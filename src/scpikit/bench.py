"""台架编排:把"设配置 → 测量 → 判有效 → 记录"做成一次原子调用。

**为什么要有这一层。** 如果让智能体自己拼脚本,它可能改了配置没测、测了两次、
或者测完忘了记配置 —— 日志里就会出现**配置与测量对不上**的记录。而对评测来说,
"每条 trial 的配置、仪器状态、测量结果三者严格对应"是公平比较的前提。
没有这一层,出了问题连"是哪一条错的"都查不出来。

**接口只暴露语义,不暴露 SCPI。** 参数名是 ``freq_hz`` / ``amplitude_vpp`` /
``bias_voltage``,不是 ``:SOURce1:VOLTage``。一旦调用方可以发原始指令,白名单就形同虚设。

**硬件参数原样记录。** 电路侧的增益档、滤波档由硬件与嵌入式同学设定的接口决定,
本层**不执行**它们,但会把调用方声称的配置**原样写进 trial 记录** ——
这样即使配置是外部施加的,配置与测量之间的对应关系仍然可追溯。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .errors import BenchError, BudgetExhausted, ConfigRejected
from .features import measure_gain
from .instruments.generator.sdg3162x import Sdg3162X
from .instruments.psu.dp2031 import CHANNELS as PSU_CHANNELS
from .instruments.psu.dp2031 import Dp2031
from .instruments.scope.mho954 import MEMORY_DEPTHS, RigolMHO, snap_memory_depth
from .store import TrialRecord, WaveformStore, new_trial

# 垂直档位与时基都按 1-2-5 步进,必须从这些表里挑,否则仪器会改成最近值
# 双通道采样率上限(MHO954 标称:单通道 4 GSa/s、半通道 2 GSa/s、四通道 1 GSa/s)
FS_MAX_TWO_CHANNELS = 2.0e9

V_SCALE_LADDER = (1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 1e-1, 2e-1, 5e-1, 1.0, 2.0, 5.0, 10.0)
TIME_LADDER = (1e-6, 2e-6, 5e-6, 1e-5, 2e-5, 5e-5, 1e-4, 2e-4, 5e-4,
               1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 1e-1)

# 白名单:允许的字段与取值范围。范围取设备的保守下限,真正的上限在运行时由设备自己报。
STIMULUS_RANGE = {
    "freq_hz": (1e-3, 160e6),
    "amplitude_vpp": (0.002, 20.0),
    "offset_v": (-10.0, 10.0),
}


def _snap(value: float, ladder: tuple[float, ...]) -> float:
    for step in ladder:
        if step >= value * (1.0 - 1e-9):
            return step
    return ladder[-1]


# --------------------------------------------------------------------- 配置
@dataclass(frozen=True)
class Stimulus:
    """激励:由信号发生器提供。"""

    freq_hz: float
    amplitude_vpp: float
    offset_v: float = 0.0
    channel: int = 1
    # 把**同一个激励**同时送一路到另一个输出通道。用于"自环验证":
    # 两路看的是同一个信号,算出的增益应当正好是 1.000。
    # 有真实电路时不需要它 —— 那时两路看的是电路的不同节点。
    mirror_channel: int | None = None


@dataclass(frozen=True)
class Acquisition:
    """采集:由示波器完成。``channels`` 是 (输入, 输出) 两路。"""

    channels: tuple[int, int] = (1, 2)
    vertical_scale: float | None = None      # None → 按激励幅度自动选
    timebase: float | None = None            # None → 按频率自动选(约 10 个周期)
    memory_depth: int = 10_000
    raw: bool = True


@dataclass(frozen=True)
class Bias:
    """偏置:由程控电源提供。"""

    channel: int
    voltage: float
    current: float


@dataclass
class TrialConfig:
    """一次试验的完整配置。

    ``hardware`` 里放电路侧的参数(增益档、滤波档等)。本层**不执行**它们,
    只原样记录 —— 它们由硬件与嵌入式同学定义的接口设定。
    """

    stimulus: Stimulus
    acquisition: Acquisition = field(default_factory=Acquisition)
    bias: Bias | None = None
    hardware: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "stimulus": {
                "freq_hz": self.stimulus.freq_hz,
                "amplitude_vpp": self.stimulus.amplitude_vpp,
                "offset_v": self.stimulus.offset_v,
                "channel": self.stimulus.channel,
            },
            "acquisition": {
                "channels": list(self.acquisition.channels),
                "memory_depth": self.acquisition.memory_depth,
                "raw": self.acquisition.raw,
            },
            "hardware": dict(self.hardware),
        }
        if self.acquisition.vertical_scale is not None:
            data["acquisition"]["vertical_scale"] = self.acquisition.vertical_scale
        if self.acquisition.timebase is not None:
            data["acquisition"]["timebase"] = self.acquisition.timebase
        if self.stimulus.mirror_channel is not None:
            data["stimulus"]["mirror_channel"] = self.stimulus.mirror_channel
        if self.bias is not None:
            data["bias"] = {
                "channel": self.bias.channel,
                "voltage": self.bias.voltage,
                "current": self.bias.current,
            }
        if self.note:
            data["note"] = self.note
        return data


def timebase_for(freq_hz: float, memory_depth: int, requested: float | None = None) -> float:
    """时基要同时满足两件事:窗口装得下若干周期,采样率不超双通道上限。

    ``采样率 = 存储深度 / (10 格 × 时基)``。25 Mpts 配 1 kHz 时按"10 个周期"
    取 1 ms/div,采样率会算成 **2.5 GSa/s** —— 双通道只能到 2 GSa/s,
    仪器无法两者都满足,只能悄悄舍一个(这正是"设了却没生效"的经典来源)。
    所以取"窗口时基"与"采样率时基"的较大者,再吸附到合法档位。

    显式指定 ``requested`` 时只做吸附,不做这条计算 —— 那时由调用方负责。
    """
    if requested is not None:
        return _snap(float(requested), TIME_LADDER)
    window_tb = 1.0 / freq_hz
    fs_tb = memory_depth / (10.0 * FS_MAX_TWO_CHANNELS)
    return _snap(max(window_tb, fs_tb), TIME_LADDER)


def validate(config: TrialConfig) -> dict[str, Any]:
    """校验配置。不合法就明确拒绝,并告诉调用方合法范围。

    校验在代码里,不靠文档约定 —— 文档挡不住任何人。
    """
    s = config.stimulus
    for name, (low, high) in STIMULUS_RANGE.items():
        value = getattr(s, name)
        if not isinstance(value, (int, float)) or not low <= float(value) <= high:
            raise ConfigRejected(
                f"stimulus.{name} = {value!r} 越界,合法范围 [{low:g}, {high:g}]"
            )
    if s.channel not in (1, 2):
        raise ConfigRejected(f"stimulus.channel = {s.channel!r},只支持 1 或 2")
    if s.mirror_channel is not None:
        if s.mirror_channel not in (1, 2):
            raise ConfigRejected(f"stimulus.mirror_channel = {s.mirror_channel!r},只支持 1 或 2")
        if s.mirror_channel == s.channel:
            raise ConfigRejected("stimulus.mirror_channel 不能与 channel 相同")

    a = config.acquisition
    if len(a.channels) != 2 or any(ch not in (1, 2, 3, 4) for ch in a.channels):
        raise ConfigRejected(f"acquisition.channels = {a.channels!r},需为两个 1~4 的通道号")
    if a.channels[0] == a.channels[1]:
        raise ConfigRejected("acquisition.channels 的输入与输出不能是同一通道")
    if snap_memory_depth(int(a.memory_depth)) not in MEMORY_DEPTHS:
        raise ConfigRejected(f"acquisition.memory_depth = {a.memory_depth!r} 不合法")
    if a.vertical_scale is not None and a.vertical_scale <= 0:
        raise ConfigRejected("acquisition.vertical_scale 必须为正")
    if a.timebase is not None and a.timebase <= 0:
        raise ConfigRejected("acquisition.timebase 必须为正")
    # 采样率上限是硬约束:深度、时基、采样率三者只有两个自由度。
    # 显式给了时基就要当场检查,否则仪器会悄悄把存储深度改小,
    # 而我们拿到的数据点数与配置不一致,还找不到原因。
    depth_eff = snap_memory_depth(int(a.memory_depth))
    timebase_eff = timebase_for(s.freq_hz, depth_eff, a.timebase)
    fs = depth_eff / (10.0 * timebase_eff)
    if fs > FS_MAX_TWO_CHANNELS * 1.001:
        need = depth_eff / (10.0 * FS_MAX_TWO_CHANNELS)
        raise ConfigRejected(
            f"存储深度 {depth_eff:,} 与 {a.timebase:g} s/div 不能同时成立:"
            f"采样率会到 {fs / 1e9:.3g} GSa/s,双通道上限 "
            f"{FS_MAX_TWO_CHANNELS / 1e9:g} GSa/s。"
            f"把时基调到 ≥ {need:g} s/div,或把存储深度降到 "
            f"{int(FS_MAX_TWO_CHANNELS * 10.0 * timebase_eff):,} 点以下"
        )

    if config.bias is not None:
        b = config.bias
        if b.channel not in PSU_CHANNELS:
            raise ConfigRejected(f"bias.channel = {b.channel!r},只支持 {PSU_CHANNELS}")
        if b.current <= 0:
            raise ConfigRejected("bias.current 必须为正 —— 限流是保护手段,不能设成 0")
    return config.as_dict()


# --------------------------------------------------------------------- 预算
@dataclass
class Budget:
    """实验预算:限制 trial 数与总墙钟时间。

    "同一机时"的公平比较靠它落地 —— 各方法在同一预算下跑。
    """

    max_trials: int | None = None
    max_wallclock_s: float | None = None
    trials_done: int = 0
    started_at: float = field(default_factory=time.monotonic)

    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def exhausted(self) -> bool:
        if self.max_trials is not None and self.trials_done >= self.max_trials:
            return True
        if self.max_wallclock_s is not None and self.elapsed() >= self.max_wallclock_s:
            return True
        return False

    def describe(self) -> dict[str, Any]:
        return {
            "max_trials": self.max_trials,
            "max_wallclock_s": self.max_wallclock_s,
            "trials_done": self.trials_done,
            "elapsed_s": round(self.elapsed(), 3),
            "exhausted": self.exhausted(),
        }


# --------------------------------------------------------------------- 台架
class Bench:
    """一台示波器 + 一台发生器 + (可选)一台电源。"""

    def __init__(
        self,
        scope: RigolMHO,
        generator: Sdg3162X,
        psu: Dp2031 | None = None,
        store: WaveformStore | None = None,
        *,
        budget: Budget | None = None,
        save_waveforms: str = "auto",
        reconfigure_every_trial: bool = False,
    ) -> None:
        self.scope = scope
        self.generator = generator
        self.psu = psu
        self.store = store
        self.budget = budget or Budget()
        if save_waveforms not in ("auto", "always", "never"):
            raise ValueError("save_waveforms 只能是 auto / always / never")
        self.save_waveforms = save_waveforms
        # 连续 trial 的档位/时基/深度往往相同,而重配一次约 900 ms。
        # 默认先回读校验、符合就跳过;置 True 则每个 trial 都强制重配。
        self.reconfigure_every_trial = reconfigure_every_trial
        self._index = 0
        self._baseline: dict[str, Any] | None = None
        self._scope_key: tuple[Any, ...] | None = None

    # ------------------------------------------------------------- 能力描述
    def config_space(self) -> dict[str, Any]:
        """告诉调用方:哪些参数可改、范围多大。

        与 :func:`validate` 用同一份常量,所以不会出现"文档说能改、代码却拒绝"。
        """
        space: dict[str, Any] = {
            "stimulus": {
                name: {"min": low, "max": high}
                for name, (low, high) in STIMULUS_RANGE.items()
            },
            "stimulus_channel": {"allowed": [1, 2]},
            "stimulus_mirror_channel": {
                "allowed": [1, 2, None],
                "note": "把同一激励同时送到第二个输出;用于自环验证(mirror==channel 会被拒绝)",
            },
            "acquisition": {
                "channels": {"allowed": [1, 2, 3, 4], "count": 2, "distinct": True},
                "memory_depth": {"allowed": list(MEMORY_DEPTHS)},
                "raw": {"allowed": [True, False]},
            },
            "hardware": {
                "note": "电路侧参数(增益档/滤波档等)由外部接口设定;本层只记录不执行",
                "type": "object",
            },
        }
        if self.psu is not None:
            space["bias"] = {
                "channel": {"allowed": list(PSU_CHANNELS)},
                "voltage": {"min": -32.0, "max": 32.0, "note": "各通道上限以设备回读为准"},
                "current": {"min": 0.001, "max": 5.0},
            }
        return space

    def snapshot(
        self,
        *,
        scope_channels: tuple[int, ...] = (1, 2),
        generator_channels: tuple[int, ...] = (1, 2),
        psu_channels: tuple[int, ...] = (1, 2, 3),
    ) -> dict[str, Any]:
        """三台仪器的状态快照。

        **必须能指定通道**:每次快照要发几十次查询(电源三个通道各七项就是 21 次),
        在 30 ms/查询的链路上,全量快照一次就接近 1 秒。只查这次真的用到的通道,
        单次 trial 的开销能砍掉一大半。
        """
        snap: dict[str, Any] = {
            "scope": self.scope.snapshot(channels=scope_channels),
            "generator": self.generator.snapshot(channels=generator_channels),
        }
        if self.psu is not None:
            snap["psu"] = self.psu.snapshot(channels=psu_channels)
        return snap

    # ------------------------------------------------------------- 只改参数
    def apply_config(self, config: TrialConfig, *, enable_output: bool = True) -> dict[str, Any]:
        """**只把参数设下去,不测量**。返回实际生效的仪器状态快照。

        与 :meth:`run_trial` 的区别:那个是"设完就测",这个是"只设不测"。
        用途是调试、或和硬件同学联调时先把台架摆到某个状态。

        同样会校验配置(不合法直接拒)、逐项回读校验。``enable_output=False``
        时只设不改输出状态 —— 在不清楚接线的情况下应该用它。
        """
        validate(config)
        before = self.snapshot(
            scope_channels=tuple(config.acquisition.channels),
            generator_channels=(config.stimulus.channel,)
            + ((config.stimulus.mirror_channel,) if config.stimulus.mirror_channel else ()),
            psu_channels=(config.bias.channel,) if config.bias else (),
        )
        try:
            if config.bias is not None and self.psu is not None:
                self._apply_bias(config.bias)
            self._apply_stimulus(config.stimulus)
            vin_ch, vout_ch = config.acquisition.channels
            scale = config.acquisition.vertical_scale or _snap(
                config.stimulus.amplitude_vpp / 2.0 / 2.5, V_SCALE_LADDER
            )
            timebase = timebase_for(
                config.stimulus.freq_hz,
                snap_memory_depth(int(config.acquisition.memory_depth)),
                config.acquisition.timebase,
            )
            self.scope.configure_for_measurement(
                channels=(vin_ch, vout_ch),
                vertical_scale=scale,
                timebase_scale=timebase,
                memory_depth=snap_memory_depth(int(config.acquisition.memory_depth)),
            )
            applied = self.snapshot(
                scope_channels=tuple(config.acquisition.channels),
                generator_channels=(config.stimulus.channel,)
                + ((config.stimulus.mirror_channel,) if config.stimulus.mirror_channel else ()),
                psu_channels=(config.bias.channel,) if config.bias else (),
            )
        finally:
            if not enable_output:
                try:
                    self.generator.safe_off()
                finally:
                    if self.psu is not None:
                        self.psu.safe_off()
        return {"before": before, "applied": applied, "config": config.as_dict()}

    # ------------------------------------------------------------- 单次试验
    def run_trial(self, config: TrialConfig, *, trial_id: str | None = None) -> TrialRecord:
        """跑一次完整试验并返回记录。

        顺序有意为之:

        1. **先校验配置**(不合法就不碰仪器);
        2. 记录**仪器快照**(设置之前的原始状态);
        3. 设电源:先限流/保护,再电压,最后开输出;
        4. 设激励,开输出;
        5. 配示波器 → 采集 → 读两路;
        6. 特征提取与有效性判定;
        7. 落盘 + 写 manifest;
        8. ``finally`` 里无条件关掉发生器与电源输出。
        """
        if self.budget.exhausted():
            raise BudgetExhausted(f"预算已用尽:{self.budget.describe()}")

        normalized = validate(config)
        wall_start = time.perf_counter()
        self._index += 1
        record = new_trial(
            exp_id=time.strftime("%Y%m%d"), index=self._index, config=normalized
        )
        if trial_id:
            record.trial_id = trial_id
        timings: dict[str, float] = {}
        result: dict[str, Any] = {}
        waves: dict[int, Any] = {}
        failure: BenchError | None = None

        scope_channels = tuple(config.acquisition.channels)
        generator_channels: tuple[int, ...] = (config.stimulus.channel,)
        if config.stimulus.mirror_channel is not None:
            generator_channels = (*generator_channels, config.stimulus.mirror_channel)
        psu_channels: tuple[int, ...] = (
            (config.bias.channel,) if config.bias is not None else ()
        )

        try:
            # 基线快照只取一次:各 trial 开始前的状态是一样的,重复查只是浪费往返
            if self._baseline is None:
                t0 = time.perf_counter()
                self._baseline = self.snapshot(
                    scope_channels=scope_channels,
                    generator_channels=generator_channels,
                    psu_channels=psu_channels or (1,),
                )
                timings["baseline_snapshot"] = time.perf_counter() - t0
            record.instrument = dict(self._baseline)

            t0 = time.perf_counter()
            if config.bias is not None and self.psu is not None:
                self._apply_bias(config.bias)
            timings["bias"] = time.perf_counter() - t0

            t0 = time.perf_counter()
            self._apply_stimulus(config.stimulus)
            timings["stimulus"] = time.perf_counter() - t0

            vin_ch, vout_ch = config.acquisition.channels
            scale = config.acquisition.vertical_scale or _snap(
                config.stimulus.amplitude_vpp / 2.0 / 2.5, V_SCALE_LADDER
            )
            timebase = timebase_for(
                config.stimulus.freq_hz,
                snap_memory_depth(int(config.acquisition.memory_depth)),
                config.acquisition.timebase,
            )

            depth = snap_memory_depth(int(config.acquisition.memory_depth))
            key = (tuple(config.acquisition.channels), round(scale, 9),
                   round(timebase, 12), depth)

            t0 = time.perf_counter()
            # **零查询跳过**:只要本次请求与上次成功配置的一致,就直接相信自己。
            # 用回读校验来判断是行不通的 —— 校验要十来次查询,在这个链路上
            # (实测已退化到 ~96 ms/次)比重新配置还慢,上一版就是这么变成负优化的。
            reconfigured = self.reconfigure_every_trial or key != self._scope_key
            if reconfigured:
                self.scope.configure_for_measurement(
                    channels=(vin_ch, vout_ch),
                    vertical_scale=scale,
                    timebase_scale=timebase,
                    memory_depth=depth,
                )
                self._scope_key = key
            timings["scope_configure"] = time.perf_counter() - t0
            timings["scope_reconfigured"] = 1.0 if reconfigured else 0.0

            # 把**实际生效**的状态也记下来。只记施加前的状态,出了"设了却没生效"
            # 这类问题时,事后根本没法定性 —— 这次就吃过亏。只查本次用到的通道。
            # 计时单独放:它不该算进采集时间里(上一版就重复计了一次)。
            t0 = time.perf_counter()
            record.instrument["applied"] = self.snapshot(
                scope_channels=scope_channels,
                generator_channels=generator_channels,
                psu_channels=psu_channels,
            )
            timings["applied_snapshot"] = time.perf_counter() - t0

            # 用这份**本来就要取**的快照兜底校验:跳过重配的前提是仪器没被外部改过。
            # 若快照与期望不符,立刻重配一次并覆盖快照 —— 这比每次重配便宜得多,
            # 又比"完全不校验"安全。
            if self._scope_config_drifted(record.instrument["applied"]["scope"], scale,
                                          timebase, depth, config.acquisition.channels):
                t0 = time.perf_counter()
                self.scope.configure_for_measurement(
                    channels=(vin_ch, vout_ch),
                    vertical_scale=scale,
                    timebase_scale=timebase,
                    memory_depth=depth,
                )
                record.instrument["applied"]["scope"] = self.scope.snapshot(
                    channels=scope_channels
                )
                timings["scope_reconfigured"] = 1.0
                timings["scope_repair"] = time.perf_counter() - t0

            t0 = time.perf_counter()
            acquired = self.scope.acquire_screen(vin_ch)
            if acquired.points == 0:
                raise BenchError("示波器没有采到数据")
            timings["acquire"] = time.perf_counter() - t0

            t0 = time.perf_counter()
            waves = {
                vin_ch: self.scope.read_waveform(vin_ch, raw=config.acquisition.raw),
                vout_ch: self.scope.read_waveform(vout_ch, raw=config.acquisition.raw),
            }
            timings["read_waveforms"] = time.perf_counter() - t0

            t0 = time.perf_counter()
            result = self._analyse(waves, config.stimulus.freq_hz)
            timings["analysis"] = time.perf_counter() - t0

            record.features = result
            record.valid = bool(result.get("valid", True))
            record.invalid_reason = str(result.get("invalid_reason", ""))

            if self.psu is not None and config.bias is not None:
                try:
                    record.features["bias_measured"] = self.psu.measure(config.bias.channel)
                except BenchError:
                    pass

        except BenchError as exc:
            record.valid = False
            record.invalid_reason = f"{type(exc).__name__}: {exc}"
            failure = exc
        finally:
            record.ended_at = time.strftime("%Y%m%dT%H%M%S")
            # 用真实墙钟,而不是各阶段之和 —— 只加各阶段会把快照、收尾等漏掉,
            # 让记录里的耗时比实际偏乐观
            record.duration_s = round(time.perf_counter() - wall_start, 3)
            record.features.setdefault("timings", {k: round(v, 4) for k, v in timings.items()})
            t0 = time.perf_counter()
            try:
                self.generator.safe_off()
            finally:
                if self.psu is not None:
                    self.psu.safe_off()
            timings["cleanup"] = time.perf_counter() - t0
            self.budget.trials_done += 1

        # 落盘必须放在 finally 之后:否则写出去的记录里 duration 与 timings 还是空的
        t0 = time.perf_counter()
        if self.store is not None:
            keep = self.save_waveforms == "always" or (
                self.save_waveforms == "auto" and (not record.valid or self._index == 1)
            )
            if keep:
                record.files = self.store.save_trial(record, waves or None)
            else:
                self.store.append_manifest(record)
        timings["persist"] = time.perf_counter() - t0
        record.features["timings"] = {k: round(v, 4) for k, v in timings.items()}
        if failure is not None:
            raise failure
        return record

    # ------------------------------------------------------------- 内部
    @staticmethod
    def _scope_config_drifted(
        snapshot: dict[str, Any],
        vertical_scale: float,
        timebase: float,
        memory_depth: int,
        channels: tuple[int, ...],
        tolerance: float = 0.02,
    ) -> bool:
        """拿施加后快照比对期望配置。任何关键项不符即视为外部改动过。"""
        try:
            if int(float(snapshot["memory_depth"])) != int(memory_depth):
                return True
            tb = float(snapshot["timebase_s_per_div"])
            if abs(tb - timebase) > abs(timebase) * tolerance:
                return True
            for channel in channels:
                cfg = snapshot["channels"][str(channel)]
                if str(cfg["display"]).upper() != "ON":
                    return True
                scale = float(cfg["scale_v_per_div"])
                if abs(scale - vertical_scale) > abs(vertical_scale) * tolerance:
                    return True
        except (KeyError, TypeError, ValueError):
            return True
        return False

    def _apply_bias(self, bias: Bias) -> None:
        assert self.psu is not None
        # 先设限流与保护,再给电压 —— 顺序反了就可能在没有限流的情况下加压
        self.psu.set_channel(bias.channel, voltage=0.0, current=bias.current)
        self.psu.set_channel(bias.channel, voltage=bias.voltage, current=bias.current)
        self.psu.set_output(bias.channel, True)

    def _apply_stimulus(self, stimulus: Stimulus) -> None:
        self.generator.safe_off()
        outputs = [stimulus.channel]
        if stimulus.mirror_channel is not None:
            outputs.append(stimulus.mirror_channel)
        for channel in outputs:
            self.generator.set_load(channel, None)      # 高阻:示波器输入是 1 MΩ
            self.generator.set_waveform(
                channel,
                freq_hz=stimulus.freq_hz,
                amplitude_vpp=stimulus.amplitude_vpp,
                offset_v=stimulus.offset_v,
            )
            self.generator.set_output(channel, True)

    def _analyse(self, waves: dict[int, Any], freq_hz: float) -> dict[str, Any]:
        channels = sorted(waves)
        if len(channels) != 2:
            return {"valid": False, "invalid_reason": "需要两路波形才能算增益"}
        vin, vout = waves[channels[0]], waves[channels[1]]
        try:
            measurement = measure_gain(vin, vout, freq_hz)
        except ValueError as exc:
            return {"valid": False, "invalid_reason": f"measure_gain 失败:{exc}"}
        data = measurement.as_dict()
        return data

    def close(self) -> None:
        """释放资源:关输出。"""
        try:
            self.generator.safe_off()
        finally:
            if self.psu is not None:
                self.psu.safe_off()


__all__ = [
    "Acquisition",
    "Bench",
    "Bias",
    "Budget",
    "BudgetExhausted",
    "ConfigRejected",
    "Stimulus",
    "TrialConfig",
    "validate",
]
