"""Read-only UDS transmit guard, shared by did_sweep and telemetryd.

The panda ELM327 safety mode only checks address and length (opendbc/safety/modes/elm327.h), so it would pass
session changes, writes and routine control. Every frame this feature sends goes through check_tx() instead.
"""
from collections.abc import Callable

READ_DATA_BY_IDENTIFIER = 0x22
TESTER_PRESENT = 0x3E
READ_DTC_INFORMATION = 0x19
# 0x19 sub-functions allowed: 0x01 count by status mask, 0x02 DTCs by status mask (both + 1 mask byte), 0x0A supported DTCs
DTC_SUBFUNCTIONS = {0x01: 3, 0x02: 3, 0x0A: 2}


class TxBlocked(Exception):
  pass


def is_diag_addr(addr: int) -> bool:
  # 11-bit physical 0x700-0x7FF (minus the 0x7DF functional broadcast) and 29-bit physical 0x18DAxxF1
  return (0x700 <= addr <= 0x7FF and addr != 0x7DF) or (addr & 0x1FFF00FF) == 0x18DA00F1


def check_tx(addr: int, dat: bytes) -> None:
  """Raise TxBlocked unless the frame is a padded ISO-TP single frame carrying 0x22, 0x3E or a DTC-report 0x19,
  or a flow-control frame."""
  if not is_diag_addr(addr):
    raise TxBlocked(f"address {addr:#x} not allowed")
  if len(dat) != 8:
    raise TxBlocked(f"frame length {len(dat)} != 8")
  if dat[0] == 0x30:  # flow control, continue to send (only needed for multi-frame responses)
    return
  n = dat[0]
  if not 1 <= n <= 7:  # only single frames; a request we allow never needs first/consecutive frames
    raise TxBlocked(f"frame type {dat[0]:#04x} not allowed")
  sid = dat[1]
  if sid == READ_DATA_BY_IDENTIFIER and n >= 3 and (n - 1) % 2 == 0:
    return
  if sid == TESTER_PRESENT and n == 2 and dat[2] in (0x00, 0x80):
    return
  if sid == READ_DTC_INFORMATION and DTC_SUBFUNCTIONS.get(dat[2]) == n:
    return
  raise TxBlocked(f"service {sid:#04x} (len {n}) not allowed")


class ReadOnlyCan:
  """Panda-like object for opendbc UdsClient: can_send(addr, dat, bus, timeout=) / can_recv() -> [(addr, dat, bus)].

  tx_allowed is consulted before every frame (e.g. ignition check); it raises TxBlocked when it returns False.
  """
  def __init__(self, send: Callable[[int, bytes, int], None], recv: Callable[[], list],
               tx_allowed: Callable[[], bool] = lambda: True):
    self._send = send
    self._recv = recv
    self._tx_allowed = tx_allowed

  def can_send(self, addr: int, dat: bytes, bus: int, timeout: int = 0) -> None:
    check_tx(addr, bytes(dat))
    if not self._tx_allowed():
      raise TxBlocked("tx not allowed now")
    self._send(addr, bytes(dat), bus)

  def can_recv(self) -> list:
    return self._recv()


def response_sid(dat: bytes) -> tuple[int, int | None] | None:
  """Parse a CAN frame as the start of a UDS response.

  Returns (positive_sid, None) for a positive single/first frame or (request_sid, nrc) for a negative response,
  None if the frame doesn't look like a response.
  """
  if len(dat) < 3:
    return None
  pci = dat[0] >> 4
  if pci == 0 and 1 <= dat[0] <= 7:
    if dat[1] == 0x7F and dat[0] >= 3 and len(dat) >= 4:
      return dat[2], dat[3]
    if dat[1] >= 0x40 and dat[1] != 0x7F:
      return dat[1], None
  elif pci == 1 and dat[2] >= 0x40 and dat[2] != 0x7F:
    return dat[2], None
  return None


def is_response_to(dat: bytes, sid: int) -> bool:
  r = response_sid(dat)
  return r is not None and (r == (sid + 0x40, None) or (r[1] is not None and r[0] == sid))
