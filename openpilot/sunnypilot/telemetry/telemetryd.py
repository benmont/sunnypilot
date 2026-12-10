#!/usr/bin/env python3
"""Offroad telemetry: one UDS DID snapshot (service 0x22, default session) per arrival at home, published to MQTT.

Started by the manager only offroad and with OffroadTelemetryEnabled set. Ignition is checked from raw pandaStates
before every CAN frame; pandad independently drops back to NO_OUTPUT on raw ignition (pandad.cc send_panda_states).
On ignition the daemon releases TX, marks itself offline and idles until ignition is off again or it is stopped.
It doesn't exit: the manager never restarts an exited process (process.py start()) until `started` toggles, which
never happens when driving with OffroadMode, so telemetry would stay dead until the next onroad cycle.
"""
import json
import logging
import signal
import time
from datetime import UTC, datetime

from opendbc.car.uds import MessageTimeoutError, NegativeResponseError, UdsClient
from openpilot.sunnypilot.telemetry.diag import ReadOnlyCan, TxBlocked
from openpilot.sunnypilot.telemetry.didmap import (SNAPSHOT_TIME_NAME, STATUS_NAME, Config, availability_topic, decode,
                                                  discovery, parse_config, state_topic)
from openpilot.sunnypilot.telemetry.mqtt import MqttClient, MqttError

DIAG_REQUEST_PARAM = "OffroadDiagRequest"
CONFIG_PARAM = "OffroadTelemetryConfig"
DIAG_READY_TIMEOUT_S = 2.0
MQTT_RETRY_MAX_S = 30.0  # arrival: Wi-Fi comes up within the snapshot window


class PandadIO:
  """Talks to pandad over msgq. Every method that could lead to TX checks unsafe() first."""
  def __init__(self, params):
    import openpilot.cereal.messaging as messaging
    from openpilot.cereal import log
    from openpilot.selfdrive.pandad import can_list_to_can_capnp
    self.messaging, self.to_capnp = messaging, can_list_to_can_capnp
    self.unknown = log.PandaState.PandaType.unknown
    self.params = params
    self.sm = messaging.SubMaster(['pandaStates', 'deviceState'])
    self.can_sock = messaging.sub_sock('can', timeout=100)
    self.sendcan = None

  def _pandas(self):
    return [ps for ps in self.sm['pandaStates'] if ps.pandaType != self.unknown]

  def unsafe(self) -> bool:
    """True if we must not transmit: raw ignition, onroad, or no fresh pandaStates (fail closed)."""
    self.sm.update(0)
    if not self.sm.seen['pandaStates'] or time.monotonic() - self.sm.recv_time['pandaStates'] > 1.0:
      return True
    if self.sm.seen['deviceState'] and self.sm['deviceState'].started:
      return True
    return any(ps.ignitionLine or ps.ignitionCan for ps in self._pandas())

  def diag_ready(self) -> bool:
    self.sm.update(0)
    p = self._pandas()
    return bool(p) and p[0].safetyModel == 'elm327' and p[0].safetyParam == 0 and not p[0].powerSaveEnabled

  def request_diag(self, on: bool) -> None:
    if on:
      if self.sendcan is None:
        # only ever created offroad with ignition off (caller checked unsafe()); card's publisher replaces it onroad
        self.sendcan = self.messaging.pub_sock('sendcan')
      self.params.put_bool(DIAG_REQUEST_PARAM, True)
    else:
      self.params.remove(DIAG_REQUEST_PARAM)

  def bus_active(self, bus: int, seconds: float) -> bool:
    """Listen-before-talk: True if any frame arrives on `bus` within `seconds`. Never transmits."""
    self.messaging.drain_sock_raw(self.can_sock)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
      if self.unsafe():
        return False
      for can in self.messaging.drain_sock(self.can_sock, wait_for_one=True):
        if any(m.src == bus for m in can.can):
          return True
    return False

  def can_send(self, addr: int, dat: bytes, bus: int) -> None:
    assert self.sendcan is not None
    self.sendcan.send(self.to_capnp([(addr, dat, bus)], msgtype='sendcan'))

  def can_recv(self) -> list:
    return [(m.address, bytes(m.dat), m.src) for can in self.messaging.drain_sock(self.can_sock) for m in can.can]


class Telemetryd:
  def __init__(self, cfg: Config, io, mqtt: MqttClient, log=None, clock=time.monotonic, sleep=time.sleep):
    self.cfg, self.io, self.mqtt = cfg, io, mqtt
    self.log = log or logging.getLogger("telemetryd")
    self.clock, self.sleep = clock, sleep
    self.next_poll = 0.0
    self.window_start: float | None = None  # set when the car is seen off; one snapshot per off period
    self.done = False
    self.mqtt_retry_s = 10.0
    self.next_mqtt = 0.0
    self.last_ping = 0.0
    self.state = ""

  def set_state(self, state: str, **kw) -> None:
    if state != self.state:
      self.log.warning(f"telemetryd state: {self.state or 'start'} -> {state} {kw if kw else ''}")
      self.state = state

  def tx_allowed(self) -> bool:
    return not self.io.unsafe()

  def poll(self) -> tuple[str, dict]:
    """One burst. Returns (status, {name: value}); status in ok / no_response / bus_asleep / error."""
    if not self.io.bus_active(0, self.cfg.listen_s):
      return "bus_asleep", {}
    if self.io.unsafe():
      return "error", {}

    self.io.request_diag(True)
    try:
      deadline = self.clock() + DIAG_READY_TIMEOUT_S
      while not self.io.diag_ready():
        if self.io.unsafe() or self.clock() > deadline:
          self.log.warning("telemetryd: pandad did not enter diag mode")
          return "error", {}
        self.sleep(0.05)

      can = ReadOnlyCan(self.io.can_send, self.io.can_recv, self.tx_allowed)
      values: dict = {}
      responded = False
      silent: set[tuple[int, int]] = set()  # ECUs that timed out this burst: don't keep knocking
      for e in self.cfg.dids:
        if (e.bus, e.tx) in silent:
          continue
        try:
          uds = UdsClient(can, e.tx, e.rx, e.bus, timeout=self.cfg.request_timeout_s, response_pending_timeout=2)
          values[e.name] = decode(e, uds.read_data_by_identifier(e.did))
          responded = True
        except NegativeResponseError as ex:
          responded = True
          self.log.warning(f"telemetryd: {e.name} {e.tx:#x}/{e.did:#06x} NRC {ex.error_code:#04x}")
        except MessageTimeoutError:
          silent.add((e.bus, e.tx))
        except TxBlocked:
          raise
        except Exception as ex:  # bad DID echo, short payload, wrong SID, ISO-TP framing from a stray frame, ...
          responded = True
          self.log.warning(f"telemetryd: {e.name}: {type(ex).__name__}: {ex}")
      status = "ok" if values else ("error" if responded else "no_response")
      return status, values
    finally:
      self.io.request_diag(False)

  def ensure_mqtt(self) -> None:
    if self.mqtt.connected or self.clock() < self.next_mqtt:
      return
    try:
      self.mqtt.connect()
      for topic, payload in discovery(self.cfg):
        self.mqtt.publish(topic, json.dumps(payload), retain=True)
      self.mqtt.publish(availability_topic(self.cfg), "online", retain=True)
      self.mqtt_retry_s = 10.0
      self.last_ping = self.clock()
      self.log.warning("telemetryd: mqtt connected")
    except (OSError, MqttError) as ex:
      self.mqtt.close()
      self.next_mqtt = self.clock() + self.mqtt_retry_s
      self.log.warning(f"telemetryd: mqtt connect failed ({ex}), retry in {self.mqtt_retry_s:.0f}s")
      self.mqtt_retry_s = min(self.mqtt_retry_s * 2, MQTT_RETRY_MAX_S)

  def publish(self, status: str, values: dict) -> None:
    if not self.mqtt.connected:
      return
    try:
      for name, value in values.items():
        self.mqtt.publish(state_topic(self.cfg, name), str(value), retain=True)
      self.mqtt.publish(state_topic(self.cfg, STATUS_NAME), status, retain=True)
    except MqttError as ex:
      self.log.warning(f"telemetryd: mqtt publish failed: {ex}")

  def go_idle(self) -> None:
    self.io.request_diag(False)
    if self.mqtt.connected:
      try:
        self.mqtt.publish(availability_topic(self.cfg), "offline", retain=True)
      except MqttError:
        pass
      self.mqtt.disconnect()

  def step(self) -> None:
    """One 10 Hz iteration of the main loop: take one snapshot per car-off period, then just stay connected."""
    if self.io.unsafe():
      if self.state != "idle_ignition":
        self.go_idle()
        self.set_state("idle_ignition")
      self.next_poll, self.window_start, self.done = 0.0, None, False
      return

    now = self.clock()
    if self.window_start is None:
      self.window_start = now
    in_window = now - self.window_start <= self.cfg.window_s
    if in_window or self.done:
      self.ensure_mqtt()

    if not self.done and in_window and now >= self.next_poll and self.mqtt.connected:  # broker = at home
      try:
        status, values = self.poll()
      except TxBlocked as ex:  # ignition came on mid-burst
        self.log.warning(f"telemetryd: burst aborted: {ex}")
        return
      self.publish(status, values)
      self.next_poll = self.clock() + self.cfg.poll_interval_s
      self.done = status == "ok"
      if self.done:
        self.publish_snapshot_time()
      self.set_state("snapshot_done" if self.done else status, values=len(values))
    elif not self.done and not in_window:
      if self.state != "window_expired":
        self.publish("window_expired", {})
        self.set_state("window_expired")
    elif self.mqtt.connected and now - self.last_ping > self.mqtt.keepalive / 2:
      try:
        self.mqtt.ping()
        self.last_ping = now
      except MqttError as ex:
        self.log.warning(f"telemetryd: mqtt ping failed: {ex}")

  def publish_snapshot_time(self) -> None:
    try:
      self.mqtt.publish(state_topic(self.cfg, SNAPSHOT_TIME_NAME), datetime.now(UTC).isoformat(timespec="seconds"),
                        retain=True)
    except MqttError as ex:
      self.log.warning(f"telemetryd: mqtt publish failed: {ex}")


def _raise_interrupt(*_):
  raise KeyboardInterrupt


def main() -> None:
  from msgq import MultiplePublishersError
  from openpilot.common.params import Params
  from openpilot.common.swaglog import cloudlog

  signal.signal(signal.SIGTERM, _raise_interrupt)  # manager sends SIGINT -> KeyboardInterrupt
  params = Params()
  params.remove(DIAG_REQUEST_PARAM)
  try:
    cfg = parse_config(params.get(CONFIG_PARAM))
  except ValueError as ex:
    cloudlog.error(f"telemetryd: invalid {CONFIG_PARAM}: {ex}")  # not restarted until the enable param or offroad state toggles
    return

  io = PandadIO(params)
  m = cfg.mqtt
  mqtt = MqttClient(m.host, m.port, client_id=f"{m.prefix}-telemetryd", username=m.username, password=m.password,
                    tls=m.tls, keepalive=120, timeout=3.0, will_topic=availability_topic(cfg), will_payload=b"offline")
  d = Telemetryd(cfg, io, mqtt, log=cloudlog)
  try:
    while True:
      d.step()
      time.sleep(0.1)
  except MultiplePublishersError:
    cloudlog.warning("telemetryd: sendcan taken over (card started), exiting")
  except KeyboardInterrupt:
    cloudlog.warning("telemetryd: stopping")
  finally:
    d.go_idle()


if __name__ == "__main__":
  main()
