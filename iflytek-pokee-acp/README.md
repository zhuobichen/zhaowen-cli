# 讯飞录音笔 Pokee USB HID 逆向报告（MVsilicon ACP）

> 结论：**不是厂商私有的神秘协议**。Pokee 的 `MI_04` 是 MVsilicon（MV-SILICON）音频 SoC 家系通用的 **ACP 配置协议**，帧格式与 FIFINE SC3 / AM8 逆向文档一致；本机已实测读到固件版本与系统音频块。
>
> 但 ACP 是**音频编解码器配置**协议，**没有读取录音文件/存储或控制录音启停的接口**。Pokee 未暴露 U 盘/MTP，录音文件要通过讯飞 App / 云端 / Wi-Fi 快传访问，不能靠这条 HID 读出来。

## 1. 设备枚举

在 Windows 上（`Get-PnpDevice`）：

```
USB\VID_1237&PID_17B8\20190808          USB Composite Device
├─ MI_00  MEDIA      Newmine              USB Audio（麦克风 + 扬声器）
├─ MI_03  HIDClass   USB 输入设备         HID Consumer Control
└─ MI_04  HIDClass   USB 输入设备         HID Vendor-defined（ACP）
```

USB 描述符：

| 项 | 值 |
|---|---|
| VID / PID | `0x1237 / 0x17B8` |
| 产品字符串 | `Newmine` |
| 厂商字符串 | `MV-SILICON` |
| 序列号 | `20190808` |

> `Newmine` 是 USB 产品字符串，不是“纽曼录音笔”；厂商描述符 `MV-SILICON` 才是指向 MVsilicon 芯片家系的线索。

HID 接口能力（`HidP_GetCaps`）：

| 接口 | Usage Page / Usage | Input | Output | Feature | 用途 |
|---|---|---:|---:|---:|---|
| `MI_03` | `0x000C / 0x0001`（Consumer） | 2 字节 | 0 | 0 | 音量/媒体等标准按键（8 个单 bit usage） |
| `MI_04` | `0xFF00 / 0x55AA`（Vendor） | 257 字节 | 257 字节 | 9 字节 | **ACP 配置通道** |

`MI_04` 的 read Feature 报告返回：

```text
00 00 01 00 03 04 00 08 00
```

> 同类 AM8 逆向文档记录正常 Feature 报告为 `00 01 00 03 04 00 08 00`（8 字节）；本机多出的首字节是 Report ID `00`，与 257 字节含 report ID 的约定一致。

## 2. 协议判定：MVsilicon ACP

参考资料（均为 MVsilicon 芯片家系）：

- [`dank0i/sc3`](https://github.com/dank0i/sc3)：FIFINE SC3 的 ACP 协议完整文档与 `tools/acp.py`
- [`Austrum-lab/fifine-am8`](https://github.com/Austrum-lab/fifine-am8)：FIFINE AM8 的 vendor HID 协议记录
- [`leadercxn/bp1048_sdk_v0.1.12`](https://github.com/leadercxn/bp1048_sdk_v0.1.12)：MVsilicon BP10xx SDK

ACP 帧：

```text
TX: A5 5A [CTRL] [LEN] [body ...] 16     LEN = 0 表示读
RX: A5 5A [CTRL] [LEN] [body ...] 16
```

`MI_04` 的 Report ID 为 0，257 字节报告布局：

```text
buf[0]      = 0x00              Report ID
buf[1..]    = ACP 帧            从 buf[1] 开始
buf[257..]  = 0x00 填充（可选）
```

Windows 传输：

- 发送：`HidD_SetOutputReport(handle, buf, 257)`（等价 hidapi `hid_write`）
- 接收：`HidD_GetInputReport(handle, buf, 257)`（等价 hidapi `hid_get_input_report`）

### 两个必须遵守的实测行为

1. **`HidD_GetInputReport` 可能返回上一条缓存回复**。设备对未实现控制不回应时，会重复旧回包。必须校验 `frame[0]==0xA5`、`frame[1]==0x5A`、`frame[2]==CTRL`，否则会把死控制误判为活。
2. **读请求需要重试**。社区实测 delay 10ms / retries 4 最稳；`0x05`、`0x0A`~`0x0D` 在本机多次重试均为 stale cached reply（= 未实现/无响应）。

## 3. 本机实测（只读，白名单系统块）

对 `MI_04` 发送 `LEN=0` 的只读请求，结果如下（原始 body 为十六进制）：

| CTRL | 名称（按 MVsilicon 家系文档） | 结果 |
|---|---|---|
| `0x00` | Firmware version | ✅ `42 00 04 01 02 26 00 02 11 02 02 42 35 01` |
| `0x01` | System control | ✅ `ff 00 00 00 00 00 01 07 00 01 00 00 00 00 00 00 01` |
| `0x02` | RAM / MIPS stats | ✅ `ff 78 00 35 00 00 f0 00 00 01 00 00`（会随音频变化） |
| `0x03` | PGA0（模拟输入前端） | ✅ `ff 00 00 00 00 01 00 01 00 0e 00 0e 00` |
| `0x04` | ADC0 | ✅ `ff 03 00 00 00 00 10 00 10 07 00 00 00 00 00 05 00 00 00 01 00` |
| `0x05` | AGC0 | ❌ 无回复（stale） |
| `0x06` | PGA1 | ✅ `ff 00 00 01 00 01 00 19 00` |
| `0x07` | ADC1（麦克风数字音量） | ✅ `ff 03 00 00 00 00 10 00 10 07 00 00 00 00 00 05 00 00 00 01 00` |
| `0x08` | AGC1 | ✅ `ff 00 00 00 00 00 00 00 00 00 00 00 00 0a 00 0a 00 0a 00 0a 00 00 00 05 00 00 00 00 00` |
| `0x09` | DAC0（耳机/扬声器） | ✅ `ff 03 00 07 00 00 00 00 10 00 10 00 00 03 00 00 00 00 00 00 00 00 00 05 00 00 00 00 00` |
| `0x0A`~`0x0D` | DAC1 / I2S / SPDIF / GPIO（家系文档） | ❌ 无回复（stale） |

> 这些块的含义来自同芯片家系文档（SC3/AM8）；本机已确认的仅是“能读、字节形状和家系一致”，**未做写测试、未验证每个字节语义**。
> `0x00` 的回复与 AM8/SC3 文档结构一致（首字节 `0x42`、版本块长度 14），是本机属于 MVsilicon ACP 家系的确凿证据。

## 4. 关键限制：这条 HID 读不到录音文件

从参考项目与本次实测可以确定：

- **ACP 空间是音频编解码器配置**（固件版本、系统时钟、PGA/ADC/AGC/DAC、效果节点等），不包含文件系统、存储块或录音文件读取命令。
- SC3 文档明确写了 "**No memory read primitive**"；AM8 文档也写了 "**There is no flash or memory read over ACP, HID or vendor requests**"。
- 本机设备**没有**暴露 USB Mass Storage、MTP/WPD 或可移动卷；Windows 只能看到音频 + HID。
- 因此**不能通过 MI_04 直接导出/读取/删除录音文件，也不能直接控制录音启停**（录音笔的录音/同步走设备固件、手机 App、Wi-Fi/蓝牙、云端）。
- 录音文件目前可行的访问路径仍是：讯飞录音笔 App / `cloud.iflyrecorder.com`（本次已用 `recording-assistant-prod` 技能读到云端录音列表）。

## 5. 安全红线（不要越过）

以下来自 MVsilicon 逆向资料，**本脚本全部不发送**：

- ❌ **不要发 Feature 报告写**：AM8 家系中 `SET_REPORT(Feature)` 首字节 `0xAA`（或 `0x55`）会触发进入 flash bootloader。**本工具不调用任何 SetFeature。**
- ❌ **不要发 ACP 控制 `0xFE`**：OTA / flashboot 触发（厂家 SDK 里是一去不回）。
- ❌ **不要发 `0xFB` / `0xFD`**：厂家源码里有未检查长度 / 会被当成越界节点。
- ❌ **不要读/写效果节点 `0x80` 以上**（尤其 `0xB7+`）：SC3 上越界读会让 ACP 通道卡死到重插；本机 Pokee 的节点数未确认，**本工具完全不触碰节点**。
- ❌ **不要做写测试**：ACP 写入会落到实时寄存器；虽然断电可回滚，但这次目的只是读取，不冒险。

本脚本只允许 9 个系统读控制：`0x00 0x01 0x02 0x03 0x04 0x06 0x07 0x08 0x09`（全部 `LEN=0`）。

## 6. 脚本用法

`acp_client.py` 是 **Windows + Python 3.9+ 标准库** 独立脚本（只用 ctypes，不需要 pip 装 hidapi）：

```powershell
# 列出匹配的设备接口路径
python acp_client.py --list

# 读取固件版本
python acp_client.py --read 0x00

# 读取所有已确认的系统块
python acp_client.py --dump
```

输出示例：

```text
0x00 firmware version: len=14 body=42 00 04 01 02 26 00 02 11 02 02 42 35 01
  frame=00 a5 5a 00 0e 42 00 04 01 02 26 00 02 11 02 02 42 35 01 16
```

脚本行为：

- 从注册表 `HKLM\SYSTEM\CurrentControlSet\Control\DeviceClasses\{4d1e55b2-...}` 找 `VID_1237&PID_17B8` 的 MI_04 设备接口路径
- 校验 VID/PID、UsagePage `0xFF00`/Usage `0x55AA`、报告长度 257
- 只发 `LEN=0` 读请求，校验回包 CTRL 与帧尾 `0x16`
- 10ms 间隔、4 次重试；无合法回包输出 `NO REPLY`
- 无任何写接口、无 SetFeature、无节点访问

## 7. 没能做的事 / 下一步

- 没做写命令测试（改增益、静音等），因此**没有验证写入语义**；要安全验证的话可以在单参数节点读写上做小步实验，但需要先确认本机 Pokee 的节点表和容量，避免越界。
- 录音文件不在 HID/ACP 里：要看文件只能走讯飞 App / 云端 / Wi-Fi 快传；本仓库只提供 USB HID 协议层。
- 若要继续深入，推荐方向是抓手机 App 与设备之间的 Wi-Fi/蓝牙协议，或看讯飞官方开放平台是否有设备文件接口；不是继续挖 ACP 节点。

## 8. 参考

- [dank0i/sc3 — ACP protocol](https://github.com/dank0i/sc3/blob/master/docs/acp-protocol.md)（SC3 逆向，最完整的 ACP 文档与安全约束）
- [dank0i/sc3 — tools/acp.py](https://github.com/dank0i/sc3/blob/master/tools/acp.py)（ACP 客户端参考实现）
- [Austrum-lab/fifine-am8 — PROTOCOL.md](https://github.com/Austrum-lab/fifine-am8/blob/main/PROTOCOL.md)（AM8 同芯片家系，Feature 报告/启动器说明）
- [leadercxn/bp1048_sdk_v0.1.12](https://github.com/leadercxn/bp1048_sdk_v0.1.12)（MVsilicon BP10xx SDK）

---

*生成于 2026-12-15；设备：讯飞录音笔 Pokee（USB 复合设备 `VID_1237&PID_17B8`，序列号 `20190808`）*
