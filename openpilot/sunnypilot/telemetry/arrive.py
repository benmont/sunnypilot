#!/usr/bin/env python3
"""Pacifica PHEV arrival snapshot over a direct panda link, with openpilot stopped. Read-only (diag.py guard).

Usage: arrive.py OUT.json [ECUS.json]   (ECUS.json from `did_sweep.py discover`, for active fault codes)
Listens on bus 0 first and sends nothing if the car is asleep. Writes {"time", "status", "values", "raw"}.
"""
import json
import sys
from datetime import UTC, datetime

from opendbc.car.uds import InvalidServiceIdError, MessageTimeoutError, NegativeResponseError, UdsClient
from openpilot.sunnypilot.telemetry.diag import TxBlocked
from openpilot.sunnypilot.telemetry.did_sweep import BusAsleep, PandaLink, read_dtcs

BUS = 1
BPCM = (0x7E7, 0x7EF)
OBCM = (0x76E, 0x4EE)
BPCM_DIDS = [0x010C, 0xA009, 0xA010, *range(0xA100, 0xA108), 0xA200]
OBCM_DIDS = [0x030A]
MODULES = {0x740: "RFH", 0x742: "IPC", 0x749: "ESM", 0x75A: "EPS", 0x763: "SCCM", 0x76A: "APM", 0x76B: "EAC",
           0x76C: "AHCP", 0x76E: "OBCM", 0x7AB: "TBM", 0x7E2: "HCP", 0x7E3: "EBBM", 0x7E4: "ABS", 0x7E7: "BPCM",
           0x18DACBF1: "SGW"}


def read(link, tx: int, rx: int, dids: list[int], max_timeouts: int = 3) -> dict[int, bytes]:
  """One retry per DID (the BPCM drops a request now and then); give up on the module after max_timeouts in a row."""
  uds = UdsClient(link.can, tx, rx, BUS, timeout=0.5, response_pending_timeout=2)
  out: dict[int, bytes] = {}
  streak = 0
  for did in dids:
    for _ in range(2):
      try:
        out[did] = uds.read_data_by_identifier(did)
        streak = 0
        break
      except (NegativeResponseError, ValueError, InvalidServiceIdError):
        streak = 0
        break
      except MessageTimeoutError:
        streak += 1
        if streak >= max_timeouts:
          return out
    link.sleep(0.05)
  return out


def u16(d: bytes, o: int) -> int:
  return int.from_bytes(d[o:o + 2], "big")


def decode(bpcm: dict[int, bytes], obcm: dict[int, bytes]) -> dict:
  v: dict = {}
  if len(d := bpcm.get(0x010C, b"")) >= 3:  # odometer, 0.1 km (confirmed against the dash: 99,977 mi)
    v["odometer_mi"] = round(int.from_bytes(d[:3], "big") / 10 / 1.609344, 1)
  if len(d := bpcm.get(0xA010, b"")) >= 6:  # SOC: dash % ~= (raw - 76) / 1.51, fit on 55% / ~64% / near full
    raw = sum(d[2:6]) / 4
    v["soc_raw"] = raw
    v["soc_pct"] = max(0, min(100, round((raw - 76) / 1.51)))
  if len(d := bpcm.get(0xA009, b"")) >= 6:
    v["cell_max_v"], v["cell_min_v"] = u16(d, 2) / 1000, u16(d, 4) / 1000
  cells = [bpcm.get(0xA100 + i, b"") for i in range(8)]
  if all(len(c) == 24 for c in cells):  # 96 cells, 12 x u16 mV per DID
    v["pack_v"] = round(sum(u16(c, o) for c in cells for o in range(0, 24, 2)) / 1000, 1)
  if len(d := bpcm.get(0xA200, b"")) >= 12:
    temps = [b - 40 for b in d[:12]]
    v["batt_temp_min_c"], v["batt_temp_max_c"] = min(temps), max(temps)
  if len(d := obcm.get(0x030A, b"")) >= 5:  # AC line voltage, 0.1 V (242 V plugged in, ~2 V unplugged)
    v["ac_v"] = u16(d, 3) / 10
  return v


def active_dtcs(dtcs: list[dict]) -> dict:
  codes = [f"{MODULES.get(int(r['tx'], 16), r['tx'])} {d['code']}"
           for r in dtcs for d in r.get("dtcs", []) if d["status"] & 0x09]  # testFailed | confirmed
  return {"active_dtc_count": len(codes), "active_dtcs": ", ".join(codes) or "none"}


def main() -> None:
  out_path = sys.argv[1]
  ecus = []
  if len(sys.argv) > 2:
    with open(sys.argv[2]) as f:
      ecus = [(int(e["tx"], 16), int(e["rx"], 16)) for e in json.load(f)]
  res: dict = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "status": "error", "values": {}}
  link = None
  try:
    link = PandaLink(listen_s=1.5)
    bpcm = read(link, *BPCM, BPCM_DIDS)
    obcm = read(link, *OBCM, OBCM_DIDS, max_timeouts=2)
    res["values"] = decode(bpcm, obcm)
    if ecus and bpcm:
      res["values"] |= active_dtcs(read_dtcs(link, BUS, ecus, 0.5))
    res["raw"] = {f"bpcm_{k:04x}": d.hex() for k, d in bpcm.items()} | {f"obcm_{k:04x}": d.hex() for k, d in obcm.items()}
    res["status"] = "ok" if "soc_pct" in res["values"] else "no_response"
  except BusAsleep:
    res["status"] = "asleep"
  except TxBlocked:
    res["status"] = "ignition_on"
  except SystemExit as e:  # PandaLink refuses: pandad running or ignition on
    res["status"], res["error"] = "refused", str(e)
  except Exception as e:
    res["error"] = f"{type(e).__name__}: {e}"
  finally:
    if link is not None:
      try:
        link.close()
      except Exception:
        pass
    with open(out_path, "w") as f:
      json.dump(res, f)
  print(json.dumps(res))


if __name__ == "__main__":
  main()
