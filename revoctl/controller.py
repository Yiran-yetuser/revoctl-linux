"""Discovery, explicit session ownership and fail-closed controls."""

from collections import deque
from dataclasses import dataclass
import time

from .protocol import (
    ADAPTER, CHAR, DEVICE, METER_QUERY, VERSION_QUERY, Refused, candidates,
    check_identity, endpoints, fan_packet, firmware_version, flow_ok, light_packet,
)


@dataclass(frozen=True)
class Status:
    version: str | None = None
    flow: bool | None = None

    @property
    def flow_text(self):
        return {True: "正常", False: "异常", None: "未知"}[self.flow]


class Controller:
    """All methods run serially on one thread. No automatic retries or restores."""

    def __init__(self, transport, *, scan_seconds=6, reply_seconds=3):
        self.io = transport
        self.scan_seconds = scan_seconds
        self.reply_seconds = reply_seconds
        self.found = []
        self.current = None
        self.ports = None
        self.status = Status()
        self._notifying = False
        self._meter_confirmed = False
        self._invalid = False
        self._inbox = deque()
        self._generation = 0

    def scan(self):
        if self.current:
            raise Refused("请先断开当前连接。")
        self.found = []
        adapters = [path for path, row in self.io.objects().items()
                    if row.get(ADAPTER, {}).get("Powered")]
        if len(adapters) != 1:
            raise Refused("需要一个已开启的蓝牙适配器，请检查系统蓝牙设置。")
        adapter = adapters[0]
        self.io.filter(adapter)
        self.io.action(adapter, ADAPTER, "StartDiscovery")
        try:
            self.io.poll(self.scan_seconds)
            items = candidates(self.io.objects(), adapter)
        finally:
            self.io.action(adapter, ADAPTER, "StopDiscovery")
        self.found = items
        return tuple(items)

    def connect(self, key):
        if self.current:
            raise Refused("已有连接，请先断开。")
        matching = [item for item in self.found if item.key == key]
        if len(matching) != 1:
            raise Refused("未找到唯一对应的设备，请重新扫描并核对编号。")
        item = matching[0]
        if check_identity(self.io.objects(), item).get("Connected"):
            raise Refused("设备已有蓝牙连接。为避免争用，请先退出其他控制程序。")
        self.io.action(item.path, DEVICE, "Connect")
        self.current = item
        self._invalid = False
        try:
            until = time.monotonic() + 8
            while True:
                state = self.io.objects()
                d = check_identity(state, item)
                if d.get("Connected") and d.get("ServicesResolved"):
                    break
                if time.monotonic() >= until:
                    raise Refused("等待蓝牙服务超时，请检查水冷供电。")
                self.io.poll(0.1)
            self.ports = endpoints(state, item)
            if state[self.ports.rx][CHAR].get("Notifying"):
                raise Refused("已有程序在监听水冷通知，无法独占连接。")
        except BaseException:
            self.disconnect()
            raise
        return item

    def _watch(self):
        if self._notifying:
            return
        generation = self._generation

        def lost():
            if generation == self._generation:
                self._invalid = True

        def receive(data):
            if generation == self._generation:
                if len(self._inbox) >= 64:
                    lost()
                else:
                    self._inbox.append(data)

        self.io.listen(self.current.path, self.ports.rx, receive, lost)
        self.io.action(self.ports.rx, CHAR, "StartNotify")
        self._notifying = True

    def _check(self):
        if not self.current or not self.ports:
            raise Refused("请先选择并连接水冷。")
        self.io.poll(0)
        state = self.io.objects()
        if (self._invalid or endpoints(state, self.current) != self.ports
                or bool(state[self.ports.rx][CHAR].get("Notifying")) != self._notifying):
            raise Refused("蓝牙链路或特征已变化，请断开后重新扫描。")

    def _drain(self):
        while self._inbox:
            data = self._inbox.popleft()
            if data[:2] == b"\xfe\x31":
                self.status = Status(self.status.version, flow_ok(data))
            else:
                raise Refused("收到非预期的设备响应，请断开后再试。")

    def monitor(self):
        """Passive UI refresh: BlueZ properties and unsolicited flow messages only."""
        self._check()
        self._drain()
        return self.status

    def _request(self, query):
        self._check()
        self._drain()
        self.io.write(self.ports.tx, query)
        end = time.monotonic() + self.reply_seconds
        while True:
            self.io.poll(0.04)
            if self._invalid:
                raise Refused("等待响应时蓝牙连接发生变化，请重新扫描。")
            while self._inbox:
                data = self._inbox.popleft()
                if data[:2] == b"\xfe\x31":
                    self.status = Status(self.status.version, flow_ok(data))
                    if self.status.flow is False:
                        raise Refused("设备报告流量异常，请先检查水路。")
                else:
                    return data
            if time.monotonic() >= end:
                return None

    def query(self):
        """Explicit queries write two documented requests, never set output levels."""
        self._meter_confirmed = False
        self.status = Status()
        self._check()
        self._watch()
        reply = self._request(VERSION_QUERY)
        if reply is None:
            raise Refused("固件查询超时，未确认型号，已锁定控制。")
        version = firmware_version(self.current.name, reply)
        self.status = Status(version)
        reply = self._request(METER_QUERY)
        if reply is not None:
            if reply[:2] != b"\xfe\x32":
                raise Refused("流量计响应类型不匹配，已锁定控制。")
            self.status = Status(version, flow_ok(reply))
            self._meter_confirmed = self.status.flow is True
        # An unsolicited normal notification alone cannot authorize a fan change.
        return self.monitor()

    def _apply(self, packet, *, require_flow, confirmed):
        if confirmed is not True:
            raise Refused("没有明确确认，不会调整设备。")
        status = self.query()
        if status.flow is False or (require_flow and
                                    (not self._meter_confirmed or status.flow is not True)):
            raise Refused("流量未确认正常，不调整风扇；请先检查水路和设备状态。"
                          if require_flow else "设备报告流量异常，请先检查水路。")
        # No retries: even a timeout after WriteValue can mean it took effect.
        try:
            self.io.write(self.ports.tx, packet)
        except Refused:
            raise Refused("控制请求未获确认，结果未知。请核对实物，不要连续重试。") from None
        return status

    def fan(self, level, *, confirmed=False):
        return self._apply(fan_packet(level), require_flow=True, confirmed=confirmed)

    def light(self, mode, color=None, *, confirmed=False):
        return self._apply(light_packet(mode, color), require_flow=False, confirmed=confirmed)

    def disconnect(self):
        current, ports = self.current, self.ports
        self._generation += 1
        self.current, self.ports = None, None
        self.status = Status()
        self._inbox.clear()
        self.io.unlisten()
        was_notifying, self._notifying = self._notifying, False
        if current is None or self._invalid:
            return
        # Never send an output-off command, clear pairing or adopt another link.
        state = self.io.objects()
        if not check_identity(state, current).get("Connected"):
            return
        try:
            if was_notifying and ports and ports.rx in state:
                self.io.action(ports.rx, CHAR, "StopNotify")
        finally:
            self.io.action(current.path, DEVICE, "Disconnect")

    def close(self):
        try:
            self.disconnect()
        finally:
            self.io.close()
