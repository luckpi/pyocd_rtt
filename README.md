# pyocd_rtt_udp

通过 pyOCD 调试探针连接 MCU，读取 RTT (Real-Time Transfer) 日志输出，并通过 UDP 双向转发。

```
MCU  ──RTT up──▶  pyocd_rtt_udp  ──UDP──▶  客户端
MCU  ◀─RTT down──  pyocd_rtt_udp  ◀─UDP──  客户端
```

## 安装

```bash
pip install pyocd textual
```

## 配置

编辑 `config.json`：

```json
{
    "probe": {
        "unique_id": null,          // 探针序列号 (null=自动)
        "target_override": null,    // MCU 型号 (null=自动, 如 "stm32f407vg")
        "frequency": 4000000        // SWD 时钟频率
    },
    "rtt": {
        "channel_index": 0,         // RTT 通道索引
        "rtt_address": null,        // RTT 控制块地址 (null=自动搜索)
        "rtt_search_size": null,    // 搜索范围 (null=整个 RAM)
        "poll_interval_ms": 1       // 轮询间隔
    },
    "udp": {
        "host": "127.0.0.1",        // 目标 IP
        "local_port": 9998,         // 本机绑定端口 (收数据)
        "target_port": 9999         // 远程目标端口 (发数据)
    }
}
```

配置值支持十六进制字符串，如 `"rtt_address": "0x20000000"`。

## 运行

```bash
python pyocd_rtt_udp.py
```

## TUI 界面

```
┌─ pyOCD RTT → UDP Forwarder ──────────────────────────┐
│ ● Connected  |  STM32F407  |  ch0(4096B)  |  :9998↔127.0.0.1:9999 │
│ RTT: ↑12.3KB 1.2KB/s  │  UDP: ↑12.3KB 1.2KB/s  │  Pkts: 1234 │
├──────────────────────────────────────────────────────┤
│ [10:30:01] Target: STM32F407VG                        │
│ [10:30:02] RTT channel: terminal(4096B)               │
│ Hello from MCU                                        │
│ Sensor value: 42                                      │
├──────────────────────────────────────────────────────┤
│ q:Quit  i:Toggle Display  t:Select Target  c:Connect/Disconnect │
└──────────────────────────────────────────────────────┘
```

## 快捷键

| 键 | 功能 |
|----|------|
| `q` | 退出 |
| `i` | 切换显示模式: [In+Out] → [Out] → [In] → [Off] |
| `t` | 选择目标 MCU 型号 |
| `c` | 连接 / 断开 |

## 显示模式

| 模式 | RTT 输出 (MCU→UDP) | UDP 输入 |
|------|:---:|:---:|
| `[In+Out]` | 显示 | 显示 |
| `[Out]` | 显示 | 隐藏 |
| `[In]` | 隐藏 | 显示 |
| `[Off]` (默认) | 隐藏 | 隐藏 |

数据转发不受显示模式影响，双向始终工作。

## 状态栏统计

| 指标 | 含义 |
|------|------|
| `RTT ↑` | 从 MCU 读取的字节及速率 |
| `RTT ↓` | 写入 MCU down-channel 的字节及速率 |
| `UDP ↑` | 发出的 UDP 字节及速率 |
| `UDP ↓` | 收到的 UDP 字节及速率 |
| `Pkts` | 收发包计数 |

## 断开保护

MCU 未连接或连接断开时，UDP 端口仍保持监听。收到数据自动回复 `MCU not connected\n`，并记录在日志中。

## 查看可用目标

```bash
pyocd list --targets
```
