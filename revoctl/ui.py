"""GTK4 desktop panel. The sole Bluetooth worker never touches the GTK thread."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk

from .controller import LINK_WARNING, Status
from .protocol import FAN_LEVELS, MODES, Refused

COLORS = ("#62E5CC", "#4D9AFF", "#B892FF", "#FF8CA4", "#FFBC5F")
LIGHT_NAMES = ("常亮", "呼吸", "关闭")


def box(horizontal=False, spacing=10, css=None):
    line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if horizontal else Gtk.Orientation.VERTICAL,
                   spacing=spacing)
    if css:
        line.add_css_class(css)
    return line


def label(text, css=None):
    item = Gtk.Label(label=text, xalign=0)
    if css:
        item.add_css_class(css)
    return item


def button(text, action, primary=False):
    item = Gtk.Button(label=text)
    if primary:
        item.add_css_class("primary")
    item.connect("clicked", action)
    return item


def icon(kind, color="#77E5CE"):
    # Original scalable glyphs for the two settings, not hardware telemetry.
    if kind == "fan":
        blade = '<path d="M31,25 Q13,26 16,14 Q28,3 34,24 Z"'
        body = "".join(f'{blade} transform="rotate({a} 32 32)"/>' for a in range(0, 360, 72))
        body += '<circle cx="32" cy="32" r="5"/>'
    else:
        body = '<circle cx="32" cy="32" r="16" fill-opacity=".22"/><circle cx="32" cy="32" r="9"/>'
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="104" height="104" '
           f'viewBox="0 0 64 64" fill="{color}"><circle cx="32" cy="32" r="30" '
           f'fill-opacity=".10" stroke="{color}" stroke-opacity=".45"/>{body}</svg>')
    try:
        loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
        loader.write(svg.encode())
        loader.close()
        image = Gtk.Image.new_from_paintable(Gdk.Texture.new_for_pixbuf(loader.get_pixbuf()))
    except GLib.Error:
        image = Gtk.Image.new_from_icon_name("weather-windy-symbolic" if kind == "fan" else "display-brightness-symbolic")
    image.set_pixel_size(52)
    return image


class Panel:
    def __init__(self, app, make_controller, demo):
        self.make_controller = make_controller
        self.demo = demo
        self.connecting = False
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.session = None
        self.devices = ()
        self.device = None
        self.state = Status()
        self.busy = self.closing = False
        self.dialog = None
        self.window = Gtk.ApplicationWindow(application=app, title="Revoctl Linux · 外接水冷")
        self.window.add_css_class("revo")
        self.window.set_default_size(804, -1)
        self.window.connect("close-request", self.close)
        provider = Gtk.CssProvider()
        styles = Path(__file__).with_name("panel.css").read_text()
        styles += "".join(f".revo .tone{i} {{ background: {hexcode}; }}\n"
                          for i, hexcode in enumerate(COLORS))
        if hasattr(provider, "load_from_string"):
            provider.load_from_string(styles)
        else:
            provider.load_from_data(styles.encode())
        Gtk.StyleContext.add_provider_for_display(
            self.window.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        root = box(spacing=16)
        for edge in ("top", "bottom", "start", "end"):
            getattr(root, f"set_margin_{edge}")(24)
        self.window.set_child(root)

        header = box(True)
        wordmark = box(spacing=2)
        wordmark.set_hexpand(True)
        wordmark.append(label("REVOCTL   /   LINUX", "brand"))
        wordmark.append(label("外接水冷控制中心", "heading"))
        header.append(wordmark)
        badge = label("模拟模式 · 不连接实物" if demo else "真实设备 · BlueZ", "badge")
        badge.set_valign(Gtk.Align.CENTER)
        if demo:
            badge.add_css_class("simulation")
        header.append(badge)
        root.append(header)

        device_card = box(spacing=16, css="card")
        controls = box(True)
        self.picker = Gtk.DropDown.new_from_strings(["等待扫描"])
        self.picker.set_hexpand(True)
        self.picker.connect("notify::selected", lambda *_: self.refresh())
        self.scan = button("扫描水冷", self.on_scan, True)
        self.link = button("连接", self.on_link)
        self.read = button("读取状态", self.on_query)
        for item in (self.picker, self.scan, self.link, self.read):
            controls.append(item)
        device_card.append(controls)
        metrics = box(True, 20)
        self.metrics = []
        for name in ("蓝牙链路", "固件版本", "最近流量状态"):
            area = box(spacing=3)
            area.set_hexpand(True)
            area.append(label(name, "caption"))
            value = label("未读取", "metric")
            area.append(value)
            if self.metrics:
                metrics.append(box(css="divider"))
            self.metrics.append(value)
            metrics.append(area)
        device_card.append(metrics)
        if not demo:
            device_card.append(label("蓝牙通信和流量计状态不代表泵已启动。本程序不发送开泵指令。", "caption"))
        root.append(device_card)

        settings = box(True, 16)
        settings.set_homogeneous(True)
        self.fan_card = self.card("风扇强度", "只调外接风扇，不改变水泵", "fan")
        self.light_card = self.card("水冷主灯", "独立控制，不改散热参数", "led")
        self.levels = self.options(self.fan_card, [f"{v}%" for v in FAN_LEVELS], 1)
        self.modes = self.options(self.light_card, LIGHT_NAMES, 0)
        target = box(True)
        target.append(label("目标占空比", "caption"))
        self.percent = label("80%", "readout")
        target.append(self.percent)
        target.set_vexpand(True)
        self.fan_card.append(target)
        colors = box(True, 6)
        self.color = Gtk.Entry(text=COLORS[0], max_length=7, width_chars=8)
        self.color.set_hexpand(True)
        self.color.connect("changed", lambda *_: self.refresh())
        colors.append(self.color)
        self.swatches = []
        for i, color in enumerate(COLORS):
            swatch = button("", lambda _, c=color: self.color.set_text(c))
            swatch.set_tooltip_text(color)
            swatch.add_css_class("swatch")
            swatch.add_css_class(f"tone{i}")
            swatch.set_valign(Gtk.Align.CENTER)
            colors.append(swatch)
            self.swatches.append(swatch)
        self.light_card.append(colors)
        self.fan_apply = button("应用风扇档位", self.on_fan, True)
        self.light_apply = button("应用主灯", self.on_light, True)
        self.fan_card.append(self.fan_apply)
        self.light_card.append(self.light_apply)
        for card in (self.fan_card, self.light_card):
            settings.append(card)
        root.append(settings)

        self.feedback = label("先扫描水冷，核对设备后连接。连接本身不会写入特征。", "feedback")
        self.feedback.set_wrap(True)
        root.append(self.feedback)
        footnote = label("非官方实验版 · 风扇和主灯显示目标值，不是设备回读。仅在水路正常、电脑空闲时调整。", "caption")
        footnote.set_wrap(True)
        root.append(footnote)
        self.refresh()
        self.timer = GLib.timeout_add_seconds(3, self.monitor)

    def card(self, title, note, glyph):
        card = box(spacing=16, css="card")
        line = box(True, 12)
        picture = icon(glyph)
        if glyph == "led":
            self.swatch_icon, self.light_header = picture, line
        line.append(picture)
        detail = box(spacing=4)
        detail.append(label(title, "feature"))
        detail.append(label(note, "caption"))
        line.append(detail)
        card.append(line)
        return card

    def options(self, card, labels, selected):
        row = box(True, 6)
        row.set_homogeneous(True)
        group = []
        for name in labels:
            part = Gtk.ToggleButton(label=name)
            if group:
                part.set_group(group[0])
            row.append(part)
            group.append(part)
        group[selected].set_active(True)
        for part in group:
            part.connect("toggled", lambda *_: self.refresh())
        card.append(row)
        return group

    def level(self):
        return next((v for v, item in zip(FAN_LEVELS, self.levels) if item.get_active()), None)

    def mode(self):
        return next((v for v, item in zip(MODES, self.modes) if item.get_active()), None)

    def refresh(self):
        free = not self.busy and not self.closing and not self.dialog
        connected = self.device is not None
        self.scan.set_sensitive(free and not connected)
        self.picker.set_sensitive(free and not connected and bool(self.devices))
        self.link.set_label("断开" if connected else "连接")
        self.link.set_sensitive(free and (connected or 0 < self.picker.get_selected() <= len(self.devices)))
        self.read.set_sensitive(free and connected)
        linked = "已连接" if self.demo else "通信已建立"
        self.metrics[0].set_text(linked if connected else "未连接")
        self.metrics[1].set_text(self.state.version or "未读取")
        self.metrics[2].set_text(self.state.flow_text)
        for value, good in zip(self.metrics, (connected, bool(self.state.version), self.state.controls_ready)):
            value.remove_css_class("good")
            value.remove_css_class("warning")
            if good:
                value.add_css_class("good")
        if self.state.flow is False:
            self.metrics[2].add_css_class("warning")
        level, mode = self.level(), self.mode()
        if level:
            self.percent.set_text(f"{level}%")
        color = self.color.get_text()
        valid = bool(re.fullmatch(r"#[a-fA-F0-9]{6}", color))
        for option in self.levels + self.modes:
            option.set_sensitive(free)
        self.color.set_sensitive(free and mode != "off")
        for swatch in self.swatches:
            swatch.set_sensitive(free and mode != "off")
        if valid or mode == "off":
            target = "#647888" if mode == "off" else color
            if getattr(self, "_previous_color", None) != target:
                self._previous_color = target
                self.light_header.remove(self.swatch_icon)
                self.swatch_icon = icon("led", target)
                self.light_header.prepend(self.swatch_icon)
        unlocked = free and connected and self.state.controls_ready
        self.fan_apply.set_sensitive(unlocked and level is not None)
        self.light_apply.set_sensitive(unlocked and mode is not None and (mode == "off" or valid))

    def say(self, text, warning=False):
        self.feedback.set_text(text)
        self.feedback.remove_css_class("warning")
        if warning:
            self.feedback.add_css_class("warning")

    def submit(self, task, done, progress, *, release_sender_on_error=False):
        if self.busy or self.closing:
            return
        self.busy = True
        if progress:
            self.say(progress)
            self.refresh()

        def work():
            if self.session is None or self.session.retired:
                self.session = self.make_controller()
            try:
                return task(self.session)
            except Exception as error:
                if release_sender_on_error:
                    # A timed-out start or failed stop can leave our discovery
                    # registered. Retire this private sender, not the adapter.
                    failed, self.session = self.session, None
                    failed.close()
                else:
                    warning = self.session.disconnect()
                    if warning:
                        note = str(error) if isinstance(error, Refused) else "蓝牙操作失败。"
                        raise Refused(note + warning) from None
                raise

        def deliver(future):
            had_link = self.connecting or self.device is not None
            self.busy = self.connecting = False
            if self.closing:
                return False
            if self.session and self.session.retired:
                self.devices = ()
                self.picker.set_model(Gtk.StringList.new(["请重新扫描"]))
            try:
                value = future.result()
            except Exception as error:
                self.device, self.state = None, Status()
                message = str(error) if isinstance(error, Refused) else "蓝牙操作失败，请重新扫描。"
                if had_link and not self.demo:
                    message += " 断连可能中断水冷循环，请核对实物。"
                self.say(message, True)
            else:
                done(value)
            self.refresh()
            return False

        self.worker.submit(work).add_done_callback(lambda future: GLib.idle_add(deliver, future))

    def on_scan(self, *_):
        self.devices = ()

        def scanned(devices):
            self.devices = devices
            names = [item.label for item in devices] or ["未发现兼容设备"]
            if devices:
                names.insert(0, "请选择你的水冷")
            self.picker.set_model(Gtk.StringList.new(names))
            self.picker.set_selected(0)
            self.say("请核对水冷型号和本地编号，再选择连接。" if devices
                     else "未找到兼容水冷。请检查供电、蓝牙广播和其他控制程序。", not devices)

        self.submit(lambda link: link.scan(), scanned, "正在扫描兼容水冷…",
                    release_sender_on_error=True)

    def on_link(self, *_):
        if self.busy or self.dialog or self.closing:
            return
        if self.device:
            def detached(warning):
                self.device, self.state = None, Status()
                if warning:
                    self.say(warning, True)
                else:
                    self.say("已断开。请确认水冷实际运行状态。" if not self.demo else "模拟设备已断开。")

            def disconnect():
                self.submit(lambda link: link.disconnect(), detached, "正在断开…")

            if self.demo:
                disconnect()
            else:
                self.ask("断开可能中断水冷循环", LINK_WARNING, "确认断开", disconnect)
        else:
            selection = self.picker.get_selected()
            if not 0 < selection <= len(self.devices):
                return
            target = self.devices[selection - 1]

            def attached(item):
                self.device = item
                if self.demo:
                    self.say("模拟 GATT 结构匹配。点击「读取状态」查询模拟固件和流量。")
                else:
                    self.say("蓝牙通信已建立，泵运行未确认。点击「读取状态」查询固件和流量。")

            def connect():
                self.connecting = True
                self.submit(lambda link: link.connect(target.key, ack_idle_disconnect=True),
                            attached, "正在连接并核对蓝牙服务…")

            if self.demo:
                connect()
            else:
                self.ask("连接前请确认散热条件",
                         f"{target.label}\n{LINK_WARNING}\n即使只检查状态，退出或意外掉线也有此风险。",
                         "确认空闲并连接", connect)

    def report(self, state, message):
        self.state = state
        if state.flow is False:
            self.say("流量未确认正常，泵状态未知。已锁定本次连接的风扇和主灯控制。", True)
        elif not state.controls_ready:
            self.say("没有收到有效的正常流量查询应答，风扇和主灯控制已锁定。", True)
        else:
            self.say(message)

    def on_query(self, *_):
        self.submit(lambda link: link.query(), lambda state: self.report(state, "已读取固件和流量状态。"),
                    "正在查询固件与流量计…")

    def monitor(self):
        if self.device and not self.busy and not self.dialog and not self.closing:
            def update(state):
                if state != self.state:
                    self.report(state, "收到流量状态更新。")
            self.submit(lambda link: link.monitor(), update, None)
        return not self.closing

    def ask(self, title, details, action, accepted):
        self.dialog = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                        text=title, secondary_text=details)
        self.dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        self.dialog.add_button(action, Gtk.ResponseType.ACCEPT)
        self.dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def answer(dialog, response):
            dialog.destroy()
            self.dialog = None
            if response == Gtk.ResponseType.ACCEPT:
                accepted()
            self.refresh()

        self.dialog.connect("response", answer)
        self.refresh()
        self.dialog.present()

    def confirm(self, title, task):
        if self.busy or self.dialog or not self.device:
            return

        def apply():
            self.submit(task, lambda state: self.report(state, "请求已获 GATT 确认，请查看实际设备。"),
                        "正在复核并发送请求…")

        self.ask(title, f"{self.device.label}\n请确认这是你的水冷，已注水且稳定运行，电脑空闲。\n"
                        "将重新核对固件和流量。结果需在实物上确认。", "确认应用", apply)

    def on_fan(self, *_):
        level = self.level()
        self.confirm(f"将外接风扇调整至 {level}%？",
                     lambda link: link.fan(level, confirmed=True))

    def on_light(self, *_):
        mode = self.mode()
        color = None if mode == "off" else self.color.get_text()
        choice = LIGHT_NAMES[MODES.index(mode)]
        title = f"主灯：{choice} {color or ''}？"
        if self.state.compact_mk2:
            title += "\n会先清除当前灯效，中断时可能只完成部分步骤。"
        self.confirm(title, lambda link: link.light(mode, color, confirmed=True))

    def close(self, *_):
        if self.closing:
            return True
        if self.dialog:
            self.dialog.present()
        elif not self.demo and (self.device or self.connecting):
            self.ask("退出会断开蓝牙，可能中断水冷循环", LINK_WARNING, "断开并退出", self.shutdown)
        else:
            self.shutdown()
        return True

    def shutdown(self):
        self.closing = True
        GLib.source_remove(self.timer)
        self.say("正在释放本次蓝牙连接…")
        self.refresh()

        def finish():
            if self.session:
                return self.session.close()

        def finished(future):
            try:
                warning = future.result()
            except Exception:
                warning = "退出时未确认蓝牙连接状态，请核对实物。"
            if warning:
                notice = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                           text=warning, buttons=Gtk.ButtonsType.CLOSE)
                def dismissed(dialog, response):
                    dialog.destroy()
                    self.window.destroy()

                notice.connect("response", dismissed)
                notice.present()
            else:
                self.window.destroy()
            return False

        self.worker.submit(finish).add_done_callback(
            lambda future: GLib.idle_add(finished, future))
        self.worker.shutdown(wait=False)


def run(factory, demo):
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        raise Refused("当前没有图形会话，请在 Ubuntu 桌面启动，或用命令行 scan。")
    app = Gtk.Application(application_id="io.github.revoctl.Linux", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(application):
        application.panel = Panel(application, factory, demo)
        application.panel.window.present()

    app.connect("activate", activate)
    return app.run(["revoctl-linux"])
