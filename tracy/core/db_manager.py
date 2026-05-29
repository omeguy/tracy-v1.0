# core/db_manager.py

from dataclasses import dataclass
from typing import Any, Optional, Dict, List, Tuple
import re

from tracy.services.db import DB


def _safe_name(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r"[^a-zA-Z0-9_]+", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    if not name:
        raise ValueError("bot_name produced an empty safe table prefix")
    return name


def _mk_identity_key(strategy: str, market: str, symbol: str) -> str:
    # Match engine helper: market lower, symbol upper.
    return f"{(strategy or '').strip()}:{(market or '').strip().lower()}:{(symbol or '').strip().upper()}"


@dataclass(slots=True)
class DBManager:
    """
    High-level DB manager:
    - Engine-prefixed tables (per BOT_NAME)
    - One bot registry table per engine, not per bot
    - Magic allocation helpers; DB wins on restart
    """
    db: DB
    logger: Any
    bot_name: str

    # ----------------------------
    # table names
    # ----------------------------
    def _bot_prefix(self) -> str:
        return _safe_name(self.bot_name)

    def _manager_table(self) -> str:
        return f"{self._bot_prefix()}_manager"

    def _positions_table(self) -> str:
        return f"{self._bot_prefix()}_positions"

    def _position_events_table(self) -> str:
        return f"{self._bot_prefix()}_position_events"

    def _orders_table(self) -> str:
        return f"{self._bot_prefix()}_orders"

    def _bot_registry_table(self) -> str:
        return f"{self._bot_prefix()}_bot_registry"

    # =====================================================
    # TABLE CREATION
    # =====================================================
    def ensure_tables(self):
        manager_table = self._manager_table()
        positions_table = self._positions_table()
        events_table = self._position_events_table()
        orders_table = self._orders_table()
        registry_table = self._bot_registry_table()

        sql_manager = f"""
        CREATE TABLE IF NOT EXISTS `{manager_table}` (
            manager_key VARCHAR(255) PRIMARY KEY,
            bot_name VARCHAR(255) NOT NULL,

            crash_count INT DEFAULT 0,
            restart_count INT DEFAULT 0,

            last_seen_at TIMESTAMP NULL,

            system_stop_clean BOOLEAN DEFAULT FALSE,
            admin_stop_clean BOOLEAN DEFAULT FALSE,
            user_stop_clean BOOLEAN DEFAULT FALSE,

            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """

        sql_positions = f"""
        CREATE TABLE IF NOT EXISTS `{positions_table}` (
            ticket BIGINT PRIMARY KEY,

            symbol VARCHAR(32) NOT NULL,
            side VARCHAR(2) NOT NULL,
            type INT NOT NULL,

            volume DOUBLE,
            price_open DOUBLE,
            price_current DOUBLE,

            sl DOUBLE,
            tp DOUBLE,

            magic INT,
            comment TEXT,
            external_id VARCHAR(128),

            time_open BIGINT,
            time_update BIGINT,

            profit DOUBLE,
            swap DOUBLE,

            status VARCHAR(16) DEFAULT 'new',

            close_time BIGINT NULL,
            close_price DOUBLE NULL,
            commission DOUBLE NULL,
            total_pnl DOUBLE NULL,

            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

            INDEX idx_symbol_status (symbol, status),
            INDEX idx_magic (magic),
            INDEX idx_updated_at (updated_at)
        );
        """

        sql_events = f"""
        CREATE TABLE IF NOT EXISTS `{events_table}` (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,

            ticket BIGINT NULL,
            symbol VARCHAR(32) NULL,

            event_type VARCHAR(64) NOT NULL,
            reason VARCHAR(128) NULL,

            mt5_retcode INT NULL,
            mt5_retmsg VARCHAR(255) NULL,

            payload TEXT NULL,

            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

            INDEX idx_ticket (ticket),
            INDEX idx_symbol (symbol),
            INDEX idx_event_type (event_type),
            INDEX idx_created_at (created_at)
        );
        """

        sql_orders = f"""
        CREATE TABLE IF NOT EXISTS `{orders_table}` (
            order_ticket BIGINT PRIMARY KEY,

            symbol VARCHAR(32) NOT NULL,
            magic INT NOT NULL,

            type INT NULL,
            state INT NULL,

            time_setup BIGINT NULL,
            time_done BIGINT NULL,

            volume_initial DOUBLE NULL,
            volume_current DOUBLE NULL,

            price_open DOUBLE NULL,
            sl DOUBLE NULL,
            tp DOUBLE NULL,

            comment TEXT NULL,

            status VARCHAR(16) DEFAULT 'pending',

            cancel_time BIGINT NULL,
            cancel_reason VARCHAR(128) NULL,
            mt5_retcode INT NULL,
            mt5_retmsg VARCHAR(255) NULL,

            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

            INDEX idx_symbol_magic (symbol, magic),
            INDEX idx_status (status),
            INDEX idx_updated_at (updated_at)
        );
        """

        # Bot registry. Safe: no UNIQUE(magic).
        sql_registry = f"""
        CREATE TABLE IF NOT EXISTS `{registry_table}` (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,

            identity_key VARCHAR(255) NOT NULL UNIQUE,   -- strategy:market:symbol
            strategy_name VARCHAR(128) NOT NULL,
            market VARCHAR(32) NOT NULL,
            symbol VARCHAR(32) NOT NULL,

            magic INT NOT NULL,
            active BOOLEAN DEFAULT TRUE,

            last_seen_at TIMESTAMP NULL,

            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

            INDEX idx_active (active),
            INDEX idx_magic (magic),
            INDEX idx_market (market),
            INDEX idx_symbol (symbol)
        );
        """

        self.db.execute(sql_manager)
        self.db.execute(sql_positions)
        self.db.execute(sql_events)
        self.db.execute(sql_orders)
        self.db.execute(sql_registry)

        self.logger.info(
            f"[DBManager] Ensured tables -> {manager_table}, {positions_table}, {events_table}, {orders_table}, {registry_table}"
        )

        # GLOBAL: urgent/issues/history (unchanged)
        sql_urgent = """
        CREATE TABLE IF NOT EXISTS admin_urgent_issues (
            id INT AUTO_INCREMENT PRIMARY KEY,

            bot_name VARCHAR(255),
            bot_class VARCHAR(255),

            market VARCHAR(50),
            symbol VARCHAR(50),

            error_message TEXT,
            severity ENUM('CRITICAL', 'HIGH', 'MEDIUM') DEFAULT 'CRITICAL',

            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            resolved_flag BOOLEAN DEFAULT FALSE,
            resolved_at TIMESTAMP NULL
        );
        """
        self.db.execute(sql_urgent)

        sql_history = """
        CREATE TABLE IF NOT EXISTS bot_issue_history (
            id INT AUTO_INCREMENT PRIMARY KEY,

            bot_name VARCHAR(255),
            bot_class VARCHAR(255),

            market VARCHAR(50),
            symbol VARCHAR(50),

            error_message TEXT,
            severity ENUM('CRITICAL','HIGH','MEDIUM'),

            created_at TIMESTAMP,
            resolved_at TIMESTAMP,
            resolution_notes TEXT,

            archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
        self.db.execute(sql_history)

        # REQUIRED: strategies (unchanged)
        try:
            self.db.fetchone("SELECT 1 FROM strategies LIMIT 1")
        except Exception:
            msg = (
                "\n[DBManager] REQUIRED table 'strategies' is missing.\n"
                "Create this table manually before starting the engine.\n"
            )
            self.logger.error(msg)
            raise RuntimeError(msg)

    # =====================================================
        # Bot registry. Safe: no UNIQUE(magic).
    # =====================================================
    def fetch_registry_all(self) -> List[Dict[str, Any]]:
        t = self._bot_registry_table()
        rows = self.db.fetchall(f"SELECT * FROM `{t}` ORDER BY created_at ASC", as_dict=True)
        return rows or []

    def fetch_registry_by_identity(self, identity_key: str) -> Optional[Dict[str, Any]]:
        t = self._bot_registry_table()
        row = self.db.fetchone(
            f"SELECT * FROM `{t}` WHERE identity_key=%s LIMIT 1",
            (identity_key,),
            as_dict=True
        )
        return row

    def set_registry_active(self, identity_key: str, active: bool) -> int:
        t = self._bot_registry_table()
        return self.db.execute(
            f"UPDATE `{t}` SET active=%s WHERE identity_key=%s",
            (bool(active), identity_key)
        )

    def touch_bot_last_seen(self, identity_key: str) -> None:
        t = self._bot_registry_table()
        self.db.execute(
            f"UPDATE `{t}` SET last_seen_at=NOW() WHERE identity_key=%s",
            (identity_key,)
        )

    def upsert_registry_row(
        self,
        *,
        identity_key: str,
        strategy_name: str,
        market: str,
        symbol: str,
        magic: int,
        active: bool = True,
    ) -> None:
        t = self._bot_registry_table()
        sql = f"""
        INSERT INTO `{t}` (
            identity_key, strategy_name, market, symbol, magic, active, last_seen_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, NULL
        )
        ON DUPLICATE KEY UPDATE
            strategy_name=VALUES(strategy_name),
            market=VALUES(market),
            symbol=VALUES(symbol),
            magic=VALUES(magic),
            active=VALUES(active)
        ;
        """
        self.db.execute(sql, (
            identity_key,
            strategy_name,
            (market or "").strip().lower(),
            str(symbol or "").strip().upper(),
            int(magic),
            bool(active),
        ))

    def sync_bot_registry_and_allocate_magics(
        self,
        *,
        botmap_identities: List[Tuple[str, str, str]],  # (strategy, market, symbol)
        engine_magic_base: int,
        range_size: int = 10,
    ) -> Dict[str, int]:
        """
        DB wins:
        - if identity exists (even if inactive) -> keep its magic
        - stale identities -> mark inactive (don't delete)
        - allocate smallest free magic in allowed range among ACTIVE+DESIRED
        """
        base = int(engine_magic_base or 0)
        if base <= 0:
            raise ValueError("engine_magic_base must be > 0")

        start = base + 1
        end = base + int(range_size)
        allowed = list(range(start, end + 1))

        # Normalize + de-dupe
        desired_meta: Dict[str, Tuple[str, str, str]] = {}
        for strategy, market, symbol in (botmap_identities or []):
            ik = _mk_identity_key(strategy, market, symbol)
            desired_meta[ik] = (strategy, market, symbol)

        desired_keys = list(desired_meta.keys())
        if not desired_keys:
            raise RuntimeError("BOT_NODE_MAP resolved to zero valid bot identities")

        if len(desired_keys) > len(allowed):
            raise RuntimeError(
                f"BOT_NODE_MAP wants {len(desired_keys)} bots but magic range allows only {len(allowed)} "
                f"(base={base}, allowed={allowed[0]}..{allowed[-1]})."
            )

        t = self._bot_registry_table()

        # Load all rows once
        rows = self.db.fetchall(
            f"SELECT identity_key, magic, active FROM `{t}`",
            as_dict=True
        ) or []

        existing: Dict[str, Dict[str, Any]] = {str(r["identity_key"]): r for r in rows}

        # Mark stale inactive
        for ik in list(existing.keys()):
            if ik not in desired_meta and bool(existing[ik].get("active")):
                self.set_registry_active(ik, False)

        # Used magics = active rows that are STILL desired
        used_magics: set[int] = set()
        for ik, r in existing.items():
            if ik in desired_meta and bool(r.get("active")):
                try:
                    mg = int(r.get("magic") or 0)
                    if start <= mg <= end:
                        used_magics.add(mg)
                except Exception:
                    pass

        # Allocation
        allocated: Dict[str, int] = {}

        def next_free_magic() -> int:
            for mg in allowed:
                if mg not in used_magics:
                    return mg
            raise RuntimeError(
                f"Magic range exhausted for base={base}. Allowed {start}..{end}."
            )

        for ik in desired_keys:
            r = existing.get(ik)
            if r and r.get("magic") is not None:
                mg = int(r["magic"])
                # If magic in range, keep it; else reassign
                if start <= mg <= end:
                    allocated[ik] = mg
                    # ensure active
                    self.set_registry_active(ik, True)
                    used_magics.add(mg)
                    continue

            mg = next_free_magic()
            allocated[ik] = int(mg)
            used_magics.add(int(mg))

        # Upsert all desired rows as active with correct magic
        for ik, mg in allocated.items():
            strategy, market, symbol = desired_meta[ik]
            self.upsert_registry_row(
                identity_key=ik,
                strategy_name=strategy,
                market=market,
                symbol=symbol,
                magic=int(mg),
                active=True,
            )

        return allocated

    # =====================================================
    # POSITIONS HELPERS
    # =====================================================
    def upsert_position(self, data: Dict[str, Any]) -> None:
        if data.get("ticket") is None:
            raise ValueError("upsert_position requires ticket")
        
        t = self._positions_table()
        sql = f"""
        INSERT INTO `{t}` (
            ticket, symbol, side, type,
            volume, price_open, price_current,
            sl, tp, magic, comment, external_id,
            time_open, time_update,
            profit, swap,
            status,
            close_time, close_price, commission, total_pnl
        ) VALUES (
            %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s,
            %s, %s,
            %s,
            %s, %s, %s, %s
        )
        ON DUPLICATE KEY UPDATE
            symbol=VALUES(symbol),
            side=VALUES(side),
            type=VALUES(type),
            volume=VALUES(volume),
            price_open=VALUES(price_open),
            price_current=VALUES(price_current),
            sl=VALUES(sl),
            tp=VALUES(tp),
            magic=VALUES(magic),
            comment=VALUES(comment),
            external_id=VALUES(external_id),
            time_open=VALUES(time_open),
            time_update=VALUES(time_update),
            profit=VALUES(profit),
            swap=VALUES(swap),
            status=VALUES(status),
            close_time=VALUES(close_time),
            close_price=VALUES(close_price),
            commission=VALUES(commission),
            total_pnl=VALUES(total_pnl)
        ;
        """
        params = (
            data.get("ticket"),
            str(data.get("symbol") or "").upper(),
            data.get("side"),
            data.get("type"),
            data.get("volume"),
            data.get("price_open"),
            data.get("price_current"),
            data.get("sl"),
            data.get("tp"),
            data.get("magic"),
            data.get("comment"),
            data.get("external_id"),
            data.get("time_open"),
            data.get("time_update"),
            data.get("profit"),
            data.get("swap"),
            data.get("status"),
            data.get("close_time"),
            data.get("close_price"),
            data.get("commission"),
            data.get("total_pnl"),
        )
        self.db.execute(sql, params)

    def mark_position_closed(self, ticket: int, close_data: Dict[str, Any]) -> None:
        t = self._positions_table()
        sql = f"""
        UPDATE `{t}`
        SET
            symbol=%s,
            side=%s,
            type=%s,
            status='closed',
            close_time=%s,
            close_price=%s,
            commission=%s,
            total_pnl=%s,
            profit=%s,
            swap=%s,
            time_update=%s
        WHERE ticket=%s
        ;
        """
        ct = close_data.get("close_time")
        params = (
            str(close_data.get("symbol") or "").upper(),
            str(close_data.get("side") or ""),
            int(close_data.get("type") or 0),
            ct,
            close_data.get("close_price"),
            close_data.get("commission"),
            close_data.get("total_pnl"),
            close_data.get("profit"),
            close_data.get("swap"),
            ct,  # time_update = close_time (nice + consistent)
            int(ticket),
        )
        self.db.execute(sql, params)


    # =====================================================
    # EVENTS HELPERS
    # =====================================================
    def insert_position_event(
        self,
        *,
        event_type: str,
        reason: Optional[str] = None,
        ticket: Optional[int] = None,
        symbol: Optional[str] = None,
        mt5_retcode: Optional[int] = None,
        mt5_retmsg: Optional[str] = None,
        payload: Optional[str] = None,
    ) -> None:
        t = self._position_events_table()
        sql = f"""
        INSERT INTO `{t}` (ticket, symbol, event_type, reason, mt5_retcode, mt5_retmsg, payload)
        VALUES (%s, %s, %s, %s, %s, %s, %s);
        """
        params = (
            int(ticket) if ticket is not None else None,
            str(symbol).upper() if symbol else None,
            str(event_type),
            str(reason) if reason else None,
            int(mt5_retcode) if mt5_retcode is not None else None,
            str(mt5_retmsg)[:255] if mt5_retmsg else None,
            payload,
        )
        self.db.execute(sql, params)

    # =====================================================
    # ORDERS HELPERS
    # =====================================================
    def upsert_order(self, data: Dict[str, Any]) -> None:
        t = self._orders_table()
        sql = f"""
        INSERT INTO `{t}` (
            order_ticket, symbol, magic,
            type, state,
            time_setup, time_done,
            volume_initial, volume_current,
            price_open, sl, tp,
            comment,
            status,
            cancel_time, cancel_reason, mt5_retcode, mt5_retmsg
        ) VALUES (
            %s, %s, %s,
            %s, %s,
            %s, %s,
            %s, %s,
            %s, %s, %s,
            %s,
            %s,
            %s, %s, %s, %s
        )
        ON DUPLICATE KEY UPDATE
            symbol=VALUES(symbol),
            magic=VALUES(magic),
            type=VALUES(type),
            state=VALUES(state),
            time_setup=VALUES(time_setup),
            time_done=VALUES(time_done),
            volume_initial=VALUES(volume_initial),
            volume_current=VALUES(volume_current),
            price_open=VALUES(price_open),
            sl=VALUES(sl),
            tp=VALUES(tp),
            comment=VALUES(comment),
            status=VALUES(status),
            cancel_time=VALUES(cancel_time),
            cancel_reason=VALUES(cancel_reason),
            mt5_retcode=VALUES(mt5_retcode),
            mt5_retmsg=VALUES(mt5_retmsg)
        ;
        """
        params = (
            data.get("order_ticket"),
            str(data.get("symbol", "")).upper(),
            int(data.get("magic") or 0),
            data.get("type"),
            data.get("state"),
            data.get("time_setup"),
            data.get("time_done"),
            data.get("volume_initial"),
            data.get("volume_current"),
            data.get("price_open"),
            data.get("sl"),
            data.get("tp"),
            data.get("comment"),
            data.get("status", "pending"),
            data.get("cancel_time"),
            data.get("cancel_reason"),
            data.get("mt5_retcode"),
            data.get("mt5_retmsg"),
        )
        self.db.execute(sql, params)

    def mark_order_canceled(
        self,
        *,
        order_ticket: int,
        cancel_time: Optional[int] = None,
        cancel_reason: Optional[str] = None,
        mt5_retcode: Optional[int] = None,
        mt5_retmsg: Optional[str] = None,
    ) -> None:
        t = self._orders_table()
        sql = f"""
        UPDATE `{t}`
        SET
            status='canceled',
            cancel_time=%s,
            cancel_reason=%s,
            mt5_retcode=%s,
            mt5_retmsg=%s
        WHERE order_ticket=%s;
        """
        params = (
            cancel_time,
            cancel_reason,
            mt5_retcode,
            str(mt5_retmsg)[:255] if mt5_retmsg else None,
            int(order_ticket),
        )
        self.db.execute(sql, params)

    def fetch_orders(
        self,
        *,
        limit: int = 500,
        symbol: Optional[str] = None,
        magic: Optional[int] = None,
        magics: Optional[List[int]] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        t = self._orders_table()

        limit = max(1, min(int(limit or 500), 5000))

        where = []
        params: List[Any] = []

        if symbol:
            where.append("symbol=%s")
            params.append(str(symbol).upper())

        if magic is not None:
            where.append("magic=%s")
            params.append(int(magic))

        owned_magics: List[int] = []
        if magics is not None:
            owned_magics = [int(m) for m in magics if int(m) != 0]

        if owned_magics:
            placeholders = ",".join(["%s"] * len(owned_magics))
            where.append(f"magic IN ({placeholders})")
            params.extend(owned_magics)

        if status:
            where.append("status=%s")
            params.append(str(status).lower())

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        sql = f"""
        SELECT *
        FROM `{t}`
        {where_sql}
        ORDER BY updated_at DESC
        LIMIT %s
        """
        params.append(limit)

        rows = self.db.fetchall(sql, tuple(params), as_dict=True)
        return rows or []

    def fetch_orders_for_bot_key(
        self,
        *,
        bot_key: str,
        limit: int = 500,
        status: Optional[str] = None,
        symbol: Optional[str] = None,
        magics: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Prefer explicit owned magics because strategies can derive leg magics from the base bot magic.
        Fallback uses the last ':' chunk for older callers/status payloads.
        """
        if not bot_key:
            return []

        owned_magics = [int(m) for m in (magics or []) if int(m) != 0]
        if owned_magics:
            return self.fetch_orders(
                limit=limit,
                symbol=symbol,
                magics=owned_magics,
                status=status,
            )

        magic = None
        try:
            magic = int(str(bot_key).split(":")[-1])
        except Exception:
            magic = None

        if magic is None:
            return []

        return self.fetch_orders(
            limit=limit,
            symbol=symbol,
            magic=magic,
            status=status,
        )

    # =====================================================
    # READ HELPERS
    # =====================================================
    def fetch_open_tickets(
        self,
        limit: int = 5000,
        symbol: Optional[str] = None,
        magic: Optional[int] = None,
        magics: Optional[List[int]] = None,
    ):
        t = self._positions_table()

        where = ["status='open'"]
        params: List[Any] = []

        if symbol:
            where.append("symbol=%s")
            params.append(str(symbol).upper())

        owned_magics: List[int] = []
        if magics is not None:
            owned_magics = [int(m) for m in magics if int(m) != 0]
        elif magic is not None:
            owned_magics = [int(magic)]

        if owned_magics:
            placeholders = ",".join(["%s"] * len(owned_magics))
            where.append(f"magic IN ({placeholders})")
            params.extend(owned_magics)

        params.append(int(limit))
        sql = f"SELECT ticket FROM `{t}` WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT %s"
        rows = self.db.fetchall(sql, tuple(params), as_dict=True)
        return [int(r["ticket"]) for r in rows] if rows else []

    # =====================================================
    # MANAGER HELPERS
    # =====================================================
    def create_manager_row(self, manager_key: str):
        table = self._manager_table()
        sql = f"""
        INSERT IGNORE INTO `{table}` (manager_key, bot_name)
        VALUES (%s, %s);
        """
        self.db.execute(sql, (manager_key, self.bot_name))
        self.logger.info(f"[DBManager] Manager row ensured: {manager_key}")

    def update_last_seen(self, manager_key: str):
        table = self._manager_table()
        sql = f"UPDATE `{table}` SET last_seen_at = NOW() WHERE manager_key = %s;"
        self.db.execute(sql, (manager_key,))

    def increment_crash(self, manager_key: str):
        table = self._manager_table()
        sql = f"UPDATE `{table}` SET crash_count = crash_count + 1 WHERE manager_key = %s;"
        self.db.execute(sql, (manager_key,))

    def increment_restart(self, manager_key: str):
        table = self._manager_table()
        sql = f"UPDATE `{table}` SET restart_count = restart_count + 1 WHERE manager_key = %s;"
        self.db.execute(sql, (manager_key,))

    def mark_system_stop(self, manager_key: str):
        table = self._manager_table()
        sql = f"UPDATE `{table}` SET system_stop_clean = TRUE WHERE manager_key = %s;"
        self.db.execute(sql, (manager_key,))

    def mark_admin_stop(self, manager_key: str):
        table = self._manager_table()
        sql = f"UPDATE `{table}` SET admin_stop_clean = TRUE WHERE manager_key = %s;"
        self.db.execute(sql, (manager_key,))

    def mark_user_stop(self, manager_key: str):
        table = self._manager_table()
        sql = f"UPDATE `{table}` SET user_stop_clean = TRUE WHERE manager_key = %s;"
        self.db.execute(sql, (manager_key,))

    # =====================================================
    # ISSUE ESCALATION / RESOLUTION (unchanged)
    # =====================================================
    def escalate_issue(self, *, bot_class: str, error_message: str, symbol: Optional[str] = None, market: Optional[str] = None):
        sql = """
        INSERT INTO admin_urgent_issues
        (bot_name, bot_class, market, symbol, error_message)
        VALUES (%s, %s, %s, %s, %s);
        """
        params = (
            self.bot_name,
            bot_class,
            market or "N/A",
            symbol or "N/A",
            error_message
        )
        self.db.execute(sql, params)
        self.logger.error(f"[DBManager] ESCALATED -> {bot_class} | {symbol}/{market} | {error_message}")

    def resolve_issue(self, issue_id: int, notes: Optional[str] = None):
        row = self.db.fetchone(
            "SELECT bot_name, bot_class, market, symbol, error_message, severity, created_at "
            "FROM admin_urgent_issues WHERE id = %s",
            (issue_id,)
        )
        if not row:
            raise ValueError("Issue not found")

        bot_name, bot_class, market, symbol, msg, sev, created_at = row

        sql_hist = """
        INSERT INTO bot_issue_history (
            bot_name, bot_class, market, symbol,
            error_message, severity,
            created_at, resolved_at, resolution_notes
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,NOW(),%s);
        """
        self.db.execute(sql_hist, (
            bot_name, bot_class, market, symbol,
            msg, sev, created_at, notes
        ))

        self.db.execute(
            "UPDATE admin_urgent_issues SET resolved_flag = TRUE, resolved_at = NOW() WHERE id = %s",
            (issue_id,)
        )
        self.db.execute("DELETE FROM admin_urgent_issues WHERE id = %s", (issue_id,))
        self.logger.info(f"[DBManager] Issue {issue_id} resolved + archived.")


    def fetch_positions(
        self,
        *,
        limit: int = 500,
        symbol: Optional[str] = None,
        magic: Optional[int] = None,
        magics: Optional[List[int]] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        t = self._positions_table()

        limit = max(1, min(int(limit or 500), 5000))

        where = []
        params: List[Any] = []

        if symbol:
            where.append("symbol=%s")
            params.append(str(symbol).upper())

        if magic is not None:
            where.append("magic=%s")
            params.append(int(magic))

        owned_magics: List[int] = []
        if magics is not None:
            owned_magics = [int(m) for m in magics if int(m) != 0]

        if owned_magics:
            placeholders = ",".join(["%s"] * len(owned_magics))
            where.append(f"magic IN ({placeholders})")
            params.extend(owned_magics)

        if status:
            where.append("status=%s")
            params.append(str(status).lower())

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        sql = f"""
        SELECT *
        FROM `{t}`
        {where_sql}
        ORDER BY updated_at DESC
        LIMIT %s
        """
        params.append(limit)

        rows = self.db.fetchall(sql, tuple(params), as_dict=True)
        return rows or []


    def fetch_positions_for_bot_key(
        self,
        *,
        bot_key: str,
        limit: int = 500,
        status: Optional[str] = None,
        symbol: Optional[str] = None,
        magics: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        bot_key format (engine): strategy:market:symbol:magic
        Prefer explicit owned magics because strategies can derive leg magics from the base bot magic.
        Fallback uses the last ':' chunk for older callers/status payloads.
        """
        if not bot_key:
            return []

        owned_magics = [int(m) for m in (magics or []) if int(m) != 0]
        if owned_magics:
            return self.fetch_positions(
                limit=limit,
                symbol=symbol,
                magics=owned_magics,
                status=status,
            )

        magic = None
        try:
            magic = int(str(bot_key).split(":")[-1])
        except Exception:
            magic = None

        if magic is None:
            return []

        return self.fetch_positions(
            limit=limit,
            symbol=symbol,
            magic=magic,
            status=status,
        )
