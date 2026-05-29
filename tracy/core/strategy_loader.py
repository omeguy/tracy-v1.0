import sys
import types


class StrategyLoader:

    @staticmethod
    def load_from_db(*, db, logger, strategy_name: str):
        row = db.fetchone(
            """
            SELECT class_name, python_code, approved
            FROM strategies
            WHERE name=%s OR strategy_map_name=%s
            LIMIT 1
            """,
            (strategy_name, strategy_name),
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

        if not str(python_code or "").strip():
            raise RuntimeError(f"Strategy '{strategy_name}' has empty python_code")

        # Compile into an in-memory module.
        module_name = str(strategy_name)
        module = types.ModuleType(module_name)

        # Register the module so dataclasses/typing can resolve __module__.
        sys.modules[module.__name__] = module

        try:
            exec(python_code, module.__dict__)
        except Exception:
            # Keep successful import behavior unchanged, but remove broken half-loaded modules.
            sys.modules.pop(module.__name__, None)
            raise

        if not hasattr(module, class_name):
            sys.modules.pop(module.__name__, None)
            raise RuntimeError(
                f"Strategy '{strategy_name}' is missing class '{class_name}'"
            )

        StrategyClass = getattr(module, class_name)
        return StrategyClass
