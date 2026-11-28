import unittest
from collections import deque
from decimal import Decimal
from unittest.mock import Mock, patch

from pymavlink.dialects.v10 import ardupilotmega as mav1
from pymavlink.dialects.v20 import ardupilotmega as mav

from VTOL.Operations import takeoff as operation
from VTOL.vtol import TakeoffStatus as Status, TakeoffTimeouts, takeoff

GUIDED, QSTABILIZE, QHOVER, QLOITER, QLAND = 15, 17, 18, 19, 20
MODE, ARM, TAKEOFF = mav.MAV_CMD_DO_SET_MODE, mav.MAV_CMD_COMPONENT_ARM_DISARM, mav.MAV_CMD_NAV_TAKEOFF
ACCEPTED, DENIED = mav.MAV_RESULT_ACCEPTED, mav.MAV_RESULT_DENIED
GROUND, AIR = mav.MAV_LANDED_STATE_ON_GROUND, mav.MAV_LANDED_STATE_IN_AIR
TARGET, GCS = (42, 1), (251, 190)
SAFETY = mav.MAV_SYS_STATUS_SENSOR_MOTOR_OUTPUTS | mav.MAV_SYS_STATUS_PREARM_CHECK
TIMEOUTS = TakeoffTimeouts(connection=0.65, mode_change=0.5, arming=0.5, acknowledgment=0.35, climb=0.8, telemetry=0.6)


def heartbeat(mode=GUIDED, *, armed=True, status=mav.MAV_STATE_STANDBY):
    flags = mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (mav.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0)
    return mav.MAVLink_heartbeat_message(mav.MAV_TYPE_FIXED_WING, mav.MAV_AUTOPILOT_ARDUPILOTMEGA, flags, mode, status, 3)


def landed(state=GROUND, *, vtol=mav.MAV_VTOL_STATE_MC):
    return mav.MAVLink_extended_sys_state_message(vtol, state)


def safety(*, enabled=SAFETY, health=SAFETY):
    return mav.MAVLink_sys_status_message(SAFETY, enabled, health, *([0] * 10))


def position(boot_ms, climb_mm=0):
    return mav.MAVLink_global_position_int_message(boot_ms, 0, 0, 120_000 + climb_mm, 31_000, 0, 0, 0, 0)


def ack(command=TAKEOFF, result=ACCEPTED, *, recipient=GCS):
    return mav.MAVLink_command_ack_message(command, result, target_system=recipient[0], target_component=recipient[1])


def sender(message, system, component=1):
    message._header.srcSystem, message._header.srcComponent = system, component
    return message


def preflight(mode=GUIDED, *, armed=True, ready=False):
    packets = (heartbeat(mode, armed=armed), landed(), safety(), position(1))
    return (*packets, position(2)) if ready else packets


def streams(*, mode=GUIDED, armed=True, state=GROUND, climb_mm=None):
    for boot_ms in range(10, 18):
        yield heartbeat(mode, armed=armed)
        yield landed(state)
        yield safety()
        if climb_mm is not None:
            yield position(boot_ms, climb_mm)


class MockConnection:
    """Script packet delivery using a virtual clock and an in-memory sender."""

    def __init__(self):
        self.target_system, self.target_component = TARGET
        self.mav = Mock(spec=mav.MAVLink)
        self.mav.srcSystem, self.mav.srcComponent = GCS
        self.events = deque()
        self.now = 0.0

    def feed(self, *packets, queued=False):
        when = self.events[-1][0] if self.events else self.now
        for packet in packets:
            when += 0 if queued else 0.04
            if not packet.get_srcSystem():
                sender(packet, *TARGET)
            self.events.append((when, packet))

    def recv_match(self, *, blocking, timeout=None):
        deadline = self.now + timeout if blocking else self.now
        at, packet = self.events[0] if self.events else (deadline, None)
        if packet is not None and at <= deadline:
            self.now = max(self.now, at)
            self.events.popleft()
            return packet
        self.now = deadline


class TakeoffTests(unittest.TestCase):
    def check(self, expected, *packets, commands=(), height=10, arm=False, link=None):
        link = link or MockConnection()
        link.feed(*packets)
        with patch.object(operation, "monotonic", lambda: link.now):
            result = takeoff(link, height, timeouts=TIMEOUTS, arm=arm)
        sends = [call.args for call in link.mav.command_long_send.call_args_list]
        self.assertEqual(result.status, expected, result.detail)
        self.assertEqual([send[2] for send in sends], list(commands))
        return result, sends

    def test_guided_and_q_mode_takeoffs(self):
        for mode in (GUIDED, QSTABILIZE, QHOVER, QLOITER):
            with self.subTest(mode=mode):
                transition = () if mode == GUIDED else (heartbeat(), ack(MODE))
                commands = [TAKEOFF] if mode == GUIDED else [MODE, TAKEOFF]
                result, sends = self.check(Status.TARGET_REACHED, *preflight(mode), *transition, position(2),
                                           ack(), landed(AIR), position(3, 9700), commands=commands)
                self.assertTrue(result.command_accepted and result.climb_completed)
                self.assertEqual(result.climb_m, 9.7)
                self.assertEqual(sends[-1], (*TARGET, TAKEOFF, 0, 0, 0, 0, 0, 0, 0, 10))
                if transition:
                    self.assertEqual(sends[0], (*TARGET, MODE, 0, mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                                                GUIDED, 0, 0, 0, 0, 0))

    def test_mode_and_arming_failures_stop_before_takeoff(self):
        for expected, initial, command, arm, replies in (
            (Status.MODE_REJECTED, QHOVER, MODE, False, (ack(MODE, DENIED),)),
            (Status.MODE_TIMEOUT, QHOVER, MODE, False, (ack(MODE),)),
            (Status.INTERRUPTED, QHOVER, MODE, False, (heartbeat(), heartbeat(QHOVER))),
            (Status.ARM_REJECTED, GUIDED, ARM, True, (ack(ARM, DENIED),)),
            (Status.ARM_TIMEOUT, GUIDED, ARM, True, (ack(ARM),)),
            (Status.ARM_TIMEOUT, GUIDED, None, False, ()),
        ):
            with self.subTest(expected=expected, command=command):
                self.check(expected, *preflight(initial, armed=False), *replies,
                           *streams(mode=initial, armed=False, climb_mm=0),
                           commands=[command] if command else [], arm=arm)

    def test_explicit_and_external_arming(self):
        for arm in (False, True):
            with self.subTest(arm=arm):
                replies = (ack(ARM),) if arm else ()
                _, sends = self.check(Status.TARGET_REACHED, *preflight(armed=False), *replies,
                                      heartbeat(), position(2), ack(), landed(AIR), position(3, 10_000),
                                      commands=[ARM, TAKEOFF] if arm else [TAKEOFF], arm=arm)
                if arm:
                    self.assertEqual(sends[0], (*TARGET, ARM, 0, 1, 0, 0, 0, 0, 0, 0))

    def test_invalid_requests_and_unsafe_start(self):
        for height in (0, -1, 0.001, float("nan"), float("inf"), float("-inf"), 1e300, 3j, "10", True, None):
            with self.subTest(height=height):
                link = MockConnection()
                self.check(Status.INVALID_REQUEST, height=height, link=link)
                self.assertEqual(link.now, 0)
        self.check(Status.INVALID_REQUEST, *preflight(QHOVER, armed=False), height=2_147_400, arm=True)
        for packet, expected in (
            (landed(AIR), Status.ALREADY_AIRBORNE),
            (landed(mav.MAV_LANDED_STATE_TAKEOFF), Status.ALREADY_AIRBORNE),
            (landed(mav.MAV_LANDED_STATE_LANDING), Status.ALREADY_AIRBORNE),
            (landed(vtol=mav.MAV_VTOL_STATE_UNDEFINED), Status.UNSUPPORTED_VEHICLE),
            (heartbeat(QLAND), Status.UNSUPPORTED_MODE),
            (safety(enabled=0), Status.UNSAFE_STATE),
            (safety(health=mav.MAV_SYS_STATUS_SENSOR_MOTOR_OUTPUTS), Status.UNSAFE_STATE),
        ):
            with self.subTest(packet=packet):
                self.check(expected, packet, arm=True)

    def test_ignores_old_and_unrelated_acks_before_terminal_rejection(self):
        link = MockConnection()
        link.feed(*preflight(ready=True))
        link.feed(ack(), queued=True)
        result, _ = self.check(Status.COMMAND_REJECTED, ack(MODE), sender(ack(), 43), sender(ack(), 42, 2),
                               ack(recipient=(250, GCS[1])), ack(recipient=(GCS[0], 1)),
                               ack(result=mav.MAV_RESULT_IN_PROGRESS), ack(result=DENIED),
                               link=link, commands=[TAKEOFF])
        self.assertIs(result.command_accepted, False)
        self.assertEqual(result.ack_result, DENIED)

    def test_unbound_target_mavlink1_ack_and_small_height_tolerance(self):
        link = MockConnection()
        link.target_system = link.target_component = 0
        result, sends = self.check(Status.TARGET_REACHED, *preflight(ready=True),
                                   mav1.MAVLink_command_ack_message(TAKEOFF, ACCEPTED), landed(AIR),
                                   position(3, 150), position(4, 180), height=Decimal("0.2"),
                                   link=link, commands=[TAKEOFF])
        self.assertEqual(result.climb_m, 0.18)
        self.assertEqual(sends[0][:2], TARGET)

    def test_missing_and_stale_preflight_telemetry(self):
        self.check(Status.CONNECTION_TIMEOUT, sender(heartbeat(), 43))
        self.check(Status.TELEMETRY_LOST, heartbeat(), landed(), safety())
        self.check(Status.TELEMETRY_LOST, *preflight(), position(1), *streams())

    def test_climb_timeout_or_stale_altitude_preserves_acceptance(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                old_packets = (position(2, 10_000), position(1, 10_000), sender(position(3, 10_000), 43))
                climb_packets = (*old_packets, *streams(state=AIR)) if stale else streams(state=AIR, climb_mm=9400)
                result, _ = self.check(Status.TELEMETRY_LOST if stale else Status.CLIMB_TIMEOUT,
                                       *preflight(ready=True), ack(), landed(AIR), *climb_packets, commands=[TAKEOFF])
                self.assertTrue(result.command_accepted)
                self.assertFalse(result.climb_completed)
                self.assertEqual(result.climb_m, 0 if stale else 9.4)

    def test_pilot_changes_and_failsafe_stop_monitoring(self):
        for packet, expected in (
            (heartbeat(QLAND), Status.INTERRUPTED), (heartbeat(armed=False), Status.INTERRUPTED),
            (landed(), Status.INTERRUPTED), (heartbeat(status=mav.MAV_STATE_CRITICAL), Status.UNSAFE_STATE),
        ):
            with self.subTest(packet=packet):
                result, _ = self.check(expected, *preflight(ready=True), ack(), landed(AIR), packet, commands=[TAKEOFF])
                self.assertTrue(result.command_accepted)
        link = MockConnection()
        link.feed(*preflight(ready=True))
        link.feed(heartbeat(QLAND), queued=True)
        self.check(Status.INTERRUPTED, link=link)

    def test_ack_timeout_and_duplicate_protection_until_ground_disarm(self):
        link = MockConnection()
        nested = []
        link.mav.command_long_send.side_effect = lambda *args: nested.append(takeoff(link, 10))
        result, _ = self.check(Status.ACK_TIMEOUT, *preflight(ready=True), ack(MODE), landed(AIR),
                               position(3, 10_000), link=link, commands=[TAKEOFF])
        self.assertIsNone(result.command_accepted)
        self.assertFalse(result.climb_completed)
        self.assertEqual(nested[0].status, Status.DUPLICATE_REQUEST)
        self.check(Status.DUPLICATE_REQUEST, *preflight(), link=link, commands=[TAKEOFF])
        self.check(Status.TARGET_REACHED, *preflight(armed=False), heartbeat(), position(2), ack(),
                   landed(AIR), position(3, 10_000), link=link, commands=[TAKEOFF, TAKEOFF])

    def test_transport_error_and_caller_interrupt_leave_acceptance_unknown(self):
        for error, expected in ((OSError("link lost"), Status.LINK_ERROR), (KeyboardInterrupt(), Status.INTERRUPTED)):
            with self.subTest(expected=expected):
                link = MockConnection()
                link.mav.command_long_send.side_effect = error
                result, _ = self.check(expected, *preflight(ready=True), link=link, commands=[TAKEOFF])
                self.assertIsNone(result.command_accepted)
