"""Standalone ArduPlane QuadPlane takeoff over an existing MAVLink connection."""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from math import isfinite
from numbers import Real
from threading import Lock
from time import monotonic
from weakref import WeakKeyDictionary

from pymavlink import mavutil

# Support imports from either the submodule root or the parent application's package.
if __package__ == "VTOL.Operations":
    from General.Operations.mode import plane_modes
else:
    from ...General.Operations.mode import plane_modes


_MAV = mavutil.mavlink
_GUIDED = plane_modes["PLANE_MODE_GUIDED"]
_START_MODES = {plane_modes[f"PLANE_MODE_{mode}"] for mode in ("GUIDED", "QSTABILIZE", "QHOVER", "QLOITER")}
_STREAMS = ("HEARTBEAT", "EXTENDED_SYS_STATE", "SYS_STATUS", "GLOBAL_POSITION_INT")
_GROUND = _MAV.MAV_LANDED_STATE_ON_GROUND
_AIRBORNE = {_MAV.MAV_LANDED_STATE_TAKEOFF, _MAV.MAV_LANDED_STATE_IN_AIR}
_SAFETY_FLAGS = _MAV.MAV_SYS_STATUS_SENSOR_MOTOR_OUTPUTS | _MAV.MAV_SYS_STATUS_PREARM_CHECK
_MAX_ALT_MM = (1 << 31) - 1


class TakeoffStatus(str, Enum):
    TARGET_REACHED = "target_reached"
    INVALID_REQUEST = "invalid_request"
    DUPLICATE_REQUEST = "duplicate_request"
    CONNECTION_TIMEOUT = "connection_timeout"
    UNSUPPORTED_VEHICLE = "unsupported_vehicle"
    UNSUPPORTED_MODE = "unsupported_mode"
    UNSAFE_STATE = "unsafe_state"
    ALREADY_AIRBORNE = "already_airborne"
    MODE_REJECTED = "mode_rejected"
    MODE_TIMEOUT = "mode_timeout"
    ARM_REJECTED = "arm_rejected"
    ARM_TIMEOUT = "arm_timeout"
    COMMAND_REJECTED = "command_rejected"
    ACK_TIMEOUT = "ack_timeout"
    CLIMB_TIMEOUT = "climb_timeout"
    TELEMETRY_LOST = "telemetry_lost"
    INTERRUPTED = "interrupted"
    LINK_ERROR = "link_error"


@dataclass(frozen=True)
class TakeoffTimeouts:
    """Phase deadlines and maximum telemetry age, all in seconds."""

    connection: float = 10.0
    mode_change: float = 5.0
    arming: float = 10.0
    acknowledgment: float = 5.0
    climb: float = 45.0
    telemetry: float = 3.0

    def __post_init__(self):
        for name, seconds in vars(self).items():
            if isinstance(seconds, bool) or not isfinite(seconds) or seconds <= 0:
                raise ValueError(f"{name} timeout must be positive and finite")


@dataclass(frozen=True)
class TakeoffOutcome:
    """Acceptance is None when dispatch was attempted without a terminal ACK."""

    status: TakeoffStatus
    detail: str
    command_accepted: bool | None = False
    ack_result: int | None = None
    climb_m: float | None = None

    @property
    def climb_completed(self) -> bool:
        return self.status is TakeoffStatus.TARGET_REACHED


_requests = WeakKeyDictionary()  # connection -> (active, last target awaiting a ground disarm)
_requests_lock = Lock()


class _Stop(Exception):
    """End the operation with a status and detail while keeping any takeoff ACK."""


def _armed(heartbeat):
    return bool(heartbeat.base_mode & _MAV.MAV_MODE_FLAG_SAFETY_ARMED)


def _check_telemetry(kind, msg, previous, *, changing_mode, dispatched):
    if kind == "HEARTBEAT":
        if msg.autopilot != _MAV.MAV_AUTOPILOT_ARDUPILOTMEGA or msg.type not in (
            _MAV.MAV_TYPE_FIXED_WING, _MAV.MAV_TYPE_VTOL_TILTROTOR
        ):
            raise _Stop(TakeoffStatus.UNSUPPORTED_VEHICLE, "Expected ArduPlane")
        if msg.system_status not in (_MAV.MAV_STATE_STANDBY, _MAV.MAV_STATE_ACTIVE):
            raise _Stop(TakeoffStatus.UNSAFE_STATE, "Autopilot is in a failsafe or is not ready")
        if not msg.base_mode & _MAV.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED:
            raise _Stop(TakeoffStatus.UNSUPPORTED_MODE, "Heartbeat lacks a custom mode")
        if previous is None:
            if msg.custom_mode not in _START_MODES:
                raise _Stop(TakeoffStatus.UNSUPPORTED_MODE, f"Unsupported starting mode {msg.custom_mode}")
        else:
            # An unexpected mode change or disarm means the takeoff plan no longer applies.
            if msg.custom_mode != previous.custom_mode and not (changing_mode and msg.custom_mode == _GUIDED):
                raise _Stop(TakeoffStatus.INTERRUPTED, f"Vehicle changed to mode {msg.custom_mode}")
            if _armed(previous) and not _armed(msg):
                raise _Stop(TakeoffStatus.INTERRUPTED, "Vehicle disarmed")
    elif kind == "EXTENDED_SYS_STATE":
        if msg.vtol_state == _MAV.MAV_VTOL_STATE_UNDEFINED:
            raise _Stop(TakeoffStatus.UNSUPPORTED_VEHICLE, "QuadPlane VTOL state is unavailable")
        state = msg.landed_state
        if dispatched:
            if state not in _AIRBORNE and (state != _GROUND or previous.landed_state in _AIRBORNE):
                raise _Stop(TakeoffStatus.INTERRUPTED, "Vehicle left the takeoff flight state")
        elif state in _AIRBORNE or state == _MAV.MAV_LANDED_STATE_LANDING:
            raise _Stop(TakeoffStatus.ALREADY_AIRBORNE, "Vehicle is already airborne or taking off")
        elif state != _GROUND or msg.vtol_state not in (_MAV.MAV_VTOL_STATE_FW, _MAV.MAV_VTOL_STATE_MC):
            raise _Stop(TakeoffStatus.UNSAFE_STATE, "Vehicle must be on the ground and out of transition")
    elif kind == "SYS_STATUS":
        ready = (msg.onboard_control_sensors_present & msg.onboard_control_sensors_enabled
                 & msg.onboard_control_sensors_health)
        if ready & _SAFETY_FLAGS != _SAFETY_FLAGS:
            raise _Stop(TakeoffStatus.UNSAFE_STATE, "Motor safety or pre-arm checks are not ready")


def takeoff(
    vehicle_connection, takeoff_height, *, arm: bool = False, timeouts: TakeoffTimeouts = TakeoffTimeouts()
) -> TakeoffOutcome:
    """Climb above the starting ground position from GUIDED or a grounded Q mode.

    QSTABILIZE, QHOVER and QLOITER can transition to GUIDED. Use arm=True to
    request normal arming. Takeoff needs exclusive use of the connection and
    fresh HEARTBEAT, EXTENDED_SYS_STATE, SYS_STATUS and GLOBAL_POSITION_INT.
    A repeat request after dispatch requires a confirmed ground disarm.

    Completion requires airborne state and an MSL altitude gain of at least
    the requested climb minus 0.5 m (minus 10% for heights below 5 m).
    """
    valid_number = isinstance(takeoff_height, (Real, Decimal)) and not isinstance(takeoff_height, bool)
    try:
        height_m = float(takeoff_height) if valid_number else 0
    except (TypeError, ValueError, OverflowError):
        height_m = 0
    if not 0.01 <= height_m <= _MAX_ALT_MM / 1000:
        return TakeoffOutcome(
            TakeoffStatus.INVALID_REQUEST,
            "Height must be a finite number from 0.01 m to the MAVLink altitude limit",
        )
    if not isinstance(arm, bool) or not isinstance(timeouts, TakeoffTimeouts):
        return TakeoffOutcome(TakeoffStatus.INVALID_REQUEST, "Expected a boolean arm option and TakeoffTimeouts")
    if vehicle_connection is None:
        return TakeoffOutcome(TakeoffStatus.INVALID_REQUEST, "A vehicle connection is required")

    latest = {}
    expires = dict.fromkeys(_STREAMS, float("-inf"))  # Missing streams start expired.
    ground_alt_mm = ack_result = None

    def observe(msg, changing_mode=False):
        nonlocal target
        kind = msg.get_type()
        source = msg.get_srcSystem(), msg.get_srcComponent()
        if (not target[0] and kind == "HEARTBEAT" and source[1] == target[1]
                and msg.autopilot != _MAV.MAV_AUTOPILOT_INVALID):
            target = source
        if not target[0] or source != target:
            return None
        if kind in expires:
            previous = latest.get(kind)
            if kind == "GLOBAL_POSITION_INT" and previous is not None:
                # Unsigned boot time wraps. Reject duplicates and older altitude packets.
                elapsed = (msg.time_boot_ms - previous.time_boot_ms) % (1 << 32)
                if not 0 < elapsed < (1 << 31):
                    return None
            _check_telemetry(kind, msg, previous, changing_mode=changing_mode, dispatched=ground_alt_mm is not None)
            latest[kind], expires[kind] = msg, monotonic() + timeouts.telemetry
        return msg if kind == "COMMAND_ACK" else None

    def drain(startup_deadline=None):
        # Clear the backlog at entry and old ACKs before sends. Check any
        # queued state changes before sending a flight command.
        startup = startup_deadline is not None
        deadline = startup_deadline if startup else min(expires.values())
        while monotonic() < deadline:
            msg = vehicle_connection.recv_match(blocking=False)
            if msg is None:
                if startup or monotonic() < min(expires.values()):
                    return
                break
            if not startup:
                observe(msg)
        raise _Stop(TakeoffStatus.TELEMETRY_LOST, "Could not clear the receive queue with fresh telemetry")

    def run_phase(seconds, timed_out, ready=None, *, command=None, rejected=None, param1=0, param2=0, param7=0):
        nonlocal ack_result
        if command is not None:
            vehicle_connection.mav.command_long_send(*target, command, 0, param1, param2, 0, 0, 0, 0, param7)
        deadline = monotonic() + seconds
        connecting = timed_out is TakeoffStatus.CONNECTION_TIMEOUT
        if connecting:
            drain(startup_deadline=deadline)
        awaiting_ack = command is not None
        while True:
            now = monotonic()
            # Each required stream must stay fresh throughout the flight phases.
            telemetry_deadline = min(expires.values())
            if not connecting and now >= telemetry_deadline:
                raise _Stop(TakeoffStatus.TELEMETRY_LOST, f"No fresh {min(expires, key=expires.get)} telemetry")
            if now >= deadline:
                break
            if now < telemetry_deadline and not awaiting_ack and (ready is None or ready()):
                return

            receive_until = deadline if connecting else min(deadline, telemetry_deadline)
            msg = vehicle_connection.recv_match(blocking=True, timeout=min(receive_until - now, 0.2))
            if msg is None or monotonic() >= receive_until:
                continue
            reply = observe(msg, changing_mode=command == _MAV.MAV_CMD_DO_SET_MODE)
            if not awaiting_ack or reply is None or reply.command != command:
                continue
            mav = vehicle_connection.mav
            # Older ACKs may omit the recipient. Ignore replies addressed elsewhere.
            if (getattr(reply, "target_system", 0) not in (0, mav.srcSystem)
                    or getattr(reply, "target_component", 0) not in (0, mav.srcComponent)):
                continue
            if command == _MAV.MAV_CMD_NAV_TAKEOFF:
                ack_result = reply.result
            # Keep waiting because an in-progress ACK can still end in rejection.
            if reply.result == _MAV.MAV_RESULT_IN_PROGRESS:
                continue
            if reply.result != _MAV.MAV_RESULT_ACCEPTED:
                raise _Stop(rejected, f"Command {command} returned MAV_RESULT {reply.result}")
            awaiting_ack = False
        if connecting and "HEARTBEAT" in latest:
            raise _Stop(TakeoffStatus.TELEMETRY_LOST, "Could not obtain fresh preflight telemetry")
        raise _Stop(timed_out, f"Timed out waiting for {timed_out.value.removesuffix('_timeout')}")

    def armed():
        return _armed(latest["HEARTBEAT"])

    def ground_altitude():
        altitude_mm = latest["GLOBAL_POSITION_INT"].alt
        if altitude_mm + height_m * 1000 > _MAX_ALT_MM:
            raise _Stop(TakeoffStatus.INVALID_REQUEST, "Target altitude exceeds the telemetry range")
        return altitude_mm

    def climb_metres():
        return (latest["GLOBAL_POSITION_INT"].alt - ground_alt_mm) / 1000

    with _requests_lock:
        active, pending_target = _requests.get(vehicle_connection, (False, None))
        if active:
            return TakeoffOutcome(TakeoffStatus.DUPLICATE_REQUEST, "Takeoff is already using this connection")
        _requests[vehicle_connection] = True, pending_target

    try:
        target = (vehicle_connection.target_system,
                  vehicle_connection.target_component or _MAV.MAV_COMP_ID_AUTOPILOT1)
        run_phase(timeouts.connection, TakeoffStatus.CONNECTION_TIMEOUT)
        ground_altitude()
        if pending_target is not None and (pending_target != target or armed()):
            raise _Stop(TakeoffStatus.DUPLICATE_REQUEST, "Previous takeoff has no confirmed ground disarm")
        pending_target = None

        # Confirm GUIDED in the heartbeat before proceeding to arming.
        if latest["HEARTBEAT"].custom_mode != _GUIDED:
            drain()
            run_phase(timeouts.mode_change, TakeoffStatus.MODE_TIMEOUT, lambda: latest["HEARTBEAT"].custom_mode == _GUIDED,
                      command=_MAV.MAV_CMD_DO_SET_MODE, rejected=TakeoffStatus.MODE_REJECTED,
                      param1=_MAV.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, param2=_GUIDED)

        if arm and not armed():
            drain()
            if not armed():
                # param2=0 retains normal arming checks.
                run_phase(timeouts.arming, TakeoffStatus.ARM_TIMEOUT, armed, param1=1,
                          command=_MAV.MAV_CMD_COMPONENT_ARM_DISARM, rejected=TakeoffStatus.ARM_REJECTED)
        elif not armed():
            run_phase(timeouts.arming, TakeoffStatus.ARM_TIMEOUT, armed)

        previous_position = latest["GLOBAL_POSITION_INT"]
        run_phase(timeouts.telemetry, TakeoffStatus.TELEMETRY_LOST,
                  lambda: latest["GLOBAL_POSITION_INT"] is not previous_position)
        drain()
        ground_alt_mm = ground_altitude()
        # Remember the attempt before sending, since a lost ACK leaves delivery uncertain.
        pending_target = target
        run_phase(timeouts.acknowledgment, TakeoffStatus.ACK_TIMEOUT, param7=height_m,
                  command=_MAV.MAV_CMD_NAV_TAKEOFF, rejected=TakeoffStatus.COMMAND_REJECTED)

        tolerance_m = min(0.5, height_m * 0.1)
        run_phase(timeouts.climb, TakeoffStatus.CLIMB_TIMEOUT,
                  lambda: latest["EXTENDED_SYS_STATE"].landed_state in _AIRBORNE
                  and climb_metres() + tolerance_m >= height_m)
        status, detail = TakeoffStatus.TARGET_REACHED, "Reached the requested climb height"
    except _Stop as stop:
        status, detail = stop.args
    except (OSError, EOFError) as error:
        status, detail = TakeoffStatus.LINK_ERROR, str(error)
    except KeyboardInterrupt:
        status, detail = TakeoffStatus.INTERRUPTED, "Takeoff monitoring interrupted by caller"
    finally:
        with _requests_lock:
            if pending_target is None:
                del _requests[vehicle_connection]
            else:
                _requests[vehicle_connection] = False, pending_target

    if ground_alt_mm is None:
        return TakeoffOutcome(status, detail)
    accepted = None if ack_result in (None, _MAV.MAV_RESULT_IN_PROGRESS) else ack_result == _MAV.MAV_RESULT_ACCEPTED
    return TakeoffOutcome(status, detail, accepted, ack_result, climb_metres())
