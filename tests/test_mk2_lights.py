"""In-memory Mk2: a GATT ack can update the base without changing visible RGB."""

import unittest
from unittest.mock import patch

from revoctl.controller import Controller
from revoctl.demo import Demo
from revoctl.protocol import CHAR, Refused

FW = b"MCU F/W Version: 2.0.0.4"
HEALTHY = bytes.fromhex("fe320502ef")
QUERIES = [b"sw", bytes.fromhex("fe320000000000ef")]
CLEAR = bytes.fromhex("fe330000000000ef")
SOLID = bytes.fromhex("fe1e0112ab3400ef")
DARK = bytes.fromhex("fe1e0000000000ef")
BASE_PULSE = bytes.fromhex("fe1e0112ab3401ef")
PULSE = bytes.fromhex("fe330112ab3401ef")


class Lamp(Demo):
    def __init__(self):
        super().__init__()
        self.base = None
        self.effect = "previous effect"
        self.after = lambda _: None
        self.attempts = []

    @property
    def visible(self):
        return self.effect or self.base

    def write(self, path, packet):
        super().write(path, packet)
        if packet in QUERIES:
            return
        self.attempts.append(packet)
        if packet[1] == 0x33:
            self.effect = packet if packet[2] else None
        elif packet[1] == 0x1E:
            self.base = packet if packet[2] else None
        else:
            raise AssertionError("Unexpected command in simulated lamp")
        self.after(len(self.attempts))


class Lighting(unittest.TestCase):
    def fixture(self, *, index=1, compact=True):
        io = Lamp()
        session = Controller(io, scan_seconds=0, reply_seconds=0)
        device = session.scan()[index]
        session.connect(device.key, ack_idle_disconnect=True)
        self.addCleanup(session.close)
        if compact:
            io.versions[session.ports.tx] = FW
            io.meter = HEALTHY
        return io, session

    def test_previous_single_frame_path_can_be_invisible(self):
        for packet in (SOLID, DARK, BASE_PULSE):
            io, session = self.fixture()
            io.write(session.ports.tx, packet)
            self.assertEqual(io.visible, "previous effect")

    def test_clear_base_and_optional_effect(self):
        io, session = self.fixture()
        for mode, color, expected, visible in [
            ("breathe", "#12ab34", [CLEAR, BASE_PULSE, PULSE], PULSE),
            ("static", "#12ab34", [CLEAR, SOLID], SOLID),
            ("breathe", "#12ab34", [CLEAR, BASE_PULSE, PULSE], PULSE),
            ("off", None, [CLEAR, DARK], None),
        ]:
            io.writes.clear()
            state = session.light(mode, color, confirmed=True)
            self.assertTrue(state.compact_mk2)
            self.assertEqual(io.writes, QUERIES + expected)
            self.assertEqual(io.visible, visible)

    def test_original_profiles_keep_one_base_packet(self):
        for index in (0, 1):
            io, session = self.fixture(index=index, compact=False)
            session.light("breathe", "#12ab34", confirmed=True)
            self.assertEqual(io.writes, QUERIES + [BASE_PULSE])

    def test_invalid_or_unconfirmed_never_clears_effect(self):
        io, session = self.fixture()
        with self.assertRaises(Refused):
            session.light("off")
        with self.assertRaises(Refused):
            session.light("breathe", "#??", confirmed=True)
        self.assertEqual(io.writes, [])
        io.meter = None
        with self.assertRaises(Refused):
            session.light("off", confirmed=True)
        self.assertEqual(io.writes, QUERIES)

    def test_missing_ack_never_retries_and_locks_until_reconnect(self):
        for position in (1, 2, 3):
            io, session = self.fixture()
            key = session.current.key

            def lost_ack(count):
                if count == position:
                    raise Refused("模拟超时。")

            io.after = lost_ack
            with self.assertRaisesRegex(Refused, f"{position-1}/3.*结果未知"):
                session.light("breathe", "#12ab34", confirmed=True)
            self.assertFalse(session.status.controls_ready)
            with self.assertRaisesRegex(Refused, "锁定"):
                session.light("off", confirmed=True)
            self.assertEqual(io.writes, QUERIES + [CLEAR, BASE_PULSE, PULSE][:position])
            session.disconnect()
            session.connect(key, ack_idle_disconnect=True)
            io.after = lambda _: None
            io.writes.clear()
            session.light("off", confirmed=True)
            self.assertEqual(io.writes, QUERIES + [CLEAR, DARK])

    def test_static_second_write_failure_is_not_success(self):
        io, session = self.fixture()

        def timeout(count):
            if count == 2:
                raise Refused("模拟超时。")

        io.after = timeout
        with self.assertRaisesRegex(Refused, "1/2.*核对实物"):
            session.light("static", "#12ab34", confirmed=True)
        self.assertEqual(io.writes, QUERIES + [CLEAR, SOLID])

    def test_veto_or_link_change_stops_before_next_step(self):
        for condition in ("flow", "lost", "port"):
            io, session = self.fixture()

            def interrupt(count):
                if condition == "flow":
                    io.receive(bytes.fromhex("fe310501ef"))
                elif condition == "lost":
                    io.lost()
                else:
                    io.tree[session.ports.tx][CHAR]["Flags"] = []

            io.after = interrupt
            with self.assertRaisesRegex(Refused, "1/3.*结果未知"):
                session.light("breathe", "#12ab34", confirmed=True)
            self.assertEqual(io.writes, QUERIES + [CLEAR])

    def test_no_stale_sequence_after_long_delay(self):
        io, session = self.fixture()
        clock = [100.0]
        io.after = lambda count: clock.__setitem__(0, clock[0] + 4.0)
        with patch("revoctl.controller.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(Refused, "过期"):
                session.light("off", confirmed=True)
        self.assertEqual(io.writes, QUERIES + [CLEAR])
