import types
import sys
from typing import Any

class StrategyLoader:

    @staticmethod
    def load_from_db(*, db, logger, strategy_name: str):
        row = db.fetchone(
            """
            SELECT class_name, python_code, approved
            FROM strategies
            WHERE name=%s
            LIMIT 1
            """,
            (strategy_name,)
        )

        if not row:
            raise RuntimeError(f"Strategy '{strategy_name}' not found in DB")

        class_name, python_code, approved_flag = row

        if not approved_flag:
            raise PermissionError(
                f"Strategy '{strategy_name}' is NOT APPROVED. "
                "Admin approval required before activation."
            )

        logger.info(f"[StrategyLoader] Loading strategy from DB -> {strategy_name}")

        # ✅ Compile into an in-memory module
        module = types.ModuleType(strategy_name)

        # ✅ THIS is the fix: register module so dataclasses/typing can resolve __module__
        sys.modules[module.__name__] = module

        exec(python_code, module.__dict__)

        if not hasattr(module, class_name):
            raise RuntimeError(
                f"Strategy '{strategy_name}' is missing class '{class_name}'"
            )

        StrategyClass = getattr(module, class_name)
        return StrategyClass
