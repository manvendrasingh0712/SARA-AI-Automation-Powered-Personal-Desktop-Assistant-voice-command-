"""
sara.audio.tts.player
Persistent sounddevice/pygame playback worker shared across speak() calls.
"""
from __future__ import annotations

from .synth import _apply_volume


import logging
import os
import queue
import re
import threading
import time
from typing import Optional

import numpy as np

from config import Config
from sara.core.diag import swallowed

logger = logging.getLogger("sara.core_logic")

try:
    import sounddevice as sd

    _SD_OK = True
except (ImportError, OSError):
    _SD_OK = False
    sd = None
    print("[TTS] sounddevice not found — pip install sounddevice")

try:
    import pygame

    _PG_OK = True
except ImportError:
    _PG_OK = False
    pygame = None

try:
    from kokoro_onnx import Kokoro

    _KOKORO_OK = True
except ImportError:
    _KOKORO_OK = False
    Kokoro = None
    print("[TTS] kokoro-onnx not found — pip install kokoro-onnx")

try:
    import onnxruntime as _ort

    _ORT_OK = True
except ImportError:
    _ORT_OK = False
    _ort = None

# ── Constants ─────────────────────────────────────────────────────────────────
_SAMPLE_RATE = 24000  # Kokoro v1.0 native output rate
_CHANNELS = 1
_POLL_S = 0.008
_MIN_CHUNK = 8
_MAX_CHUNK = 180
_FIRST_TRIGGER = 5  # lowered from 8 — flush first micro-chunk sooner
_QUEUE_TIMEOUT = 15.0

_PLAY_BUFFER_MS = int(getattr(Config, "TTS_PLAYBACK_BUFFER_MS", 40))
# CHANGED: "low" -> "high". Confirmed via real run log ("output stream
# status: output underflow" x3 at startup) that "low" doesn't give
# PortAudio enough OS-level buffer headroom to survive the CPU/GIL burst
# from concurrent Whisper GPU load + Kokoro CUDA session build at boot.
# "high" trades a small amount of extra output latency (~10-20ms) for
# eliminating that audible underflow glitch -- a net perceived-quality
# win. Explicit Config.TTS_SD_LATENCY (if set) still overrides this.
_PLAY_LATENCY = getattr(Config, "TTS_SD_LATENCY", "high")
_BLOCK_SIZE = max(256, int(_SAMPLE_RATE * _PLAY_BUFFER_MS / 1000))

# Sub-chunk size used when feeding PCM into the persistent player's queue —
# keeps individual queued items small so stop()/clear() during playback
# takes effect within a few blocks instead of after one giant array drains.
_ENQUEUE_CHUNK_SAMPLES = _BLOCK_SIZE * 4

# Bounded queue for handing played blocks off to the AEC far-end feeder
# thread. Small and lossy by design — dropping an occasional block just
# means a few ms less far-end reference data, which AEC tolerates fine;
# blocking the real-time callback to guarantee delivery is far worse.
_FAR_END_QUEUE_MAXSIZE = 64
_FAR_END_IDLE_POLL_S = 0.5

# Same pattern, reused for the GUI orb's live TTS level meter (see
# _PersistentPlayer._callback/_level_worker below): small + lossy so the
# real-time output callback never blocks, RMS math + ~10-15Hz throttling
# both happen off-thread.
_LEVEL_QUEUE_MAXSIZE = 8
_LEVEL_IDLE_POLL_S = 0.5
_WORKER_JOIN_TIMEOUT_S = 1.0
_LEVEL_PUSH_INTERVAL_S = float(getattr(Config, "AUDIO_LEVEL_PUSH_INTERVAL_S", 0.08))
_LEVEL_PEAK_RMS = float(getattr(Config, "AUDIO_LEVEL_TTS_PEAK_RMS", 6000.0))

_ORT_INTRA_THREADS = int(getattr(Config, "ORT_INTRA_THREADS", os.cpu_count() or 4))
_ORT_INTER_THREADS = int(getattr(Config, "ORT_INTER_THREADS", 1))

_WARMUP_TEXTS_EN = ["Hi.", "This is a warm up sentence for the model."]
_WARMUP_TEXTS_HI = ["नमस्ते।"]
_WARMUP_WAIT_S = float(getattr(Config, "TTS_WARMUP_WAIT_S", 2.0))

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

# CUDA availability, decided once at import time — drives adaptive queue sizing.
_CUDA_AVAILABLE = bool(
    _ORT_OK and "CUDAExecutionProvider" in _ort.get_available_providers()
)

# Adaptive queue sizing — GPU path synthesizes faster, so deeper queues keep
# the pipeline fed without wasting memory on CPU-only setups.
_SYNTH_QUEUE_SIZE = int(
    getattr(Config, "TTS_SYNTH_QUEUE_SIZE", 12 if _CUDA_AVAILABLE else 8)
)
_PLAY_QUEUE_SIZE = int(
    getattr(Config, "TTS_PLAY_QUEUE_SIZE", 6 if _CUDA_AVAILABLE else 4)
)

# Short-phrase PCM cache (greetings, acks, wake responses, etc.)
_PHRASE_CACHE_MAX = int(getattr(Config, "TTS_PHRASE_CACHE_SIZE", 64))
_PHRASE_CACHE_MAXLEN = int(getattr(Config, "TTS_PHRASE_CACHE_MAXLEN", 40))


# ══════════════════════════════════════════════════════════════════════════════
#  LANGUAGE DETECTION
# ══════════════════════════════════════════════════════════════════════════════




# ══════════════════════════════════════════════════════════════════════════════
#  SEGMENT-COMPLETION SENTINEL
# ══════════════════════════════════════════════════════════════════════════════


class _SegmentEnd:
    """Zero-audio marker pushed into the persistent player's `_chunk_q`
    right after one segment's PCM sub-chunks (see `enqueue()`). This is
    what lets a caller enqueue segment N+1 *while segment N is still
    playing* (no gap) and still learn precisely when segment N's audio
    is done: when the real-time callback pops this marker off the same
    ordered queue (meaning every sample before it has already been
    written to the device), it sets `event`. If the segment's audio is
    instead dropped before the callback gets to it (stop()/clear()
    during playback), `clear()` fires `event` itself so a waiter never
    blocks forever on a marker that will now never reach the callback.
    Carries no audio and costs the callback nothing beyond a cheap,
    non-blocking `Event.set()`."""

    __slots__ = ("event",)

    def __init__(self, event: threading.Event) -> None:
        self.event = event

class _SegmentStart:
    """Zero-audio marker pushed into the persistent player's `_chunk_q`
    right before one segment's PCM sub-chunks. When the real-time callback
    pops this marker, it sets `event`, allowing callers to know precisely
    when a segment begins playing out of the speaker."""
    
    __slots__ = ("event",)

    def __init__(self, event: threading.Event) -> None:
        self.event = event


# ══════════════════════════════════════════════════════════════════════════════
#  PERSISTENT PLAYER  (v11 — single long-lived OutputStream, non-blocking
#  real-time callback, AEC far-end feed on a dedicated background thread.
#  v16 — segments hand off to the SAME ordered queue with no inter-segment
#  wait, and the callback reuses a persistent scratch buffer instead of
#  allocating one every call.)
# ══════════════════════════════════════════════════════════════════════════════


class _PersistentPlayer:
    """
    One sounddevice OutputStream, opened once and kept alive for the whole
    TextToSpeech object lifetime, fed through a queue instead of being
    opened/closed per spoken segment.

    AEC far-end feed (v11): the real-time `_callback` does ONLY a
    queue.put_nowait() of the exact block it just wrote — no locks, no
    resampling, no native calls. A separate `_far_end_worker` thread
    drains that queue and does the actual `aec.feed_far_end()` work
    (resample + WebRTC APM call), completely off the real-time audio
    path. This is what "output underflow" in earlier logs was actually
    caused by — that work running directly inside the callback.

    v16 (LATENCY): `enqueue()` can be called for segment N+1 while
    segment N's audio is still draining from `_chunk_q` — both segments'
    sub-chunks land in the SAME FIFO queue, so the callback just keeps
    consuming continuously with no gap between segments, no reordering,
    and no overlap (only one `_current` chunk is ever being read from at
    a time). `play_and_wait()` and `_playback_worker` (engine.py) use the
    optional `_SegmentEnd` completion marker instead of blocking until
    the queue looks empty from another thread.
    """

    def __init__(self, aec=None, on_level=None) -> None:
        self._aec = aec
        self._chunk_q: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=256)
        self._current: Optional[np.ndarray] = None
        self._current_pos: int = 0
        self._clear_flag = threading.Event()
        self._stream = None
        self._closed = False

        # Live TTS level meter for the GUI orb (js/home.js 'ev:audio_level').
        # on_level(level: float), 0.0-1.0, called from _level_worker's own
        # background thread — never from _callback (the real-time thread).
        # If omitted, behaves exactly as before (no added overhead).
        self._on_level = on_level
        self._level_q: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=_LEVEL_QUEUE_MAXSIZE)
        self._level_stop = threading.Event()
        self._level_thread: Optional[threading.Thread] = None
        if self._on_level is not None:
            self._level_thread = threading.Thread(
                target=self._level_worker, daemon=True, name="TTS-Level"
            )
            self._level_thread.start()

        # v16 (PERF): persistent, grow-only scratch buffer for the
        # real-time callback's output block — avoids allocating a fresh
        # np.zeros(...) array on every callback invocation (every
        # _PLAY_BUFFER_MS). Sized for the configured blocksize up front;
        # sounddevice with a fixed `blocksize=` always requests exactly
        # that many frames, so this is expected to never need to grow in
        # practice — the shape check below just makes a different
        # `frames` value safe instead of assumed.
        self._scratch_block = np.zeros(_BLOCK_SIZE, dtype=np.int16)

        # T15 ducking state. _duck_target is written from other threads as a
        # plain float; _duck_gain/_duck_step are only advanced by _callback.
        self._duck_target: float = 1.0
        self._duck_gain: float = 1.0
        self._duck_step: float = 1.0
        self._duck_idx = np.arange(1, _BLOCK_SIZE + 1, dtype=np.float32)
        self._duck_buf = np.zeros(_BLOCK_SIZE, dtype=np.float32)

        self._far_end_q: "queue.Queue[np.ndarray]" = queue.Queue(
            maxsize=_FAR_END_QUEUE_MAXSIZE
        )
        self._far_end_stop = threading.Event()
        self._far_end_thread: Optional[threading.Thread] = None
        if self._aec is not None:
            self._far_end_thread = threading.Thread(
                target=self._far_end_worker, daemon=True, name="TTS-AEC-FarEnd"
            )
            self._far_end_thread.start()

        if _SD_OK and sd is not None:
            self._open_stream()
        elif getattr(Config, "DEBUG_MODE", False):
            print(
                "[TTS] sounddevice unavailable — persistent player will use "
                "pygame fallback (per-call, no continuous AEC reference)."
            )

    def _open_stream(self) -> None:
        try:
            self._stream = sd.OutputStream(
                samplerate=_SAMPLE_RATE,
                channels=_CHANNELS,
                dtype="int16",
                blocksize=_BLOCK_SIZE,
                latency=_PLAY_LATENCY,
                callback=self._callback,
            )
            self._stream.start()
            if getattr(Config, "DEBUG_MODE", False):
                print("[TTS] Persistent OutputStream opened.")
        except Exception as e:
            print(f"[TTS] Persistent OutputStream open failed: {e}")
            self._stream = None

    def _far_end_worker(self) -> None:
        """Runs off the real-time thread. Does the actual resample +
        WebRTC APM far-end feed work that used to live inside _callback."""
        while not self._far_end_stop.is_set():
            try:
                block = self._far_end_q.get(timeout=_FAR_END_IDLE_POLL_S)
            except queue.Empty:
                continue
            try:
                self._aec.feed_far_end(block, _SAMPLE_RATE)
            except Exception as _exc:
                swallowed(None, "player._far_end_worker:287", _exc)

    def _level_worker(self) -> None:
        """Background consumer for the live TTS level meter (see
        _callback below). Does the RMS math and the ~10-15Hz throttling
        itself, so the real-time output callback never does more than a
        lossy queue.put_nowait()."""
        last_push = 0.0
        while not self._level_stop.is_set():
            try:
                block = self._level_q.get(timeout=_LEVEL_IDLE_POLL_S)
            except queue.Empty:
                continue
            now = time.monotonic()
            if now - last_push < _LEVEL_PUSH_INTERVAL_S:
                continue
            last_push = now
            try:
                rms = float(np.sqrt(np.mean(block.astype(np.float32) ** 2)))
                self._on_level(min(1.0, rms / _LEVEL_PEAK_RMS))
            except Exception as _exc:
                swallowed(None, "player._level_worker:308", _exc)

    def _callback(self, outdata, frames, time_info, status) -> None:
        if status and getattr(Config, "DEBUG_MODE", False):
            print(f"[TTS] output stream status: {status}")

        if self._clear_flag.is_set():
            self._current = None
            self._current_pos = 0
            self._clear_flag.clear()

        scratch = self._scratch_block
        if scratch.shape[0] < frames:
            # Only happens if sounddevice ever calls back with more
            # frames than the configured blocksize — grow once and keep
            # the larger buffer rather than reallocating every call.
            scratch = np.zeros(frames, dtype=np.int16)
            self._scratch_block = scratch
        block = scratch[:frames]
        block.fill(0)

        filled = 0
        while filled < frames:
            if self._current is None or self._current_pos >= len(self._current):
                try:
                    item = self._chunk_q.get_nowait()
                except queue.Empty:
                    break
                if isinstance(item, _SegmentEnd):
                    try:
                        item.event.set()
                    except Exception:
                        pass
                    continue
                if isinstance(item, _SegmentStart):
                    try:
                        item.event.set()
                    except Exception:
                        pass
                    continue
                self._current = item
                self._current_pos = 0
            remaining = len(self._current) - self._current_pos
            take = min(frames - filled, remaining)
            block[filled : filled + take] = self._current[
                self._current_pos : self._current_pos + take
            ]
            self._current_pos += take
            filled += take

        target = self._duck_target
        if target != 1.0 or self._duck_gain != 1.0:
            try:
                self._apply_duck(block, frames, target)
            except Exception:
                pass

        outdata[:, 0] = block

        # Live TTS level meter hand-off — same lock-free, non-blocking
        # pattern as the AEC far-end feed just below. `filled` is only
        # >0 when real speech samples were actually written this block
        # (an empty chunk_q leaves `block` all zeros, i.e. the stream is
        # idle between utterances) — skip the queue entirely then so we
        # don't waste cycles pushing/consuming silence.
        if self._on_level is not None and filled > 0:
            try:
                self._level_q.put_nowait(block.copy())
            except queue.Full:
                pass

        # v11: hand off to the background thread instead of processing
        # here — this line must stay a cheap, non-blocking, lock-free
        # enqueue, since it runs on the real-time audio thread.
        #
        # v16: `block` is now a VIEW into the persistent, REUSED
        # `self._scratch_block` — the NEXT callback will `fill(0)` (or
        # overwrite) that same memory before the far-end worker thread
        # necessarily gets to read it. A previous version of this could
        # skip the copy because `block` used to be a fresh allocation
        # every call; now it must be copied explicitly for the
        # cross-thread hand-off, or AEC could end up fed stale/corrupted
        # reference audio. Only costs an allocation when AEC is active.
        if self._aec is not None:
            try:
                self._far_end_q.put_nowait(block.copy())
            except queue.Full:
                pass  # dropping one far-end block is harmless; blocking here is not

    @property
    def duck_active(self) -> bool:
        """True while a duck (gain below unity) is requested."""
        return self._duck_target < 1.0

    def set_duck_gain(self, db: float, ramp_ms: int) -> None:
        """Request output gain `db` (<= 0; 0 restores) reached over `ramp_ms`.
        Lock-free: only plain floats are written; never raises."""
        try:
            db_f = max(-60.0, min(0.0, float(db)))
            ramp = max(1.0, min(1000.0, float(ramp_ms)))
            if db_f != db_f or ramp != ramp:
                return
            target = 1.0 if db_f >= 0.0 else 10.0 ** (db_f / 20.0)
            blocks = max(1.0, ramp / 1000.0 * _SAMPLE_RATE / _BLOCK_SIZE)
            span = max(abs(self._duck_gain - target), 1e-6)
            self._duck_step = span / blocks
            self._duck_target = target
        except Exception as _exc:
            swallowed(None, "player.set_duck_gain:416", _exc)

    def _apply_duck(self, block: np.ndarray, frames: int, target: float) -> None:
        """Real-time: scale `block` in place by a gain ramping one step toward
        `target`. No locks, no logging, preallocated buffers."""
        g0 = self._duck_gain
        if g0 < target:
            g1 = min(target, g0 + self._duck_step)
        elif g0 > target:
            g1 = max(target, g0 - self._duck_step)
        else:
            g1 = g0
        self._duck_gain = g1
        gains = self._duck_buf
        if gains.shape[0] < frames:
            gains = np.zeros(frames, dtype=np.float32)
            self._duck_buf = gains
            self._duck_idx = np.arange(1, frames + 1, dtype=np.float32)
        gains = gains[:frames]
        if g1 == g0:
            gains.fill(g1)
        else:
            np.multiply(self._duck_idx[:frames], (g1 - g0) / frames, out=gains)
            gains += g0
        np.multiply(block, gains, out=gains)
        block[:] = gains

    def enqueue(
        self,
        pcm: np.ndarray,
        volume: float = 1.0,
        on_complete: Optional[threading.Event] = None,
        on_start: Optional[threading.Event] = None,
    ) -> None:
        """Queue `pcm` (raw int16 audio) onto the single ordered playback
        queue. If `on_complete` is given, it is set exactly once — either
        when this segment's audio has actually finished playing (the
        real-time callback reached the marker placed after it) or when
        it gets dropped by `clear()` (stop/barge-in) before that happens.
        Safe to call again for the NEXT segment before this one has
        finished playing — both segments' sub-chunks land in the same
        FIFO queue in call order, so playback stays gap-free and strictly
        sequential with no overlap."""
        if pcm is not None and len(pcm) > 0:
            if on_start is not None:
                self._chunk_q.put(_SegmentStart(on_start))
            pcm = _apply_volume(pcm, volume)
            for i in range(0, len(pcm), _ENQUEUE_CHUNK_SAMPLES):
                self._chunk_q.put(pcm[i : i + _ENQUEUE_CHUNK_SAMPLES])
        if on_complete is not None:
            self._chunk_q.put(_SegmentEnd(on_complete))

    def clear(self) -> None:
        while True:
            try:
                item = self._chunk_q.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _SegmentEnd):
                # This segment's audio is being dropped before the
                # real-time callback ever reached it — fire its
                # completion event now so anything waiting on it (e.g.
                # play_and_wait()) doesn't block forever on a marker
                # that will never reach the callback.
                try:
                    item.event.set()
                except Exception as _exc:
                    swallowed(None, "player.clear:483", _exc)
            # _SegmentStart is intentionally dropped without firing, so
            # UI callbacks for cancelled segments never trigger.
        self._duck_target = 1.0
        self._clear_flag.set()

    def _pygame_play_and_wait(
        self, pcm: np.ndarray, stop_event: threading.Event
    ) -> bool:
        if not (_PG_OK and pygame is not None):
            return False
        if self._aec is not None:
            try:
                self._far_end_q.put_nowait(pcm)
            except queue.Full as _exc:
                swallowed(None, "player._pygame_play_and_wait:498", _exc)
        try:
            stereo = np.column_stack([pcm, pcm])
            sound = pygame.sndarray.make_sound(stereo)
            channel = sound.play()
            if channel:
                while channel.get_busy():
                    if stop_event.is_set():
                        channel.stop()
                        return True
                    time.sleep(_POLL_S)
        except Exception as e:
            if getattr(Config, "DEBUG_MODE", False):
                print(f"[TTS] pygame fallback error: {e}")
        return False

    def play_and_wait(
        self, pcm: np.ndarray, stop_event: threading.Event, volume: float = 1.0
    ) -> bool:
        """Plays `pcm` (already-synthesized int16 audio) and blocks the
        CALLING thread until it finishes or `stop_event` is set. Returns
        True if interrupted. The actual audio hardware I/O happens on the
        persistent stream's own callback thread — this call just enqueues
        and waits on a completion Event, so it's safe to run this from a
        worker thread while other work (e.g. synthesizing the next
        segment) proceeds concurrently on the caller side."""
        if pcm is None or len(pcm) == 0:
            return False

        if self._stream is None:
            return self._pygame_play_and_wait(_apply_volume(pcm, volume), stop_event)

        done = threading.Event()
        self.enqueue(pcm, volume, on_complete=done)
        while True:
            if stop_event.is_set():
                self.clear()
                return True
            if done.wait(timeout=_POLL_S):
                return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._far_end_stop.set()
        self._level_stop.set()
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        self._stream = None
        current = threading.current_thread()
        for worker in (self._far_end_thread, self._level_thread):
            if worker is not None and worker is not current:
                worker.join(timeout=_WORKER_JOIN_TIMEOUT_S)
                if worker.is_alive():
                    logger.warning("[TTS] player worker %s did not exit during close", worker.name)


def _drain(q: queue.Queue) -> None:
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            break
