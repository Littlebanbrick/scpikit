# MHO954 指令笔记

本型号全部知识收在这个文件里。换一台示波器时,把这份文件复制到新的型号目录下重写即可。

仪器实测身份(2026-11-30):

```
*IDN? → RIGOL TECHNOLOGIES,MHO954,MHO9B000000000,00.01.00
VID:PID 1ab1:0452 · USBTMC(FE/03/01) · MAC 00:19:AF:xx:xx:xx
```

## 驱动实际使用的指令

| 用途 | 指令 | 注意 |
|---|---|---|
| 身份 | `*IDN?` | 厂商,型号,序列号,固件 |
| 错误队列 | `:SYSTem:ERRor?` | 空队列回 `0,"No error"` |
| 通道显示 | `:CHANnel<n>:DISPlay ON\|OFF` | 用不到的通道要关掉,见下方采样率 |
| 垂直档位 | `:CHANnel<n>:SCALe <V/div>` | **必须回读校验** |
| 垂直偏移 | `:CHANnel<n>:OFFSet <V>` | 回读校验,容差 1 mV |
| 耦合 | `:CHANnel<n>:COUPling DC\|AC` | — |
| 探头倍率 | `:CHANnel<n>:PROBe <n>` | 影响量程换算 |
| 带宽限制 | `:CHANnel<n>:BWLimit 20M` | 测噪声时打开,滤掉示波器自身噪声 |
| 时基 | `:TIMebase:MAIN:SCALe <s/div>` | 屏幕共 10 格 |
| 存储深度 | `:ACQuire:MDEPth <点数>` | 不支持的值会被静默取近似 |
| 采样率回读 | `:ACQuire:SRATe?` | 只读 |
| 单次采集 | `:SINGle` | 之后**必须**轮询触发状态 |
| 触发状态 | `:TRIGger:STATus?` | `WAIT` / `TD` / `STOP` / `AUTO` / `RUN` |
| 停止 | `:STOP` | 内存波形必须在停止状态下读取 |
| 波形源 | `:WAVeform:SOURce CHANnel<n>` | — |
| 波形格式 | `:WAVeform:FORMat WORD` | **12 bit 不能读 BYTE** |
| 读模式 | `:WAVeform:MODE NORMal\|RAW` | RAW 读全部存储深度 |
| 读区间 | `:WAVeform:STARt` / `STOP` | RAW 模式分块用 |
| 前导码 | `:WAVeform:PREamble?` | 10 个字段,见下 |
| 数据 | `:WAVeform:DATA?` | IEEE 488.2 块 |

**不使用的**:`:RUN`、`:AUToscale`、任何自动量程。原因见 README。

## 采样率的物理关系

```
采样率 = 存储深度 / (10 格 × 时基)
```

所以「4 GSa/s + 默认 10 kpts」的窗口只有 **2.5 µs**,kHz 级 AFE 信号连一个周期的
百分之一都装不下。做自动化实验时**刻意压低采样率**:

| 场景 | 时基 | 存储深度 | 采样率 | 窗口 | 传输量 |
|---|---|---|---|---|---|
| 1 kHz,10 周期 | 1 ms/div | 100 kpts | 10 MSa/s | 10 ms | 约 200 KB |
| 10 kHz,10 周期 | 200 µs/div | 100 kpts | 50 MSa/s | 2 ms | 约 200 KB |

**通道数会影响采样率**:数据手册标称 4 GSa/s 是单通道;半通道 2 GSa/s;**四通道全开只有
1 GSa/s**。所以 `configure_for_measurement()` 会先关掉用不到的通道。

## 前导码的十个字段

```
:WAVeform:PREamble? → 格式,类型,点数,计数,X增量,X原点,X参考,Y增量,Y原点,Y参考
```

电压换算:

```
V = (原始码 - YOrigin - YReference) × YIncrement
t = XOrigin + i × XIncrement
```

**YOrigin 与 YReference 一律从回读值取,不要硬编码。** 12 bit 按 WORD 读时
YReference 通常是 32768,BYTE 时通常是 128 —— 但这是观测值不是承诺。

## 块数据格式

```
#800001000 <1000 字节二进制>
│└─ 8 位长度                        ↑
└── 长度位数的位数                   数据体(小端 uint16)
```

忘剥头,波形会整体错位。块尾有时多一个换行,必须吃掉,否则污染下一次查询。

## 三个坑

1. **发完 `:SINGle` 立刻读波形,读到的是上一轮的旧数据**,而且看起来完全正常。
   必须轮询 `:TRIGger:STATus?` 直到 `TD`/`STOP`。状态为 `AUTO` 说明触发条件
   一直没满足(通常是信号太小或没接),此时数据不可信,应判无效而非重试掩盖。

2. **自动量程会让不同 trial 不可比**。不同垂直档位的量化误差不同,整批数据就混了。
   全部档位显式设定并回读校验,不符立即抛 `SettingMismatch`。

3. **削顶的波形依然"像"正弦**,但算出来的增益偏低。这是最危险的失效模式:
   智能体会把它当成真实规律学下去,而且自洽。必须用「波峰/波谷处逐位相同的样本占比」
   来判定,不要用「相邻差值小」——过采样时后者会全量误报。
