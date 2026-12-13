"""Only the session's own notifications may be released on ambiguous links."""

import unittest

from revoctl.controller import Controller, UNCERTAIN
from revoctl.demo import Demo
from revoctl.protocol import CHAR, DEVICE, Refused


class RacyAdapter(Demo):
    def __init__(self):
        super().__init__()
        self.closed = False
        self.after = lambda _: None
        self.pending = None

    def action(self, path, iface, method):
        super().action(path, iface, method)
        self.after(method)

    def close(self):
        self.closed = True

    def poll(self, seconds):
        if self.pending:
            callback, self.pending = self.pending, None
            callback()


class Cleanup(unittest.TestCase):
    def fixture(self):
        io = RacyAdapter()
        c = Controller(io, scan_seconds=0, reply_seconds=0)
        item = c.scan()[1]
        self.addCleanup(c.close)
        return io, c, item, io.tree[item.path + "/service01/char03"][CHAR]

    def released_locally(self, io, session):
        self.assertTrue(io.closed)
        self.assertTrue(session.retired)
        self.assertIsNone(session.current)
        self.assertIsNone(io.lost)
        self.assertIsNone(io.receive)
        self.assertNotIn("Disconnect", io.actions)

    def test_missing_connected_is_not_evidence_of_disconnection(self):
        for value in (None, 0, True):
            io, session, item, _ = self.fixture()
            row = io.tree[item.path][DEVICE]
            if value is None:
                del row["Connected"]
            else:
                row["Connected"] = value
            with self.assertRaises(Refused):
                session.connect(item.key, ack_idle_disconnect=True)
            session.close()
            self.assertNotIn("Connect", io.actions)
            self.released_locally(io, session)

    def test_another_client_connects_while_observer_is_registered(self):
        io, session, item, _ = self.fixture()
        watch = io.watch_link

        def external_connection(path, lost):
            watch(path, lost)
            io.tree[path][DEVICE]["Connected"] = True

        io.watch_link = external_connection
        with self.assertRaisesRegex(Refused, "连接前设备状态已变化"):
            session.connect(item.key, ack_idle_disconnect=True)
        self.assertNotIn("Connect", io.actions)
        self.released_locally(io, session)

    def test_connect_timeout_or_busy_never_tears_down_possible_link(self):
        for error in (Refused("AlreadyConnected"), Refused("InProgress"), TimeoutError()):
            io, session, item, _ = self.fixture()

            def fail(method):
                if method == "Connect":
                    raise error

            io.after = fail
            with self.assertRaisesRegex(Refused, "实际连接状态未知"):
                session.connect(item.key, ack_idle_disconnect=True)
            self.assertEqual(io.actions.count("Connect"), 1)
            self.released_locally(io, session)

    def test_foreign_notification_after_connect_is_not_ours(self):
        for flag in ("Notifying", "NotifyAcquired", "WriteAcquired", "missing"):
            io, session, item, rx = self.fixture()

            def take_over(method):
                if method == "Connect":
                    if flag == "missing":
                        del rx["Notifying"]
                    else:
                        rx[flag] = True

            io.after = take_over
            with self.assertRaisesRegex(Refused, "实际连接状态未知"):
                session.connect(item.key, ack_idle_disconnect=True)
            self.assertEqual(io.actions[-1], "Connect")
            self.assertEqual(io.writes, [])
            self.released_locally(io, session)

    def test_inspection_notifies_or_late_link_loss(self):
        for kind in ("lost", "listener", "unknown", "queued_change"):
            io, session, item, rx = self.fixture()
            session.connect(item.key, ack_idle_disconnect=True)
            if kind == "lost":
                io.pending = io.lost
            elif kind == "listener":
                rx["Notifying"] = True
            elif kind == "queued_change":
                io.pending = lambda: io.notifying(True)
            else:
                del io.tree[item.path][DEVICE]["Connected"]
            self.assertEqual(session.disconnect(), UNCERTAIN)
            self.assertNotIn("StopNotify", io.actions)
            self.released_locally(io, session)

    def test_foreign_listener_remains_after_own_stop(self):
        io, session, item, rx = self.fixture()
        session.connect(item.key, ack_idle_disconnect=True)
        session.query()

        def shared(method):
            if method == "StopNotify":
                rx["Notifying"] = True

        io.after = shared
        self.assertEqual(session.close(), UNCERTAIN)
        self.assertEqual(io.actions.count("StopNotify"), 1)
        self.assertTrue(rx["Notifying"])
        self.released_locally(io, session)

    def test_failed_start_or_stop_and_queued_disconnect(self):
        for phase in ("StartNotify", "StopNotify", "queued"):
            io, session, item, _ = self.fixture()
            session.connect(item.key, ack_idle_disconnect=True)

            def fail(method):
                if phase == method:
                    raise Refused("timeout")
                if phase == "queued" and method == "StopNotify":
                    io.pending = io.lost

            io.after = fail
            if phase == "StartNotify":
                with self.assertRaises(Refused):
                    session.query()
            else:
                session.query()
            self.assertEqual(session.close(), UNCERTAIN)
            self.released_locally(io, session)

    def test_stale_snapshot_fails_closed(self):
        io, session, item, _ = self.fixture()
        session.connect(item.key, ack_idle_disconnect=True)

        def timeout():
            raise TimeoutError()

        io.objects = timeout
        self.assertEqual(session.close(), UNCERTAIN)
        self.released_locally(io, session)

    def test_normal_owned_cleanup_once(self):
        io, session, item, _ = self.fixture()
        session.connect(item.key, ack_idle_disconnect=True)
        session.query()
        self.assertIsNone(session.disconnect())
        self.assertIsNone(session.close())
        self.assertEqual(io.actions[-2:], ["StopNotify", "Disconnect"])
        self.assertEqual(io.actions.count("Disconnect"), 1)
