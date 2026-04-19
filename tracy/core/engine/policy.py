# core/engine/policy.py
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class StopReason(str, Enum):
    # hard stops / commands
    PANIC = "panic"                  # crash, redis lock loss, critical failure
    USER_STOP = "user_stop"
    ADMIN_STOP = "admin_stop"
    SYSTEM_STOP = "system_stop"

    # market-driven
    MARKET_CLOSED = "market_closed"
    MARKET_UNKNOWN = "market_unknown"
    HALT_WINDOW = "halt_window"
    WEEKEND = "weekend"

    # normal / no-stop
    OK = "ok"


class CloseBehavior(str, Enum):
    CLOSE_ALL = "close_all"          # close owned exposure (symbol+magic or global)
    KEEP_OPEN = "keep_open"          # do not close positions; stop opening new trades


class RunMode(str, Enum):
    TRADING = "trading"              # bot can open new trades
    MANAGE_ONLY = "manage_only"      # bot should not open new trades but may manage/monitor
    SLEEP = "sleep"                  # bot should sleep until next check/open
    STOP = "stop"                    # bot should stop (thread can stop)
    PANIC = "panic"                  # bot should emergency cleanup then stop


@dataclass(frozen=True)
class PolicyDecision:
    mode: RunMode
    close_behavior: CloseBehavior
    reason: StopReason
    sleep_seconds: int = 0
    notes: str = ""


@dataclass(frozen=True)
class MarketPolicy:
    """
    Policy per market type.
    Can be overridden per bot later (e.g., bot wants CLOSE_ALL on weekend).
    """
    market: str  # forex|stocks|crypto

    # schedule
    allow_weekend: bool = False
    halt_window_minutes: int = 20

    # optional behaviors (THIS is what you asked for)
    on_market_close: CloseBehavior = CloseBehavior.KEEP_OPEN
    on_weekend: CloseBehavior = CloseBehavior.KEEP_OPEN

    # market status flakiness handling (your "not severe" requirement)
    unknown_recheck_attempts: int = 3
    unknown_recheck_delay_sec: int = 10

    # after unknown persists, we DEGRADE (not panic)
    unknown_degrade_mode: RunMode = RunMode.MANAGE_ONLY

    # closed polling
    sleep_when_closed_sec: int = 60


@dataclass(frozen=True)
class MarketSnapshot:
    """
    Engine view of a market right now.
    """
    market: str
    is_open: Optional[bool]  # True/False/None(unknown)
    minutes_to_close: Optional[int] = None
    minutes_to_open: Optional[int] = None
    next_open_utc: Optional[str] = None
    next_close_utc: Optional[str] = None


class PolicyEngine:
    """
    Controlled but practical rules engine.

    Key principle:
    - PANIC is always PANIC (close + stop).
    - Market unknown/failed status is NOT panic; it is "recheck then degrade".
    - Market close/weekend: close behavior is OPTIONAL (KEEP_OPEN or CLOSE_ALL).
    """

    def __init__(self, logger: Any, *, forex: MarketPolicy, stocks: MarketPolicy, crypto: MarketPolicy):
        self.logger = logger
        self._policies = {
            "forex": forex,
            "stocks": stocks,
            "crypto": crypto,
        }

    @staticmethod
    def default(logger: Any, halt_window_minutes: int = 20) -> "PolicyEngine":
        return PolicyEngine(
            logger,
            forex=MarketPolicy(
                market="forex",
                allow_weekend=False,
                halt_window_minutes=halt_window_minutes,
                on_market_close=CloseBehavior.KEEP_OPEN,   # optional
                on_weekend=CloseBehavior.KEEP_OPEN,        # optional
            ),
            stocks=MarketPolicy(
                market="stocks",
                allow_weekend=False,
                halt_window_minutes=halt_window_minutes,
                on_market_close=CloseBehavior.KEEP_OPEN,
                on_weekend=CloseBehavior.KEEP_OPEN,
            ),
            crypto=MarketPolicy(
                market="crypto",
                allow_weekend=True,
                halt_window_minutes=0,                     # no close model here
                on_market_close=CloseBehavior.KEEP_OPEN,
                on_weekend=CloseBehavior.KEEP_OPEN,
            ),
        )

    def get_policy(self, market: str) -> MarketPolicy:
        m = (market or "").lower().strip()
        return self._policies.get(m, self._policies["forex"])

    def decide(
        self,
        *,
        market_snapshot: MarketSnapshot,
        now_is_weekend: bool,
        stop_reason: Optional[StopReason] = None,
        unknown_fail_count: int = 0,
        any_bot_should_trade: bool = False,
        # OPTIONAL per-bot overrides (keeps engine clean)
        override_on_weekend: Optional[CloseBehavior] = None,
        override_on_market_close: Optional[CloseBehavior] = None,
    ) -> PolicyDecision:
        m = (market_snapshot.market or "").lower().strip()
        policy = self.get_policy(m)

        # apply per-bot overrides if provided
        on_weekend = override_on_weekend or policy.on_weekend
        on_market_close = override_on_market_close or policy.on_market_close

        # 1) PANIC is always hard stop + compulsory close
        if stop_reason == StopReason.PANIC:
            return PolicyDecision(
                mode=RunMode.PANIC,
                close_behavior=CloseBehavior.CLOSE_ALL,
                reason=StopReason.PANIC,
                notes="panic cleanup required",
            )

        # 2) Explicit stops (user/admin/system): stop opening trades.
        # Close behavior can be KEEP_OPEN or CLOSE_ALL depending on how you trigger stop upstream.
        if stop_reason in (StopReason.USER_STOP, StopReason.ADMIN_STOP, StopReason.SYSTEM_STOP):
            cb = CloseBehavior.KEEP_OPEN
            mode = RunMode.MANAGE_ONLY if cb == CloseBehavior.KEEP_OPEN else RunMode.STOP
            return PolicyDecision(
                mode=mode,
                close_behavior=cb,
                reason=stop_reason,
                sleep_seconds=5 if mode == RunMode.MANAGE_ONLY else 0,
                notes="explicit stop requested",
            )

        # 3) Weekend handling (forex/stocks typically no trading; crypto allowed)
        if now_is_weekend and not policy.allow_weekend:
            cb = on_weekend
            # If keeping exposure, we manage only (or sleep, but manage_only keeps the bot alive to monitor).
            mode = RunMode.MANAGE_ONLY if cb == CloseBehavior.KEEP_OPEN else RunMode.STOP
            return PolicyDecision(
                mode=mode,
                close_behavior=cb,
                reason=StopReason.WEEKEND,
                sleep_seconds=policy.sleep_when_closed_sec if mode == RunMode.MANAGE_ONLY else 0,
                notes="weekend policy applied",
            )

        # 4) Market status unknown (NOT severe): recheck then degrade (no instant halt)
        if market_snapshot.is_open is None:
            if unknown_fail_count < policy.unknown_recheck_attempts:
                return PolicyDecision(
                    mode=RunMode.SLEEP,
                    close_behavior=CloseBehavior.KEEP_OPEN,
                    reason=StopReason.MARKET_UNKNOWN,
                    sleep_seconds=policy.unknown_recheck_delay_sec,
                    notes=f"market unknown: recheck {unknown_fail_count+1}/{policy.unknown_recheck_attempts}",
                )
            # after retries: degrade (still not panic)
            return PolicyDecision(
                mode=policy.unknown_degrade_mode,
                close_behavior=CloseBehavior.KEEP_OPEN,
                reason=StopReason.MARKET_UNKNOWN,
                sleep_seconds=policy.sleep_when_closed_sec,
                notes="market unknown persisted: degraded mode",
            )

        # 5) Market closed
        if market_snapshot.is_open is False:
            cb = on_market_close
            # closed means: no new trades. keep open => sleep; close_all => stop (cleanup happens elsewhere)
            mode = RunMode.SLEEP if cb == CloseBehavior.KEEP_OPEN else RunMode.STOP

            # Sleep tuning: poll faster near open
            sleep_sec = policy.sleep_when_closed_sec
            if market_snapshot.minutes_to_open is not None:
                if market_snapshot.minutes_to_open <= 5:
                    sleep_sec = 10
                elif market_snapshot.minutes_to_open <= 30:
                    sleep_sec = 30

            return PolicyDecision(
                mode=mode,
                close_behavior=cb,
                reason=StopReason.MARKET_CLOSED,
                sleep_seconds=sleep_sec if mode == RunMode.SLEEP else 0,
                notes=f"market closed; next_open={market_snapshot.next_open_utc}",
            )

        # 6) Market open, but halt window (forex/stocks): manage only
        if m in ("forex", "stocks") and policy.halt_window_minutes > 0:
            mtc = market_snapshot.minutes_to_close
            if mtc is not None and mtc <= policy.halt_window_minutes:
                return PolicyDecision(
                    mode=RunMode.MANAGE_ONLY,
                    close_behavior=CloseBehavior.KEEP_OPEN,
                    reason=StopReason.HALT_WINDOW,
                    sleep_seconds=5,
                    notes=f"halt window active (mtc={mtc}m)",
                )

        # 7) Market open: trade
        return PolicyDecision(
            mode=RunMode.TRADING,
            close_behavior=CloseBehavior.KEEP_OPEN,
            reason=StopReason.OK,
            sleep_seconds=0,
            notes="market open: trading allowed",
        )
