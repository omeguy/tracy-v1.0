from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Any, Tuple, List
import threading
import traceback
import time
import logging


@dataclass(frozen=True, slots=True)
class ThreadSpec:
    name: str
    target: Callable[..., Any]

    group: str = "default"
    args: Tuple[Any, ...] = field(default_factory=tuple)
    kwargs: Dict[str, Any] = field(default_factory=dict)

    daemon: bool = True
    restart: bool = True
    max_restarts: int = 5

    backoff_initial: float = 2.0
    backoff_max: float = 60.0


@dataclass(slots=True)
class ThreadState:
    spec: ThreadSpec
    thread: Optional[threading.Thread] = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    running: bool = False
    restarts: int = 0
    last_exception: Optional[str] = None
    backoff: float = 0.0


class ThreadManager:
    def __init__(self, logger: Optional[logging.Logger] = None):
        self.logger = logger or logging.getLogger("ThreadManager")
        self._threads: Dict[str, ThreadState] = {}
        self._lock = threading.RLock()

        self._monitor_thread: Optional[threading.Thread] = None
        self._monitor_stop = threading.Event()

    # ------------------------
    # Registration
    # ------------------------
    def register(self, spec: ThreadSpec):
        with self._lock:
            if spec.name in self._threads:
                raise ValueError(f"Thread '{spec.name}' already registered")
            self._threads[spec.name] = ThreadState(spec=spec)
        self.logger.info(f"[ThreadManager] Registered '{spec.name}' (group={spec.group}, restart={spec.restart})")

    # ------------------------
    # Start
    # ------------------------
    def start(self, name: str):
        with self._lock:
            state = self._threads.get(name)
            if not state:
                raise KeyError(f"Unknown thread '{name}'")

            if state.running and state.thread and state.thread.is_alive():
                self.logger.info(f"[ThreadManager] '{name}' already running")
                return

            state.stop_event.clear()
            state.last_exception = None
            state.backoff = 0.0

            state.thread = self._spawn_thread(state)
            state.running = True

        self.logger.info(f"[ThreadManager] Started '{name}'")

    def start_all(self, group: Optional[str] = None):
        with self._lock:
            names = [n for n, st in self._threads.items() if group is None or st.spec.group == group]
        for name in names:
            self.start(name)

    # ------------------------
    # Stop
    # ------------------------
    def stop(self, name: str, timeout: float = 5.0):
        with self._lock:
            state = self._threads.get(name)
            if not state:
                return

            if state.stop_event.is_set() and not state.running:
                return

            state.stop_event.set()
            t = state.thread

        if t and t is not threading.current_thread():
            t.join(timeout=timeout)

        with self._lock:
            state.running = False

        self.logger.info(f"[ThreadManager] Stopped '{name}'")

    def stop_all(self, group: Optional[str] = None, timeout: float = 5.0):
        with self._lock:
            names = [n for n, st in self._threads.items() if group is None or st.spec.group == group]
        for name in names:
            self.stop(name, timeout=timeout)

    # ------------------------
    # Spawn
    # ------------------------
    def _spawn_thread(self, state: ThreadState) -> threading.Thread:
        spec = state.spec
        log = self.logger

        def runner():
            try:
                kwargs = dict(spec.kwargs)
                kwargs.setdefault("stop_event", state.stop_event)
                spec.target(*spec.args, **kwargs)

            except Exception as e:
                tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
                with self._lock:
                    state.last_exception = tb
                log.error(f"[ThreadManager] Exception in '{spec.name}': {e}")

            finally:
                with self._lock:
                    state.running = False

        t = threading.Thread(
            target=runner,
            name=spec.name,
            daemon=spec.daemon,
        )
        t.start()
        return t

    # ------------------------
    # Monitor loop
    # ------------------------
    def _monitor_loop(self, interval: float):
        log = self.logger

        while not self._monitor_stop.is_set():
            time.sleep(interval)

            with self._lock:
                items: List[Tuple[str, ThreadState]] = list(self._threads.items())

            for name, state in items:
                with self._lock:
                    # If we've been asked to stop this thread, don't treat it as a crash.
                    if state.stop_event.is_set():
                        state.running = False
                        continue

                    if not state.running:
                        continue

                    alive = bool(state.thread and state.thread.is_alive())

                if alive:
                    continue

                spec = state.spec
                log.warning(f"[ThreadManager] '{name}' died.")

                with self._lock:
                    # If stop requested during race, do nothing.
                    if state.stop_event.is_set():
                        state.running = False
                        continue

                    if (not spec.restart) or (state.restarts >= spec.max_restarts):
                        log.error(
                            f"[ThreadManager] '{name}' will NOT restart "
                            f"(restart={spec.restart}, restarts={state.restarts})"
                        )
                        state.running = False
                        continue

                    # backoff
                    if state.backoff == 0:
                        state.backoff = spec.backoff_initial
                    else:
                        state.backoff = min(state.backoff * 2, spec.backoff_max)

                    wait = state.backoff
                    attempt = state.restarts + 1

                log.info(f"[ThreadManager] Restarting '{name}' in {wait:.1f}s (attempt {attempt}/{spec.max_restarts})")
                time.sleep(wait)

                with self._lock:
                    # If a stop was requested while sleeping, do not restart.
                    if state.stop_event.is_set():
                        state.running = False
                        continue

                    state.restarts += 1
                    state.stop_event.clear()
                    state.thread = self._spawn_thread(state)
                    state.running = True

    # ------------------------
    # Monitor control
    # ------------------------
    def start_monitoring(self, interval: float = 2.0):
        if self._monitor_thread and self._monitor_thread.is_alive():
            self.logger.info("[ThreadManager] Monitor already running")
            return

        self._monitor_stop.clear()

        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            args=(interval,),
            name="TM-Monitor",
            daemon=True,
        )
        self._monitor_thread.start()

        self.logger.info("[ThreadManager] Monitoring started")

    def stop_monitoring(self):
        self._monitor_stop.set()
        if self._monitor_thread:
            self._monitor_thread.join(timeout=5.0)
        self.logger.info("[ThreadManager] Monitoring stopped")

    # ------------------------
    # Introspection
    # ------------------------
    def list_status(self):
        with self._lock:
            items = list(self._threads.items())

        out = []
        for name, state in items:
            out.append({
                "name": name,
                "group": state.spec.group,
                "alive": bool(state.thread and state.thread.is_alive()),
                "running": state.running,
                "restarts": state.restarts,
                "restart_enabled": state.spec.restart,
                "last_exception": state.last_exception,
            })
        return out
