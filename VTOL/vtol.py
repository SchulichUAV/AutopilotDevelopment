"""VTOL flight operations for an existing vehicle connection."""

from .Operations.takeoff import TakeoffOutcome, TakeoffStatus, TakeoffTimeouts, takeoff

__all__ = ["takeoff", "TakeoffOutcome", "TakeoffStatus", "TakeoffTimeouts"]
