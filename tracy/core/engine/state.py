# core/engine/state.py
from enum import Enum

class EngineState(str, Enum):
    STOPPED="stopped"
    STARTING="starting"
    RUNNING="running"
    STOPPING="stopping"
    PANICKING="panicking"
    CRASHED="crashed"

class BotState(str, Enum):
    OFF="off"
    STARTING="starting"
    TRADING="trading"
    MANAGE_ONLY="manage_only"
    SLEEPING="sleeping"
    STOPPING="stopping"
    PANICKING="panicking"
    ERROR="error"
