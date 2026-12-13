"""A private BlueZ D-Bus connection, owned by one worker thread."""

import time

from .protocol import CHAR, DEVICE, Refused

BLUEZ = "org.bluez"
PROPERTIES = "org.freedesktop.DBus.Properties"
MANAGER = "org.freedesktop.DBus.ObjectManager"


class BlueZ:
    def __init__(self):
        try:
            from gi.repository import Gio, GLib
        except ImportError:
            raise Refused("找不到 PyGObject，请使用 Ubuntu 的 /usr/bin/python3 和 python3-gi。") from None
        self.gio, self.glib = Gio, GLib
        self.context = GLib.MainContext.new()
        self.subscriptions = []
        try:
            flags = Gio.DBusConnectionFlags
            self.bus = Gio.DBusConnection.new_for_address_sync(
                Gio.dbus_address_get_for_bus_sync(Gio.BusType.SYSTEM, None),
                flags.AUTHENTICATION_CLIENT | flags.MESSAGE_BUS_CONNECTION,
                None, None,
            )
            self.bus.set_exit_on_close(False)
        except GLib.Error:
            raise Refused("无法连接系统 D-Bus。请在有蓝牙权限的 Linux 本地会话中运行。") from None

    def _call(self, path, interface, method, params=None, timeout=5000):
        try:
            return self.bus.call_sync(
                BLUEZ, path, interface, method, params, None,
                self.gio.DBusCallFlags.NO_AUTO_START, timeout, None,
            ).unpack()
        except self.glib.Error as error:
            # BlueZ errors can contain addresses, paths or unrelated device names.
            remote = self.gio.DBusError.get_remote_error(error) or ""
            if remote.endswith(("NotAuthorized", "AccessDenied", "NotPermitted")):
                raise Refused("BlueZ 拒绝操作，请检查当前用户的蓝牙权限。") from None
            if remote.endswith(("ServiceUnknown", "NameHasNoOwner", "NotReady")):
                raise Refused("蓝牙服务未就绪，请检查 BlueZ 和系统蓝牙开关。") from None
            if remote.endswith(("AlreadyConnected", "InProgress")):
                raise Refused("设备正在被使用，请先退出其他水冷控制程序。") from None
            raise Refused(f"蓝牙操作 {method} 失败或超时，请检查设备和连接。") from None

    def objects(self):
        return self._call("/", MANAGER, "GetManagedObjects")[0]

    def action(self, path, interface, method):
        self._call(path, interface, method, timeout=15000 if method == "Connect" else 5000)

    def filter(self, adapter):
        variant = self.glib.Variant
        values = {"Transport": variant("s", "le"), "Pattern": variant("s", "CoolingSystem LCT")}
        self._call(adapter, "org.bluez.Adapter1", "SetDiscoveryFilter", variant("(a{sv})", (values,)))

    def write(self, path, payload):
        variant = self.glib.Variant
        params = variant("(aya{sv})", (payload, {"type": variant("s", "request")}))
        self._call(path, CHAR, "WriteValue", params)

    def _observe(self, sender, interface, member, path, arg, callback):
        self.context.push_thread_default()
        try:
            self.subscriptions.append(self.bus.signal_subscribe(
                sender, interface, member, path, arg, self.gio.DBusSignalFlags.NONE, callback))
        finally:
            self.context.pop_thread_default()

    def watch_link(self, device, lost):
        # Local D-Bus subscriptions only. No StartNotify or attribute access.
        def changed(bus, sender, path, interface, signal, params):
            _, updates, invalid = params.unpack()
            if (updates.get("Connected") is False or updates.get("ServicesResolved") is False
                    or {"Connected", "ServicesResolved", "Name"}.intersection(invalid)):
                lost()

        def removed(bus, sender, path, interface, signal, params):
            target, _ = params.unpack()
            if target == device or target.startswith(device + "/"):
                lost()

        self._observe(BLUEZ, PROPERTIES, "PropertiesChanged", device, DEVICE, changed)
        self._observe(BLUEZ, MANAGER, "InterfacesRemoved", "/", None, removed)
        self._observe("org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                      "/org/freedesktop/DBus", BLUEZ, lambda *_: lost())

    def listen(self, rx, receive, notifying, lost):
        def changed(bus, sender, path, interface, signal, params):
            _, updates, invalid = params.unpack()
            if "Notifying" in invalid or updates.get("NotifyAcquired"):
                lost()
            if "Notifying" in updates:
                notifying(updates["Notifying"])
            if "Value" in updates:
                receive(bytes(updates["Value"]))

        self._observe(BLUEZ, PROPERTIES, "PropertiesChanged", rx, CHAR, changed)

    def unlisten(self):
        for token in self.subscriptions:
            self.bus.signal_unsubscribe(token)
        self.subscriptions.clear()

    def poll(self, seconds):
        deadline = time.monotonic() + seconds
        while True:
            for _ in range(128):
                if not self.context.iteration(False):
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.02, remaining))

    def close(self):
        self.unlisten()
        try:
            self.bus.close_sync(None)
        except self.glib.Error:
            pass
