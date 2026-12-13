"""Fail-closed behavior at the transport boundary."""

from copy import deepcopy
import unittest

from revoctl.controller import Controller
from revoctl.demo import Demo
from revoctl.protocol import (
    ADAPTER, CHAR, DEVICE, SERVICE, Refused, fan_packet, firmware_version,
    flow_ok, light_packet,
)


class Packets(unittest.TestCase):
    def test_known_vectors(self):
        self.assertEqual(fan_packet(60).hex(), "fe1b013c000000ef")
        self.assertEqual(fan_packet(80).hex(), "fe1b0150000000ef")
        self.assertEqual(fan_packet(100).hex(), "fe1b0164000000ef")
        self.assertEqual(light_packet("static", "#A1b2C3").hex(), "fe1e01a1b2c300ef")
        self.assertEqual(light_packet("breathe", "#12ABFE").hex(), "fe1e0112abfe01ef")
        self.assertEqual(light_packet("off").hex(), "fe1e0000000000ef")

    def test_refuse_unbounded_fan(self):
        for level in (None, -1, 0, 59, 90, 101, 80.0, "100", True):
            with self.subTest(level=level), self.assertRaises(Refused):
                fan_packet(level)

    def test_refuse_bad_light(self):
        for mode, color in [("static", None), ("off", "#111111"), ("rgb", "#FFFFFF"),
                            ("breathe", "123456"), ("static", "#111111\n"), ("static", "#GGGGGG")]:
            with self.subTest(mode=mode, color=color), self.assertRaises(Refused):
                light_packet(mode, color)

    def test_exact_model_firmware_pair(self):
        self.assertEqual(firmware_version("CoolingSystem LCT21001", b"CoolingSystem FW V1.0.1.7"), "1.0.1.7")
        for value in (b"", b"x" * 19, b"CoolingSystem FW V2.0.0.4",
                      b"CoolingSystem FW V1.0.1.7 ", b"CoolingSystem FW V1.0.1.70"):
            with self.subTest(value=value), self.assertRaises(Refused):
                firmware_version("CoolingSystem LCT21001", value)

    def test_meter_frames(self):
        self.assertTrue(flow_ok(bytes.fromhex("fe310002000000ef")))
        self.assertFalse(flow_ok(bytes.fromhex("fe320001000000ef")))
        for frame in ("", "fe320002", "fe000002000000ef", "fe320002000001ef",
                      "fe32000200000000", "fe320002000000ef00"):
            with self.subTest(frame=frame), self.assertRaises(Refused):
                flow_ok(bytes.fromhex(frame))


class Session(unittest.TestCase):
    def setUp(self):
        self.io = Demo()
        self.c = Controller(self.io, scan_seconds=0, reply_seconds=0)
        self.items = self.c.scan()
        self.item = self.items[0]
        self.dev = self.item.path
        self.svc = self.dev + "/service01"
        self.tx, self.rx = self.svc + "/char02", self.svc + "/char03"
        self.queries = [b"sw", bytes.fromhex("fe320000000000ef")]

    def connect(self):
        self.c.connect(self.item.key, ack_idle_disconnect=True)

    def test_link_acknowledgement_is_per_attempt_and_strict(self):
        for value in (None, False, 1, "yes"):
            with self.subTest(value=value), self.assertRaisesRegex(Refused, "水冷循环"):
                self.c.connect(self.item.key, ack_idle_disconnect=value)
        self.assertNotIn("Connect", self.io.actions)
        self.connect()
        self.c.disconnect()
        with self.assertRaises(Refused):
            self.c.connect(self.item.key)
        self.assertEqual(self.io.actions.count("Connect"), 1)
        self.assertEqual(self.io.writes, [])

    def test_no_connect_during_scan(self):
        self.assertEqual(len(self.items), 2)
        self.assertEqual(self.io.actions, ["StartDiscovery", "StopDiscovery"])
        self.assertEqual(self.io.writes, [])
        self.assertNotIn("dev_", self.item.label)

    def test_no_alias_or_substring_match(self):
        for name in ("Firmware", "LCT21001", "CoolingSystem LCT21001 ", "CoolingSystem LCT99999"):
            path = self.io.add("other", name, "1.0.1.7")
            self.io.tree[path][DEVICE]["Alias"] = self.item.name
            self.assertEqual(self.c.scan(), self.items)

    def test_no_cached_or_blocked_device(self):
        self.io.tree[self.dev][DEVICE].pop("RSSI")
        self.assertNotIn(self.item, self.c.scan())
        self.io.tree[self.dev][DEVICE].update(RSSI=-30, Blocked=True)
        self.assertNotIn(self.item, self.c.scan())

    def test_adapter_ambiguity(self):
        self.io.tree["/demo/hci1"] = {ADAPTER: {"Powered": True}}
        with self.assertRaises(Refused):
            self.c.scan()
        self.assertEqual(self.c.found, [])

    def test_release_scan_after_error(self):
        def broken(_):
            raise Refused("timeout")
        self.io.poll = broken
        with self.assertRaises(Refused):
            self.c.scan()
        self.assertEqual(self.io.actions[-1], "StopDiscovery")

    def test_only_scanned_selection(self):
        with self.assertRaises(Refused):
            self.c.connect("anything", ack_idle_disconnect=True)
        self.c.found.append(self.item)
        with self.assertRaises(Refused):
            self.connect()
        self.assertNotIn("Connect", self.io.actions)

    def test_no_takeover(self):
        self.io.tree[self.dev][DEVICE]["Connected"] = True
        with self.assertRaises(Refused):
            self.connect()
        self.c.close()
        self.assertNotIn("Disconnect", self.io.actions)
        self.assertNotIn("Connect", self.io.actions)

    def test_gatt_only_inspection(self):
        self.connect()
        self.c.monitor()
        self.c.close()
        self.assertEqual(self.io.writes, [])
        self.assertEqual(self.io.actions[-2:], ["Connect", "Disconnect"])

    def test_refuse_endpoint_mismatch(self):
        original = deepcopy(self.io.tree)
        for path, key, value in [
            (self.svc, "Device", self.items[1].path),
            (self.svc, "UUID", "bad"), (self.svc, "Primary", False),
            (self.tx, "Flags", ["write-without-response"]),
            (self.tx, "UUID", "bad"), (self.rx, "Flags", ["read"]),
            (self.rx, "Service", self.items[1].path + "/service01"),
            (self.rx, "Notifying", True),
        ]:
            self.io.tree = deepcopy(original)
            self.c = Controller(self.io, scan_seconds=0, reply_seconds=0)
            self.c.scan()
            self.io.tree[path][SERVICE if path == self.svc else CHAR][key] = value
            with self.subTest(path=path, key=key), self.assertRaises(Refused):
                self.connect()
            self.assertEqual(self.io.writes, [])
            self.assertIsNone(self.c.current)

    def test_refuse_duplicate_ports(self):
        self.io.tree[self.svc + "/char11"] = deepcopy(self.io.tree[self.tx])
        with self.assertRaises(Refused):
            self.connect()
        self.assertEqual(self.io.writes, [])

    def test_refuse_changed_identity(self):
        self.connect()
        self.io.tree[self.dev][DEVICE]["Name"] = self.items[1].name
        with self.assertRaises(Refused):
            self.c.fan(100, confirmed=True)
        self.assertEqual(self.io.writes, [])

    def test_require_confirmation_before_queries(self):
        self.connect()
        with self.assertRaises(Refused):
            self.c.light("off")
        with self.assertRaises(Refused):
            self.c.fan(80, confirmed=1)
        self.assertEqual(self.io.writes, [])

    def test_version_mismatch_or_timeout_never_reaches_fan(self):
        for response in (b"some other device", None):
            self.io.versions[self.tx] = response
            self.connect()
            with self.assertRaises(Refused):
                self.c.fan(80, confirmed=True)
            self.c.disconnect()
        self.assertEqual(self.io.writes, [b"sw", b"sw"])

    def test_meter_required_for_fan(self):
        self.io.meter = None
        self.connect()
        with self.assertRaises(Refused):
            self.c.fan(80, confirmed=True)
        self.assertEqual(self.io.writes, self.queries)
        with self.assertRaises(Refused):
            self.c.light("off", confirmed=True)
        self.assertIsNone(self.c.status.flow)
        self.assertEqual(self.io.writes, self.queries * 2)

    def test_meter_alarm_or_malformed_locks_controls(self):
        for frame in ("fe320003000000ef", "fe320002", "1234"):
            self.connect()
            self.io.meter = bytes.fromhex(frame)
            with self.assertRaises(Refused):
                self.c.light("off", confirmed=True)
            with self.assertRaises(Refused):
                self.c.fan(60, confirmed=True)
            self.c.disconnect()
        self.assertEqual(self.io.writes, self.queries * 3)

    def test_single_change_rechecks_and_disconnect_never_switches_off(self):
        self.connect()
        self.assertTrue(self.c.query().flow)
        self.c.fan(80, confirmed=True)
        self.c.light("breathe", "#AA66DD", confirmed=True)
        self.c.close()
        self.assertEqual(self.io.writes, self.queries * 2 + [bytes.fromhex("fe1b0150000000ef")]
                         + self.queries + [bytes.fromhex("fe1e01aa66dd01ef")])
        self.assertEqual(self.io.actions.count("StartNotify"), 1)
        self.assertEqual(self.io.actions[-2:], ["StopNotify", "Disconnect"])

    def test_disconnected_during_handshake(self):
        self.connect()
        self.io.write = lambda *args: self.io.lost()
        with self.assertRaises(Refused):
            self.c.fan(100, confirmed=True)
        self.c.disconnect()
        self.assertNotIn("Disconnect", self.io.actions)

    def test_queued_alarm_prevents_apply(self):
        self.connect()
        self.c.query()
        self.io.receive(bytes.fromhex("fe310001000000ef"))
        self.assertFalse(self.c.monitor().flow)
        self.assertEqual(self.io.writes, self.queries)

    def test_no_automatic_retries(self):
        self.connect()
        write = self.io.write

        def ambiguous(path, data):
            write(path, data)
            if data not in self.queries:
                raise Refused("timeout")

        self.io.write = ambiguous
        with self.assertRaisesRegex(Refused, "结果未知"):
            self.c.fan(60, confirmed=True)
        self.assertEqual(len(self.io.writes), 3)

    def test_unrequested_meter_notification_cannot_replace_query_response(self):
        self.connect()
        self.io.meter = bytes.fromhex("fe310002000000ef")
        with self.assertRaises(Refused):
            self.c.fan(80, confirmed=True)
        self.assertEqual(self.io.writes, self.queries)

    def test_queued_change_of_endpoints(self):
        self.connect()
        self.c.query()
        self.io.tree[self.tx][CHAR]["Flags"] = ["write-without-response"]
        with self.assertRaises(Refused):
            self.c.light("off", confirmed=True)
        self.assertEqual(self.io.writes, self.queries)
