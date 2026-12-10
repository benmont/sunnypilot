"""Minimal MQTT 3.1.1 publisher (stdlib only): CONNECT with last-will and credentials, QoS 0 PUBLISH, PINGREQ, DISCONNECT.

ponytail: QoS 0 only and no inbound message handling; switch to a vendored paho-mqtt if QoS 1 or subscriptions are needed.
"""
import socket
import ssl
import struct


class MqttError(Exception):
  pass


def _varint(n: int) -> bytes:
  out = bytearray()
  while True:
    b, n = n % 128, n // 128
    out.append(b | (0x80 if n else 0))
    if not n:
      return bytes(out)


def _str(s: str | bytes) -> bytes:
  b = s.encode() if isinstance(s, str) else s
  return struct.pack("!H", len(b)) + b


def _packet(header: int, body: bytes) -> bytes:
  return bytes([header]) + _varint(len(body)) + body


def connect_packet(client_id: str, keepalive: int, username: str | None = None, password: str | None = None,
                   will_topic: str | None = None, will_payload: bytes = b"", will_retain: bool = True) -> bytes:
  flags = 0x02  # clean session
  payload = _str(client_id)
  if will_topic:
    flags |= 0x04 | (0x20 if will_retain else 0)
    payload += _str(will_topic) + _str(will_payload)
  if username:
    flags |= 0x80
    payload += _str(username)
    if password:
      flags |= 0x40
      payload += _str(password)
  return _packet(0x10, _str("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive) + payload)


def publish_packet(topic: str, payload: bytes, retain: bool = False) -> bytes:
  return _packet(0x30 | (0x01 if retain else 0), _str(topic) + payload)


class MqttClient:
  def __init__(self, host: str, port: int, client_id: str, username: str | None = None, password: str | None = None,
               tls: bool = False, keepalive: int = 120, timeout: float = 5.0,
               will_topic: str | None = None, will_payload: bytes = b"offline"):
    self.host, self.port, self.client_id = host, port, client_id
    self.username, self.password, self.tls = username, password, tls
    self.keepalive, self.timeout = keepalive, timeout
    self.will_topic, self.will_payload = will_topic, will_payload
    self.sock: socket.socket | None = None

  def _open(self) -> socket.socket:
    sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
    if self.tls:
      sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
    return sock

  def _read(self, n: int) -> bytes:
    assert self.sock is not None
    buf = b""
    while len(buf) < n:
      chunk = self.sock.recv(n - len(buf))
      if not chunk:
        raise MqttError("connection closed")
      buf += chunk
    return buf

  def connect(self) -> None:
    self.close()
    self.sock = self._open()
    self.sock.settimeout(self.timeout)
    self.sock.sendall(connect_packet(self.client_id, self.keepalive, self.username, self.password,
                                     self.will_topic, self.will_payload))
    ack = self._read(4)
    if ack[0] != 0x20 or ack[1] != 0x02:
      raise MqttError(f"unexpected CONNACK {ack.hex()}")
    if ack[3] != 0:
      raise MqttError(f"connection refused, return code {ack[3]}")  # 4 = bad credentials, 5 = not authorized

  @property
  def connected(self) -> bool:
    return self.sock is not None

  def publish(self, topic: str, payload: str | bytes, retain: bool = False) -> None:
    if self.sock is None:
      raise MqttError("not connected")
    data = payload.encode() if isinstance(payload, str) else payload
    try:
      self.sock.sendall(publish_packet(topic, data, retain))
    except OSError as e:
      self.close()
      raise MqttError(str(e)) from e

  def ping(self) -> None:
    if self.sock is None:
      raise MqttError("not connected")
    try:
      self.sock.sendall(b"\xc0\x00")
      if self._read(2) != b"\xd0\x00":
        raise MqttError("bad PINGRESP")
    except OSError as e:
      self.close()
      raise MqttError(str(e)) from e

  def disconnect(self) -> None:
    """Clean disconnect. Note the broker does NOT publish the will on a clean disconnect; publish 'offline' first."""
    if self.sock is not None:
      try:
        self.sock.sendall(b"\xe0\x00")
      except OSError:
        pass
    self.close()

  def close(self) -> None:
    if self.sock is not None:
      try:
        self.sock.close()
      except OSError:
        pass
      self.sock = None
