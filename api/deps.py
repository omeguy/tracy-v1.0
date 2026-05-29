# api/deps.py
from __future__ import annotations

import traceback

import os
import sys
import time
import signal
import threading
import subprocess
import logging
from dataclasses import dataclass, field
from typing import Any, Optional, Deque, List, Tuple
from collections import deque
from pathlib import Path

from tracy.config.setup_config import DBConfig, RedisConfig
from tracy.services.cache import Cache
from tracy.services.db import DB
from tracy.core.db_manager import DBManager


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, default))
    except Exception:
        return int(default)


def _env_str(key: str, default: str = "") -> str:
    return (os.getenv(key, default) or default).strip()


# ----------------------------
# Engine subprocess supervisor
# ----------------------------
class _MemLogHandler(logging.Handler):
    def __init__(self, buf):
        super().__init__()
        self._buf = buf

    def emit(self, record):
        try:
            ts = time.time()
            msg = self.format(record)
            # Store the real logger name (Tracy.Main, Tracy.API, etc).
            self._buf.append((ts, record.name, msg))
        except Exception:
            pass


@dataclass(slots=True)
class EngineProc:
    started_at: float
    last_exit_code: Optional[int] = None
    logs: Deque[Tuple[float, str, str]] = field(default_factory=lambda: deque(maxlen=2000))


@dataclass(slots=True)
class EngineSupervisor:
    """
    Runs tracy/main.py in-process (thread) and captures logs.

    Option B:
      - API becomes READY first
      - Engine starts (and bots run) either automatically after READY or via /engine/start
      - Logs are kept in memory (for /engine/logs)
    """
    logger: Any
    project_root: Path

    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _proc: Optional[EngineProc] = field(default=None, init=False, repr=False)

    _thread: Optional[threading.Thread] = field(default=None, init=False, repr=False)
    _shutdown_event: threading.Event = field(default_factory=threading.Event, init=False, repr=False)

    _log_handler: Optional[logging.Handler] = field(default=None, init=False, repr=False)

    def __post_init__(self):
        pass

    def _engine_script(self) -> Path:
        return self.project_root / "tracy" / "main.py"

    def is_running(self) -> bool:
        with self._lock:
            t = self._thread
            return bool(t and t.is_alive())

    def status(self) -> dict:
        with self._lock:
            if not self._proc:
                return {
                    "running": False,
                    "pid": None,
                    "started_at": None,
                    "uptime_sec": 0,
                    "returncode": None,
                    "last_exit_code": None,
                }

            now = time.time()
            running = self.is_running()
            return {
                "running": running,
                "pid": None,
                "started_at": self._proc.started_at,
                "uptime_sec": int(now - self._proc.started_at) if self._proc.started_at else 0,
                "returncode": None if running else self._proc.last_exit_code,
                "last_exit_code": self._proc.last_exit_code,
            }

    def start(self) -> dict:
        with self._lock:
            if self.is_running():
                return {"ok": True, "already_running": True, **self.status()}

            self._shutdown_event.clear()

            ep = EngineProc(started_at=time.time())
            self._proc = ep

            # Attach memory logger to ROOT so AppLogger("Tracy.Main") cannot remove it.
            root = logging.getLogger()
            h = _MemLogHandler(ep.logs)
            h._tracy_capture_handler = True
            h.setLevel(logging.DEBUG)
            h.setFormatter(logging.Formatter("%(levelname)s | %(name)s | %(message)s"))

            # optional: only keep Tracy.* logs (filters noisy libs)
            class _TracyFilter(logging.Filter):
                def filter(self, record: logging.LogRecord) -> bool:
                    return record.name.startswith("Tracy.")

            h.addFilter(_TracyFilter())

            root.addHandler(h)
            self._log_handler = h

            def _run():
                # Let /engine/start return before MT5 initialization can block the API thread.
                time.sleep(0.25)
                try:
                    # Make "core", "services", and "config" resolvable as top-level modules.
                    try:
                        pkg_root_linux = str((self.project_root / "tracy").resolve())
                    except Exception:
                        pkg_root_linux = "/opt/tracy/tracy"

                    pkg_root_wine = r"Z:\opt\tracy\tracy"

                    if pkg_root_linux not in sys.path:
                        sys.path.insert(0, pkg_root_linux)
                    if pkg_root_wine not in sys.path:
                        sys.path.insert(0, pkg_root_wine)

                    from tracy import main as tracy_main
                    tracy_main.main(shutdown_event=self._shutdown_event)

                    with self._lock:
                        if self._proc:
                            self._proc.last_exit_code = 0

                except SystemExit as e:
                    code = getattr(e, "code", None)
                    try:
                        code = int(code)
                    except Exception:
                        code = 0

                    with self._lock:
                        if self._proc:
                            self._proc.last_exit_code = code

                except Exception as e:
                    tb = traceback.format_exc()

                    with self._lock:
                        if self._proc:
                            self._proc.last_exit_code = 1
                            try:
                                ts = time.time()
                                self._proc.logs.append((ts, "stderr", f"Engine thread crashed: {e}"))
                                for line in tb.splitlines():
                                    self._proc.logs.append((ts, "stderr", line))
                            except Exception:
                                pass

                    try:
                        self.logger.error(f"[EngineSupervisor] Engine thread crashed: {e}")
                        self.logger.error(tb)
                    except Exception:
                        pass

            t = threading.Thread(target=_run, daemon=True)
            self._thread = t
            t.start()

            return {"ok": True, "already_running": False, **self.status()}

    def stop(self, *, timeout_sec: int = 12) -> dict:
        with self._lock:
            if not self._proc:
                return {"ok": True, "not_running": True, **self.status()}

            if not self.is_running():
                return {"ok": True, "not_running": True, **self.status()}

            self._shutdown_event.set()
            t = self._thread

        if t:
            t.join(timeout=max(1, int(timeout_sec)))

        with self._lock:
            running = self.is_running()

            if self._log_handler is not None:
                try:
                    # Remove from root where we attached it.
                    logging.getLogger().removeHandler(self._log_handler)
                except Exception:
                    pass
                self._log_handler = None

        return {"ok": True, "not_running": (not running), **self.status()}

    def restart(self, *, timeout_sec: int = 12) -> dict:
        self.stop(timeout_sec=timeout_sec)
        return self.start()

    def logs(self, *, tail: int = 200) -> List[dict]:
        with self._lock:
            if not self._proc:
                return []
            items = list(self._proc.logs)[-max(1, int(tail)) :]
        return [{"ts": ts, "stream": s, "line": line} for (ts, s, line) in items]

    def _drain_stream(self, stream, stream_name: str, ep: EngineProc) -> None:
        return


# ----------------------------
# Infra (API dependencies)
# ----------------------------
@dataclass(slots=True)
class Infra:
    cache: Cache
    db: DB
    dbm: DBManager
    bot_name: str
    engine: EngineSupervisor


_infra: Optional[Infra] = None


def get_infra() -> Infra:
    if _infra is None:
        raise RuntimeError("Infra not initialized yet (startup not run).")
    return _infra


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _ensure_strategies_table_shape(db: DB) -> None:
    try:
        cols = db.fetchall("SHOW COLUMNS FROM strategies")
    except Exception as e:
        raise RuntimeError(f"[READY] Missing required table 'strategies' in DB. Error: {e}")

    have = {str(r.get("Field") if isinstance(r, dict) else r[0]).lower() for r in (cols or [])}
    missing = [c for c in ("name", "class_name", "python_code", "approved") if c not in have]
    if missing:
        raise RuntimeError(
            "[READY] Table 'strategies' exists but columns are wrong. "
            f"Missing: {missing}. "
            "Create/alter it to include (name, class_name, python_code, approved)."
        )

    db.fetchone("SELECT name, class_name, approved FROM strategies LIMIT 1")


def init_infra(*, logger: Any) -> Infra:
    global _infra
    if _infra is not None:
        return _infra

    redis_cfg = RedisConfig.load()
    db_cfg = DBConfig.load()

    cache = Cache(cfg=redis_cfg, logger=logger)
    cache.ping()

    db = DB(config=db_cfg, logger=logger)

    bot_name = redis_cfg.bot_name

    dbm = DBManager(db=db, logger=logger, bot_name=bot_name)

    engine = EngineSupervisor(logger=logger, project_root=_project_root())

    _infra = Infra(cache=cache, db=db, dbm=dbm, bot_name=bot_name, engine=engine)
    return _infra


def ready_checks() -> dict:
    infra = get_infra()

    infra.cache.ping()
    infra.db.fetchone("SELECT 1")
    infra.dbm.ensure_tables()
    _ensure_strategies_table_shape(infra.db)

    return {"ok": True, "bot_name": infra.bot_name}


def close_infra() -> None:
    global _infra
    if _infra is None:
        return

    try:
        _infra.engine.stop(timeout_sec=_env_int("ENGINE_STOP_TIMEOUT", 6))
    except Exception:
        pass

    try:
        _infra.cache.close()
    except Exception:
        pass

    _infra = None
