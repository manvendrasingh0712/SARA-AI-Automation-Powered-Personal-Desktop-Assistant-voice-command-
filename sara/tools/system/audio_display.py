"""
sara.tools.system.audio_display
System volume and screen-brightness control.
"""
from ._shared import _ensure_windows

import logging
import re
import platform
import threading



from config import Config
from sara.core.com_thread import run_on_com_thread

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"
_BRIGHTNESS_CONTROL_LOCK = threading.RLock()

# PRODUCTION-AUDIT FIX: previously computed as os.path.join(os.getcwd(),
# "sara_notes.txt"), which meant launching the app from a different
# working directory could silently point at a different physical file
# than the one database.py/reminders.py use. Now resolved from a single,
# CWD-independent, project-root-based path defined once in config.py.
_NOTES_FILE = Config.NOTES_FILE_PATH

# FINAL PRODUCTION POLISH: single canonical definition, used by
# get_notes() below to parse each "[timestamp] text" line back out of
# sara_notes.txt. Previously this regex existed in two places — one
# unreachable/dead copy mis-indented inside clear_notes(), and one real
# copy declared AFTER get_notes() (which only worked because Python
# resolves names inside a function body at call time, not definition
# time — fragile and confusing to read). Consolidated here, declared
# before anything references it.
_NOTE_LINE_RE = re.compile(r"^\[(?P<ts>[^\]]+)\]\s?(?P<text>.*)$")




# ============================================================
# VOLUME
# ============================================================


def set_volume(level: int) -> str:
    _ensure_windows()

    try:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        level = max(0, min(100, int(level)))

        def _work():
            # every COM pointer is created, used and deleted HERE, on the one COM thread (sara/core/com_thread.py)
            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume = cast(interface, POINTER(IAudioEndpointVolume))
            volume.SetMasterVolumeLevelScalar(level / 100.0, None)
            del volume, interface, devices

        run_on_com_thread(_work)
        return f"Volume set to {level}%."
    except ImportError:
        return "Volume control requires 'pycaw' and 'comtypes'. Run: pip install pycaw comtypes"
    except Exception as e:
        logger.error(f"set_volume failed: {e}")
        return "Sorry, I couldn't set the volume right now."


def adjust_volume(delta: int) -> str:
    _ensure_windows()

    try:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        def _work():
            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume = cast(interface, POINTER(IAudioEndpointVolume))
            # BUG FIX: GetMasterVolumeLevelScalar can return None on some drivers
            current = volume.GetMasterVolumeLevelScalar()
            if current is None:
                current = 0.0
            new = max(0.0, min(1.0, current + (delta / 100.0)))
            volume.SetMasterVolumeLevelScalar(new, None)
            del volume, interface, devices
            return new

        new_level = run_on_com_thread(_work)
        return f"Volume adjusted to {round(new_level * 100)}%."
    except ImportError:
        return "Volume control requires 'pycaw' and 'comtypes'. Run: pip install pycaw comtypes"
    except Exception as e:
        logger.error(f"adjust_volume failed: {e}")
        return "Sorry, I couldn't adjust the volume right now."


def _volume_endpoint_operation(operation, level=None, delta=None):
    """Run one atomic endpoint read/write/readback on SARA's COM thread."""
    _ensure_windows()
    from ctypes import POINTER, cast
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    def _work():
        devices = AudioUtilities.GetSpeakers()
        interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume = cast(interface, POINTER(IAudioEndpointVolume))
        try:
            current = volume.GetMasterVolumeLevelScalar()
            if current is None:
                raise RuntimeError("audio endpoint did not report its current volume")
            previous = max(0, min(100, round(float(current) * 100)))
            if operation == "get":
                return previous, previous, previous
            if operation == "set":
                target = max(0, min(100, int(level)))
            elif operation == "adjust":
                target = max(0, min(100, previous + int(delta)))
            else:
                raise ValueError("unsupported volume operation")
            volume.SetMasterVolumeLevelScalar(target / 100.0, None)
            observed = volume.GetMasterVolumeLevelScalar()
            if observed is None:
                raise RuntimeError("audio endpoint did not report volume after the change")
            actual = max(0, min(100, round(float(observed) * 100)))
            return previous, target, actual
        finally:
            del volume, interface, devices

    return run_on_com_thread(_work)


def get_volume_level() -> int:
    """Read the Windows master volume; unlike the legacy API, errors propagate."""
    return _volume_endpoint_operation("get")[2]


def set_volume_level_verified(level: int) -> tuple[int, int, int]:
    """Set a clamped master-volume percentage and return prior/requested/read-back."""
    return _volume_endpoint_operation("set", level=level)


def adjust_volume_level_verified(delta: int) -> tuple[int, int, int]:
    """Atomically adjust the current master volume and return prior/requested/read-back."""
    return _volume_endpoint_operation("adjust", delta=delta)


# ============================================================
# BRIGHTNESS
# ============================================================


def get_brightness_status() -> str:
    try:
        import screen_brightness_control as sbc

        levels = run_on_com_thread(sbc.get_brightness)
        level = levels[0] if isinstance(levels, list) else levels
        return f"Screen brightness is currently at {level}%."
    except ImportError:
        return "Brightness control requires 'screen-brightness-control'. Run: pip install screen-brightness-control"
    except Exception as e:
        logger.error(f"get_brightness_status failed: {e}")
        return "Sorry, I couldn't retrieve the brightness right now."


def _brightness_readback(sbc) -> int:
    values = run_on_com_thread(sbc.get_brightness)
    value = values[0] if isinstance(values, (list, tuple)) else values
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError("display provider did not return a numeric brightness")
    return max(0, min(100, round(float(value))))


def get_brightness_level() -> int:
    """Read primary-display brightness; provider and unsupported-device errors propagate."""
    import screen_brightness_control as sbc

    with _BRIGHTNESS_CONTROL_LOCK:
        return _brightness_readback(sbc)


def _brightness_change(*, level=None, delta=None) -> tuple[int, int, int]:
    import screen_brightness_control as sbc

    with _BRIGHTNESS_CONTROL_LOCK:
        previous = _brightness_readback(sbc)
        target = (
            max(0, min(100, int(level)))
            if level is not None
            else max(0, min(100, previous + int(delta)))
        )
        run_on_com_thread(lambda: sbc.set_brightness(target))
        actual = _brightness_readback(sbc)
        return previous, target, actual


def set_brightness_level_verified(level: int) -> tuple[int, int, int]:
    """Set brightness and return prior/requested/read-back percentages."""
    return _brightness_change(level=level)


def adjust_brightness_level_verified(delta: int) -> tuple[int, int, int]:
    """Adjust brightness under a process lock and return prior/requested/read-back."""
    return _brightness_change(delta=delta)


def set_brightness(level: int) -> str:
    try:
        import screen_brightness_control as sbc

        level = max(0, min(100, int(level)))
        run_on_com_thread(lambda: sbc.set_brightness(level))
        return f"Brightness set to {level}%."
    except ImportError:
        return "Brightness control requires 'screen-brightness-control'. Run: pip install screen-brightness-control"
    except Exception as e:
        logger.error(f"set_brightness failed: {e}")
        return "Sorry, I couldn't set the brightness right now."


def adjust_brightness(delta: int) -> str:
    try:
        import screen_brightness_control as sbc

        current = run_on_com_thread(sbc.get_brightness)
        current = current[0] if isinstance(current, list) else current
        new_level = max(0, min(100, current + delta))
        run_on_com_thread(lambda: sbc.set_brightness(new_level))
        return f"Brightness adjusted to {new_level}%."
    except ImportError:
        return "Brightness control requires 'screen-brightness-control'. Run: pip install screen-brightness-control"
    except Exception as e:
        logger.error(f"adjust_brightness failed: {e}")
        return "Sorry, I couldn't adjust the brightness right now."
