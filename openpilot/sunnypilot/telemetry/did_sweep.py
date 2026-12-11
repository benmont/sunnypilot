#!/usr/bin/env python3
"""DID sweep over a direct panda connection. Read-only: UDS 0x3E / 0x22 in the default session only.

Run over SSH with openpilot stopped (tmux kill-server), ignition OFF, car awake:
  export PYTHONPATH=/data/openpilot; cd /data/openpilot; S="python3 -m openpilot.sunnypilot.telemetry.did_sweep"
  $S discover --bus 1 --out /data/ecus.json            # 11-bit 0x700-0x7FF and 29-bit 0x18DAxxF1
  $S sweep --bus 1 --tx 0x7e2 --rx 0x7ea --out /data/hcp_charging.jsonl [--dids 0x0000-0xffff]
  $S diff /data/hcp_unplugged.jsonl /data/hcp_charging.jsonl
  $S summary /data/hcp_charging.jsonl

Bus 1 is multiplexed to the OBD port (ELM327 safety param 0); bus 0 is the car side of the camera harness.
"""
import argparse
import json
import subprocess
import sys
import time
from collections import Counter

from opendbc.car.uds import (DTC_REPORT_TYPE, InvalidServiceIdError, MessageTimeoutError, NegativeResponseError,
                             UdsClient, _negative_response_codes, get_dtc_num_as_str, get_dtc_status_names)
from openpilot.sunnypilot.telemetry.diag import (READ_DATA_BY_IDENTIFIER, TESTER_PRESENT, ReadOnlyCan, TxBlocked,
                                                 is_response_to)

PROBES = {"tp": (TESTER_PRESENT, b"\x02\x3e\x00"), "vin": (READ_DATA_BY_IDENTIFIER, b"\x03\x22\xf1\x90")}


def parse_range(s: str) -> range:
  lo, _, hi = s.partition("-")
  lo_i = int(lo, 0)
  return range(lo_i, (int(hi, 0) if hi else lo_i) + 1)


def parse_dids(s: str) -> list[int]:
  """Comma-separated DIDs/ranges, e.g. 0x0100-0x01ff,0xf45b. 'heads' = first 16 DIDs of every 0x100 block."""
  out: set[int] = set()
  for part in s.split(","):
    if part.strip() == "heads":
      out.update(b << 8 | i for b in range(256) for i in range(16))
    else:
      out.update(parse_range(part.strip()))
  if not out or min(out) < 0 or max(out) > 0xFFFF:
    raise argparse.ArgumentTypeError("DIDs must be within 0x0000-0xffff")
  return sorted(out)


class BusAsleep(Exception):
  pass


class PandaLink:
  """Owns the panda while openpilot is stopped: ELM327 with OBD multiplexing, power save off, heartbeats."""
  def __init__(self, listen_s: float = 0.0):
    """listen_s > 0: first listen on bus 0 (powered even in power save) and refuse to transmit if it is silent."""
    try:
      subprocess.check_output(["pidof", "pandad"])
      sys.exit("pandad is running, stop openpilot first (aborted)")
    except subprocess.CalledProcessError as e:
      if e.returncode != 1:
        raise
    from panda import Panda
    from opendbc.car.structs import CarParams
    self.Safety = CarParams.SafetyModel
    self.panda = Panda()
    if self.ignition():
      sys.exit("ignition is on, aborted")
    self.panda.send_heartbeat(engaged=False)
    if listen_s > 0 and not self.bus0_active(listen_s):
      raise BusAsleep("no traffic on bus 0: car asleep, nothing sent")
    self.panda.set_safety_mode(self.Safety.elm327, 0)
    self.panda.set_power_save(0)
    self.last_hb = time.monotonic()
    self.can = ReadOnlyCan(lambda a, d, b: self.panda.can_send(a, d, b), self.panda.can_recv, self.tx_allowed)

  def bus0_active(self, listen_s: float) -> bool:
    self.panda.can_recv()  # drop frames buffered before we looked
    end = time.monotonic() + listen_s
    while time.monotonic() < end:
      if any(src == 0 for _, _, src in self.panda.can_recv()):
        return True
      time.sleep(0.05)
    return False

  def ignition(self) -> bool:
    h = self.panda.health()
    return h["ignition_line"] or h["ignition_can"]

  def tx_allowed(self) -> bool:
    if time.monotonic() - self.last_hb > 0.5:
      self.panda.send_heartbeat(engaged=False)
      self.last_hb = time.monotonic()
    return not self.ignition()

  def sleep(self, s: float) -> None:
    end = time.monotonic() + s
    while (left := end - time.monotonic()) > 0:
      self.tx_allowed()
      time.sleep(min(left, 0.2))

  def close(self) -> None:
    self.panda.set_safety_mode(self.Safety.noOutput)
    self.panda.set_power_save(1)


def discover(link: PandaLink, bus: int, addrs: list[int], probe: str, timeout: float, rate: float) -> list[dict]:
  sid, req = PROBES[probe]
  found = []
  for i, tx in enumerate(addrs):
    link.can.can_recv()  # drop stale frames
    link.can.can_send(tx, req.ljust(8, b"\x00"), bus)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
      for addr, dat, src in link.can.can_recv():
        if src == bus and is_response_to(bytes(dat), sid):
          rec = {"bus": bus, "tx": hex(tx), "rx": hex(addr), "resp": bytes(dat).hex()}
          print(f"  {rec['tx']} -> {rec['rx']}  {rec['resp']}", flush=True)
          found.append(rec)
    if i % 32 == 31:
      print(f"probed {i + 1}/{len(addrs)}", file=sys.stderr, flush=True)
    link.sleep(1 / rate)
  return found


def load_jsonl(path: str) -> list[dict]:
  try:
    with open(path) as f:
      return [json.loads(line) for line in f if line.strip()]
  except FileNotFoundError:
    return []


def key(rec: dict) -> tuple:
  return rec["bus"], rec["tx"], rec["did"]


def sweep(link: PandaLink, bus: int, tx: int, rx: int, dids: list[int], out: str, rate: float, timeout: float,
          max_timeouts: int) -> None:
  # resume: skip DIDs that already have an answer (positive, NRC or error); timeouts are retried
  done = {key(r) for r in load_jsonl(out) if "timeout" not in r}
  uds = UdsClient(link.can, tx, rx, bus, timeout=timeout, response_pending_timeout=2)
  streak = 0
  with open(out, "a") as f:
    for did in dids:
      rec: dict = {"t": round(time.time(), 3),  # noqa: TID251 wall-clock capture timestamp
                    "bus": bus, "tx": hex(tx), "rx": hex(rx), "did": f"0x{did:04x}"}
      if key(rec) in done:
        continue
      try:
        rec["data"] = uds.read_data_by_identifier(did).hex()
        print(f"  {rec['did']}: {rec['data']}", flush=True)
      except NegativeResponseError as e:
        rec["nrc"] = e.error_code
      except MessageTimeoutError:
        rec["timeout"] = True
      except (ValueError, InvalidServiceIdError) as e:
        rec["error"] = str(e)
      f.write(json.dumps(rec) + "\n")
      f.flush()
      streak = streak + 1 if "timeout" in rec else 0
      if streak >= max_timeouts:
        print(f"{streak} timeouts in a row at {rec['did']}: module asleep or wrong rx? stopping (rerun to resume)")
        break
      link.sleep(1 / rate)
  summary(out)


def fmt_dtc(b: bytes) -> str:
  c = get_dtc_num_as_str(b).upper()  # e.g. P0A1B00 -> P0A1B-00 (code + failure type byte)
  return f"{c[:5]}-{c[5:]}"


def read_dtcs(link: PandaLink, bus: int, modules: list[tuple[int, int]], timeout: float) -> list[dict]:
  """Stored/pending DTCs per module via 19 02 FF (report DTCs by status mask, all bits)."""
  out = []
  for tx, rx in modules:
    rec: dict = {"t": round(time.time(), 3), "bus": bus, "tx": hex(tx), "rx": hex(rx)}  # noqa: TID251 wall clock
    try:
      data = UdsClient(link.can, tx, rx, bus, timeout=timeout, response_pending_timeout=2).read_dtc_information(
        DTC_REPORT_TYPE.DTC_BY_STATUS_MASK)
      rec["dtcs"] = [{"code": fmt_dtc(data[i:i + 3]), "status": data[i + 3],
                      "flags": get_dtc_status_names(data[i + 3])} for i in range(1, len(data) - 3, 4)]
    except NegativeResponseError as e:
      rec["nrc"] = e.error_code
    except MessageTimeoutError:
      rec["timeout"] = True
    except (ValueError, InvalidServiceIdError) as e:
      rec["error"] = str(e)
    print(json.dumps(rec), flush=True)
    out.append(rec)
    link.sleep(0.1)
  return out


def summary(path: str) -> None:
  recs = {key(r): r for r in load_jsonl(path)}.values()
  counts = Counter("positive" if "data" in r else f"nrc 0x{r['nrc']:02x} {_negative_response_codes.get(r['nrc'], '?')}"
                   if "nrc" in r else "timeout" if "timeout" in r else "error" for r in recs)
  print(f"{path}: {len(recs)} DIDs")
  for k, n in counts.most_common():
    print(f"  {n:6d}  {k}")


def diff(a_path: str, b_path: str, show_all: bool = False) -> list[dict]:
  a = {key(r): r.get("data") for r in load_jsonl(a_path)}
  b = {key(r): r.get("data") for r in load_jsonl(b_path)}
  changes = []
  for k in sorted(set(a) | set(b), key=lambda k: (k[0], int(k[1], 16), int(k[2], 16))):
    da, db = a.get(k), b.get(k)
    if da == db and not show_all:
      continue
    if da is None and db is None:
      continue
    ba, bb = bytes.fromhex(da or ""), bytes.fromhex(db or "")
    changed = [i for i in range(max(len(ba), len(bb))) if ba[i:i + 1] != bb[i:i + 1]]
    changes.append({"bus": k[0], "tx": k[1], "did": k[2], "a": da, "b": db, "changed_bytes": changed})
  for c in changes:
    print(f"bus {c['bus']} {c['tx']} {c['did']}: {c['a']} -> {c['b']}  bytes {c['changed_bytes']}")
  return changes


def main(argv=None) -> None:
  p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  sub = p.add_subparsers(dest="cmd", required=True)
  d = sub.add_parser("discover")
  d.add_argument("--bus", type=int, default=1)
  d.add_argument("--range11", default="0x700-0x7ff")
  d.add_argument("--no-29bit", action="store_true")
  d.add_argument("--probe", choices=PROBES, default="tp")
  d.add_argument("--timeout", type=float, default=0.1)
  d.add_argument("--rate", type=float, default=20)
  d.add_argument("--out")
  s = sub.add_parser("sweep")
  s.add_argument("--bus", type=int, default=1)
  s.add_argument("--tx", type=lambda x: int(x, 0), required=True)
  s.add_argument("--rx", type=lambda x: int(x, 0), required=True)
  s.add_argument("--dids", type=parse_dids, default=parse_dids("0x0000-0xffff"), help="e.g. heads,0xf400-0xf4ff")
  s.add_argument("--out", required=True)
  s.add_argument("--rate", type=float, default=20)
  s.add_argument("--timeout", type=float, default=0.2)
  s.add_argument("--max-timeouts", type=int, default=20)
  dt = sub.add_parser("dtc")
  dt.add_argument("--bus", type=int, default=1)
  dt.add_argument("--ecus", required=True, help="JSON from discover (list of {tx, rx})")
  dt.add_argument("--timeout", type=float, default=0.5)
  dt.add_argument("--out")
  df = sub.add_parser("diff")
  df.add_argument("a")
  df.add_argument("b")
  df.add_argument("--all", action="store_true")
  sm = sub.add_parser("summary")
  sm.add_argument("file")
  args = p.parse_args(argv)

  if args.cmd == "diff":
    diff(args.a, args.b, args.all)
    return
  if args.cmd == "summary":
    return summary(args.file)

  link = PandaLink()
  try:
    if args.cmd == "discover":
      addrs = [a for a in parse_range(args.range11) if a != 0x7DF]
      if not args.no_29bit:
        addrs += [0x18DA00F1 | (i << 8) for i in range(256)]
      found = discover(link, args.bus, addrs, args.probe, args.timeout, args.rate)
      print(json.dumps(found, indent=2))
      if args.out:
        with open(args.out, "w") as f:
          json.dump(found, f, indent=2)
    elif args.cmd == "dtc":
      with open(args.ecus) as f:
        modules = [(int(e["tx"], 16), int(e["rx"], 16)) for e in json.load(f)]
      found = read_dtcs(link, args.bus, modules, args.timeout)
      if args.out:
        with open(args.out, "w") as f:
          json.dump(found, f, indent=2)
    else:
      sweep(link, args.bus, args.tx, args.rx, args.dids, args.out, args.rate, args.timeout, args.max_timeouts)
  except TxBlocked as e:
    sys.exit(f"stopped: {e} (ignition on?)")
  except KeyboardInterrupt:
    print("interrupted; rerun the same command to resume")
  finally:
    link.close()


if __name__ == "__main__":
  main()
