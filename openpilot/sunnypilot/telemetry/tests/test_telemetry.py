import json

import pytest

from openpilot.sunnypilot.telemetry import mqtt as mqtt_mod
from openpilot.sunnypilot.telemetry.diag import ReadOnlyCan, TxBlocked, check_tx, is_response_to, response_sid
from openpilot.sunnypilot.telemetry.didmap import decode, discovery, parse_config, parse_did
from openpilot.sunnypilot.telemetry.telemetryd import Telemetryd


def sf(*b: int) -> bytes:
  return bytes([len(b), *b]).ljust(8, b"\x00")


# ---------- read-only guard ----------

@pytest.mark.parametrize("addr,dat", [
  (0x7e2, sf(0x22, 0xF1, 0x90)),
  (0x7e2, sf(0x22, 0x01, 0x02, 0x03, 0x04)),  # two DIDs
  (0x742, sf(0x3E, 0x00)),
  (0x742, sf(0x3E, 0x80)),
  (0x18DA42F1, sf(0x22, 0xF1, 0x90)),
  (0x7e2, bytes([0x30, 0, 0, 0, 0, 0, 0, 0])),  # flow control
  (0x7e2, sf(0x19, 0x01, 0xFF)),  # DTC count by status mask
  (0x7e2, sf(0x19, 0x02, 0xFF)),  # DTCs by status mask
  (0x7e2, sf(0x19, 0x0A)),  # supported DTCs
])
def test_guard_allows_read_only(addr, dat):
  check_tx(addr, dat)


@pytest.mark.parametrize("addr,dat", [
  (0x7e2, sf(0x10, 0x03)),  # session control
  (0x7e2, sf(0x27, 0x01)),  # security access
  (0x7e2, sf(0x2E, 0xF1, 0x90, 0x00)),  # write DID
  (0x7e2, sf(0x2E, 0xF1, 0x90)),  # write DID, same shape as a valid read
  (0x7e2, sf(0x2F, 0x01, 0x02)),  # IO control, same shape as a valid read
  (0x7e2, sf(0x31, 0x01, 0xFF, 0x00)),  # routine control
  (0x7e2, sf(0x11, 0x01)),  # ECU reset
  (0x7e2, sf(0x14, 0xFF, 0xFF, 0xFF)),  # clear DTC
  (0x7e2, sf(0x19, 0x04, 0x01, 0x02, 0x03, 0xFF)),  # snapshot records: not on the list
  (0x7e2, sf(0x19, 0x02)),  # missing status mask
  (0x7e2, sf(0x19, 0x0A, 0x00)),  # wrong length
  (0x7e2, sf(0x22, 0xF1)),  # truncated DID
  (0x7e2, sf(0x3E, 0x01)),  # bad tester present subfunction
  (0x7e2, bytes([0x10, 0x0A, 0x2E, 0xF1, 0x90, 0, 0, 0])),  # first frame
  (0x7e2, bytes([0x21, 0, 0, 0, 0, 0, 0, 0])),  # consecutive frame
  (0x7e2, bytes([0x31, 0, 0, 0, 0, 0, 0, 0])),  # flow control wait: never needed
  (0x7e2, sf(0x22, 0xF1, 0x90)[:7]),  # not padded
  (0x7DF, sf(0x22, 0xF1, 0x90)),  # functional broadcast
  (0x123, sf(0x22, 0xF1, 0x90)),  # normal message id
  (0x18DB33F1, sf(0x22, 0xF1, 0x90)),
])
def test_guard_blocks(addr, dat):
  with pytest.raises(TxBlocked):
    check_tx(addr, dat)


def test_readonly_can_checks_gate_per_frame():
  sent, allowed = [], [True]
  can = ReadOnlyCan(lambda a, d, b: sent.append(a), list, lambda: allowed[0])
  can.can_send(0x7e2, sf(0x22, 0xF1, 0x90), 1, timeout=1000)
  allowed[0] = False
  with pytest.raises(TxBlocked):
    can.can_send(0x7e2, sf(0x22, 0xF1, 0x90), 1)
  with pytest.raises(TxBlocked):  # guard runs even when the gate is open
    ReadOnlyCan(lambda *a: sent.append(a), list).can_send(0x7e2, sf(0x2E, 1, 2, 3), 1)
  assert sent == [0x7e2]


def test_response_parsing():
  assert response_sid(sf(0x7E, 0x00)) == (0x7E, None)
  assert response_sid(sf(0x7F, 0x22, 0x31)) == (0x22, 0x31)
  assert response_sid(bytes([0x10, 0x14, 0x62, 0xF1, 0x90, 0x31, 0x43, 0x34])) == (0x62, None)
  assert response_sid(sf(0x22, 0xF1, 0x90)) is None  # a request, not a response
  assert is_response_to(sf(0x7E, 0x00), 0x3E)
  assert is_response_to(sf(0x7F, 0x3E, 0x11), 0x3E)
  assert not is_response_to(sf(0x7F, 0x22, 0x31), 0x3E)


# ---------- DID map ----------

def config(**over):
  cfg = {
    "mqtt": {"host": "ha.local", "username": "u", "password": "p"},
    "device_name": "Pacifica",
    "poll_interval_s": 30,
    "window_s": 600,
    "dids": [
      {"name": "hv_soc", "tx": "0x7e4", "rx": "0x7ec", "did": "0x4801", "len": 2, "scale": 0.01, "unit": "%",
       "device_class": "battery", "state_class": "measurement"},
      {"name": "charge_state", "tx": "0x7e4", "rx": "0x7ec", "did": "0x4802", "map": {"0": "unplugged", "2": "charging"}},
    ],
  }
  cfg.update(over)
  return cfg


def test_parse_config_ok():
  c = parse_config(config())
  assert c.mqtt.port == 1883 and c.mqtt.username == "u"
  assert c.dids[0].tx == 0x7e4 and c.dids[0].did == 0x4801 and c.dids[0].bus == 1
  assert c.dids[1].map == {"0": "unplugged", "2": "charging"}


@pytest.mark.parametrize("bad", [
  {"name": "Bad Name", "tx": "0x7e4", "rx": "0x7ec", "did": 1},
  {"name": "x", "tx": "0x123", "rx": "0x7ec", "did": 1},  # not a diag address
  {"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 0x10000},
  {"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 1, "len": 9},
  {"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 1, "endian": "middle"},
  {"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 1, "mask": "0x100"},  # doesn't fit len 1
  {"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 1, "signed": True, "mask": 1},
  {"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 1, "expr": "__import__('os')"},  # no expressions
  {"name": "x", "tx": "0x7e4", "did": 1},  # rx required
])
def test_parse_did_rejects(bad):
  with pytest.raises(ValueError):
    parse_did(bad, 0)


def test_parse_config_rejects():
  for bad in (None, {}, config(mqtt={}), config(dids=[]), config(poll_interval_s=1), config(max_backoff_s=600),
              config(dids=[{**config()["dids"][0], "name": "snapshot_time"}]),
              config(dids=[config()["dids"][0], config()["dids"][0]])):
    with pytest.raises(ValueError):
      parse_config(bad)


def test_decode():
  def d(**kw):
    return parse_did({"name": "x", "tx": "0x7e4", "rx": "0x7ec", "did": 1, **kw}, 0)
  assert decode(d(len=2, scale=0.01), bytes([0x1F, 0x40])) == 80.0
  assert decode(d(start=1, len=2, endian="little", signed=True), bytes([0xAA, 0xFE, 0xFF])) == -2
  assert decode(d(len=2, scale=0.1, offset=-40, signed=True), bytes([0x01, 0x90])) == 0.0
  assert decode(d(mask="0x30"), bytes([0b0010_0101])) == 2
  assert decode(d(map={"0x02": "charging"}), bytes([2])) == "charging"
  assert decode(d(map={"2": "charging"}), bytes([7])) == "unknown (7)"
  assert decode(d(), bytes([200])) == 200
  with pytest.raises(ValueError):
    decode(d(start=1, len=2), bytes([1, 2]))


def test_discovery():
  c = parse_config(config())
  topics = dict(discovery(c))
  soc = topics["homeassistant/sensor/sunnypilot_telemetry/hv_soc/config"]
  assert soc["state_topic"] == "sunnypilot_telemetry/hv_soc"
  assert soc["availability_topic"] == "sunnypilot_telemetry/availability"
  assert soc["unit_of_measurement"] == "%" and soc["device_class"] == "battery"
  assert "unit_of_measurement" not in topics["homeassistant/sensor/sunnypilot_telemetry/charge_state/config"]
  assert "homeassistant/sensor/sunnypilot_telemetry/poll_status/config" in topics
  json.dumps(list(topics.values()))


# ---------- MQTT ----------

def test_mqtt_encoding():
  assert mqtt_mod._varint(0) == b"\x00" and mqtt_mod._varint(321) == b"\xc1\x02"
  assert mqtt_mod.publish_packet("a/b", b"on", retain=True) == b"\x31\x07\x00\x03a/bon"
  pkt = mqtt_mod.connect_packet("cid", 60, "u", "p", "t/avail", b"offline")
  assert pkt[0] == 0x10
  assert pkt[2:10] == b"\x00\x04MQTT\x04" + bytes([0x80 | 0x40 | 0x20 | 0x04 | 0x02])
  assert pkt[10:12] == b"\x00\x3c"
  assert pkt[12:] == b"\x00\x03cid\x00\x07t/avail\x00\x07offline\x00\x01u\x00\x01p"
  assert pkt[1] == len(pkt) - 2


class FakeSock:
  def __init__(self, rx: bytes):
    self.rx, self.tx = rx, b""

  def settimeout(self, t): pass
  def sendall(self, b): self.tx += b
  def close(self): pass

  def recv(self, n):
    out, self.rx = self.rx[:n], self.rx[n:]
    return out


def test_mqtt_client_connect(monkeypatch):
  c = mqtt_mod.MqttClient("h", 1883, "cid")
  sock = FakeSock(b"\x20\x02\x00\x00\xd0\x00")
  monkeypatch.setattr(c, "_open", lambda: sock)
  c.connect()
  c.publish("t", "v", retain=True)
  c.ping()
  assert sock.tx.endswith(b"\x31\x04\x00\x01tv\xc0\x00")
  c2 = mqtt_mod.MqttClient("h", 1883, "cid")
  monkeypatch.setattr(c2, "_open", lambda: FakeSock(b"\x20\x02\x00\x05"))
  with pytest.raises(mqtt_mod.MqttError, match="return code 5"):
    c2.connect()


# ---------- daemon: gating, polling, backoff with mocked CAN ----------

class Clock:
  def __init__(self): self.t = 1000.0
  def __call__(self): return self.t
  def sleep(self, s): self.t += s


class FakeIO:
  """Fake pandad + ECUs. responses: {(tx, did): bytes payload | int NRC}. ECU replies on tx+8 by default."""
  def __init__(self, responses, rx_offset=8):
    self.responses, self.rx_offset = responses, rx_offset
    self.ignition, self.awake, self.diag, self.sent, self.rx = False, True, False, [], []
    self.pending_cf: list[bytes] = []
    self.ignite_after_frames: int | None = None
    self.diag_requests: list[bool] = []

  def unsafe(self): return self.ignition
  def diag_ready(self): return self.diag and not self.ignition
  def bus_active(self, bus, seconds): return self.awake and not self.ignition

  def request_diag(self, on):
    self.diag = on
    self.diag_requests.append(on)

  def can_recv(self):
    out, self.rx = self.rx, []
    return out

  def can_send(self, addr, dat, bus):
    assert not self.ignition, "transmitted with ignition on"
    assert self.diag, "transmitted without diag mode"
    self.sent.append((addr, dat, bus))
    if self.ignite_after_frames is not None and len(self.sent) >= self.ignite_after_frames:
      self.ignition = True
    rx = addr + self.rx_offset
    if dat[0] == 0x30:  # flow control -> send queued consecutive frames
      self.rx += [(rx, cf, bus) for cf in self.pending_cf]
      self.pending_cf = []
      return
    did = int.from_bytes(dat[2:4], "big")
    resp = self.responses.get((addr, did))
    if resp is None:
      return
    if isinstance(resp, int):
      self.rx.append((rx, sf(0x7F, 0x22, resp), bus))
      return
    msg = bytes([0x62]) + dat[2:4] + resp
    if len(msg) <= 7:
      self.rx.append((rx, sf(*msg), bus))
    else:
      self.rx.append((rx, bytes([0x10 | (len(msg) >> 8), len(msg) & 0xFF]) + msg[:6], bus))
      rest = msg[6:]
      self.pending_cf = [bytes([0x21 + i]) + rest[i * 7:(i + 1) * 7].ljust(7, b"\x00") for i in range((len(rest) + 6) // 7)]


class FakeMqtt:
  keepalive = 120

  def __init__(self): self.connected, self.pub = False, []
  def connect(self): self.connected = True
  def publish(self, t, p, retain=False): self.pub.append((t, p))
  def ping(self): pass
  def close(self): self.connected = False
  def disconnect(self): self.connected = False

  def last(self, topic):
    return [p for t, p in self.pub if t == topic][-1]


def make(responses, **cfg_over):
  cfg = parse_config(config(**cfg_over))
  io, mq, clock = FakeIO(responses), FakeMqtt(), Clock()
  return Telemetryd(cfg, io, mq, clock=clock, sleep=clock.sleep), io, mq, clock


def test_poll_publishes_and_releases_tx():
  d, io, mq, _ = make({(0x7e4, 0x4801): bytes([0x1F, 0x40]), (0x7e4, 0x4802): bytes([2])})
  d.step()
  assert mq.last("sunnypilot_telemetry/hv_soc") == "80.0"
  assert mq.last("sunnypilot_telemetry/charge_state") == "charging"
  assert mq.last("sunnypilot_telemetry/poll_status") == "ok"
  assert mq.last("sunnypilot_telemetry/availability") == "online"
  assert io.diag_requests == [True, False] and not io.diag
  assert d.state == "snapshot_done"
  assert all(check_tx(a, d) is None for a, d, _ in io.sent)


def test_multiframe_response_and_nrc():
  long = bytes(range(10))
  d, io, mq, _ = make({(0x7e4, 0x4801): long, (0x7e4, 0x4802): 0x31},
                      dids=[{"name": "big", "tx": "0x7e4", "rx": "0x7ec", "did": "0x4801", "start": 8, "len": 2},
                            {"name": "nrc", "tx": "0x7e4", "rx": "0x7ec", "did": "0x4802"}])
  d.step()
  assert mq.last("sunnypilot_telemetry/big") == "2057"  # 0x0809
  assert not [p for t, p in mq.pub if t == "sunnypilot_telemetry/nrc"]
  assert any(dat[0] == 0x30 for _, dat, _ in io.sent)  # flow control went through the guard


def test_custom_rx_offset():
  d, io, mq, _ = make({(0x742, 0x4801): bytes([5])},
                      dids=[{"name": "x", "tx": "0x742", "rx": "0x4c2", "did": "0x4801"}])
  io.rx_offset = -0x280
  d.step()
  assert mq.last("sunnypilot_telemetry/x") == "5"


def test_no_response_retries_within_window_then_gives_up():
  d, io, mq, clock = make({})
  d.step()
  assert mq.last("sunnypilot_telemetry/poll_status") == "no_response"
  assert len(io.sent) == 1  # second DID on the same silent ECU skipped
  while clock.t - 1000.0 <= 600:  # window_s
    clock.t = max(clock.t + 1, d.next_poll)
    d.step()
  assert d.state == "window_expired"
  assert mq.last("sunnypilot_telemetry/poll_status") == "window_expired"
  sent = len(io.sent)
  assert sent <= 600 // 30 + 2  # one request per retry, bounded by the window
  io.responses = {(0x7e4, 0x4801): bytes([1, 2])}
  for _ in range(5):
    clock.t += 60
    d.step()
  assert len(io.sent) == sent  # nothing after the window, even if the car would now answer


def test_one_snapshot_per_arrival():
  d, io, mq, clock = make({(0x7e4, 0x4801): bytes([0x1F, 0x40]), (0x7e4, 0x4802): bytes([2])})
  d.step()
  assert d.state == "snapshot_done"
  assert mq.last("sunnypilot_telemetry/snapshot_time").endswith("+00:00")
  sent = len(io.sent)
  for _ in range(20):
    clock.t += 120
    d.step()
  assert len(io.sent) == sent and mq.connected  # no more polling; stays online
  io.ignition = True  # drive...
  d.step()
  io.ignition = False  # ...and arrive again: a new snapshot
  d.step()
  assert len(io.sent) == 2 * sent and d.state == "snapshot_done"


def test_no_broker_no_transmit_and_window_still_runs():
  d, io, mq, clock = make({(0x7e4, 0x4801): bytes([1, 2])})
  mq.connect = lambda: (_ for _ in ()).throw(OSError("away from home"))
  for _ in range(30):
    clock.t += 30
    d.step()
  assert io.sent == [] and d.state == "window_expired"


def test_bus_asleep_never_transmits():
  d, io, mq, _ = make({(0x7e4, 0x4801): bytes([1, 2])})
  io.awake = False
  d.step()
  assert io.sent == [] and io.diag_requests == []
  assert mq.last("sunnypilot_telemetry/poll_status") == "bus_asleep"


def test_ignition_mid_burst_stops_tx():
  d, io, mq, _ = make({(0x7e4, 0x4801): bytes([1, 2]), (0x7e4, 0x4802): bytes([2])})
  io.ignite_after_frames = 1
  d.step()  # FakeIO.can_send asserts if anything is sent after ignition
  assert len(io.sent) == 1
  assert io.diag_requests[-1] is False
  d.step()
  assert d.state == "idle_ignition" and not mq.connected
  assert mq.last("sunnypilot_telemetry/availability") == "offline"


def test_ignition_on_idles_until_off():
  d, io, mq, clock = make({(0x7e4, 0x4801): bytes([1, 2])})
  io.ignition = True
  for _ in range(5):
    d.step()
    clock.sleep(0.1)
  assert io.sent == [] and not mq.connected and d.state == "idle_ignition"
  io.ignition = False
  d.step()
  assert len(io.sent) >= 1 and mq.last("sunnypilot_telemetry/availability") == "online"


def test_diag_mode_not_granted():
  d, io, mq, _ = make({(0x7e4, 0x4801): bytes([1, 2])})
  io.diag_ready = lambda: False
  d.step()
  assert io.sent == [] and io.diag_requests == [True, False]
  assert mq.last("sunnypilot_telemetry/poll_status") == "error"


# ---------- sweep diff ----------

def test_sweep_diff(tmp_path, capsys):
  from openpilot.sunnypilot.telemetry.did_sweep import diff, summary
  def rec(did, **kw):
    return json.dumps({"bus": 1, "tx": "0x7e4", "rx": "0x7ec", "did": did, **kw})
  a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
  a.write_text("\n".join([rec("0x0001", data="0010"), rec("0x0002", data="aa"), rec("0x0003", nrc=0x31),
                          rec("0x0004", timeout=True), rec("0x0005", data="01")]) + "\n")
  b.write_text("\n".join([rec("0x0001", data="0011"), rec("0x0002", data="aa"), rec("0x0003", nrc=0x31),
                          rec("0x0004", data="02")]) + "\n")
  changes = {c["did"]: c for c in diff(str(a), str(b))}
  assert set(changes) == {"0x0001", "0x0004", "0x0005"}
  assert changes["0x0001"]["changed_bytes"] == [1]
  assert changes["0x0005"]["b"] is None
  summary(str(a))
  assert "nrc 0x31" in capsys.readouterr().out


def test_unexpected_reply_does_not_kill_daemon():
  d, io, mq, _ = make({(0x7e4, 0x4802): bytes([2])})
  real_send = io.can_send

  def send(addr, dat, bus):
    real_send(addr, dat, bus)
    if dat[1] == 0x22 and dat[2:4] == b"\x48\x01":
      io.rx.append((addr + 8, sf(0x63, 0x48, 0x01, 0x00), bus))  # wrong positive SID
  io.can_send = send
  d.step()
  assert mq.last("sunnypilot_telemetry/charge_state") == "charging"  # next DID still polled
  assert io.diag_requests == [True, False]


def test_parse_dids():
  from openpilot.sunnypilot.telemetry.did_sweep import parse_dids
  assert parse_dids("0x0100-0x0102,0xf45b,0x0101") == [0x100, 0x101, 0x102, 0xF45B]
  heads = parse_dids("heads")
  assert len(heads) == 4096 and heads[:17] == [*range(16), 0x100] and heads[-1] == 0xFF0F
  import argparse
  with pytest.raises(argparse.ArgumentTypeError):
    parse_dids("0x10000")


def test_read_dtcs_multiframe():
  from openpilot.sunnypilot.telemetry import did_sweep
  sent, rx = [], []

  def send(a, d, b):
    sent.append(d)
    if d[1] == 0x19:
      rx.append((0x7ea, bytes([0x10, 0x0B, 0x59, 0x02, 0xFF, 0x0A, 0x1B, 0x00]), 1))
    elif d[0] == 0x30:
      rx.append((0x7ea, bytes([0x21, 0x2F, 0x41, 0x23, 0x45, 0x08, 0, 0]), 1))

  def recv():
    out = rx[:]
    rx.clear()
    return out

  class Link:
    can = ReadOnlyCan(send, recv)

    def sleep(self, s):
      pass

  r = did_sweep.read_dtcs(Link(), 1, [(0x7e2, 0x7ea)], 0.5)
  assert [d["code"] for d in r[0]["dtcs"]] == ["P0A1B-00", "C0123-45"]
  assert r[0]["dtcs"][1]["flags"] == ["CONFIRMED_DTC"]
  assert sent[0][:4] == bytes([3, 0x19, 0x02, 0xFF]) and sent[1][0] == 0x30
