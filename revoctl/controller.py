"""Discovery, explicit session ownership and fail-closed controls."""

from collections import deque
from dataclasses import dataclass, replace
import time

from .protocol import (
    ADAPTER, CHAR, DEVICE, METER_QUERY, MK2_COMPACT_FIRMWARE, VERSION_QUERY, Refused, candidates,
    check_identity, endpoints, fan_packet, firmware_version, flow_ok, light_packet, mk2_light_sequence,
)


LINK_WARNING = "请确认电脑空闲、没有任务依赖外接水冷，并知悉蓝牙断开可能中断水冷循环。"


UNCERTAIN = "连接归属或状态不明确，已释放本程序会话，未请求断开设备；实际连接状态未知。"


@dataclass(frozen=True)
class Status:
    version: str | None = None
    flow: bool | None = None
    meter_confirmed: bool = False
    compact_mk2: bool = False

    @property
    def flow_text(self):
        if self.flow is False:
            return "未确认正常（泵状态未知）"
        if self.flow is True:
            return "正常" if self.meter_confirmed else "仅收到正常推送"
        return "未知"

    @property
    def controls_ready(self):
        return bool(self.version and self.flow is True and self.meter_confirmed)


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
        self._bad_frame = False
        self._meter_size = None
        self._light_error = None
        self._invalid = False
        self._inbox = deque()
        self._generation = 0
        self.retired = False

    def scan(self):
        if self.retired:
            raise Refused("本次蓝牙会话已释放，请重新打开面板。")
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

    def connect(self, key, *, ack_idle_disconnect=False):
        # This acknowledgement is scoped to a single connection, never saved.
        if ack_idle_disconnect is not True:
            raise Refused(LINK_WARNING)
        if self.current:
            raise Refused("已有连接，请先断开。")
        matching = [item for item in self.found if item.key == key]
        if len(matching) != 1:
            raise Refused("未找到唯一对应的设备，请重新扫描并核对编号。")
        item = matching[0]
        state = self.io.objects()
        if check_identity(state, item).get("Connected") is not False or self._busy(state, item):
            raise Refused("设备已有连接或状态不明确，不接管设备。")
        self._bad_frame = False
        self._meter_size = None
        self._light_error = None
        self._invalid = False
        generation = self._generation

        def lost():
            if generation == self._generation:
                self._invalid = True

        def notifying(enabled):
            if enabled is not self._notifying:
                lost()

        def receive(data):
            if generation == self._generation and self._notifying:
                if len(self._inbox) >= 64:
                    lost()
                else:
                    self._inbox.append(data)

        try:
            self.io.watch_link(item.path, lost)
            state = self.io.objects()
            self.io.poll(0)
            if (self._invalid or check_identity(state, item).get("Connected") is not False
                    or self._busy(state, item)):
                raise Refused("连接前设备状态已变化。")
            self.io.action(item.path, DEVICE, "Connect")
            until = time.monotonic() + 8
            while True:
                self.io.poll(0)
                state = self.io.objects()
                d = check_identity(state, item)
                if self._invalid or d.get("Connected") is not True:
                    raise Refused("连接已变化。")
                if d.get("ServicesResolved") is True:
                    break
                if time.monotonic() >= until:
                    raise Refused("等待蓝牙服务超时。")
                self.io.poll(0.1)
            self.current, self.ports = item, endpoints(state, item)
            if state[self.ports.rx][CHAR].get("Notifying") is not False or self._busy(state, item):
                raise Refused("水冷通知已被占用或状态不明确。")
            self.io.listen(self.ports.rx, receive, notifying, lost)
            self._verify_link()
        except BaseException as error:
            # Connect errors/timeouts and failed qualification convey no right
            # to tear down a device-wide ACL, even if Connect had returned.
            self._retire()
            if isinstance(error, (Refused, TimeoutError)):
                reason = str(error) if isinstance(error, Refused) else "连接超时。"
                raise Refused(reason + UNCERTAIN) from None
            raise
        return item

    @staticmethod
    def _busy(state, item, own_rx=None):
        for path, obj in state.items():
            if not path.startswith(item.path + "/"):
                continue
            ch = obj.get(CHAR, {})
            if (ch.get("NotifyAcquired") or ch.get("WriteAcquired")
                    or (ch.get("Notifying") and path != own_rx)):
                return True
        return False

    def _watch(self):
        if not self._notifying:
            try:
                self.io.action(self.ports.rx, CHAR, "StartNotify")
            except BaseException:
                self._invalid = True
                raise
            self._notifying = True

    def _verify_link(self):
        try:
            self.io.poll(0)
            state = self.io.objects()
            self.io.poll(0)
            d = check_identity(state, self.current)
            if (self._invalid or d.get("Connected") is not True or d.get("ServicesResolved") is not True
                    or endpoints(state, self.current) != self.ports
                    or state[self.ports.rx][CHAR].get("Notifying") is not self._notifying
                    or self._busy(state, self.current, self.ports.rx if self._notifying else None)):
                raise Refused("链路、特征或通知状态已变化，请重新扫描。")
        except BaseException:
            self._invalid = True
            raise

    def _check(self):
        if not self.current or not self.ports:
            raise Refused("请先选择并连接水冷。")
        if self._light_error:
            raise Refused(self._light_error)
        if self._bad_frame:
            raise Refused("响应格式不匹配，已锁定本次连接。")
        self._verify_link()

    def _bind_meter_size(self, size):
        # A push can precede the firmware. Require every positive frame on
        # this link to agree with its exact firmware dialect, in either order.
        if self.status.flow is False:
            return
        if self._meter_size not in (None, size):
            self._bad_frame = True
            self.status = Status(self.status.version)
            raise Refused("固件与流量报文格式不匹配，已锁定控制。")
        self._meter_size = size

    def _record_flow(self, data, *, solicited=False):
        try:
            normal = flow_ok(data, model=self.current.name)
        except Refused:
            self._bad_frame = True
            self.status = Status(self.status.version, False if self.status.flow is False else None)
            raise
        # A non-normal reading is a veto for this link, not evidence of a
        # broken pump. Later good pushes/replies must not erase the veto.
        normal = normal and self.status.flow is not False
        if normal:
            self._bind_meter_size(len(data))
        confirmed = normal and (solicited or self.status.meter_confirmed)
        self.status = replace(self.status, flow=normal, meter_confirmed=confirmed)

    def _drain(self):
        while self._inbox:
            data = self._inbox.popleft()
            if data[:2] == b"\xfe\x31":
                self._record_flow(data)
            else:
                self._bad_frame = True
                self.status = Status(self.status.version, False if self.status.flow is False else None)
                raise Refused("收到非预期的设备响应，请断开后再试。")

    def monitor(self):
        """Passive UI refresh: BlueZ properties and unsolicited flow messages only."""
        self._check()
        self._drain()
        return self.status

    def _request(self, query):
        self._check()
        self._drain()
        if query == METER_QUERY and self.status.flow is False:
            return None
        self.io.write(self.ports.tx, query)
        end = time.monotonic() + self.reply_seconds
        while True:
            self.io.poll(0.04)
            if self._invalid:
                raise Refused("等待响应时蓝牙连接发生变化，请重新扫描。")
            while self._inbox:
                data = self._inbox.popleft()
                if data[:2] == b"\xfe\x31":
                    self._record_flow(data)
                else:
                    return data
            if time.monotonic() >= end:
                return None

    def query(self):
        """Query identity, then the meter unless an earlier push vetoed it."""
        self._check()
        if self.status.flow is False:
            return self.monitor()
        self.status = Status()
        self._watch()
        reply = self._request(VERSION_QUERY)
        if reply is None:
            if self.status.flow is False:
                return self.monitor()
            raise Refused("固件查询超时，未确认型号，已锁定控制。")
        try:
            version = firmware_version(self.current.name, reply)
        except Refused:
            self._bad_frame = True
            if self.status.flow is False:
                raise Refused("流量未确认正常（泵状态未知），固件未核验，已锁定控制。") from None
            raise
        # Preserve interleaved notifications while awaiting the firmware.
        self.status = replace(self.status, version=version, compact_mk2=reply == MK2_COMPACT_FIRMWARE)
        self._bind_meter_size(5 if self.status.compact_mk2 else 8)
        reply = self._request(METER_QUERY)
        if reply is not None:
            if reply[:2] != b"\xfe\x32":
                self._bad_frame = True
                raise Refused("流量计响应类型不匹配，已锁定控制。")
            self._record_flow(reply, solicited=True)
        return self.monitor()

    def _authorize(self, confirmed):
        if confirmed is not True:
            raise Refused("没有明确确认，不会调整设备。")
        status = self.query()
        if not status.controls_ready:
            raise Refused(f"流量计：{status.flow_text}。未获得正常查询应答，已锁定控制。")
        return status

    def _send_steps(self, steps):
        # One explicitly confirmed operation; no rollback, retry or delayed replay.
        deadline = time.monotonic() + 3
        for index, packet in enumerate(steps):
            try:
                if index:
                    status = self.monitor()  # Same peer, same ports, drain pending vetoes.
                    if not status.controls_ready:
                        raise Refused(f"流量计：{status.flow_text}。")
                    if time.monotonic() >= deadline:
                        raise Refused("本次流量核验已过期。")
                self.io.write(self.ports.tx, packet)
            except Refused as error:
                if len(steps) == 1:
                    raise Refused("控制请求未获确认，结果未知。请核对实物，不要连续重试。") from None
                self.status = replace(self.status, meter_confirmed=False)
                self._light_error = (
                    f"主灯仅获 {index}/{len(steps)} 个 GATT 确认，可能部分生效，结果未知。"
                    f"{error} 已锁定本次连接，请核对实物。")
                raise Refused(self._light_error) from None
        return self.status

    def fan(self, level, *, confirmed=False):
        packet = fan_packet(level)
        self._authorize(confirmed)
        return self._send_steps((packet,))

    def light(self, mode, color=None, *, confirmed=False):
        base = light_packet(mode, color)
        status = self._authorize(confirmed)
        if (self.current.name == "CoolingSystem LCT22002" and status.version == "2.0.0.4"
                and status.compact_mk2 and self._meter_size == 5):
            return self._send_steps(mk2_light_sequence(mode, color))
        return self._send_steps((base,))

    def _forget(self):
        self._generation += 1
        self.current, self.ports = None, None
        self.status = Status()
        self._notifying = False
        self._inbox.clear()
        self.io.unlisten()

    def _retire(self):
        if not self.retired:
            self.retired = True
            self.found = []
            self._forget()
            self.io.close()

    def disconnect(self):
        if not self.current:
            return None
        try:
            self._verify_link()
            if self._notifying:
                # StopNotify drops our subscription only. If Notifying stays
                # true, another client may still be listening on this link.
                self.io.action(self.ports.rx, CHAR, "StopNotify")
                self._notifying = False
                self._verify_link()
        except (Refused, TimeoutError):
            self._retire()
            return UNCERTAIN
        # BlueZ has no atomic ownership guarantee. Never retry Disconnect.
        try:
            self.io.action(self.current.path, DEVICE, "Disconnect")
        except (Refused, TimeoutError):
            self._retire()
            return "断开请求未获确认，实际连接状态未知。"
        self._forget()
        return None

    def close(self):
        try:
            return self.disconnect()
        finally:
            self._retire()
