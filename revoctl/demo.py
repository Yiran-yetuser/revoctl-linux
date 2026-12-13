"""An in-memory adapter with two synthetic device fixtures. Never imports BlueZ."""

from copy import deepcopy

from .protocol import (
    ADAPTER, CHAR, COMMAND, DEVICE, METER_QUERY, NOTIFY, NUS, SERVICE,
    VERSION_QUERY, Refused,
)


class Demo:
    adapter = "/demo/hci0"

    def __init__(self):
        self.tree = {self.adapter: {ADAPTER: {"Powered": True}}}
        self.writes = []
        self.actions = []
        self.receive = self.notifying = self.lost = None
        self.versions = {}
        self.meter = b"\xfe\x32\x00\x02\x00\x00\x00\xef"
        self.add("Mk1", "CoolingSystem LCT21001", "1.0.1.7")
        self.add("Mk2", "CoolingSystem LCT22002", "2.0.0.4")

    def add(self, key, name, version):
        dev = f"{self.adapter}/dev_{key}"
        svc = dev + "/service01"
        self.tree[dev] = {DEVICE: {"Name": name, "Adapter": self.adapter, "RSSI": -50,
                                  "Connected": False, "ServicesResolved": False}}
        self.tree[svc] = {SERVICE: {"Device": dev, "UUID": NUS, "Primary": True}}
        self.tree[svc + "/char02"] = {
            CHAR: {"UUID": COMMAND, "Service": svc, "Flags": ["write"]}}
        self.tree[svc + "/char03"] = {
            CHAR: {"UUID": NOTIFY, "Service": svc, "Flags": ["notify"], "Notifying": False}}
        self.versions[svc + "/char02"] = f"CoolingSystem FW V{version}".encode()
        return dev

    def objects(self):
        return deepcopy(self.tree)

    def filter(self, adapter):
        if adapter != self.adapter:
            raise Refused("模拟适配器不匹配。")

    def action(self, path, iface, method):
        self.actions.append(method)
        if iface == DEVICE:
            self.tree[path][iface].update(Connected=method == "Connect",
                                          ServicesResolved=method == "Connect")
        if iface == CHAR:
            self.tree[path][iface]["Notifying"] = method == "StartNotify"

    def write(self, path, data):
        self.writes.append(data)
        if data == VERSION_QUERY and self.versions.get(path) is not None:
            self.receive(self.versions[path])
        elif data == METER_QUERY and self.meter is not None:
            self.receive(self.meter)

    def watch_link(self, device, lost):
        self.lost = lost

    def listen(self, rx, receive, notifying, lost):
        self.receive, self.notifying = receive, notifying

    def unlisten(self):
        self.receive = self.notifying = self.lost = None

    def poll(self, seconds):
        pass

    def close(self):
        pass
