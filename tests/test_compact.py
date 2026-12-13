"""Mk2 interleaving exercises. The fixture accepts queries, never output writes."""

import unittest

from revoctl.controller import Controller
from revoctl.demo import Demo
from revoctl.protocol import METER_QUERY, VERSION_QUERY, Refused, firmware_version, flow_ok

MK2 = "CoolingSystem LCT22002"
MK1 = "CoolingSystem LCT21001"
VERSION = b"MCU F/W Version: 2.0.0.4"
VETO = bytes.fromhex("fe310501ef")
GOOD = bytes.fromhex("fe310502ef")
METER = bytes.fromhex("fe320502ef")


class QueryFixture(Demo):
    def __init__(self):
        super().__init__()
        self.responses = {VERSION_QUERY: [VETO, VERSION], METER_QUERY: [METER]}

    def write(self, path, data):
        if data not in self.responses:
            raise AssertionError("No control packet is permitted in this fixture")
        self.writes.append(data)
        for frame in self.responses[data]:
            self.receive(frame)


class Compact(unittest.TestCase):
    def setUp(self):
        self.io = QueryFixture()
        self.session = Controller(self.io, scan_seconds=0, reply_seconds=0)
        self.item = next(item for item in self.session.scan() if item.name == MK2)
        self.session.connect(self.item.key, ack_idle_disconnect=True)
        self.addCleanup(self.session.close)

    def test_name_bound_and_exact(self):
        self.assertEqual(firmware_version(MK2, VERSION), "2.0.0.4")
        for model, payload in [(MK1, VERSION), (MK2, VERSION + b"\x00"),
                               (MK2, VERSION[:-1] + b"5"), (MK2, b"2.0.0.4")]:
            with self.subTest(model=model, payload=payload), self.assertRaises(Refused):
                firmware_version(model, payload)
        for data in (VETO, GOOD, METER, bytes.fromhex("fe320501ef")):
            with self.assertRaises(Refused):
                flow_ok(data, model=MK1)
            self.assertEqual(flow_ok(data, model=MK2), data[3] == 2)
        for packet in ("fe310402ef", "fe310503ef", "fe31050200", "fe3105ef",
                       "fe31050200ef", "fe330502ef", "ff320501ef"):
            with self.subTest(packet=packet), self.assertRaises(Refused):
                flow_ok(bytes.fromhex(packet), model=MK2)

    def assert_locked(self):
        self.assertFalse(self.session.status.controls_ready)
        with self.assertRaises(Refused):
            self.session.fan(80, confirmed=True)
        with self.assertRaises(Refused):
            self.session.light("off", confirmed=True)

    def test_early_veto_only_completes_pending_identity(self):
        state = self.session.query()
        self.assertEqual(state.version, "2.0.0.4")
        self.assertFalse(state.flow)
        self.assertIn("泵状态未知", state.flow_text)
        self.io.receive(GOOD)
        self.assertFalse(self.session.monitor().flow)
        self.assert_locked()
        self.assertEqual(self.io.writes, [VERSION_QUERY])

    def test_veto_without_version_never_claims_identity(self):
        self.io.responses[VERSION_QUERY] = [VETO]
        state = self.session.query()
        self.assertIsNone(state.version)
        self.assertIs(state.flow, False)
        self.assert_locked()
        self.assertEqual(self.io.writes, [VERSION_QUERY])

    def test_alarm_after_version_in_same_batch_blocks_meter(self):
        self.io.responses[VERSION_QUERY] = [VERSION, VETO, GOOD]
        self.assertIs(self.session.query().flow, False)
        self.assert_locked()
        self.assertEqual(self.io.writes, [VERSION_QUERY])

    def test_veto_beats_normal_meter_and_good_push_in_both_orders(self):
        self.io.responses[VERSION_QUERY] = [VERSION]
        for frames in ([VETO, GOOD, METER], [METER, VETO, GOOD], [bytes.fromhex("fe320501ef")]):
            self.io.responses[METER_QUERY] = frames
            state = self.session.query()
            self.assertIs(state.flow, False)
            self.assert_locked()
            self.session.disconnect()
            self.session.connect(self.item.key, ack_idle_disconnect=True)
        self.assertEqual(self.io.writes, [VERSION_QUERY, METER_QUERY] * 3)

    def test_positive_push_cannot_authorize_either_control(self):
        self.io.responses[VERSION_QUERY] = [GOOD, VERSION]
        self.io.responses[METER_QUERY] = [GOOD]
        state = self.session.query()
        self.assertIs(state.flow, True)
        self.assertFalse(state.meter_confirmed)
        self.assert_locked()

    def test_fresh_query_needed_even_after_success(self):
        self.io.responses[VERSION_QUERY] = [GOOD, VERSION]
        self.assertTrue(self.session.query().controls_ready)
        self.io.responses[METER_QUERY] = []
        with self.assertRaises(Refused):
            self.session.fan(80, confirmed=True)
        self.assertFalse(self.session.status.controls_ready)
        self.assertEqual(self.io.writes, [VERSION_QUERY, METER_QUERY] * 2)

    def test_malformed_push_blocks_session(self):
        self.io.responses[VERSION_QUERY] = [bytes.fromhex("fe31050200"), VERSION]
        with self.assertRaises(Refused):
            self.session.query()
        self.io.responses[VERSION_QUERY] = [VERSION]
        self.assert_locked()
        self.assertEqual(self.io.writes, [VERSION_QUERY])

    def test_no_mixed_firmware_and_meter_dialects(self):
        legacy = b"CoolingSystem FW V2.0.0.4"
        padded = bytes.fromhex("fe320002000000ef")
        padded_push = bytes.fromhex("fe310002000000ef")
        for before, meter in (
            ([legacy], METER), ([VERSION], padded),
            ([GOOD, legacy], padded), ([padded_push, VERSION], METER),
        ):
            with self.subTest(before=before, meter=meter):
                self.io.responses[VERSION_QUERY] = before
                self.io.responses[METER_QUERY] = [meter]
                with self.assertRaisesRegex(Refused, "格式不匹配"):
                    self.session.query()
                self.assert_locked()
                self.session.disconnect()
                self.session.connect(self.item.key, ack_idle_disconnect=True)

    def test_original_padded_pair_unchanged_but_compact_veto_still_stops_it(self):
        self.io.responses[VERSION_QUERY] = [b"CoolingSystem FW V2.0.0.4"]
        self.io.responses[METER_QUERY] = [bytes.fromhex("fe320002000000ef")]
        self.assertTrue(self.session.query().controls_ready)
        self.io.receive(VETO)
        self.assertIs(self.session.monitor().flow, False)
        self.assert_locked()
        self.assertEqual(self.io.writes, [VERSION_QUERY, METER_QUERY])
