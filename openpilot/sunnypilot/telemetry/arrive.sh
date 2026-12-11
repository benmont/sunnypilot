#!/bin/bash
# Started detached by the NAS trigger after it stopped openpilot. Takes the snapshot, then ALWAYS reboots
# so openpilot comes back, whatever happened. arrive.py refuses on its own if pandad still runs or ignition is on.
cd /data/telemetry_sweep || { sudo reboot; exit 1; }
trap 'sudo reboot' EXIT
export PYTHONPATH=/data/openpilot
mkdir -p arrival
timeout 120 /usr/local/venv/bin/python arrive.py arrival/latest.json ecus_bus1.json > arrival/latest.log 2>&1
