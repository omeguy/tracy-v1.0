# core/engine/node_engine.py
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional
import time
import datetime

from services.cache import Cache

from .policy import (
    PolicyEngine,
    PolicyDecision,
    MarketSnapshot,
    StopReason,
    CloseBehavior,
    RunMode,
    MarketPolicy,
)


class BotState(str, Enum):
    INIT = "init"
    RUNNING = "running"
    SLEEPING = "sleeping"
    MANAGE_ONLY = "manage_only"
    STOPPING = "stopping"
    STOPPED = "stopped"
    PANICKING = "panicking"
    CRASHED = "crashed"


@dataclass(slots=True)
class NodeEngine:
    """
    Tiny per-bot decision engine.

    Responsibilities:
    - receives MarketSnapshot updates (from controller)
    - receives stop signals (panic/admin/user/system)
    - runs PolicyEngine.decide()
    - tracks state + last decision + unknown market failure counter
    - offers helper methods the bot/engine can consult

    Added:
    - Warmup transition hint (entering TRADING from non-trading)
    - Friday pre-close "once per day" trigger (minutes_to_close <= threshold)
      Stored in Redis so restart won't repeat.
    """

    bot_key: str
    market: str
    symbol: str
    logger: Any

    policy: PolicyEngine
    market_policy_override: Optional[MarketPolicy] = None

    cache: Optional[Cache] = None

    _friday_done_ymd: Optional[str] = field(default=None, init=False)

    state: BotState = field(default=BotState.INIT, init=False)
    last_decision: Optional[PolicyDecision] = field(default=None, init=False)
    last_market: Optional[MarketSnapshot] = field(default=None, init=False)

    _unknown_fail_count: int = field(default=0, init=False)
    _stop_reason: Optional[StopReason] = field(default=None, init=False)

    _sleep_until_ts: float = field(default=0.0, init=False)
    _prev_mode: Optional[RunMode] = field(default=None, init=False)

    _done_today_mem: set[str] = field(default_factory=set, init=False, repr=False)

    # -------------------------
    # Inputs from Controller / Engine
    # -------------------------
    def set_market_snapshot(self, snap: MarketSnapshot) -> None:
        self.last_market = snap
        if snap.is_open is not None:
            self._unknown_fail_count = 0

    def signal_stop(self, reason: StopReason) -> None:
        self._stop_reason = reason
        if reason == StopReason.PANIC:
            self._set_state(BotState.PANICKING)
        else:
            self._set_state(BotState.STOPPING)

    def clear_stop(self) -> None:
        self._stop_reason = None
        if self.state not in (BotState.STOPPED, BotState.CRASHED):
            self._set_state(BotState.RUNNING)

    # -------------------------
    # Decision
    # -------------------------
    def decide(self, *, now_is_weekend: bool, any_bot_should_trade: bool = False) -> PolicyDecision:
        snap = self.last_market
        if snap is None:
            snap = MarketSnapshot(market=self.market, is_open=None)

        pe = self._policy_engine_for_this_bot()

        self._prev_mode = self.last_decision.mode if self.last_decision else None

        decision = pe.decide(
            market_snapshot=snap,
            now_is_weekend=now_is_weekend,
            stop_reason=self._stop_reason,
            unknown_fail_count=self._unknown_fail_count,
            any_bot_should_trade=any_bot_should_trade,
        )

        if snap.is_open is None:
            self._unknown_fail_count += 1

        self.last_decision = decision
        self._apply_decision_to_state(decision)
        return decision

    def _policy_engine_for_this_bot(self) -> PolicyEngine:
        """
        If market_policy_override exists, we create a shallow PolicyEngine clone
        and override only the specific market policy.
        If anything fails, we safely fall back to the original policy engine.
        """
        if self.market_policy_override is None:
            return self.policy

        try:
            pe = PolicyEngine(
                self.logger,
                forex=self.policy.get_policy("forex"),
                stocks=self.policy.get_policy("stocks"),
                crypto=self.policy.get_policy("crypto"),
            )
            # override the specific market policy
            pe._policies[self.market_policy_override.market] = self.market_policy_override  # type: ignore[attr-defined]
            return pe
        except Exception:
            return self.policy

    def _apply_decision_to_state(self, d: PolicyDecision) -> None:
        if d.mode == RunMode.PANIC:
            self._set_state(BotState.PANICKING)
            return

        if d.mode == RunMode.STOP:
            self._set_state(BotState.STOPPING)
            return

        if d.mode == RunMode.MANAGE_ONLY:
            self._set_state(BotState.MANAGE_ONLY)
            return

        if d.mode == RunMode.SLEEP:
            self._set_state(BotState.SLEEPING)
            if int(d.sleep_seconds or 0) > 0:
                self._sleep_until_ts = time.time() + int(d.sleep_seconds)
            return

        if d.mode == RunMode.TRADING:
            if self._stop_reason is None:
                self._set_state(BotState.RUNNING)
            else:
                self._set_state(BotState.STOPPING)

    # -------------------------
    # Helpers for Engine/Bot
    # -------------------------
    def desired_run_mode(self) -> Optional[RunMode]:
        d = self.last_decision
        return d.mode if d else None

    def previous_run_mode(self) -> Optional[RunMode]:
        return self._prev_mode

    def is_active(self) -> bool:
        return self.state not in (BotState.STOPPED, BotState.CRASHED)

    def should_open_new_trades(self) -> bool:
        d = self.last_decision
        return bool(d and d.mode == RunMode.TRADING)

    def should_manage_only(self) -> bool:
        d = self.last_decision
        return bool(d and d.mode == RunMode.MANAGE_ONLY)

    def should_sleep(self) -> bool:
        d = self.last_decision
        return bool(d and d.mode == RunMode.SLEEP)

    def sleep_seconds_remaining(self) -> int:
        if self.state != BotState.SLEEPING:
            return 0
        rem = int(self._sleep_until_ts - time.time())
        return rem if rem > 0 else 0

    def should_stop(self) -> bool:
        d = self.last_decision
        return bool(d and d.mode in (RunMode.STOP, RunMode.PANIC))

    def should_close_positions_on_stop(self) -> bool:
        d = self.last_decision
        if not d:
            return False
        return d.close_behavior == CloseBehavior.CLOSE_ALL

    def stop_reason(self) -> Optional[StopReason]:
        return self._stop_reason

    def state_str(self) -> str:
        return self.state.value

    def entering_trading(self) -> bool:
        cur = self.desired_run_mode()
        prev = self.previous_run_mode()
        if cur != RunMode.TRADING:
            return False
        if prev is None:
            return True
        return prev in (RunMode.SLEEP, RunMode.MANAGE_ONLY, RunMode.STOP)

    # -------------------------------------------------
    # Friday pre-close: once per day when minutes_to_close <= threshold
    # Stored in Redis so restart won't repeat.
    # -------------------------------------------------
    def _utc_now(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.timezone.utc)

    def _today_ymd(self) -> str:
        return self._utc_now().strftime("%Y%m%d")

    def _is_friday(self) -> bool:
        return self._utc_now().weekday() == 4

    def _friday_key(self) -> str:
        ymd = self._today_ymd()
        if self.cache:
            return self.cache.key("once", "fri_preclose", self.bot_key, ymd)
        return f"once:fri_preclose:{self.bot_key}:{ymd}"

    def should_run_friday_preclose_once(self, *, threshold_minutes: int = 16) -> bool:
        if not self._is_friday():
            return False

        snap = self.last_market
        if snap is None:
            return False

        mtc = snap.minutes_to_close
        if mtc is None:
            return False

        try:
            if int(mtc) > int(threshold_minutes):
                return False
        except Exception:
            return False

        key = self._friday_key()

        if self.cache:
            try:
                ok = self.cache.client().set(key, "1", nx=True, ex=48 * 3600)
                return bool(ok)
            except Exception:
                pass

        ymd = self._today_ymd()
        if self._friday_done_ymd == ymd:
            return False
        self._friday_done_ymd = ymd
        return True

    def mark_friday_preclose_done(self) -> None:
        if self.cache:
            try:
                self.cache.client().set(self._friday_key(), "1", ex=48 * 3600)
                return
            except Exception:
                pass
        self._friday_done_ymd = self._today_ymd()

    # -------------------------
    # Internal state
    # -------------------------
    def _set_state(self, new_state: BotState) -> None:
        if self.state == new_state:
            return
        old = self.state
        self.state = new_state
        try:
            self.logger.debug(f"[NodeEngine:{self.bot_key}] state {old.value} -> {new_state.value}")
        except Exception:
            pass
