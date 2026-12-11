#!/usr/bin/env python3
"""Last tire pressures from a route's logs: CAN 0x305 on bus 0, bytes 3-6 = FL FR RL RR psi. Listen-only, no TX.

Usage: tpms.py /data/media/0/realdata/<route>   (no segment suffix). Prints a JSON object, {} if none found.
"""
import glob
import json
import sys

from openpilot.tools.lib.logreader import LogReader

KEYS = ("tire_fl_psi", "tire_fr_psi", "tire_rl_psi", "tire_rr_psi")


def last_pressures(rlog: str) -> tuple[int, ...] | None:
  last = None
  for m in LogReader(rlog):
    if m.which() == "can":
      for c in m.can:
        if c.address == 0x305 and c.src == 0 and len(c.dat) >= 7:
          last = tuple(c.dat[3:7])
  return last if last and all(15 <= p <= 60 for p in last) else None


def main() -> None:
  segs = sorted(glob.glob(sys.argv[1] + "--*"), key=lambda s: int(s.rsplit("--", 1)[1]), reverse=True)
  for seg in segs[:3]:  # the last segment can be seconds long
    for rlog in glob.glob(seg + "/rlog*"):
      try:
        if p := last_pressures(rlog):
          print(json.dumps(dict(zip(KEYS, p, strict=True))))
          return
      except Exception:
        continue
  print("{}")


if __name__ == "__main__":
  main()
