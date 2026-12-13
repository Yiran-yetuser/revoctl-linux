"""Run the normal CLI against a private bus, never the system Bluetooth adapter."""

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import unittest


@unittest.skipUnless(os.environ.get("REVOCTL_BUS_TEST") == "1", "opt in with REVOCTL_BUS_TEST=1")
class PrivateBus(unittest.TestCase):
    def make_bus(self):
        if not shutil.which("dbus-daemon") or not importlib.util.find_spec("dbus"):
            self.skipTest("requires dbus-daemon and python3-dbus")
        import dbus
        import dbus.service
        from dbus.mainloop.glib import DBusGMainLoop

        # Spawn a bus ourselves rather than trusting a caller-provided bus address.
        daemon = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(daemon.stdout.close)
        self.addCleanup(daemon.wait, timeout=4)
        self.addCleanup(daemon.terminate)
        address = daemon.stdout.readline().strip()
        self.assertTrue(address.startswith("unix:"))
        private = dbus.bus.BusConnection(address, mainloop=DBusGMainLoop())
        self.addCleanup(private.close)
        owner = dbus.service.BusName("org.bluez", bus=private, do_not_queue=True)
        return address, private, owner

    def test_real_gio_transport(self):
        self.run_transport(compact_veto=False)

    def test_status_with_early_mk2_notification(self):
        self.run_transport(compact_veto=True)

    def test_late_listener_survives_failed_connection_qualification(self):
        self.run_transport(compact_veto=False, late_listener=True)

    def run_transport(self, *, compact_veto, late_listener=False):
        address, private, owner = self.make_bus()
        import dbus
        import dbus.service
        from gi.repository import GLib
        from revoctl.protocol import ADAPTER, CHAR, DEVICE, SERVICE
        from revoctl.bluez import MANAGER, PROPERTIES

        adapter = "/org/bluez/hci0"
        device = adapter + "/dev_SYNTHETIC"
        service = device + "/service12"
        tx, rx = service + "/char21", service + "/char22"
        suffix = "-b5a3-f393-e0a9-e50e24dcca9e"
        state = {
            adapter: {ADAPTER: {"Powered": True}},
            device: {DEVICE: {"Adapter": dbus.ObjectPath(adapter), "Name": "CoolingSystem LCT22002",
                              "Connected": False, "ServicesResolved": False, "RSSI": dbus.Int16(-42)}},
            service: {SERVICE: {"Device": dbus.ObjectPath(device), "Primary": True,
                                "UUID": "6e400001" + suffix}},
            tx: {CHAR: {"Service": dbus.ObjectPath(service), "UUID": "6e400002" + suffix,
                        "Flags": dbus.Array(["write"], signature="s")}},
            rx: {CHAR: {"Service": dbus.ObjectPath(service), "UUID": "6e400003" + suffix,
                        "Flags": dbus.Array(["notify"], signature="s"), "Notifying": False}},
        }
        received, actions = [], []

        class Manager(dbus.service.Object):
            @dbus.service.method(MANAGER, out_signature="a{oa{sa{sv}}}")
            def GetManagedObjects(self):
                return state

        class Adapter(dbus.service.Object):
            @dbus.service.method(ADAPTER, in_signature="a{sv}")
            def SetDiscoveryFilter(self, options):
                actions.append(dict(options))

            @dbus.service.method(ADAPTER)
            def StartDiscovery(self):
                actions.append("start")

            @dbus.service.method(ADAPTER)
            def StopDiscovery(self):
                actions.append("stop")

        class Device(dbus.service.Object):
            @dbus.service.method(DEVICE)
            def Connect(self):
                actions.append("connect")
                state[device][DEVICE].update(Connected=True, ServicesResolved=True)
                if late_listener:
                    state[rx][CHAR]["Notifying"] = True

            @dbus.service.method(DEVICE)
            def Disconnect(self):
                actions.append("disconnect")
                state[device][DEVICE].update(Connected=False, ServicesResolved=False)

        class Notifications(dbus.service.Object):
            @dbus.service.signal(PROPERTIES, signature="sa{sv}as")
            def PropertiesChanged(self, iface, changes, invalid):
                pass

            @dbus.service.method(CHAR)
            def StartNotify(self):
                actions.append("notify")
                state[rx][CHAR]["Notifying"] = True

            @dbus.service.method(CHAR)
            def StopNotify(self):
                actions.append("unsubscribe")
                state[rx][CHAR]["Notifying"] = False

        class Commands(dbus.service.Object):
            @dbus.service.method(CHAR, in_signature="aya{sv}")
            def WriteValue(self, value, options):
                packet = bytes(value)
                received.append((packet, dict(options)))
                if options.get("type") != "request" or not state[rx][CHAR]["Notifying"]:
                    raise dbus.DBusException("bad request")
                if compact_veto:
                    if packet != b"sw":
                        raise dbus.DBusException("unexpected write in identity-only scenario")
                    for value in (bytes.fromhex("fe310501ef"), b"MCU F/W Version: 2.0.0.4"):
                        receiver.PropertiesChanged(CHAR, {"Value": dbus.ByteArray(value)}, [])
                    return
                answer = {
                    b"sw": b"CoolingSystem FW V2.0.0.4",
                    bytes.fromhex("fe320000000000ef"): bytes.fromhex("fe320002000000ef"),
                }.get(packet)
                if answer:
                    receiver.PropertiesChanged(CHAR, {"Value": dbus.ByteArray(answer)}, [])

        receiver = Notifications(owner, rx)
        exports = [Manager(owner, "/"), Adapter(owner, adapter), Device(owner, device),
                   Commands(owner, tx), receiver]
        self.assertEqual(len(exports), 5)
        loop = GLib.MainLoop()
        thread = threading.Thread(target=loop.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=2)
        self.addCleanup(loop.quit)

        def run(*args):
            env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=address)
            if args[0] != "scan":
                args = (*args, "--ack-idle-disconnect")
            # Keep the CLI path and production timeouts; no injection into the client.
            result = subprocess.run(
                ["./revoctl-linux", *args], cwd=Path(__file__).resolve().parents[1],
                env=env, text=True, capture_output=True, timeout=25)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertNotIn(device, result.stdout)
            return result.stdout

        key = run("scan").split()[-1]
        self.assertRegex(key, r"^[0-9a-f]{10}$")
        self.assertEqual(actions, [{"Transport": "le", "Pattern": "CoolingSystem LCT"}, "start", "stop"])
        if late_listener:
            refused = subprocess.run(
                ["./revoctl-linux", "inspect", key, "--ack-idle-disconnect"],
                cwd=Path(__file__).resolve().parents[1],
                env=dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=address),
                text=True, capture_output=True, timeout=15)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("实际连接状态未知", refused.stderr)
            self.assertEqual(actions[-1], "connect")
            self.assertNotIn("disconnect", actions)
            self.assertNotIn("unsubscribe", actions)
            self.assertTrue(state[device][DEVICE]["Connected"])
            self.assertTrue(state[rx][CHAR]["Notifying"])
            self.assertEqual(received, [])
            return
        if compact_veto:
            # Missing acknowledgement must fail before even scanning our bus.
            before = actions.copy()
            for args in (("inspect", key), ("status", key),
                         ("fan", key, "80", "--confirm"), ("light", key, "off", "--confirm")):
                denied = subprocess.run(
                    ["./revoctl-linux", *args], cwd=Path(__file__).resolve().parents[1],
                    env=dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=address),
                    text=True, capture_output=True, timeout=4)
                self.assertEqual(denied.returncode, 1)
                self.assertIn("--ack-idle-disconnect", denied.stderr)
                self.assertIn("没有任务依赖外接水冷", denied.stderr)
                self.assertEqual(actions, before)
                self.assertEqual(received, [])
            result = run("status", key)
            self.assertIn("蓝牙通信已建立", result)
            self.assertIn("泵运行未确认", result)
            self.assertIn("命令行不保持连接", result)
            self.assertIn("固件 2.0.0.4", result)
            self.assertIn("未确认正常（泵状态未知）", result)
            self.assertIn("已锁定", result)
            self.assertEqual(received, [(b"sw", {"type": "request"})])
            self.assertEqual(actions[-4:], ["connect", "notify", "unsubscribe", "disconnect"])
            return
        self.assertIn("未写入", run("inspect", key))
        self.assertEqual(received, [])
        self.assertIn("正常", run("status", key))
        self.assertEqual(actions[-4:], ["connect", "notify", "unsubscribe", "disconnect"])
        self.assertIn("80%", run("fan", key, "80", "--confirm"))
        self.assertIn("主灯", run("light", key, "breathe", "#12AAEF", "--confirm"))
        queries = [b"sw", bytes.fromhex("fe320000000000ef")]
        expected = queries + queries + [bytes.fromhex("fe1b0150000000ef")]
        expected += queries + [bytes.fromhex("fe1e0112aaef01ef")]
        self.assertEqual(received, [(frame, {"type": "request"}) for frame in expected])
        self.assertFalse(state[device][DEVICE]["Connected"])
        self.assertFalse(state[rx][CHAR]["Notifying"])

    @unittest.skipUnless(os.getenv("REVOCTL_UI_TEST") == "1", "requires an isolated display")
    def test_desktop_discovery_cleanup(self):
        """A missing start reply or a refused stop must not leave our sender active."""
        address, private, owner = self.make_bus()
        import dbus
        import dbus.service
        from unittest.mock import patch
        from revoctl.bluez import BlueZ, MANAGER
        from revoctl.controller import Controller
        from revoctl.protocol import ADAPTER
        from revoctl.ui import Gio, GLib, Gtk, Panel

        adapter = "/org/bluez/hci0"
        other = dbus.bus.BusConnection(address)
        self.addCleanup(other.close)
        peer = other.get_unique_name()
        active = {peer}
        starts, stops = [], []

        def owner_changed(name, old, new):
            if old and not new:
                active.discard(name)

        private.add_signal_receiver(
            owner_changed, signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus", bus_name="org.freedesktop.DBus")

        class Manager(dbus.service.Object):
            @dbus.service.method(MANAGER, out_signature="a{oa{sa{sv}}}")
            def GetManagedObjects(self):
                return {adapter: {ADAPTER: {"Powered": True, "Discovering": bool(active)}}}

        class Adapter(dbus.service.Object):
            @dbus.service.method(ADAPTER, in_signature="a{sv}")
            def SetDiscoveryFilter(self, options):
                pass

            @dbus.service.method(ADAPTER, in_signature="", out_signature="",
                                 sender_keyword="sender", async_callbacks=("reply", "error"))
            def StartDiscovery(self, reply, error, sender=None):
                starts.append(sender)
                active.add(sender)
                if len(starts) > 1:
                    reply()  # First request is accepted, but its reply never arrives.

            @dbus.service.method(ADAPTER, in_signature="", sender_keyword="sender")
            def StopDiscovery(self, sender=None):
                stops.append(sender)
                if len(starts) == 2:
                    raise dbus.DBusException("stop failed", name="org.bluez.Error.Failed")
                active.remove(sender)

        exports = [Manager(owner, "/"), Adapter(owner, adapter)]
        self.assertEqual(len(exports), 2)
        app = Gtk.Application(application_id="io.github.revoctl.ScanTest",
                              flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.assertTrue(app.register(None))

        def settle(condition):
            deadline = time.monotonic() + 8
            while not condition() and time.monotonic() < deadline:
                GLib.MainContext.default().iteration(False)
                time.sleep(0.003)
            self.assertTrue(condition(), (starts, stops, active, panel.feedback.get_text()))

        # Force the desktop's real Gio client onto this private fixture bus.
        with patch.object(Gio, "dbus_address_get_for_bus_sync", return_value=address):
            panel = Panel(app, lambda: Controller(BlueZ(), scan_seconds=0), False)
            panel.window.present()
            try:
                for i, result in enumerate(("StartDiscovery", "StopDiscovery", "未找到"), 1):
                    panel.scan.emit("clicked")
                    settle(lambda: not panel.busy and active == {peer})
                    self.assertIn(result, panel.feedback.get_text())
                    self.assertEqual(len(starts), i)
                self.assertEqual(len(set(starts)), 3)
                self.assertEqual(stops, starts[1:])
                self.assertNotIn(peer, stops)
            finally:
                panel.close()
                settle(lambda: not panel.window.get_visible())
