"""把原始波形变成"AI 可识别的格式"。

这一步是软件与数据模块的核心价值:智能体不该拿到一百万行电压采样点,
它要的是"这次配置的增益是 4.02、−3 dB 带宽 12.3 kHz、输出开始削顶"。

纯标准库实现,不用 numpy —— 单频投影 10 万点约 20 ms,对实验节奏足够,
而且省掉一个部署依赖(常驻 PC 上少装一个东西就少一个故障点)。
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

from .waveform import Waveform


# --------------------------------------------------------------------- 基础量
def project_tone(
    samples: list[float], fs: float, freq: float, *, remove_mean: bool = True
) -> tuple[float, float]:
    """用单频投影求某频率分量的**幅值(peak)**与相位(度)。

    比直接取峰峰值抗噪得多:噪声落在别的频率上,不会进这个正交投影。

    相位以**余弦为基准**:对 ``A·sin(ωt)`` 返回 ``+90°``。做相位差时
    基准会抵消,所以增益测量不受影响。
    """
    n = len(samples)
    if n == 0:
        raise ValueError("空序列无法做频率投影")
    if fs <= 0:
        raise ValueError(f"采样率非法:{fs}")

    mean = sum(samples) / n if remove_mean else 0.0
    w = 2.0 * math.pi * freq / fs
    cos_w, sin_w = math.cos(w), math.sin(w)

    re = im = 0.0
    c, s = 1.0, 0.0
    for value in samples:
        v = value - mean
        re += v * c
        im += v * s
        c, s = c * cos_w - s * sin_w, s * cos_w + c * sin_w

    amplitude = 2.0 * math.hypot(re, im) / n
    phase_deg = math.degrees(math.atan2(im, re))
    return amplitude, phase_deg


def rms(samples: list[float]) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    return math.sqrt(sum(v * v for v in samples) / n)


def ac_rms(samples: list[float]) -> float:
    """去直流后的有效值 —— 用来衡量噪声。"""
    n = len(samples)
    if n == 0:
        return 0.0
    mean = sum(samples) / n
    return math.sqrt(sum((v - mean) ** 2 for v in samples) / n)


def dc_level(samples: list[float]) -> float:
    return sum(samples) / len(samples) if samples else 0.0


def thd_percent(
    samples: list[float], fs: float, freq: float, *, harmonics: int = 3
) -> float:
    """总谐波失真(相对基波)。削顶会让它突然抬起来,是很灵的饱和判据。"""
    fund, _ = project_tone(samples, fs, freq)
    if fund <= 0:
        return math.nan
    power = 0.0
    for k in range(2, harmonics + 2):
        if freq * k >= fs / 2.0:
            break
        amp, _ = project_tone(samples, fs, freq * k)
        power += amp * amp
    return 100.0 * math.sqrt(power) / fund


# --------------------------------------------------------------------- 削顶
def clipping_metrics(wave: Waveform, *, tol_ratio: float = 0.01) -> dict[str, float]:
    """检测是否撞到量程边界。

    这件事必须显式判定:削顶后的波形依然"长得像正弦",但增益算出来偏低,
    智能体会据此得出错误的结论,而且是自洽的错。
    """
    span = wave.v_ceiling - wave.v_floor
    if span <= 0:
        return {"clip_top": 0.0, "clip_bottom": 0.0, "at_floor": 0.0, "at_ceiling": 0.0}

    tol = span * tol_ratio
    n = wave.points
    at_floor = sum(1 for v in wave.volts if v <= wave.v_floor + tol) / n
    at_ceiling = sum(1 for v in wave.volts if v >= wave.v_ceiling - tol) / n
    return {
        "clip_top": at_ceiling,
        "clip_bottom": at_floor,
        "at_floor": at_floor,
        "at_ceiling": at_ceiling,
    }


def flat_top_fraction(wave: Waveform) -> float:
    """波峰/波谷处"被钉住"的样本占比 —— 削顶的直接证据。

    真削顶的特征不是"靠近编码边界",而是 ADC 停在同一个码上:一段样本
    **逐位相同**,并且位于波形的极值处。

    这里刻意**不用"相邻差值小于阈值"**来判断:过采样时相邻样本本来就
    几乎相等(1 kHz 信号在 10 MSa/s 下相邻只差约 0.0001 V),那样会全量误报。
    """
    n = wave.points
    if n < 3:
        return 0.0
    top = max(wave.volts)
    bottom = min(wave.volts)
    at_top = sum(1 for v in wave.volts if v == top) / n
    at_bottom = sum(1 for v in wave.volts if v == bottom) / n
    return max(at_top, at_bottom)


# --------------------------------------------------------------------- 结果
@dataclass
class Measurement:
    """一次测量对智能体交付的全部信息。"""

    freq_hz: float
    input_amplitude_v: float
    output_amplitude_v: float
    gain: float
    gain_db: float
    phase_deg: float
    input_rms_v: float
    output_rms_v: float
    output_dc_v: float
    thd_percent: float
    clip_top: float
    clip_bottom: float
    flat_top: float
    input_points: int
    output_points: int
    sample_rate_hz: float
    valid: bool = True
    invalid_reason: str = ""
    extra: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _check_range_fraction(
    wave: Waveform,
    amplitude: float,
    label: str,
    min_fraction: float,
    reasons: list[str],
) -> None:
    """幅度占量程的比例太小 → 这一档量程太粗,测出来的幅度大半是量化步长。

    只比绝对幅度不够:量程设为 ±20 V 时,5 mV 的信号"量得出来",
    但 12 bit 下它只占 0.5 个码,增益的误差可以到百分之几十。
    这里比较"占量程的比例",因此不必在方法层写死仪器位数
    —— 12 bit 还是 16 bit 由驱动负责。
    """
    span = wave.v_ceiling - wave.v_floor
    if span <= 0:
        return
    if amplitude < min_fraction * span:
        reasons.append(
            f"{label}幅度只占量程的 {100.0 * amplitude / span:.2f}%"
            f"(< {100.0 * min_fraction:g}%),这一档太粗,增益不可信"
        )


def measure_gain(
    vin: Waveform,
    vout: Waveform,
    freq_hz: float,
    *,
    min_input_amplitude: float = 2e-3,
    min_output_amplitude: float = 1e-3,
    min_output_fraction: float = 0.01,
    min_periods: float = 2.0,
    clip_tolerance: float = 1e-3,
    max_flat_top: float = 0.02,
) -> Measurement:
    """从输入/输出两条波形算出增益、相位、失真,并给出有效性判定。

    有效性(``valid``)是硬门槛而不是参考值:仿真与实测都表明,
    削顶或激励过弱时算出的增益会**稳定地偏小**,智能体会当成真实规律学下去。
    """
    if vin.points == 0 or vout.points == 0:
        raise ValueError("波形为空")

    fs = vin.sample_rate
    a_in, ph_in = project_tone(vin.volts, fs, freq_hz)
    a_out, ph_out = project_tone(vout.volts, fs, freq_hz)

    gain = a_out / a_in if a_in > 0 else math.nan
    gain_db = 20.0 * math.log10(gain) if gain > 0 else math.nan
    phase = ((ph_out - ph_in + 180.0) % 360.0) - 180.0

    clip_in = clipping_metrics(vin)
    clip_out = clipping_metrics(vout)
    flat_out = flat_top_fraction(vout)
    thd = thd_percent(vout.volts, fs, freq_hz)

    reasons: list[str] = []
    if a_in < min_input_amplitude:
        reasons.append(f"激励过弱({a_in:.4g} V < {min_input_amplitude:g} V),增益不可信")
    else:
        _check_range_fraction(vin, a_in, "输入", min_output_fraction, reasons)
    # 输出这一路也必须自己有信号。只看输入会出这种事:输出通道没接(或没信号),
    # 输出幅度就是噪声投影出来的残值,增益算出来是 0(-400 dB 级别),
    # 而 THD 是三位数百分比 —— 这样的记录若标成 valid,智能体会把它学成
    # "增益约为 0"的一条真实规律。噪声底实测 44~70 µV,1 mV 留了十几倍余量。
    if a_out < min_output_amplitude:
        reasons.append(
            f"输出几乎没有信号({a_out:.4g} V < {min_output_amplitude:g} V),"
            "增益等于噪声之比,不可信"
        )
    else:
        _check_range_fraction(vout, a_out, "输出", min_output_fraction, reasons)
    periods = freq_hz * (vin.points / fs) if fs else 0.0
    if periods < min_periods:
        reasons.append(f"记录只覆盖 {periods:.2f} 个周期(< {min_periods:g}),幅值估计不稳")
    if clip_out["at_ceiling"] > clip_tolerance or clip_out["at_floor"] > clip_tolerance:
        reasons.append(
            f"输出撞到量程边界(顶 {clip_out['at_ceiling']:.1%} / 底 {clip_out['at_floor']:.1%})"
        )
    if flat_out > max_flat_top and (max(vout.volts) - min(vout.volts)) > 1e-4:
        reasons.append(f"输出存在平顶({flat_out:.1%}),疑似削顶")
    if clip_in["at_ceiling"] > clip_tolerance or clip_in["at_floor"] > clip_tolerance:
        reasons.append("输入撞到量程边界")

    return Measurement(
        freq_hz=freq_hz,
        input_amplitude_v=a_in,
        output_amplitude_v=a_out,
        gain=gain,
        gain_db=gain_db,
        phase_deg=phase,
        input_rms_v=ac_rms(vin.volts),
        output_rms_v=ac_rms(vout.volts),
        output_dc_v=dc_level(vout.volts),
        thd_percent=thd,
        clip_top=clip_out["at_ceiling"],
        clip_bottom=clip_out["at_floor"],
        flat_top=flat_out,
        input_points=vin.points,
        output_points=vout.points,
        sample_rate_hz=fs,
        valid=not reasons,
        invalid_reason=";".join(reasons),
    )


def find_minus_3db(
    points: list[tuple[float, float]], *, reference_gain: float | None = None
) -> float | None:
    """在一组 (频率, 增益) 里找 −3 dB 点,线性插值。

    增益应是**线性倍数**。找不到返回 ``None``(说明扫频范围不够),
    这时应该扩大扫频区间而不是外推 —— 外推出来的带宽是编的。
    """
    if len(points) < 2:
        return None
    ordered = sorted(points, key=lambda p: p[0])
    ref = reference_gain if reference_gain is not None else ordered[0][1]
    if ref <= 0:
        return None
    target = ref / math.sqrt(2.0)

    for (f0, g0), (f1, g1) in zip(ordered, ordered[1:]):
        if g0 >= target >= g1:
            if g0 == g1:
                return f0
            ratio = (g0 - target) / (g0 - g1)
            return f0 + ratio * (f1 - f0)
    return None
