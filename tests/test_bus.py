"""Run the normal CLI against a private bus, never the system Bluetooth adapter."""

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import threading
import unittest


@unittest.skipUnless(os.environ.get("REVOCTL_BUS_TEST") == "1", "opt in with REVOCTL_BUS_TEST=1")
class PrivateBus(unittest.TestCase):
    def test_real_gio_transport(self):
        if not shutil.which("dbus-daemon") or not importlib.util.find_spec("dbus"):
            self.skipTest("requires dbus-daemon and python3-dbus")
        import dbus
        import dbus.service
        from dbus.mainloop.glib import DBusGMainLoop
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
                answer = {
                    b"sw": b"CoolingSystem FW V2.0.0.4",
                    bytes.fromhex("fe320000000000ef"): bytes.fromhex("fe320002000000ef"),
                }.get(packet)
                if answer:
                    receiver.PropertiesChanged(CHAR, {"Value": dbus.ByteArray(answer)}, [])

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
