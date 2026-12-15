# 台架使用说明(给智能体)

**读者是智能体,不是人。** 人看的版本是 `README.md`(英文)和 `docs/` 其余三份。
本文件的目标只有一个:让做实验的智能体**不必读仪器手册**就能操作这台台架,
并且知道哪些能力必须自己发原始指令、发之前要过什么检查。

阅读顺序:§2 连接 → §3 跑一次试验 → §4 读结果 → §6 失败怎么办。
**§8 不要跳过** —— 自动接口覆盖不到的功能(典型例子:示波器内部的 FFT 数学运算)
只能走原始指令,而那有固定规程。

---

## 1. 台架上有哪些仪器

| 角色 | 型号 | 端口 | 指令方言 |
|---|---|---|---|
| 示波器 | RIGOL MHO954 | 5555 | RIGOL 标准 SCPI |
| 信号发生器 | Siglent SDG3162X | 5025 | **Siglent 键值对**(逗号分隔,不是 SCPI 风格) |
| 直流电源 | RIGOL DP2031 | 5555 | RIGOL 标准 SCPI,通道名 `CH1/CH2/CH3` |

- **只有 LAN raw socket。** 不用 VISA、不用 USB(USBTMC 实测不可用,已从代码删除)。
- **地址每次都现找,不要写死。** 台架路由器按 DHCP 分配地址:仪器断电重连、租约到期、
  换路由器,IP 都会变。(写死地址迟早指到空处 —— 或者更糟,指到另一台仪器上。)
  示波器和电源**都在 5555 端口上答话**,所以角色只能靠 `*IDN?` 里的型号认,
  不能靠 IP、也不能靠端口。
- 单条指令往返**约 96 ms**(曾测到 30 ms,后来退化)。**指令条数比指令内容更值钱**:
  能用一条链式设置做完的,不要拆成十条。波形传输另行计算,约 0.5 MB/s。
- 台架路由器**没有外网**。不要尝试联网装包。

---

## 2. 怎么连上

**先找仪器,再连接。** 发现用 `scpikit.discover`:扫网段、按 `*IDN?` 的型号归类。

```python
import sys; sys.path.insert(0, "src")

from scpikit.discover import resolve_bench, discover
from scpikit.transport import TcpTransport
from scpikit.instruments.scope.mho954 import RigolMHO
from scpikit.instruments.generator.sdg3162x import Sdg3162X
from scpikit.instruments.psu.dp2031 import Dp2031
from scpikit.bench import Bench, Budget, TrialConfig, Stimulus, Acquisition, Bias
from scpikit.store import WaveformStore, channel_stats

# "auto" = 扫网段按型号认角色;也可写死 "192.168.1.2" 或 "192.168.1.2:5555" 覆盖
addresses, found = resolve_bench(
    {"scope": "auto", "generator": "auto", "psu": "auto"},
    subnet="192.168.1.",
)
for endpoint in found.endpoints:                      # 找到了什么,先说清楚
    print(endpoint.role, endpoint.address, endpoint.model, endpoint.serial)

bench = Bench(
    RigolMHO(TcpTransport(*addresses["scope"])),
    Sdg3162X(TcpTransport(*addresses["generator"])),
    Dp2031(TcpTransport(*addresses["psu"])) if "psu" in addresses else None,
    WaveformStore("data/trials"),
    budget=Budget(max_trials=50, max_wallclock_s=1800),
)
bench.scope.drain_errors()          # 启动先清历史错误
```

发现接口:

| 调用 | 作用 |
|---|---|
| `discover(subnet="192.168.1.")` | 扫 `/24`,返回 `Discovery`(含 `endpoints`、`for_role()`、`summary()`) |
| `found.require("scope")` | 取指定角色的 `Endpoint`;缺台就抛 `AfeLabError` 并说明怎么办 |
| `resolve_bench({...})` | 把 `auto` / `IP` / `""` 一次解析成 `{role: (host, port)}`,只扫一遍 |
| `probe(host, port)` | 单点探测:发一句 `*IDN?`,答了才返回 `Endpoint` |

命令行:上架前先跑 `python3 scripts/find_bench.py` 看谁在哪个地址上答话
(退出码 0 = 三台齐全,1 = 缺台,2 = 一台都没有)。

**再过一次只读体检**,确认三台都好、错误队列干净、有没有人正占着台架:

```bash
python3 scripts/bench_probe.py            # 只读:不改参数、不开输出、不启动采集
```

```python
from scpikit.diagnostics import bench_health
report = bench_health(bench.scope, bench.generator, bench.psu)
report.ok, report.busy, report.problems   # 能不能用 / 有人在用 / 有故障
```

`report.busy` 为真表示**有输出还开着**(有人在用台架)。那不是故障,但意味着
你现在跑 `run_trial` 会关掉别人的输出 —— 先等它空下来。体检本身
**发出的每一条指令都是查询**,不会改动任何状态。

**没有硬件时用假仪器**,接口一模一样(彩排、写代码、跑测试都用它):

```python
from scpikit.instruments.scope.fake import FakeRigolTransport
from scpikit.instruments.generator.fake import FakeSdg3162X
from scpikit.instruments.psu.fake import FakeDp2031
```

`Bench` 的属性:`bench.scope` / `bench.generator` / `bench.psu` / `bench.store` / `bench.budget`。

---

## 3. 跑一次试验:只用一个入口

```python
record = bench.run_trial(TrialConfig(
    stimulus=Stimulus(freq_hz=1_000, amplitude_vpp=0.2),      # 幅度单位是 Vpp
    acquisition=Acquisition(channels=(1, 2), memory_depth=10_000),
    bias=Bias(channel=1, voltage=3.3, current=0.1),           # 不用就置 None
    hardware={"gain_code": 4, "filter_code": 2},              # 电路侧参数,只记录
))
```

`run_trial` 内部顺序是固定的,你不需要自己拼:

```
校验配置 → 记仪器快照 → 设电源(先限流再电压再开输出) → 设激励并开输出
→ 配示波器 → 采集 → 读两路波形 → 算特征与有效性 → 落盘
→ finally:无条件关闭发生器与电源输出
```

三个入口:

| 调用 | 作用 | 会不会测量 |
|---|---|---|
| `bench.run_trial(config)` | 全套:设参数 → 采集 → 判定 → 记录 | 会 |
| `bench.apply_config(config, enable_output=False)` | 只设参数、不测量,返回实际生效快照 | **不会** |
| `bench.config_space()` | 返回可调参数与范围(白名单) | 不会 |

`apply_config(..., enable_output=False)` 在**接线不明时用** —— 它不打开任何输出。

### 3.1 配置字段与单位

| 字段 | 类型 | 范围 / 取值 | 说明 |
|---|---|---|---|
| `stimulus.freq_hz` | float | 1e-3 ~ 1.6e8 | Hz |
| `stimulus.amplitude_vpp` | float | 0.002 ~ 20 | **Vpp(峰峰值)**,不是峰值,不是 RMS |
| `stimulus.offset_v` | float | −10 ~ 10 | V,直流偏置 |
| `stimulus.channel` | int | 1 或 2 | 激励从发生器哪一路出 |
| `stimulus.mirror_channel` | int \| None | 1 或 2,且 ≠ channel | 同一激励**同时**送第二路输出;自环验证用(此时增益应 ≈ 1.000) |
| `acquisition.channels` | (int, int) | 1~4,两个**不同**通道 | `(输入, 输出)` 顺序;**增益 = 第二路 / 第一路** |
| `acquisition.memory_depth` | int | 仅 `1000/1e4/1e5/1e6/1e7/2.5e7/5e7/1e8` | 非档位值会自动**向上**吸附 |
| `acquisition.vertical_scale` | float \| None | > 0 | V/div;None → 按激励幅度自动选 |
| `acquisition.timebase` | float \| None | > 0 | s/div;None → 自动(见下方约束) |
| `acquisition.raw` | bool | 默认 True | True 读全部存储深度;False 只读屏幕约 1 k 点 |
| `bias.channel` | int | 1 / 2 / 3 | 电源通道 |
| `bias.voltage` | float | −32 ~ 32 | V,越界由设备拒绝(`-222`) |
| `bias.current` | float | > 0 | **限流**,不允许 0 —— 限流是保护手段 |
| `hardware` | dict | 任意 | 电路侧参数(增益档、滤波档…)。**本层不执行,只原样记录** |
| `note` | str | 任意 | 自由文本 |

**时基与存储深度的硬约束(易错):**

```
采样率 = 存储深度 / (10 格 × 时基)          双通道上限 2 GSa/s
```

例如 25 Mpts 配 1 kHz:按"约 10 个周期"取 1 ms/div,采样率会算出 **2.5 GSa/s** —— 超上限。
这种组合 `validate()` 会直接抛 `ConfigRejected` 并告诉你该怎么改。
`timebase=None` 时由 `bench.timebase_for(freq, depth)` 自动取
"窗口时基"与"采样率时基"的较大者(25 Mpts @ 1 kHz → 2 ms/div → 1.25 GSa/s)。

**校验在代码里。** 越界配置抛 `ConfigRejected`,报错里带合法范围,
**且不消耗实验预算**(它没有真的做过一次实验)。

---

## 4. 读结果:`TrialRecord`

| 字段 | 含义 |
|---|---|
| `trial_id` / `index` / `exp_id` | 标识 |
| `started_at` / `ended_at` / `duration_s` | 墙钟时间与单次耗时 |
| `config` | 本次配置(规范化后,含 `hardware`) |
| `instrument` | 仪器快照:改动前一份;实际生效的在 `instrument["applied"]` |
| `features` | 特征与判定(见 §5) |
| `valid` / `invalid_reason` | **有效性判定,先看这个** |
| `files` | 落盘文件(相对 store 根) |
| `note` | 备注 |

**先看 `valid`。** `valid=False` 时 `features` 里的数字**依然存在**,但不要用它下结论。

### 4.1 `features` 里的量

| 键 | 单位 | 说明 |
|---|---|---|
| `freq_hz` | Hz | 计算所用的基波频率(即配置里的 `stimulus.freq_hz`) |
| `gain` / `gain_db` | — / dB | 输出基波 ÷ 输入基波 |
| `phase_deg` | 度 | 输出相对输入的相位,−180~180 |
| `input_amplitude_v` / `output_amplitude_v` | **V(峰值)** | 单频投影得到的幅度 |
| `input_rms_v` / `output_rms_v` | V | 含直流的有效值 |
| `output_dc_v` | V | 输出的直流分量(均值) |
| `thd_percent` | % | 相对基波的总谐波失真(2~4 次) |
| `clip_top` / `clip_bottom` | 比例 | 撞到量程边界(顶/底)的样本占比 |
| `flat_top` | 比例 | 波峰被"钉住"的样本占比,削顶的直接证据 |
| `input_points` / `output_points` | 点数 | 实际拿到的记录长度 |
| `sample_rate_hz` | Hz | 从回读的前导码算出来 |
| `timings` | s | 分阶段耗时(`read_waveforms` / `analysis` / `persist` …) |
| `bias_measured` | V/A/W | 有电源时:实际输出电压/电流/功率 |
| `valid` / `invalid_reason` | — / str | 与 `record.valid` / `record.invalid_reason` 同值(这里也存一份) |
| `extra` | dict | 保留字段,目前为空 |

**单位陷阱:** 配置里写的是 **Vpp**,`*_amplitude_v` 是 **峰值**。
`amplitude_vpp=0.2` → 正常应看到 `input_amplitude_v ≈ 0.1`。

---

## 5. 有效性判定:`valid` 到底查了什么

逐路检查,任一不满足即 `valid=False` 并在 `invalid_reason` 里写明原因:

| 原因关键词 | 含义 | 阈值 |
|---|---|---|
| `激励过弱` | 输入基波太小 | < 2 mV(峰值) |
| `输出几乎没有信号` | 输出那一路没信号 | < 1 mV |
| `只占量程的 x%` | 这一档量程太粗,量不准 | < 量程的 1% |
| `只覆盖 x 个周期` | 记录太短,幅值估计不稳 | < 2 个周期 |
| `输出撞到量程边界` / `存在平顶` | 削顶 | > 0.1% 样本 / 平顶 > 2% |
| `输入撞到量程边界` | 输入侧削顶 | > 0.1% 样本 |
| `需要两路波形才能算增益` | 采集只回来一路 | — |

**`valid=True` 只是必要条件,不是充分的。** 它排除的是已知的几类静默失效
(削顶、激励过弱、输出无信号、量程太粗)。接错通道、探头衰减档设错、
被测电路自己振荡,这些仍然会给出 `valid=True` 的错数据。

---

## 6. `valid=False` 怎么办

| 现象 | 动作(按顺序试) |
|---|---|
| `激励过弱` / `输出几乎没有信号` | 先确认接线;再加大 `amplitude_vpp`(≤ 20 Vpp);不要靠重试掩盖 |
| `只占量程的 x%` | 告警是**量程档位**太粗:让 `vertical_scale=None` 自动选,或手动调小一档 |
| `只覆盖 x 个周期` | 提高 `memory_depth`,或降低 `timebase`(注意 §3.1 采样率约束) |
| 削顶(`撞到量程边界`/`平顶`) | 减小 `amplitude_vpp`,或调大一档 `vertical_scale`;**不要用削顶数据算增益** |
| 报错 `SettingMismatch` | 设定值没生效(被仪器吸附或超限)。报错里有期望值与回读值,据此改配置 |
| 报错 `ConfigRejected` | 配置越界,不消耗预算。按报错里的合法范围改 |
| 报错 `BudgetExhausted` | 预算用完。这是公平比较的边界,**不要绕过它继续跑** |
| 报错 `TransportTimeout` | 链路慢或断。先 `drain_errors()` 再看错误队列;超过 ~1 万点的 RAW 读会被分块 |

所有异常都在 `scpikit.errors`:`AfeLabError`(根类)、`TransportError`、
`TransportTimeout`、`InstrumentError`、`SettingMismatch`、`InvalidMeasurement`、
`BenchError`、`ConfigRejected`、`BudgetExhausted`。**捕获 `AfeLabError` 就够。**

---

## 7. 预算:公平比较的落地

```python
Budget(max_trials=50, max_wallclock_s=1800)   # 任一用尽即 exhausted()
bench.budget.describe()                       # {'max_trials':…, 'trials_done':…, 'elapsed_s':…}
```

不同方法在同一预算下跑,结果才可比。**被拒绝的配置不计数**(没真做过实验)。
`run_trial` 会自己检查预算并在用尽时抛 `BudgetExhausted`。

---

## 8. 逃生通道:直接发原始指令

自动接口是白名单,白名单**故意**只覆盖常用的那些。需要白名单之外的能力时
(典型例子:示波器的 **FFT / 数学运算通道**、滤波、积分、模板测试、自动化测量项),
直接用底层传输发原厂指令。三个驱动都把传输放在 `driver.t` 上:

```python
bench.scope.t.write(":CHANnel3:DISPlay ON")
bench.scope.t.query(":ACQuire:MDEPTH?")
bench.scope.t.query_block(":WAVeform:DATA?")          # IEEE 488.2 块,自动剥头
bench.generator.t.write("C1:OUTP OFF")                # 发生器是键值对,不是 SCPI
bench.psu.t.query(":APPLy? CH1")
```

传输层 API(`BaseTransport`):

| 方法 | 用途 |
|---|---|
| `write(cmd, timeout=…)` | 发一条设置 |
| `query(cmd, timeout=…)` | 发一条查询,回到字符串(自动吃掉行尾) |
| `write_many([cmd, …])` | 多条设置**合成一条消息**(`;` 串联)。省往返,但仪器仍逐条执行 |
| `query_many([cmd, …])` | 链式查询。**只在示波器上验证过**,发生器/电源未验证 |
| `query_block(cmd, timeout=…)` | 查二进制块(波形数据),自动剥 `#N` 头 |
| `read_line()` / `read_block()` | 读裸行 / 读裸块(自己拼协议时用) |
| `drain()` / `pending_bytes()` | 清掉残留字节 / 查还有多少没读 |

### 8.1 四条铁律(违反其中任一条,拿到的就是静默错数据)

1. **写完必查错误队列。** `:SYSTem:ERRor?` 是 FIFO,空队列回 `0,"No error"`。
   它会**累积** —— 进场先 `driver.drain_errors()` 清空,否则会把历史错误当成当下故障。
   (发生器是 `SYST:ERR?`,会把出错指令原样带回:`-113,"Undefined header;C1:PHAS?"`)
2. **写完必回读。** "没报错"不等于"生效了"。用 `?...` 查询确认,
   数值按单位取容差(电压 1 mV、档位 1%)。不符就抛/改,不要继续。
3. **不要信缓存。** 你自己用原始指令改了示波器状态后,`bench` 里缓存的配置键会失配。
   下一 `run_trial` 会用**实际生效快照**发现漂移并自动重配(档位/时基/深度/通道显示四项),
   但**其余状态(数学运算、触发、带宽限制)不在校验范围内** —— 那些要你自己恢复。
   想每次都强制重配:`bench.reconfigure_every_trial = True`。
4. **验证过的结论写回去。** 新指令验证通过后,把结论(指令、行为、坑)追加到
   `src/scpikit/instruments/scope/scpi_notes.md`,别让它只活在你的一次对话里。

### 8.2 已验证的原始指令(可以直接用)

**示波器 MHO954** — 完整表在 `src/scpikit/instruments/scope/scpi_notes.md`,常用:

| 用途 | 指令 |
|---|---|
| 身份 / 错误队列 | `*IDN?` / `:SYSTem:ERRor?` |
| 通道显示 | `:CHANnel<n>:DISPlay ON\|OFF` ← 回读是 `1`/`0`,**不是** `ON`/`OFF` |
| 垂直档位 / 偏移 / 耦合 / 探头 | `:CHANnel<n>:SCALe <V/div>` / `:OFFSet <V>` / `:COUPling DC\|AC` / `:PROBe <n>` |
| 带宽限制 | `:CHANnel<n>:BWLimit 20M` |
| 时基 / 存储深度 | `:TIMebase:MAIN:SCALe <s/div>`(共 10 格) / `:ACQuire:MDEPth <点数>` |
| 采样率回读 | `:ACQuire:SRATe?`(只读) |
| 采集 | `:STOP` → `:RUN` → `:STOP`(不要用 `:SINGle`,原因见 §10) |
| 触发状态 | `:TRIGger:STATus?` → `WAIT`/`TD`/`STOP`/`AUTO`/`RUN` |
| 波形源 / 格式 / 模式 | `:WAVeform:SOURce CHANnel<n>` / `:FORMat WORD` / `:MODE NORMal\|RAW` |
| 读区间(RAW 分块) | `:WAVeform:STARt <n>` / `:WAVeform:STOP <n>` |
| 前导码 / 数据 | `:WAVeform:PREamble?` / `:WAVeform:DATA?` |

**发生器 SDG3162X**(键值对,注意不是 SCPI 风格):

```
C1:BSWV WVTP,SINE,FRQ,1000HZ,AMP,1V,OFST,0V,PHSE,0      # 幅度是 Vpp
C1:OUTP ON,LOAD,HZ,PLRT,NOR                              # 高阻负载;接 50 Ω 上限降到 10 Vpp
C1:BSWV?                                                 # 一次回读全部字段
C1:OUTP?                                                 # 输出状态
SYST:ERR?                                                # 错误队列
```

**电源 DP2031**:

```
:APPLy CH1,3.3,0.1          # 电压,限流(通道名是 CH1/CH2/CH3)
:APPLy? CH1                 # → CH1:32V/3A,3.300,0.1000(含额定值)
:OUTPut CH1,ON | OFF        # 开关
:OUTPut:STATe? CH1          # → 1 / 0,不是 ON/OFF
:MEASure:VOLTage? CH1       # 实测电压;电流/功率同族
:OUTPut:OVP:VALue? / :OCP:VALue?    # 保护阈值,出厂为额定的 110%
```

### 8.3 未覆盖子系统:探针协议

**本台架没有实测过任何 `:MATH:*` 指令**(FFT、代数运算、积分微分…)。
要用它们,按下面的顺序做,一步都不能省:

1. **先清干净**:`bench.scope.drain_errors()`。
2. **写**:按厂商手册拼指令发出去。手册:MHO900 Programming Guide(英文)
   <https://www.batronix.com/files/Rigol/Oszilloskope/MHO900/Manual/English/MHO900_ProgrammingGuide_EN.pdf>
   ;中文见 <https://www.rigol.com> 的《MHO900 编程手册》。**拼写以手册为准,不要凭记忆。**
3. **查错**:`:SYSTem:ERRor?` 必须回 `0,"No error"`。
4. **回读**:同名 `?...` 查询,值必须与期望一致。
5. **拿数据**:数学通道可能不在 `:WAVeform:SOURce` 的 1~4 里(可能是 `MATH`),
   驱动 `read_waveform()` 只接受通道 1~4 —— 这时用 `t.write`/`t.query_block` 自己走一遍
   §8.2 里的波形读取序列。**前导码一律从回读取**,`V = (码 − YOrigin − YReference) × YIncrement`。
6. **写回笔记**:结论进 `scpi_notes.md`。

**但先想一步:多数情况你不需要示波器的 FFT。**
原始波形已经**全分辨率**落盘(`<trial_id>.csv.gz`,`time_s, ch1_v, ch2_v`),
在 Python 里自己算频谱更好:可复现、可复核、能进记录、能重跑。
零依赖的单频投影见 `scpikit.features.project_tone(samples, fs, freq)`。
只有当你要看的就是**示波器自己算出来的那个结果**(例如核对它内置的 FFT 窗口/单位),
或者要用它的滤波/积分通道,才值得走原始指令。

---

## 9. 数据、回放与统计

```
<store>/manifest.jsonl                    每次试验一行(索引)
<store>/<exp_id>/<trial_id>.csv.gz        全分辨率原始波形(time_s, ch1_v, ch2_v …)
<store>/<exp_id>/<trial_id>.meta.json     与 record 同构的完整元数据
```

```python
store = bench.store
store.iter_manifest()                       # 所有 trial 的索引行
store.load_meta(exp_id, trial_id)           # 单 trial 元数据
store.read_csv(exp_id, trial_id)            # 读回波形(全量进内存,大文件慎用)
channel_stats(path)                         # 流式统计:mean/std/min/max/峰峰值/RMS/AC RMS
```

- CSV 头部有 `# sample_rate_hz / points / channels / valid / config_json`,
  **离开本库也能自解释**。
- `read_csv()` 把整张表读进内存:实测 1 Mpts × 2 通道(3 列)读回要多占约 100 MB,
  按此放大 25 Mpts 约 2.5 GB —— 大文件只要统计量就用 `channel_stats()`,
  它是流式的,内存与点数无关(实测 100 万点 0.86 s)。
- 代价参考(实测 + 外推):1 Mpts × 2 通道 ≈ 9 MB gz / 写盘 7 s / 整过程峰值内存 168 MB;
  **25 Mpts 是外推值**(约 300 MB、3 分钟、4 GB 内存),尚未在真机跑过。

---

## 10. 不要做的事

- ❌ **不要在别人占着台架时抢跑。** 先 `bench_probe.py` / `bench_health()`:
  `busy` 为真说明有人正在用(输出还开着),`run_trial` 的 `finally` 会关掉他的输出。
- ❌ **不要把仪器 IP 或端口写死在代码里。** 每次上架先用 `resolve_bench()` / `find_bench.py`
  现找:DHCP 会换地址,而且两个 RIGOL 都在 5555 上答话,靠地址猜角色迟早认错。
- ❌ **不要 `:AUToscale` / 任何自动量程。** 档位不同的两批数据不可比,量化误差不同。
- ❌ **不要发 `:SINGle` 然后立刻读波形。** 读到的是上一轮的旧数据,而且看着完全正常。
  要么用驱动的 `acquire_screen()`(内部有帧指纹新鲜度校验),要么 `:RUN`→`:STOP` 并自查。
- ❌ **不要用 `:WAVeform:FORMat BYTE` 读这台示波器。** 它是 12 bit,YRef 是 32768,按 8 bit 读会全错。
- ❌ **不要把 `points` 当前提。** 这台固件在 `NORMal` 模式下把 `points` 报成 **0**,
  存储深度却正常。长度取不到就退回 `:ACQuire:MDEPth?`。
- ❌ **不要相信 `:CHANnel<n>:DISPlay?` 返回 `ON`/`OFF`。** 它回 `1`/`0`。
- ❌ **不要用 0 当限流值。** 那是关掉保护。
- ❌ **不要自己拼"配置 → 采集 → 记录"的时序。** 用 `run_trial`,它保证配置与数据一致,
  并在 `finally` 里关输出。
- ❌ **不要把 `valid=False` 的数字写进结论。**
- ❌ **不要在驱动器上硬编码前导码/量程常数。** 一律从回读取。

---

## 11. 出问题时的第一手证据

1. `bench.scope.drain_errors()` / `bench.generator.drain_errors()` / `bench.psu.drain_errors()`
   —— 错误队列是**累积**的,先清再查。
2. `record.instrument["applied"]` —— 实际生效的状态(不是你以为设下去的状态)。
3. `record.features["timings"]` —— 哪一步慢/哪一步没做。
4. `bench.psu.measure(ch)`(有电源时) —— 判断"电路是否已跑飞"。
5. 波形本身:`store.read_csv()` 或 `channel_stats(path)`。

真正的故障现象、原因与处置见 `docs/排错.md`(13 条,全是实测踩出来的);
仪器能力与实测数据见 `docs/仪器参数.md`;本库**不**做什么见 `docs/已知限制.md`。

---

## 变更记录

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 新增 §2 的只读体检(`scripts/bench_probe.py` / `diagnostics.bench_health`):`busy` 表示有输出开着即台架被占用;§10 加一条"不要在别人占着台架时抢跑"。 |
| 2026-12-15 | 地址不写死:新增 `scpikit.discover`(`probe` / `discover` / `resolve_bench`)与 `scripts/find_bench.py`。§1 表格去掉硬编码 IP,§2 改为"先发现再连接",§10 加一条禁令 —— 两个 RIGOL 同端口,角色只能靠 `*IDN?` 型号认。 |
| 2026-12-15 | 创建。面向做实验的智能体:Bench 接口与单位约定、record 与 features 字段表、有效性判据与失败处置表、预算、**原始 SCPI 逃生通道与四条铁律**、三台仪器已验证指令表、未覆盖子系统(FFT/数学运算)的探针协议、落盘与回放。 |
