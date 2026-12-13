# Revoctl Linux

机械革命笔记本外接水冷的非官方 Linux 控制面板。先做水冷这一件事：用 BlueZ 找设备，检查蓝牙服务，查询固件与流量，再分别调整外接风扇和主灯。提供中文 GTK 4 桌面端和命令行。

**实验版，尚未验证实物兼容性。** 已通过模拟设备、独立 D-Bus 和桌面交互测试。真实蓝牙扫描未找到匹配设备，未验证真机握手、风扇响应、灯效或断开后的行为。不要依赖它为高负载任务提供散热保护。

![桌面端模拟模式：设备、固件、流量和编号均为虚构测试数据](docs/demo.png)

## 先试一下

Ubuntu 桌面推荐使用系统 Python 3.10+。已有依赖时不需要安装程序、注册后台服务或使用管理员权限运行。

```bash
git clone https://github.com/Yiran-yetuser/revoctl-linux.git
cd revoctl-linux
./revoctl-linux --demo          # 纯模拟面板，不访问蓝牙
./revoctl-linux --demo scan     # 没有图形桌面也能试
```

真实设备依赖 BlueZ、系统 D-Bus 和 PyGObject；桌面端另需 GTK 4。若 Ubuntu 缺少依赖，可按需安装：

```bash
sudo apt install bluez python3-gi gir1.2-gtk-4.0
```

程序直接在项目目录中运行。用普通用户启动，不要把蓝牙权限问题绕成 root 运行。

## 连接自己的设备

仅在水路已注水、设备稳定运行、电脑空闲时测试。不要在训练或游戏期间试调。先确认没有其他程序在控制同一台水冷。

1. 运行 `./revoctl-linux`。点击「扫描水冷」，从列表中选择自己的设备，核对型号和本地编号。有多个同型号设备且无法区分时，请勿连接。
2. 点击「连接」。此时只检查 GATT 服务结构，不写入设备特征。不会接管已有连接。
3. 点击「读取状态」。这一步会订阅通知，**向设备写入两条查询请求**，分别读取固件和流量状态，不改变风扇、主灯或水泵。
4. 选择风扇档位或主灯效果，点击对应的「应用」按钮并再次确认。程序会重新检查固件和流量。风扇只允许 60%、80%、100% 三个非零占空比；主灯支持常亮、呼吸、关闭及自定义 RGB。
5. 点击「断开」或关闭窗口。程序只释放本次会话，不发送停机、复位或恢复默认值的命令。不同固件可能在断连时自行改变行为，请观察实物。

界面显示的是**目标值**。GATT 确认只说明写请求获得响应，不说明风扇实际转速或灯光已经变化。流量计只有状态位，不是流速、泵速或水温。没有收到有效的正常流量查询回复时禁止调风扇；流量未知时只允许已完成固件核对的主灯操作。明确的流量异常会锁定两类控制。

### 兼容范围与限制

仅考虑下面两个候选组合。版本字符串是基于公开协议整理的保守假设，不是已测机型清单。

| BlueZ 原始设备名（严格匹配） | 预期固件回复 |
| --- | --- |
| `CoolingSystem LCT21001` | `CoolingSystem FW V1.0.1.7` |
| `CoolingSystem LCT22002` | `CoolingSystem FW V2.0.0.4` |

- 还必须有唯一的主 Nordic UART 服务、同一服务下支持有应答写入和通知的指定特征。仅靠名称、可编辑别名、品牌或通用 UART 服务不足以启用控制。上述检查不是加密认证，请自行确认设备归属。
- 不支持开启停用中的装置、停泵、修改泵电压、注水、清配对、固件操作、风扇灯分区、笔记本内置风扇、功耗或 EC 寄存器。程序不主动配对，不自动恢复设定，也不在后台重连。
- 设备编号是 BlueZ 本地对象路径的短摘要，用于本机选择，不是序列号，可能随地址变化。程序不持久化设备信息，不访问互联网。分享实测截图前请遮住设备编号及任何地址。
- 扫描不到设备时，检查系统蓝牙是否已开启、是否只有一个启用中的适配器、水冷是否在广播、是否被其他控制端占用。其他型号或固件被拒绝时，请勿绕过校验。

## 命令行

每条命令重新扫描并在结束时释放自己建立的连接。以下为**纯模拟**示例，`--demo` 必须放在子命令前。真实模式请去掉它并使用本机的 `scan` 结果，先检查再查询。

```bash
./revoctl-linux --demo scan
ID=04a0ef2e0a   # 仅为本项目的模拟设备编号
./revoctl-linux --demo inspect "$ID"                  # 只检查服务
./revoctl-linux --demo status "$ID"                   # 写入查询请求
./revoctl-linux --demo fan "$ID" 80 --confirm
./revoctl-linux --demo light "$ID" static '#62E5CC' --confirm
./revoctl-linux --demo light "$ID" breathe '#876AFF' --confirm
./revoctl-linux --demo light "$ID" off --confirm     # 只关主灯
```

真实控制必须明确提供 `--confirm`。如果报告超时或结果未知，先查看实物，不要连续重发。

## 测试

```bash
/usr/bin/python3 -B -m unittest discover -v
```

完整测试另需 `xvfb`、`xauth`、`dbus-daemon`、`python3-dbus` 和 GTK 4。下面的测试不连接实物：用私有总线模拟 BlueZ，通过实际启动脚本检查命令、通知和清理；另在虚拟显示器里点击 GTK 控件。

```bash
xvfb-run -a env GDK_BACKEND=x11 GSK_RENDERER=cairo LIBGL_ALWAYS_SOFTWARE=1 \
  REVOCTL_UI_TEST=1 REVOCTL_BUS_TEST=1 \
  /usr/bin/python3 -B -Wignore::DeprecationWarning -m unittest discover -v
```

## 参考与归属

- 功能设计参考 [Astral Memory 的 RevoHelper（MIT）](https://github.com/AstralMemory/RevoHelper/tree/3016b6343101f0c0a95a47dce5ec50b0124bec44)。该版本通过 Windows OEM 服务控制水冷，本项目独立实现 Linux 蓝牙路径，没有移植其服务、代码或界面素材。
- 蓝牙互操作依据：[Chocapikk 的 Uniwill LCT 协议记录](https://gist.github.com/Chocapikk/0baa8e68b87f8ed0873c39504184ebc6)，另对照了 [XMG Oasis Watercooler](https://github.com/deadtrickster/xmg-oasis-watercooler) 的公开实现。社区协议记录不是厂商兼容承诺。
- BlueZ D-Bus 接口：[Adapter](https://bluez.readthedocs.io/en/latest/adapter-api/)、[Device](https://bluez.readthedocs.io/en/latest/device-api/)、[GATT](https://bluez.readthedocs.io/en/latest/gatt-api/)。

本项目与机械革命、Uniwill 及参考项目均无官方关联。参考项目的许可仅适用于各自项目，本仓库目前未指定再分发许可。
