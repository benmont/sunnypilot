# Offroad telemetry (fork feature)

> **Not in use (2026-12-11).** The van runs stock openpilot, and the snapshot is taken by the NAS-triggered scripts
> `arrive.py`, `arrive.sh` and `tpms.py` in this folder instead. They're described in `nas-knowledge/tools/pacifica-arrival/README.md`.
> The `telemetryd` daemon below, and its pandad/params/manager hooks, are kept in case the device moves to this fork.

When you park at home, `telemetryd` takes one snapshot of PHEV values from the car over UDS and publishes it to Home
Assistant over MQTT. "At home" means the MQTT broker is reachable: away from home it never transmits. While the car is on
it does nothing, and openpilot behaves as upstream.

It was built for a 2021 Chrysler Pacifica Hybrid on a comma 3X, with an OBD cable plugged into the car's OBD port.

## Safety model

| Rule | Where it is enforced |
|---|---|
| Never transmit with ignition on | `telemetryd` checks raw `pandaStates.ignitionLine/ignitionCan`, `deviceState.started` and pandaStates freshness before **every CAN frame**. Separately, pandad drops back to `NO_OUTPUT` on raw ignition (`selfdrive/pandad/pandad.cc`, `send_panda_states`). On top of that, the manager clears `OffroadDiagRequest` on ignition. |
| Read-only | `diag.check_tx()` is the only path to the bus. It allows ISO-TP single frames for `0x22` ReadDataByIdentifier, `0x3E 00/80` TesterPresent and the three DTC reports `0x19 01/02/0A` (count, list by status mask, supported), plus `0x30` flow control. Everything else is rejected: no session changes, security access, writes, routine control, resets or DTC clearing. The panda's ELM327 mode checks only address and length, so it is not relied on for this. |
| Driving safety untouched | No panda firmware or opendbc changes. The pandad branch only applies when `!ignition_raw && !started && OffroadDiagRequest`. Onroad, the `configureSafetyMode` path is unchanged. |
| Don't keep a sleeping car awake | Listen-before-talk: the daemon only transmits if bus 0 already has traffic. Bus 0 stays powered in panda power save, so this check needs no TX. ECUs that don't answer are skipped for the rest of the burst. At most one successful snapshot per car-off period, with retries every `poll_interval_s` only within `window_s` of the car turning off. |
| Off by default | `OffroadTelemetryEnabled` defaults to `0`, so the process isn't started at all. |

Known limits:
- pandad samples ignition at 10 Hz, so a diagnostic frame already queued on `sendcan` can still reach the bus up to about 100 ms after ignition turns on. These are read-only frames only.
- `ignitionLine` comes from the harness ignition line. Confirm it in step 2 of the manual test.
- On the Pacifica the comma went offline about 45 minutes after the car was turned off while charging (observed once; cause not confirmed, since the device keeps no log from the previous boot). The snapshot window is sized for the minutes right after parking.

### How the arrival snapshot works

The window starts when the daemon first sees the car off (ignition off and not onroad). Within it, every `poll_interval_s`
until one burst succeeds:

1. Check that ignition is off, the MQTT broker is connected (no point transmitting otherwise), and bus 0 is awake (any frame within `listen_s`).
2. Set the `OffroadDiagRequest` param. pandad then switches the panda to ELM327 safety param 0 (bus 1 muxed to the OBD port) and turns power save off.
3. Wait until `pandaStates` shows `elm327`, param 0 and power save off (up to 2 s).
4. Read each DID with `opendbc.car.uds.UdsClient` over `sendcan`/`can`.
5. Remove the param. pandad puts the panda back in `NO_OUTPUT` with power save on.
6. Publish the values, `poll_status` and `snapshot_time` to MQTT. After a successful burst it stops polling and only keeps the MQTT connection alive. If the window passes without one, it publishes `window_expired` and stops. The next drive starts a new window.

If ignition turns on, the daemon releases TX, publishes `offline` and disconnects from MQTT. It then idles, sending nothing, until ignition goes off again or the manager stops it. It idles rather than exiting because the manager doesn't restart an exited process until `started` toggles. With `OffroadMode` on, `started` never toggles while driving, so an exit would leave telemetry dead until the next real onroad cycle. If card starts and takes over `sendcan`, the daemon gets `MultiplePublishersError` and exits.

## Params

| Param | Type | Flags | Meaning |
|---|---|---|---|
| `OffroadTelemetryEnabled` | BOOL, default 0 | PERSISTENT | Turns the feature on |
| `OffroadTelemetryConfig` | JSON | PERSISTENT, DONT_LOG | Broker, credentials and DID map. Deliberately **not** `BACKUP`, because sunnylink backups would upload your MQTT password. |
| `OffroadDiagRequest` | BOOL | CLEAR_ON_MANAGER_START, CLEAR_ON_IGNITION_ON | Internal handshake between telemetryd and pandad. Don't set it by hand. |

## Setup

1. Build the branch on the device. `params_keys.h` and `pandad.cc` are compiled, so a normal `scons` build or a reboot into the updated branch does this.
2. Find your DIDs with the sweep tool (below), then write a config file such as `/data/telemetry.json` (see the format below).
3. Load the config and enable the feature:

   ```sh
   cd /data/openpilot
   python3 -c "import json; from openpilot.common.params import Params; p = Params(); \
     p.put('OffroadTelemetryConfig', json.load(open('/data/telemetry.json'))); p.put_bool('OffroadTelemetryEnabled', True)"
   ```

4. In Home Assistant, the MQTT integration with discovery enabled (the default) picks up the device automatically.

To change the config, re-run step 3. The daemon reads the config at start, so restart it by toggling the enable param off and on, or by rebooting.

## Config / DID map format

```json
{
  "mqtt": {
    "host": "homeassistant.local",
    "port": 1883,
    "username": "pacifica",
    "password": "secret",
    "tls": false,
    "prefix": "pacifica",
    "discovery_prefix": "homeassistant"
  },
  "device_name": "Pacifica",
  "poll_interval_s": 30,
  "window_s": 900,
  "listen_s": 3,
  "request_timeout_s": 0.5,
  "dids": [
    {"name": "hv_soc", "tx": "0x7e4", "rx": "0x7ec", "bus": 1, "did": "0x0000",
     "start": 0, "len": 2, "scale": 0.01, "unit": "%", "device_class": "battery", "state_class": "measurement"},
    {"name": "charge_state", "tx": "0x7e4", "rx": "0x7ec", "bus": 1, "did": "0x0000",
     "start": 0, "len": 1, "mask": "0x0f", "map": {"0": "unplugged", "1": "plugged", "2": "charging", "3": "complete"}}
  ]
}
```

The addresses and DIDs above are **placeholders**. Replace them with what the sweep finds.

Top-level keys:
- `mqtt.host` is required.
- `poll_interval_s` (at least 10) is the retry interval until the snapshot succeeds. `window_s` (at least 60) is how long after the car turns off it keeps trying. Unknown top-level keys are rejected.
- `listen_s` is the listen-before-talk window on bus 0.

DID entries (unknown keys are rejected):

| Key | Default | Meaning |
|---|---|---|
| `name` | required | `[a-z0-9_]`. Used for the MQTT topic and the HA entity. |
| `tx`, `rx` | required | Request and response CAN IDs, as an int or hex string. Take `rx` from `did_sweep discover`. Chrysler often replies at `tx - 0x280` (e.g. `0x742` → `0x4c2`), not `tx + 8`. |
| `bus` | 1 | 1 = the OBD port. 0 = the car side of the camera harness. |
| `did` | required | 0x0000-0xFFFF |
| `start`, `len` | 0, 1 | Byte slice of the response data (the bytes after `62 DID DID`), with len 1-8. |
| `endian`, `signed` | big, false | How the slice is read as an integer. |
| `mask` | none | Bit field: `(raw & mask) >> lowest_set_bit(mask)`. Can't be combined with `signed`. |
| `scale`, `offset` | 1, 0 | `value = raw * scale + offset` |
| `map` | none | Integer → label lookup (keys may be hex). Turns the entity into a text sensor. Unmapped values publish `unknown (N)`. |
| `unit`, `device_class`, `state_class` | none | Passed to HA discovery. |

There are deliberately no free-form expressions: the config is plain data, never executed.

MQTT topics (all retained):
- `<prefix>/availability`: `online` or `offline`. `offline` is also the last-will message.
- `<prefix>/<name>`: the decoded value.
- `<prefix>/poll_status`: `ok`, `no_response`, `bus_asleep`, `error` or `window_expired`.
- `<prefix>/snapshot_time`: ISO 8601 UTC time of the last successful snapshot (HA timestamp sensor).
- Discovery configs are published under `<discovery_prefix>/sensor/<prefix>/<name>/config`.

## Finding DIDs: `did_sweep.py`

Run this over SSH with openpilot stopped and ignition off, with the car awake (plugged in, or within a few minutes of shutting it off, doors opened). Asleep modules don't answer. Install this branch as `/data/openpilot` and boot it once first, so the panda firmware matches the panda Python library. The script refuses to start while pandad runs or ignition is on, and stops if ignition turns on. It sends its own panda heartbeats, puts the panda in ELM327 param 0 with power save off, and restores `noOutput` and power save on exit.

```sh
tmux kill-server                      # stops openpilot; `pidof pandad` should now print nothing
tmux new -s sweep                     # run inside tmux so a dropped SSH session doesn't kill a long sweep
cd /data/openpilot
export PYTHONPATH=/data/openpilot     # the launch script sets this for openpilot, not for your SSH shell
T="-m openpilot.sunnypilot.telemetry.did_sweep"

# 0. Identify a module: standard identification DIDs (part number F187, system name F197, ...), ~10 s
python3 $T sweep --bus 1 --tx 0x7e2 --rx 0x7ea --dids 0xf180-0xf1ff --out /data/id_7e2.jsonl

# 1. Find which modules answer: 0x700-0x7FF and 0x18DA00F1-0x18DAFFF1, one address at a time
python3 $T discover --bus 1 --out /data/ecus_bus1.json
python3 $T discover --bus 0 --out /data/ecus_bus0.json      # car side of the harness, for comparison
python3 $T discover --bus 1 --probe vin                    # if a module ignores TesterPresent

# 2. Sweep a module's DIDs. Output is JSONL, appended, so you can resume: rerun the same command after Ctrl-C.
#    The default range is 0x0000-0xFFFF: about 55 min per module at 20 req/s. Narrow it with --dids 0x4000-0x4fff.
python3 $T sweep --bus 1 --tx 0x7e4 --rx 0x7ec --out /data/bpcm_unplugged.jsonl

# 3. Repeat with the car charging, then compare the two captures
python3 $T sweep --bus 1 --tx 0x7e4 --rx 0x7ec --out /data/bpcm_charging.jsonl
python3 $T diff /data/bpcm_unplugged.jsonl /data/bpcm_charging.jsonl
python3 $T summary /data/bpcm_charging.jsonl              # counts of positive answers and NRCs (0x31, 0x33, 0x7F, ...)

sudo reboot                                               # restart openpilot when done
```

Each JSONL record has `t` (unix time), `bus`, `tx`, `rx` and `did`, plus one of `data` (hex), `nrc`, `timeout` or `error`. On resume, DIDs that timed out are retried. The sweep stops after `--max-timeouts` timeouts in a row (default 20), which usually means the module went to sleep or the `rx` is wrong.

To find good candidates, look for DIDs whose bytes change between "unplugged" and "charging", and that move steadily during a charge. Take several captures a few minutes apart. Some useful values are probably gated by the Security Gateway (NRC `0x33`) or need a non-default session (NRC `0x7F`/`0x31`). This tool will not change sessions or unlock, by design.

## Manual test procedure (in the car)

1. **Unit tests** (dev machine or device): `pytest openpilot/sunnypilot/telemetry/tests`.
2. **Ignition signal:** with openpilot running and the feature off, run `python3 -c "import openpilot.cereal.messaging as m; s=m.sub_sock('pandaStates'); import time; [print([(p.ignitionLine, p.ignitionCan, p.safetyModel, p.powerSaveEnabled) for p in m.recv_one(s).pandaStates]) or time.sleep(1) for _ in range(30)]"`. Turn the car on and off and check that `ignitionLine` follows. Car off should show `noOutput` with power save `True`.
3. **Bus 0 traffic while charging:** with the car off and plugged in, check that `can` shows `src == 0` frames. Listen-before-talk depends on this. If bus 0 is silent while charging, the daemon will report `bus_asleep` and never poll.
4. **Sweep:** follow "Finding DIDs" above and build the DID map.
5. **Enable:** load the config and set `OffroadTelemetryEnabled`. Check `tmux a` / `/data/log/` for state lines like `telemetryd state: start -> ok`. Park at home: values and `snapshot_time` should appear in HA within a minute or two of turning the car off, and the log should show `-> snapshot_done`.
6. **TX released after the burst:** watch `pandaStates` (step 2 command). It should show `elm327` only for a moment during the snapshot, then `noOutput` with power save on.
7. **Ignition cutoff:** remove a module from reach, e.g. put a wrong `rx` in one entry so the snapshot keeps retrying, then turn the car on while it retries.
   - Expect the log line `-> idle_ignition`, HA availability `offline`, and `pandaStates` back to `noOutput`.
   - Then openpilot starts normally and fingerprints; confirm the car is recognized and engages as usual.
   - `OffroadDiagRequest` should be absent: `ls /data/params/d/OffroadDiagRequest` should fail.
8. **OffroadMode drive:** enable "Always Offroad", turn the car on, and repeat step 7's checks. The daemon must idle with no TX (`safetyTxBlocked` stays flat, safety mode `noOutput`).
9. **Away from home:** park somewhere without your Wi-Fi. Nothing should be transmitted (`safetyTxBlocked` flat, no `elm327`), and back home after the next drive the snapshot works as normal.
10. **Broker down:** stop the broker before parking. The daemon retries the connection every ≤30 s without transmitting on CAN, and reports `window_expired` if the broker doesn't return within `window_s`.

## Files

New: `openpilot/sunnypilot/telemetry/`, containing `diag.py`, `didmap.py`, `mqtt.py`, `telemetryd.py`, `did_sweep.py`, `tests/` and this README.

Upstream files touched (the only ones):

| File | Change |
|---|---|
| `openpilot/system/manager/process_config.py` | +5 lines: the `telemetryd` process, gated by `only_offroad` and `OffroadTelemetryEnabled` |
| `openpilot/common/params_keys.h` | +5 lines: three keys at the end of the list |
| `openpilot/selfdrive/pandad/pandad.cc` | about 12 lines in `send_panda_states`: the raw-ignition-gated ELM327 / power-save branch |

All three hunks are marked `fork: offroad telemetry`.

## Rebasing onto upstream sunnypilot

```sh
git remote add upstream https://github.com/sunnypilot/sunnypilot.git   # once
git fetch upstream
git rebase upstream/master          # from the offroad-telemetry branch
git submodule update --init --recursive
```

Conflicts can only come from the three files above. Search for `fork: offroad telemetry` and re-apply the hunk:
- **`params_keys.h`:** keep the three keys inside the initializer list.
- **`process_config.py`:** keep the `procs +=` block after the sunnypilot list.
- **`pandad.cc`:** if upstream restructures `send_panda_states`, keep the invariants:
  1. Diag mode only when raw `HEALTH_FLAG_IGNITION_LINE|CAN` is clear, `is_onroad` is false and the param is set.
  2. Power save off only in that case.
  3. Otherwise the original `NO_OUTPUT` logic applies on the same tick.

After rebasing, re-run the unit tests and manual steps 2, 6 and 7. Also check upstream for API changes in `opendbc.car.uds.UdsClient`, `messaging.drain_sock` and the `pandaStates` field names.
