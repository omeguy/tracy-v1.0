# tracy/main.py

import time
import sys
import signal
import threading


try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass


from .services.db import DB
from .services.mt5.mt5_service import MT5Service
from .core.thread_manager import ThreadManager, ThreadSpec

from .core.engine.engine import TradeEngine

from .config.env_config import EnvConfig
from .core.app_logger import AppLogger
from .core.db_manager import DBManager

from .services.cache import Cache, CacheError


def trigger_kill_switch(engine, logger, stop_event):
    if stop_event.is_set():
        return
    stop_event.set()
    logger.warning("[KillSwitch] Emergency shutdown activated.")
    try:
        engine.stop(system=True)
    except Exception as e:
        logger.error(f"[KillSwitch] Error during shutdown: {e}")


def esc_listener(engine, logger, stop_event, shutdown_event):
    logger.info("[KillSwitch] Press ESC at any time to shut down.")

    try:
        import msvcrt
        use_windows = True
    except ImportError:
        use_windows = False
        import select, termios, tty

    if not use_windows:
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        tty.setcbreak(fd)

    any_stop = threading.Event()

    def _bridge():
        while not any_stop.is_set():
            if stop_event.is_set() or shutdown_event.is_set():
                any_stop.set()
                return
            time.sleep(0.05)

    t = threading.Thread(target=_bridge, daemon=True)
    t.start()

    try:
        while not any_stop.is_set():

            if use_windows:
                if msvcrt.kbhit():
                    key = msvcrt.getch()
                    if key == b"\x1b":
                        trigger_kill_switch(engine, logger, shutdown_event)
                        return
            else:
                import select
                dr, _, _ = select.select([sys.stdin], [], [], 0.05)
                if dr:
                    key = sys.stdin.read(1)
                    if key == "\x1b":
                        trigger_kill_switch(engine, logger, shutdown_event)
                        return

            time.sleep(0.05)

    finally:
        any_stop.set()
        if not use_windows:
            import termios
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def main(shutdown_event=None):
    if shutdown_event is None:
        shutdown_event = threading.Event()

    logger = AppLogger("Tracy.Main").get_logger()

    logger.info("========================================")
    logger.info("         TRACY ENGINE - STARTING        ")
    logger.info("========================================")

    try:
        config = EnvConfig.load()
        logger.info("[Main] Configuration loaded.")
    except Exception as e:
        logger.error(f"[Main] Failed to load config: {e}")
        sys.exit(1)

    try:
        raw_db = DB(config=config.db, logger=logger)

        db = DBManager(
            db=raw_db,
            logger=logger,
            bot_name=config.app.bot_name
        )

        logger.info("[Main] Database connection pool initialized.")

    except Exception as e:
        logger.error(f"[Main] Failed to initialize DB: {e}")
        sys.exit(1)

    try:
        cache = Cache(config.redis, logger)
        cache.client().ping()
        logger.info("[Main] Redis cache initialized.")
    except (CacheError, Exception) as e:
        logger.error(f"[Main] Redis is REQUIRED but failed to initialize: {e}")
        sys.exit(1)

    mt5 = MT5Service(
        mt5cfg=config.mt5,
        tradecfg=config.trading,
        logger=logger
    )

    threads = ThreadManager(logger)
    threads.start_monitoring()

    engine = TradeEngine(
        config=config,
        logger=logger,
        dbm=db,
        threads=threads,
        mt5=mt5,
        cache=cache,
    )

    def _handle_signal(signum, frame):
        try:
            signame = signal.Signals(signum).name
        except Exception:
            signame = str(signum)
        logger.warning(f"[Signal] Received {signame} -> shutting down")
        trigger_kill_switch(engine, logger, shutdown_event)

    try:
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
    except Exception:
        pass

    try:
        if sys.stdin.isatty():
            threads.register(
                ThreadSpec(
                    name="KillSwitch",
                    target=lambda stop_event: esc_listener(engine, logger, stop_event, shutdown_event),
                    group="system",
                    daemon=True,
                    restart=False
                )
            )
            threads.start("KillSwitch")
    except Exception:
        pass

    engine.start()

    logger.info("========================================")
    logger.info("       Tracy TradeEngine running")
    logger.info("========================================")

    try:
        while not shutdown_event.is_set():
            time.sleep(1)

    except KeyboardInterrupt:
        logger.info("[Main] Shutdown requested (KeyboardInterrupt)...")
        trigger_kill_switch(engine, logger, shutdown_event)

    finally:
        try:
            engine.stop(system=True)
        except Exception:
            pass

        try:
            if mt5.is_connected:
                mt5.disconnect()
        except Exception:
            pass

        try:
            threads.stop_monitoring()
        except Exception:
            pass

        logger.info("========================================")
        logger.info("       Tracy shutdown complete")
        logger.info("========================================")


if __name__ == "__main__":
    main()
