"""OffroadTelemetryConfig parsing, DID decoding and Home Assistant discovery payloads. See README.md for the format."""
import re
from dataclasses import dataclass

from openpilot.sunnypilot.telemetry.diag import is_diag_addr

NAME_RE = re.compile(r"^[a-z0-9_]{1,48}$")


@dataclass(frozen=True)
class DidEntry:
  name: str
  tx: int
  rx: int
  bus: int
  did: int
  start: int = 0
  len: int = 1
  signed: bool = False
  endian: str = "big"
  scale: float = 1.0
  offset: float = 0.0
  mask: int | None = None
  map: dict[str, str] | None = None
  unit: str | None = None
  device_class: str | None = None
  state_class: str | None = None


@dataclass(frozen=True)
class MqttConfig:
  host: str
  port: int = 1883
  username: str | None = None
  password: str | None = None
  tls: bool = False
  prefix: str = "sunnypilot_telemetry"
  discovery_prefix: str = "homeassistant"


@dataclass(frozen=True)
class Config:
  mqtt: MqttConfig
  dids: list[DidEntry]
  device_name: str = "sunnypilot telemetry"
  poll_interval_s: float = 30.0  # retry interval until the arrival snapshot succeeds
  window_s: float = 900.0  # give up on the snapshot this long after the car turned off
  listen_s: float = 3.0
  request_timeout_s: float = 0.5


def _int(v, what: str) -> int:
  if isinstance(v, bool):
    raise ValueError(f"{what}: expected int, got bool")
  if isinstance(v, int):
    return v
  if isinstance(v, str):
    try:
      return int(v, 0)
    except ValueError:
      pass
  raise ValueError(f"{what}: expected int or hex string, got {v!r}")


def parse_did(d: dict, i: int) -> DidEntry:
  where = f"dids[{i}]"
  if not isinstance(d, dict):
    raise ValueError(f"{where}: expected object")
  unknown = set(d) - set(DidEntry.__dataclass_fields__)
  if unknown:
    raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
  name = d.get("name", "")
  if not isinstance(name, str) or not NAME_RE.match(name):
    raise ValueError(f"{where}: name must match {NAME_RE.pattern}")
  where = f"dids[{i}] ({name})"

  tx = _int(d.get("tx"), f"{where}.tx")
  rx = _int(d.get("rx"), f"{where}.rx")
  if not is_diag_addr(tx):
    raise ValueError(f"{where}.tx {tx:#x} is not a physical diagnostic address")
  bus = _int(d.get("bus", 1), f"{where}.bus")
  if bus not in (0, 1, 2):
    raise ValueError(f"{where}.bus must be 0, 1 or 2")
  did = _int(d.get("did"), f"{where}.did")
  if not 0 <= did <= 0xFFFF:
    raise ValueError(f"{where}.did out of range")
  start = _int(d.get("start", 0), f"{where}.start")
  length = _int(d.get("len", 1), f"{where}.len")
  if start < 0 or not 1 <= length <= 8:
    raise ValueError(f"{where}: start must be >= 0 and len 1-8")
  endian = d.get("endian", "big")
  if endian not in ("big", "little"):
    raise ValueError(f"{where}.endian must be big or little")
  mask = _int(d["mask"], f"{where}.mask") if d.get("mask") is not None else None
  if mask is not None and (mask <= 0 or mask >= 1 << (8 * length)):
    raise ValueError(f"{where}.mask must be non-zero and fit in len bytes")
  mapping = d.get("map")
  if mapping is not None:
    if not isinstance(mapping, dict) or not all(isinstance(v, str) for v in mapping.values()):
      raise ValueError(f"{where}.map must be an object of value -> label strings")
    mapping = {str(_int(k, f"{where}.map key")): v for k, v in mapping.items()}
  signed = d.get("signed", False)
  if not isinstance(signed, bool):
    raise ValueError(f"{where}.signed must be true or false")
  if signed and mask is not None:
    raise ValueError(f"{where}: signed and mask can't be combined")
  try:
    scale, offset = float(d.get("scale", 1.0)), float(d.get("offset", 0.0))
  except (TypeError, ValueError):
    raise ValueError(f"{where}: scale and offset must be numbers") from None
  for k in ("unit", "device_class", "state_class"):
    if d.get(k) is not None and not isinstance(d[k], str):
      raise ValueError(f"{where}.{k} must be a string")

  return DidEntry(name=name, tx=tx, rx=rx, bus=bus, did=did, start=start, len=length, signed=signed, endian=endian,
                  scale=scale, offset=offset, mask=mask, map=mapping, unit=d.get("unit"),
                  device_class=d.get("device_class"), state_class=d.get("state_class"))


def parse_config(raw) -> Config:
  """raw is the already-decoded JSON param (dict). Raises ValueError with a readable message."""
  if not isinstance(raw, dict):
    raise ValueError("config must be a JSON object")
  unknown = set(raw) - {"mqtt", "dids", "device_name", "poll_interval_s", "window_s", "listen_s", "request_timeout_s"}
  if unknown:
    raise ValueError(f"unknown keys {sorted(unknown)}")
  m = raw.get("mqtt")
  if not isinstance(m, dict) or not isinstance(m.get("host"), str) or not m["host"]:
    raise ValueError("mqtt.host is required")
  unknown = set(m) - set(MqttConfig.__dataclass_fields__)
  if unknown:
    raise ValueError(f"mqtt: unknown keys {sorted(unknown)}")
  mqtt = MqttConfig(host=m["host"], port=_int(m.get("port", 1883), "mqtt.port"), username=m.get("username") or None,
                    password=m.get("password") or None, tls=bool(m.get("tls", False)),
                    prefix=m.get("prefix", "sunnypilot_telemetry"),
                    discovery_prefix=m.get("discovery_prefix", "homeassistant"))
  if not re.match(r"^[A-Za-z0-9_/-]+$", mqtt.prefix + mqtt.discovery_prefix):
    raise ValueError("mqtt prefixes may only contain letters, digits, _, - and /")

  dids_raw = raw.get("dids")
  if not isinstance(dids_raw, list) or not dids_raw:
    raise ValueError("dids must be a non-empty list")
  dids = [parse_did(d, i) for i, d in enumerate(dids_raw)]
  names = [d.name for d in dids]
  if len(set(names)) != len(names):
    raise ValueError("dids: names must be unique")
  if RESERVED_NAMES & set(names):
    raise ValueError(f"dids: names {sorted(RESERVED_NAMES)} are reserved")

  def num(k, default, lo):
    v = raw.get(k, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < lo:
      raise ValueError(f"{k} must be a number >= {lo}")
    return float(v)

  return Config(mqtt=mqtt, dids=dids, device_name=str(raw.get("device_name", "sunnypilot telemetry")),
                poll_interval_s=num("poll_interval_s", 30, 10), window_s=num("window_s", 900, 60),
                listen_s=num("listen_s", 3, 0.5), request_timeout_s=num("request_timeout_s", 0.5, 0.05))


def decode(e: DidEntry, payload: bytes) -> float | int | str:
  """payload is the 0x22 response data after the echoed DID."""
  if len(payload) < e.start + e.len:
    raise ValueError(f"{e.name}: payload {payload.hex()} shorter than start+len={e.start + e.len}")
  raw = int.from_bytes(payload[e.start:e.start + e.len], e.endian, signed=e.signed)
  if e.mask is not None:
    raw = (raw & e.mask) >> ((e.mask & -e.mask).bit_length() - 1)
  if e.map is not None:
    return e.map.get(str(raw), f"unknown ({raw})")
  if e.scale == 1.0 and e.offset == 0.0:
    return raw
  return round(raw * e.scale + e.offset, 6)


def availability_topic(cfg: Config) -> str:
  return f"{cfg.mqtt.prefix}/availability"


def state_topic(cfg: Config, name: str) -> str:
  return f"{cfg.mqtt.prefix}/{name}"


STATUS_NAME = "poll_status"  # extra text sensor: ok / no_response / bus_asleep / error / window_expired
SNAPSHOT_TIME_NAME = "snapshot_time"  # extra timestamp sensor: when the published values were read
RESERVED_NAMES = {STATUS_NAME, SNAPSHOT_TIME_NAME}


def discovery(cfg: Config) -> list[tuple[str, dict]]:
  device = {"identifiers": [cfg.mqtt.prefix], "name": cfg.device_name, "manufacturer": "sunnypilot"}
  sensors = [(e.name, e) for e in cfg.dids] + [(STATUS_NAME, None), (SNAPSHOT_TIME_NAME, None)]
  out = []
  for name, e in sensors:
    payload = {
      "name": name.replace("_", " "),
      "unique_id": f"{cfg.mqtt.prefix}_{name}",
      "state_topic": state_topic(cfg, name),
      "availability_topic": availability_topic(cfg),
      "device": device,
    }
    if e is not None and e.map is None:
      extras = {"unit_of_measurement": e.unit, "device_class": e.device_class, "state_class": e.state_class}
    elif e is None:
      extras = {"entity_category": "diagnostic", "device_class": "timestamp" if name == SNAPSHOT_TIME_NAME else None}
    else:
      extras = {}
    payload.update({k: v for k, v in extras.items() if v})
    out.append((f"{cfg.mqtt.discovery_prefix}/sensor/{cfg.mqtt.prefix}/{name}/config", payload))
  return out
