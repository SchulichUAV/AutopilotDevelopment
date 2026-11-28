# Connects to the vehicle and facilitates vtol mode transtions between flight states

# Created by: Madox Kruidbos, November 2026

# Method names are WIP this file is currently in a testing state

from pymavlink import mavutil

def set_vtol_transition(vehicle_connection, transition_mode):
    # PROMISES: Sets a vtol transition mode
    # REQUIRES: Vehicle connection, the desired transtion mode
    try:
        vehicle_connection.mav.command_long_send(
            target_system=vehicle_connection.target_system,
            target_component=vehicle_connection.target_component,
            command=mavutil.mavlink.MAV_CMD_DO_VTOL_TRANSITION,
            confirmation=0,
            param1=transition_mode, #param for the state, either MAV_VTOL_STATE_MC(3) or MAV_VTOL_STATE_FW(4)
            param2=0, #if set to 1 will force the transition on 0 it will conduct the transtion normally
            param3=0,
            param4=0,
            param5=0,
            param6=0,
            param7=0
        )
        msg = vehicle_connection.recv_match(type='COMMAND_ACK', blocking=True, timeout=5) # Print ACK to confirm successful execution
        print(msg)
    except Exception as e:
        print(f"Error in function: set_vtol_transition() from file: VTOL/Operations/mode_transitions.py -> {e}")

