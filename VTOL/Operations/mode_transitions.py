# Connects to the vehicle and facilitates vtol mode transtions between flight states

# Created by: Madox Kruidbos, November 2026

# Method names are WIP this file is currently in a testing state

from pymavlink import mavutil

def set_vtol_transition(vehicle_connection, transtion_mode):

