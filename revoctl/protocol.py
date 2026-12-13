"""Allowlisted Uniwill LCT protocol subset. No arbitrary packet builder."""

from dataclasses import dataclass
from hashlib import sha256
import re

ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
SERVICE = "org.bluez.GattService1"
CHAR = "org.bluez.GattCharacteristic1"

NUS = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
COMMAND = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NOTIFY = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

# These are candidate combinations, not a list of hardware-tested devices.
VERSIONS = {
    "CoolingSystem LCT21001": ("1.0.1.7",),
    "CoolingSystem LCT22002": ("2.0.0.4",),
}
MK2_COMPACT_FIRMWARE = b"MCU F/W Version: 2.0.0.4"
VERSION_QUERY = b"sw"
METER_QUERY = bytes.fromhex("fe 32 00 00 00 00 00 ef")
FAN_LEVELS = (60, 80, 100)
MODES = ("static", "breathe", "off")


class Refused(Exception):
    """Expected failure with a user-safe, address-free message."""


@dataclass(frozen=True)
class Cooler:
    name: str
    path: str
    adapter: str

    @property
    def key(self):
        # For local selection only. Do not persist or send this to a server.
        return sha256(self.path.encode()).hexdigest()[:10]

    @property
    def label(self):
        return f"{self.name.split()[-1]}  ·  {self.key}"


@dataclass(frozen=True)
class Endpoints:
    tx: str
    rx: str


def candidates(objects, adapter):
    """Trust neither an editable BlueZ Alias nor an unrelated UART device."""
    found = []
    for path, interfaces in objects.items():
        d = interfaces.get(DEVICE, {})
        if (d.get("Adapter") == adapter and path.startswith(adapter + "/dev_")
                and d.get("Name") in VERSIONS and not d.get("Blocked")
                and ("RSSI" in d or d.get("Connected"))):
            found.append(Cooler(d["Name"], path, adapter))
    return sorted(found, key=lambda item: item.label)


def check_identity(objects, cooler):
    d = objects.get(cooler.path, {}).get(DEVICE, {})
    if (cooler.name not in VERSIONS or d.get("Name") != cooler.name
            or d.get("Adapter") != cooler.adapter or d.get("Blocked")
            or not cooler.path.startswith(cooler.adapter + "/dev_")
            or not objects.get(cooler.adapter, {}).get(ADAPTER, {}).get("Powered")):
        raise Refused("设备身份或适配器已变化，请重新扫描。")
    return d


def endpoints(objects, cooler):
    d = check_identity(objects, cooler)
    if not d.get("Connected") or not d.get("ServicesResolved"):
        raise Refused("蓝牙链路不可用或 GATT 服务尚未就绪。")
    matches = []
    for path, interfaces in objects.items():
        service = interfaces.get(SERVICE, {})
        if (service.get("Device") == cooler.path
                and path.startswith(cooler.path + "/service")
                and service.get("UUID", "").lower() == NUS):
            matches.append((path, service.get("Primary")))
    if len(matches) != 1 or not matches[0][1]:
        raise Refused("未找到唯一的主 UART 服务，拒绝发送。")
    parent = matches[0][0]

    def pick(uuid, flag):
        chars = []
        for path, interfaces in objects.items():
            char = interfaces.get(CHAR, {})
            if (char.get("Service") == parent and path.startswith(parent + "/char")
                    and char.get("UUID", "").lower() == uuid):
                chars.append((path, char.get("Flags", ())))
        if len(chars) != 1 or flag not in chars[0][1]:
            raise Refused("蓝牙特征、所属服务或读写方式不匹配，拒绝发送。")
        return chars[0][0]

    # Only acknowledged writes. Do not silently fall back to a write command.
    return Endpoints(pick(COMMAND, "write"), pick(NOTIFY, "notify"))


def firmware_version(name, payload):
    # The Mk2 capture uses a different prefix; do not accept arbitrary versions.
    if name == "CoolingSystem LCT22002" and payload == MK2_COMPACT_FIRMWARE:
        return "2.0.0.4"
    for version in VERSIONS.get(name, ()):
        if payload == f"CoolingSystem FW V{version}".encode("ascii"):
            return version
    raise Refused("固件响应不在该型号的允许列表内，已锁定控制。")


def flow_ok(payload, *, model=None):
    """Parse only the original padded format or exact Mk2 compact captures."""
    if (model == "CoolingSystem LCT22002" and len(payload) == 5
            and payload[:3] in (b"\xfe\x31\x05", b"\xfe\x32\x05")
            and payload[3] in (1, 2) and payload[4] == 0xEF):
        return payload[3] == 2
    if (len(payload) != 8 or payload[0] != 0xFE or payload[1] not in (0x31, 0x32)
            or payload[4:] != b"\x00\x00\x00\xef"):
        raise Refused("流量计数据不符合预期，已锁定控制。")
    return payload[3] == 2


def fan_packet(level):
    if type(level) is not int or level not in FAN_LEVELS:
        raise Refused("风扇占空比只能选 60%、80% 或 100%。")
    return bytes((0xFE, 0x1B, 1, level, 0, 0, 0, 0xEF))


def light_packet(mode, color=None):
    if mode == "off" and color is None:
        return bytes.fromhex("fe 1e 00 00 00 00 00 ef")
    if mode not in MODES[:2] or not re.fullmatch(r"#[0-9a-fA-F]{6}", color or ""):
        raise Refused("常亮和呼吸需要 #RRGGBB 色值；关闭主灯请不要指定颜色。")
    return b"\xfe\x1e\x01" + bytes.fromhex(color[1:]) + bytes((int(mode == "breathe"), 0xEF))


def mk2_light_sequence(mode, color=None):
    """Compact Mk2: the effect masks the base on the same visible lamp."""
    base = light_packet(mode, color)
    clear = bytes.fromhex("fe 33 00 00 00 00 00 ef")
    if mode == "breathe":
        effect = b"\xfe\x33\x01" + base[3:6] + b"\x01\xef"
        return clear, base, effect
    return clear, base
