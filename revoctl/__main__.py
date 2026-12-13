"""Command-line interface. With no subcommand, open the GTK desktop panel."""

import argparse
import sys

from . import __version__
from .controller import Controller
from .protocol import FAN_LEVELS, MODES, Refused, fan_packet, light_packet


def parser():
    app = argparse.ArgumentParser(
        prog="revoctl-linux", allow_abbrev=False,
        description="非官方机械革命外接水冷面板。默认启动 GTK 桌面端。",
    )
    app.add_argument("--demo", action="store_true", help="纯模拟，完全不访问蓝牙；放在子命令前")
    app.add_argument("--version", action="version", version=__version__)
    sub = app.add_subparsers(dest="command")
    sub.add_parser("gui", help="打开桌面面板")
    sub.add_parser("scan", help="扫描候选设备，不连接")
    for name, label in [
        ("inspect", "连接并检查 GATT 结构，不写入设备特征"),
        ("status", "发送固件和流量查询；不改变输出"),
        ("fan", "调整水冷风扇占空比，不调整泵"),
        ("light", "调整水冷主灯，不改变风扇或水泵"),
    ]:
        part = sub.add_parser(name, help=label, description=label, allow_abbrev=False)
        part.add_argument("id", help="scan 显示的本地设备编号")
        if name == "fan":
            part.add_argument("level", type=int, choices=FAN_LEVELS)
        if name == "light":
            part.add_argument("mode", choices=MODES)
            part.add_argument("color", nargs="?", help="常亮或呼吸时必填，示例 '#33D9C6'")
        if name in ("fan", "light"):
            part.add_argument("--confirm", required=True, action="store_true",
                              help="确认目标是自己的设备，已注水、正在稳定运行，电脑处于空闲状态")
    return app


def controller(demo):
    if demo:
        from .demo import Demo
        return Controller(Demo())
    from .bluez import BlueZ
    return Controller(BlueZ())


def cli(args):
    command = args.command
    print("【模拟模式 · 不访问蓝牙】" if args.demo else "【真实设备 · BlueZ】", flush=True)
    if command == "fan":
        fan_packet(args.level)
    if command == "light":
        light_packet(args.mode, args.color)
    session = controller(args.demo)
    try:
        devices = session.scan()
        if not devices:
            raise Refused("没有扫描到兼容的水冷。请检查供电、蓝牙广播和其他控制程序。")
        if command == "scan":
            for device in devices:
                print(device.label)
            return
        dev = session.connect(args.id)
        print(f"{dev.label}  ·  GATT 结构匹配，尚未核对固件")
        if command == "inspect":
            print("未订阅通知，未写入设备特征。")
            return
        if command == "status":
            state = session.query()
        elif command == "fan":
            state = session.fan(args.level, confirmed=args.confirm)
            print(f"风扇请求 {args.level}% 已获 GATT 确认，不代表实际转速。")
        else:
            state = session.light(args.mode, args.color, confirmed=args.confirm)
            print("主灯请求已获 GATT 确认，实际效果请看设备。")
        print(f"固件 {state.version or '未核验'}  ·  查询时流量计 {state.flow_text}")
        if not state.controls_ready:
            print("未获得正常流量查询应答，风扇和主灯控制已锁定。")
    finally:
        session.close()


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command in (None, "gui"):
            from .ui import run
            return run(lambda: controller(args.demo), args.demo)
        cli(args)
        return 0
    except Refused as error:
        print(f"提示：{error}", file=sys.stderr)
        return 1
    except (ImportError, ValueError):
        print("需要 Python 3.10+、python3-gi 和 GTK 4。也可以试用 --demo scan。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("操作已中断。若正在发送，请核对实际设备。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
