# config/loader.py

import os
from typing import Optional, List


def env(key: str) -> Optional[str]:
    val = os.getenv(key)
    return val.strip() if isinstance(val, str) and val.strip() else None


def env_int(key: str) -> Optional[int]:
    val = env(key)
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        raise ValueError(f"{key} must be an integer: got '{val}'")


def env_float(key: str) -> Optional[float]:
    val = env(key)
    if val is None:
        return None
    try:
        return float(val)
    except ValueError:
        raise ValueError(f"{key} must be a float: got '{val}'")


def env_list(key: str, sep=",") -> List[str]:
    val = env(key)
    if val is None:
        return []
    return [item.strip() for item in val.split(sep) if item.strip()]
