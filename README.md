# scpikit · 仪器驱动与数据链路

用 Python 把「仪器控制 → 波形采集 → 特征提取 → 数据落盘」串成一条可自动、可复现、
可回放的链路。**零第三方依赖**,标准库即可打通 LAN 与 USB 两条通道。

本仓库发布的是项目《AI 自主实验平台:智能体驱动的模拟电路探索》中**技术性最强的那部分**
——仪器驱动与数据处理。实验编排、评测方案与课题组内部材料不在本仓库内。

**当前覆盖**:RIGOL MHO954 示波器(USB USBTMC / LAN raw socket 双通道)、
波形特征提取、CSV.gz 数据仓库。
**尚未覆盖**:信号发生器、程控电源(型号待定)。

## 快速开始

不需要安装任何依赖,Python 3.10+ 即可。

```bash
# 1) 全链路自检:不需要硬件
python3 scripts/scope_probe.py --fake --capture

# 2) 连真机(USB)
python3 scripts/scope_probe.py --usb /dev/usbtmc1 --capture --freq 1000

# 3) 连真机(LAN)
python3 scripts/scope_probe.py --lan 192.168.1.50 --capture --freq 1000

# 4) 不知道示波器 IP 时先扫网段
python3 scripts/scope_probe.py --scan 192.168.1.

# 5) 跑测试(33 个用例,全部跑在假示波器上)
python3 -m unittest discover -s tests -v
```

`--capture` 打印一行 trial 摘要 —— 人只需要看见"有数据在出来",原始采样点交给程序:

```
[trial] ch=1,2 scale=0.5V/div tb=0.001s/div depth=100000 fs=10.000MSa/s pts=100000 \
  | gain=4.0000 (+12.04dB) phase=+0.0deg THD=0.00% Vin=200.0mVpk Vout=800.0mVpk | valid | 0.11s
```

## 目录

```
src/scpikit/
  errors.py                     统一异常(每个都带一句可读的原因)
  waveform.py                   与型号无关的波形数据结构:Waveform / Preamble
  features.py                   单频投影、增益/相位/THD、削顶判定、−3 dB 点
  store.py                      CSV.gz + manifest.jsonl 数据仓库与回放读取

  transport/                    ← 一次 SCPI 会话
    base.py                     write / query / query_block、IEEE 488.2 块解析、显式超时
    tcp.py                      LAN raw socket(5555)+ 网段扫描找仪器
    usbtmc.py                   USB USBTMC(/dev/usbtmcN),绕开 select 失效的坑

  instruments/                  ← 一类设备一个子目录,一个型号一个适配器文件
    base.py                     Identity 与 Instrument 最小契约
    scope/                      ★ 示波器相关的一切都在这里
      mho954.py                 RIGOL MHO954 驱动
      fake.py                   假示波器:指令级行为仿真,支撑无硬件开发与 CI
      probe.py                  命令行探针
      scpi_notes.md             本型号的指令清单与坑

scripts/scope_probe.py          免安装的运行入口
tests/test_scpikit.py           33 个用例
```

**换一台示波器**只在 `instruments/scope/` 里加一个型号适配器文件,不动其他任何地方。

## 设计约束(每条都对应一个踩过的坑)

1. **禁用 AUToscale。** 自动量程在不同 trial 之间会选不同垂直档,量化误差随之变化,
   实验之间就不可比。所有设置**回读校验**,不符立即抛 `SettingMismatch`。
2. **采样率与存储深度显式设定。** 「4 GSa/s + 默认 10 kpts」的窗口只有 2.5 µs,
   装不下一个 kHz 周期。实际跑 1~50 MSa/s、10k~200k 点。
3. **12 bit 必须按 WORD(16 bit)读波形**,用 BYTE 白丢 4 bit。
4. **时间轴回读** `:WAVeform:XINCrement?` / `XORigin?`,禁止硬编码。
5. **触发要轮询** `:TRIGger:STATus?` 再读波形。发完 `:SINGle` 立刻读,拿到的是上一轮
   的旧数据 —— 而且看起来完全正常,是最难发现的错。
6. **削顶/激励过弱判为无效**,不静默返回数据。削顶后的波形依然"像"正弦,但增益偏低,
   智能体会把它当成真实规律学下去,而且自洽。
7. **RAW 模式分块读取。** 一次读满存储深度会撑爆缓冲区并让仪器超时。

## LAN 还是 USB

两条通道都实现,共用一个 `BaseTransport` 抽象,切换只是一行配置。
**生产用 LAN,台架调试用 USB。**

| | LAN raw socket | USB USBTMC |
|---|---|---|
| 物理层上限 | 10/100 Base-T(LXI-C),约 11 MB/s | USB 2.0 HS,480 Mbps,约 35 MB/s |
| 依赖 | 无 | 内核 `usbtmc` 驱动 + udev 规则 |
| 断线恢复 | `connect` 重连即可 | 驱动可能进脏状态,**需拔插线** |
| 远程 / 无人值守 | ✅ 可远程重启仪器 | ❌ 必须物理接近 |
| 多仪器组网 | 一台交换机全接上 | 需 USB hub,多套驱动 |

**注意:USB 的物理带宽更高,LAN 的优势不在速度,而在可靠性与拓扑。**
本项目单次传输约 200 KB,两条通道都是毫秒级,速度都不构成瓶颈 ——
等待触发与电路稳定在 100 ms~1 s 量级。

### USB 通道的两个坑

1. **`select()` 在 usbtmc 上不可靠。** 实测 `select([fd], 3s)` 报不可读,而同期
   `cat` 立刻拿到回包。实现改为**常驻读线程 + 阻塞 read**,主线程带超时地从队列取。
2. **读操作被强杀会污染设备状态。** 用 `timeout` 砍掉 `cat` 之后,后续查询连续失声。
   所以正常路径上绝不强杀,并在换 trial 前 `drain()`。

首次使用需要放开节点权限:

```bash
echo 'SUBSYSTEM=="usbmisc", KERNEL=="usbtmc*", MODE="0666"' \
  | sudo tee /etc/udev/rules.d/99-usbtmc.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

## 作为库使用

```python
from scpikit.instruments.scope.mho954 import RigolMHO
from scpikit.transport import TcpTransport
from scpikit.features import measure_gain

with TcpTransport("192.168.1.50") as transport:
    scope = RigolMHO(transport)
    print(scope.identify().raw)

    scope.configure_for_measurement(
        channels=(1, 2), vertical_scale=0.5, timebase_scale=1e-3, memory_depth=100_000
    )
    scope.single_capture(timeout=5.0)

    vin, vout = scope.read_waveform(1, raw=True), scope.read_waveform(2, raw=True)
    m = measure_gain(vin, vout, freq_hz=1_000.0)
    print(m.gain, m.gain_db, m.valid, m.invalid_reason)
```

## 状态

驱动与数据处理已可独立使用;实验编排、任务队列、回放 CLI 与评测支持仍在开发。
信号源与程控电源的驱动待型号确定后按同一结构补入 `instruments/`。
## 许可证

[MIT](LICENSE) © 2026 Littlebanbrick
