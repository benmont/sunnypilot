from openpilot.sunnypilot.telemetry.arrive import active_dtcs, decode
from openpilot.sunnypilot.telemetry.did_sweep import PandaLink

# BPCM reads captured 2026-12-10 23:50 with the dash at 55%, charging
CELLS_55 = ["0efe0efe0efe0efe0f010efb0eff0efe0eff0efb0efb0ef9", "0f000f000efa0ef70f030f010eff0f010f000f010f000eff",
            "0f000f000f000eff0f010f000f000f000efb0efc0eff0efb", "0efc0efa0efb0efa0efa0efa0ef90ef70ef90ef60efa0ef7",
            "0f020f020f000f010f000f010f000f000f000f000f000f00", "0f000f010f000f010f010f000f030f010f000f010f010f02",
            "0f010f020f010f020f010f000eff0efd0f060f050f060f05", "0f030f020f050f050f030f020f030f040f050f040f040f03"]
BPCM_55 = {0x010C: "188e7b", 0xA009: "522f0f050ef4040c4c4b", 0xA010: "3b3b9fa19f9d",
           0xA200: "424242424242424242424241282828282828282828282828",
           **{0xA100 + i: c for i, c in enumerate(CELLS_55)}}


def b(d: dict) -> dict:
  return {k: bytes.fromhex(v) for k, v in d.items()}


def test_decode_matches_dash():
  v = decode(b(BPCM_55), b({0x030A: "0702ed0975b3019040ffffff"}))
  assert v == {"odometer_mi": 99999.7, "soc_raw": 159.0, "soc_pct": 55, "cell_max_v": 3.845, "cell_min_v": 3.828,
               "pack_v": 368.6, "batt_temp_min_c": 25, "batt_temp_max_c": 26, "ac_v": 242.1}
  assert decode(b({0xA010: "3b3baaacaaa8"}), {})["soc_pct"] == 62  # dash showed 63-65% a few minutes apart


def test_decode_partial_and_short_payloads():
  assert decode(b({0xA010: "3b3b", 0xA100: "0efe"}), {}) == {}
  assert decode({}, b({0x030A: "0601fa001100019000ffffff"})) == {"ac_v": 1.7}  # unplugged


def test_active_dtcs_only_failing():
  dtcs = [{"tx": "0x7ab", "dtcs": [{"code": "B1561-11", "status": 0x09}, {"code": "U0184-00", "status": 0x20}]},
          {"tx": "0x7e7", "timeout": True}]
  assert active_dtcs(dtcs) == {"active_dtc_count": 1, "active_dtcs": "TBM B1561-11"}
  assert active_dtcs([]) == {"active_dtc_count": 0, "active_dtcs": "none"}


class FakePanda:
  def __init__(self, batches):
    self.batches = batches

  def can_recv(self):
    return self.batches.pop(0) if self.batches else []


def test_listen_before_talk():
  link = PandaLink.__new__(PandaLink)
  link.panda = FakePanda([[(0x100, b"", 0)], [], [(0x7ef, b"", 1)]])  # first batch is stale: dropped
  assert not link.bus0_active(0.3)  # only bus 1 traffic after the drop
  link.panda = FakePanda([[], [(0x305, b"", 0)]])
  assert link.bus0_active(0.3)
