"""Command-line interface. With no subcommand, open the GTK desktop panel."""

import argparse
import sys

from . import __version__
from .controller import Controller, LINK_WARNING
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
        ("status", "查询固件和流量，不发送调节指令"),
        ("fan", "调整水冷风扇占空比，不调整泵"),
        ("light", "调整主灯。紧凑版 Mk2 将先清除当前灯效，中断时可能只完成部分步骤"),
    ]:
        part = sub.add_parser(name, help=label, description=label, allow_abbrev=False,
                              epilog="命令结束、失败或意外掉线时，断开蓝牙可能让水冷停止。")
        part.add_argument("--ack-idle-disconnect", action="store_true",
                          help="实机每次连接前必须确认：" + LINK_WARNING)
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
    if not args.demo and command != "scan":
        if args.ack_idle_disconnect is not True:
            raise Refused(LINK_WARNING + " 如已确认，需为本次命令添加 --ack-idle-disconnect。")
        print("注意：命令结束会断开蓝牙，即使只检查状态也可能中断水冷循环。", file=sys.stderr)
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
        dev = session.connect(args.id, ack_idle_disconnect=args.demo or args.ack_idle_disconnect)
        if args.demo:
            print(f"{dev.label}  ·  模拟 GATT 结构匹配，尚未核对固件")
        else:
            print(f"{dev.label}  ·  蓝牙通信已建立，GATT 结构匹配。泵运行未确认。")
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
        had_link = session.current is not None
        warning = session.close()
        if warning:
            print(f"提示：{warning}", file=sys.stderr)
        elif had_link and not args.demo:
            print("本次蓝牙会话已结束。命令行不保持连接，也未发送启动水泵的指令。")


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
