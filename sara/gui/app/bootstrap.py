"""
sara.gui.app.bootstrap
Window creation and application entry point (main()).
"""
from . import events
from .events import _push
from .engine import Api

import os
import threading
import webview

from sara.orchestrator import notifications, emergency_stop

# NOTE: this file lives at sara/gui/app/bootstrap.py — one directory deeper
# than the original sara/gui/app.py. index.html itself did NOT move (it's
# still at sara/gui/index.html), so BASE_DIR must go up one extra level to
# find it, unlike the original single-file version.
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML_PATH = os.path.join(BASE_DIR, "index.html")


def _start_thread_if_open(thread, shutdown_requested, lifecycle_lock) -> bool:
    """Make the final startup decision atomic with the window-close signal."""
    with lifecycle_lock:
        if shutdown_requested.is_set():
            return False
        thread.start()
        return True


def main():
    # Lazy import — avoids a circular dependency (main.py imports this
    # module's main() as its GUI entry point, so this module cannot import
    # main.py at module load time; it's only safe once main() actually runs).
    import main as sara_main

    # Sources live in js/<group>/ and style/<group>/; the page loads the two
    # bundle files. Rebuild them if a source changed since the last launch.
    from sara.gui.build import ensure_built

    ensure_built()

    if not os.path.exists(HTML_PATH):
        raise FileNotFoundError(
            f"index.html not found at: {HTML_PATH}\n"
            f"Place index.html inside sara/gui/ folder."
        )

    # DESIGN NOTE (perceived-latency fix): window ab TURANT ban jaata
    # hai; heavy init (build_core_objects -> Whisper/Kokoro/DB, watcher,
    # emergency-stop hotkey, SaraLogic thread) ek background thread
    # (_boot_heavy) par chala gaya hai. create_window(js_api=...) ko
    # turant ek object chahiye -- _ApiProxy dete hain jiske method names
    # dir(Api) se copy kiye hain, taaki JS bridge shape shuru se hi
    # Api jaisi ho. webview.start() ab bhi MAIN thread par hi chalta
    # hai (Windows requirement) -- sirf heavy init hata hai.
    events._stop_event.clear()
    events._manual_wake_event.clear()
    _boot = {
        "api": None, "core": None, "db": None,
        "logic_thread": None, "logic_started": False, "error": None,
    }
    _boot_ready = threading.Event()
    _shutdown_requested = threading.Event()
    _lifecycle_lock = threading.Lock()
    _core_cleanup_lock = threading.Lock()
    _core_cleanup_done = False
    _api_cleanup_lock = threading.Lock()
    _api_cleanup = {"done": False, "command_worker_stopped": True}

    def _cleanup_api(api, timeout):
        """Stop API-owned workers once, including when boot and main race cleanup."""
        with _api_cleanup_lock:
            if _api_cleanup["done"]:
                return _api_cleanup["command_worker_stopped"]
            _api_cleanup["done"] = True
            try:
                _api_cleanup["command_worker_stopped"] = api._shutdown_command_worker(
                    timeout=timeout
                )
            except Exception as cleanup_error:
                _api_cleanup["command_worker_stopped"] = False
                print(
                    "[shutdown] typed-command worker failed: "
                    f"{type(cleanup_error).__name__}"
                )
            try:
                api._pref_writer.stop(timeout=3.0)
            except Exception as cleanup_error:
                print(
                    "[shutdown] preference writer failed: "
                    f"{type(cleanup_error).__name__}"
                )
            return _api_cleanup["command_worker_stopped"]

    def _cleanup_partial_core(core):
        """Release services built successfully when the voice loop never took ownership."""
        nonlocal _core_cleanup_done
        if core is None:
            return
        with _core_cleanup_lock:
            if _core_cleanup_done:
                return
            _core_cleanup_done = True

        def _step(label, fn):
            if not callable(fn):
                return
            try:
                fn()
            except Exception as cleanup_error:
                print(f"[shutdown] {label} failed: {type(cleanup_error).__name__}")

        api = _boot.get("api")
        if api is not None:
            _cleanup_api(api, timeout=3.0)

        ears = getattr(core, "ears", None)
        _step("microphone shutdown", getattr(ears, "close", None))
        for attr, method in (
            ("reminders", "shutdown"),
            ("notes_memory", "close"),
            ("tts", "shutdown"),
            ("db_writer", "shutdown"),
        ):
            component = getattr(core, attr, None)
            if component is None:
                continue
            if attr == "reminders":
                # ReminderManager is created behind _Lazy. Never turn startup
                # failure into an unbounded wait for its factory.
                ready = getattr(component, "_ready", None)
                if ready is not None and not ready.wait(timeout=2.0):
                    print("[shutdown] reminders are still initializing; cleanup deferred")
                    continue
                if getattr(component, "_error", None) is not None:
                    continue
            _step(f"{attr}.{method}", getattr(component, method, None))
        _step("database close", getattr(getattr(core, "db", None), "close", None))

    class _ApiProxy:
        """Boot ke dauraan real Api ki jagah. Method names Api class se
        hi liye hain (__dir__ override) taaki pywebview ka introspection
        sahi bridge banaye. Har call real Api ready hone tak bounded-wait
        karti hai; timeout ya boot-failure par crash/hang ki jagah ek
        safe {"ok": False, ...} deti hai."""
        _WAIT_TIMEOUT = 20.0

        def __dir__(self):
            return [n for n in dir(Api) if not n.startswith("_")]

        def __getattr__(self, name):
            if name.startswith("_") or not callable(getattr(Api, name, None)):
                raise AttributeError(name)

            def _proxied(*args, **kwargs):
                if not _boot_ready.wait(timeout=self._WAIT_TIMEOUT):
                    return {"ok": False, "reason": "booting"}
                if _boot["error"] is not None:
                    return {"ok": False, "reason": "boot_failed"}
                return getattr(_boot["api"], name)(*args, **kwargs)

            return _proxied

    def _boot_heavy():
        core = None
        logic_thread = None
        try:
            # build_core_objects() ab CoreObjects (NamedTuple) return karta
            # hai -- positional unpacking ki jagah attribute access, taaki
            # field order badalne/badhne par silent mismatch kabhi na ho.
            co = sara_main.build_core_objects(_push)
            core = co
            _boot["core"] = co
            _boot["db"] = co.db
            if _shutdown_requested.is_set():
                _boot["error"] = RuntimeError("window closed during startup")
                _cleanup_partial_core(co)
                return
            brain = co.brain
            tts = co.tts
            ears = co.ears
            db = co.db
            vision = co.vision
            reminders = co.reminders
            db_writer = co.db_writer
            lang_state = co.lang_state
            assistant_state = co.assistant_state
            notes_memory = co.notes_memory

            # FIX 4 -- Startup sound: one-time Windows system "ding" on boot
            # if "setting:startup_sound" is on (default off). Runs on a
            # background daemon thread so it never delays boot, wrapped in
            # try/except so a failure here can never block/crash boot.
            try:
                if db.get_preference("setting:startup_sound", "0") == "1":
                    import winsound
                    threading.Thread(
                        target=lambda: winsound.MessageBeep(),
                        daemon=True,
                    ).start()
            except Exception as e:
                print(f"[startup sound error] {e}")

            # NEW: file-notification watcher (sara/orchestrator/notifications.py).
            try:
                notifications.init_watcher(tts, _push, db)
            except Exception as watcher_error:
                print(
                    "[startup] file-notification watcher unavailable "
                    f"({type(watcher_error).__name__}); continuing"
                )

            # CROSS-MODALITY FIX: wahi 4 shared dicts jo neeche run_sara_logic
            # thread ko bhi jaate hain -- keyword se pass kiye hain taaki
            # arg-order par depend na karna pade.
            api = Api(
                brain, tts, ears, db, vision, reminders, lang_state, assistant_state,
                confirm_state=co.confirm_state,
                volume_state=co.volume_state,
                playback_state=co.playback_state,
                context_state=co.context_state,
                notes_memory=co.notes_memory,
            )

            # NEW: global emergency-stop hotkey (sara/orchestrator/emergency_stop.py).
            emergency_stop.register_emergency_stop(api)

            logic_thread = threading.Thread(
                target=sara_main.run_sara_logic,
                args=(
                    _push,
                    events._stop_event,
                    brain,
                    tts,
                    ears,
                    db,
                    vision,
                    reminders,
                    db_writer,
                    notes_memory,
                    events._manual_wake_event,
                    lang_state,
                    assistant_state,
                ),
                kwargs={
                    # Api(...) ko upar diye gaye EXACT same dict objects.
                    "confirm_state": co.confirm_state,
                    "volume_state": co.volume_state,
                    "playback_state": co.playback_state,
                    "context_state": co.context_state,
                    "reminder_composer": co.reminder_composer,
                },
                daemon=True,
                name="SaraLogic",
            )
            _boot["api"] = api
            _boot["logic_thread"] = logic_thread
            if not _start_thread_if_open(
                logic_thread, _shutdown_requested, _lifecycle_lock
            ):
                _boot["error"] = RuntimeError("window closed during startup")
                _cleanup_partial_core(co)
                return
            _boot["logic_started"] = True

            # Ab hi Python-side API genuinely ready hai (pehle ye push
            # create_window ke turant baad, models load hone se pehle
            # hota tha -- misleading tha). Buffered rehta hai jab tak
            # page load nahi ho jaata.
            _push('backend_ready')
        except Exception as e:
            print(f"[boot heavy error] {e}")
            _boot["error"] = e
            if logic_thread is not None and logic_thread.is_alive():
                events._stop_event.set()
            elif core is not None:
                _cleanup_partial_core(core)
            _push(
                "backend_error",
                "SARA could not finish initializing. Check the startup log and restart the app.",
            )
        finally:
            # Proxy calls ko hamesha unblock karo -- boot fail ho jaye
            # tab bhi, warna woh sab _WAIT_TIMEOUT tak latke rahenge.
            _boot_ready.set()

    events._window = webview.create_window(
        "SARA AI",
        HTML_PATH,
        js_api=_ApiProxy(),
        width=1280,
        height=800,
        min_size=(1000, 640),
        background_color="#070912",
    )

    # Any _push() call made before this fires (boot greeting, ollama
    # warm-up footer text, early wake-word status) is buffered and
    # flushed here instead of being silently dropped — see the
    # STARTUP-RACE FIX note in events.py.
    events._window.events.loaded += events._on_window_loaded  # type: ignore

    boot_thread = threading.Thread(
        target=_boot_heavy, daemon=True, name="SaraBootHeavy",
    )
    boot_thread.start()

    # DEBUG_MODE also turns on pywebview's own debug flag: this enables
    # right-click "Inspect Element" / F12 DevTools on the window (off by
    # default on the EdgeChromium/WebView2 backend) and prints any
    # WebView2/js_api bridge errors to this terminal instead of
    # swallowing them silently — essential for diagnosing cases where
    # window.pywebview.api never binds (see helpers.py hallucination-
    # filter comment / troubleshooting notes for the "preview mode, no
    # backend connected" symptom this surfaces).
    try:
        webview.start(
            debug=bool(getattr(sara_main.Config, "DEBUG_MODE", False)),
            gui="edgechromium",
            private_mode=False,
        )
    finally:
        # A backend error during webview.start() is still a shutdown path.
        # The lock also prevents the boot worker from starting SaraLogic
        # after the window has already closed.
        with _lifecycle_lock:
            _shutdown_requested.set()
            events._stop_event.set()
            if _boot["api"] is None and _boot["error"] is None:
                _boot["error"] = RuntimeError("window closed during startup")
        _boot_ready.set()
        boot_thread.join(timeout=5.0)

        logic_thread = _boot["logic_thread"]
        if logic_thread is not None and logic_thread.is_alive():
            logic_thread.join(timeout=5.0)

        api = _boot["api"]
        if not _boot["logic_started"] and not boot_thread.is_alive():
            _cleanup_partial_core(_boot["core"])

    # NEW: clean teardown for the emergency-stop hotkey and the
    # notification watcher -- mirrors the existing pref-writer/db
    # teardown immediately below (each wrapped so one failing cleanup
    # step can never block the rest of shutdown).
        _safe_shutdown("emergency-stop hook", emergency_stop.unregister_emergency_stop)
        _safe_shutdown("notification watcher", notifications.shutdown_watcher)

    # NEW: stop project-owned worker executors (planner + step-correction,
    # LLM tool-router, network-call) BEFORE the pref-writer flush and
    # db.close() below. Cooperative only: wait=False, nothing is
    # force-killed, and ThreadPoolExecutor.shutdown() is idempotent so a
    # repeated shutdown is safe. Imports live inside each try so a missing
    # optional module can never block the rest of shutdown.
        _safe_shutdown("planning executors", _shutdown_planning_executors)
        _safe_shutdown("tool-router executor", _shutdown_tool_router_executor)
        _safe_shutdown("network executor", _shutdown_network_executor)

    # Flush any pending preference writes (e.g. a slider dragged right
    # before the window was closed) before the process exits. `api` tab
    # tak nahi bana agar boot complete nahi hua/fail hua -- None-check.
        api = _boot["api"]
        command_thread_stopped = True
        if api is not None:
            command_thread_stopped = _cleanup_api(api, timeout=0.0)

    # BUGFIX: db was never closed on shutdown, so the WAL file could stay
    # unmerged/unflushed across an abrupt exit — this is what caused
    # user_name (and other preferences) to silently fail to persist
    # across restarts. Close it explicitly now (None-checked, same reason).
        db = _boot["db"]
        logic_thread = _boot["logic_thread"]
        logic_stopped = logic_thread is None or not logic_thread.is_alive()
        boot_stopped = not boot_thread.is_alive()
        if db is not None and command_thread_stopped and logic_stopped and boot_stopped:
            _safe_shutdown("database", db.close)
        elif db is not None:
            print("[shutdown] database left open because an application worker is still active")


def _safe_shutdown(label, callback):
    try:
        callback()
    except Exception as exc:
        print(f"[shutdown] {label} failed: {type(exc).__name__}")


def _shutdown_planning_executors():
    from sara.core.planning import shutdown_planning_executors

    shutdown_planning_executors(wait=False)


def _shutdown_tool_router_executor():
    from sara.core.tool_router import _shutdown_tool_call_executor

    _shutdown_tool_call_executor()


def _shutdown_network_executor():
    from sara.orchestrator.network_utils import _shutdown_network_executor

    _shutdown_network_executor()
