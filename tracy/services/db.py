from dataclasses import dataclass, field
from typing import Any, Optional, Tuple, List, Sequence, Union

import mysql.connector
from mysql.connector import pooling, Error


@dataclass(slots=True)
class DB:
    """
    Clean MySQL wrapper with connection pooling.
    Designed for safe multi-thread trading operations.
    """
    config: Any   # expects: host, port, user, password, name, pool_name, pool_size, connect_timeout
    logger: Any

    _pool: Optional[pooling.MySQLConnectionPool] = field(init=False, default=None)

    def __post_init__(self):
        self._init_pool()

    # ---------------------------------------------------------
    # Initialize pool (and ensure database exists)
    # ---------------------------------------------------------
    def _init_pool(self):
        try:
            # 1) Ensure DB exists
            temp_cnx = mysql.connector.connect(
                host=self.config.host,
                port=self.config.port,
                user=self.config.user,
                password=self.config.password,
                connection_timeout=getattr(self.config, "connect_timeout", 10),
                use_pure=True,   # <-- ADD THIS

            )
            cursor = temp_cnx.cursor()
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{self.config.name}`")
            cursor.close()
            temp_cnx.close()

            self.logger.info(f"[DB] Database ready: {self.config.name}")

            # 2) Create pool
            self._pool = pooling.MySQLConnectionPool(
                pool_name=self.config.pool_name,
                pool_size=self.config.pool_size,
                pool_reset_session=True,
                host=self.config.host,
                port=self.config.port,
                user=self.config.user,
                password=self.config.password,
                database=self.config.name,
                connection_timeout=getattr(self.config, "connect_timeout", 10),
                autocommit=False,  # we manually commit/rollback
                use_pure=True,   # <-- ADD THIS
                
            )

            self.logger.info(
                f"[DB] Pool initialized - name={self.config.pool_name}, size={self.config.pool_size}"
            )

        except Exception as e:
            self.logger.error(f"[DB] Pool init FAILED -> {e}")
            raise

    # ---------------------------------------------------------
    # Fetch connection
    # ---------------------------------------------------------
    def _get_conn(self):
        try:
            return self._pool.get_connection()
        except Exception as e:
            self.logger.error(f"[DB] Connection error -> {e}")
            raise

    # ---------------------------------------------------------
    # Execute INSERT/UPDATE/DELETE (returns rowcount)
    # ---------------------------------------------------------
    def execute(self, sql: str, params: Optional[Tuple] = None) -> int:
        conn = None
        cursor = None
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute(sql, params)
            conn.commit()
            return cursor.rowcount

        except Error as e:
            if conn:
                conn.rollback()
            self.logger.error(f"[DB] Execute error: {e} | SQL={sql}")
            raise

        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    # ---------------------------------------------------------
    # Execute INSERT and return lastrowid
    # ---------------------------------------------------------
    def insert(self, sql: str, params: Optional[Tuple] = None) -> int:
        conn = None
        cursor = None
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute(sql, params)
            conn.commit()
            return int(cursor.lastrowid)

        except Error as e:
            if conn:
                conn.rollback()
            self.logger.error(f"[DB] Insert error: {e} | SQL={sql}")
            raise

        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    # ---------------------------------------------------------
    # Batch insert/update
    # ---------------------------------------------------------
    def executemany(self, sql: str, params_list: Sequence[Tuple]) -> int:
        conn = None
        cursor = None
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.executemany(sql, params_list)
            conn.commit()
            return cursor.rowcount

        except Error as e:
            if conn:
                conn.rollback()
            self.logger.error(f"[DB] ExecuteMany error: {e} | SQL={sql}")
            raise

        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    # ---------------------------------------------------------
    # Fetch one row (tuple by default, dict if as_dict=True)
    # ---------------------------------------------------------
    def fetchone(self, sql: str, params=None, as_dict: bool = False):
        conn = None
        cursor = None
        try:
            conn = self._get_conn()
            cursor = conn.cursor(dictionary=as_dict)
            cursor.execute(sql, params)
            return cursor.fetchone()

        except Error as e:
            self.logger.error(f"[DB] FetchOne error: {e} | SQL={sql}")
            raise

        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    # ---------------------------------------------------------
    # Fetch all rows (tuple list by default, dict list if as_dict=True)
    # ---------------------------------------------------------
    def fetchall(self, sql: str, params=None, as_dict: bool = False):
        conn = None
        cursor = None
        try:
            conn = self._get_conn()
            cursor = conn.cursor(dictionary=as_dict)
            cursor.execute(sql, params)
            return cursor.fetchall()

        except Error as e:
            self.logger.error(f"[DB] FetchAll error: {e} | SQL={sql}")
            raise

        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
