"""台架体检:三台仪器一次问完 —— **只读**。

和 :mod:`scpikit.discover` 的分工:

* ``discover`` 回答"**谁在哪个地址上**"(扫网段,按 ``*IDN?`` 的型号认角色);
* 这里回答"**三台现在能不能用、状态干不干净、有没有人正在用**"。

**默认只读**:不设任何参数、不开任何输出、不启动采集。
因为台架常常有人正在用(接了电路板在跑实验),体检不能把别人的实验搅了 ——
相反,它要如实说出"输出还开着,有人在用",而不是把它当成故障。

只读不等于不写:清错误队列要读一条删一条,那是必要的信息卫生,
而且错误队列本来是累积的,清掉只会让人少踩一次坑。
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field

from .errors import AfeLabError
from .instruments.generator.sdg3162x import Sdg3162X
from .instruments.psu.dp2031 import Dp2031
from .instruments.scope.mho954 import RigolMHO

#: 角色 → 中文名(报告里用)
ROLE_LABELS = {"scope": "示波器", "generator": "发生器", "psu": "电源"}

#: 往返延迟测几次取中位数:一次可能是偶然,中位数才说明链路的常态
LATENCY_SAMPLES = 5


@dataclass
class InstrumentReport:
    """一台仪器的体检结果。"""

    role: str
    ok: bool = True
    identity: dict[str, str] = field(default_factory=dict)
    latency_ms: float | None = None
    #: 进场时清出来的历史错误(队列是累积的,不清会把陈年旧账当成当下故障)
    stale_errors: list[str] = field(default_factory=list)
    #: 还开着的输出,例如 ["CH1"] —— 说明台架**正被使用**
    outputs_on: list[str] = field(default_factory=list)
    #: 各角色的状态读数(档位、时基、深度、设定值、实测值…)
    readings: dict[str, object] = field(default_factory=dict)
    #: 真故障(不是"有人在用")
    problems: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return ROLE_LABELS.get(self.role, self.role)

    def as_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "ok": self.ok,
            "identity": self.identity,
            "latency_ms": self.latency_ms,
            "stale_errors": self.stale_errors,
            "outputs_on": self.outputs_on,
            "readings": self.readings,
            "problems": self.problems,
        }


@dataclass
class BenchReport:
    """一次台架体检的完整结果。"""

    instruments: list[InstrumentReport] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def busy(self) -> bool:
        """有人正在用台架(有输出还开着)。"""
        return any(report.outputs_on for report in self.instruments)

    @property
    def ok(self) -> bool:
        return not self.missing and all(report.ok for report in self.instruments)

    @property
    def problems(self) -> list[str]:
        out = [f"缺少{ROLE_LABELS.get(role, role)}" for role in self.missing]
        for report in self.instruments:
            out.extend(f"{report.label}:{p}" for p in report.problems)
        return out

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "busy": self.busy,
            "missing": self.missing,
            "problems": self.problems,
            "instruments": [r.as_dict() for r in self.instruments],
        }


def measure_latency(driver: object, samples: int = LATENCY_SAMPLES) -> float | None:
    """量一次往返延迟的中位数(ms)。这条链路的耗时是会变的,所以现量。"""
    values: list[float] = []
    try:
        for _ in range(samples):
            start = time.perf_counter()
            driver.identify()  # type: ignore[attr-defined]
            values.append((time.perf_counter() - start) * 1000.0)
    except AfeLabError:
        return None
    if not values:
        return None
    return round(statistics.median(values), 1)


def _identity(driver: object) -> dict[str, str]:
    ident = driver.identify()  # type: ignore[attr-defined]
    return {
        "model": str(getattr(ident, "model", "")),
        "serial": str(getattr(ident, "serial", "")),
        "firmware": str(getattr(ident, "firmware", "")),
        "vendor": str(getattr(ident, "vendor", "")),
    }


def probe_scope(driver: RigolMHO) -> InstrumentReport:
    """示波器:身份、延迟、历史错误、当前档位/时基/深度/采样率、触发状态。

    **不采集**:不 ``:RUN`` 也不 ``:SINGle`` —— 那会改掉别人正在看的波形。
    """
    report = InstrumentReport(role="scope")
    report.identity = _identity(driver)
    report.latency_ms = measure_latency(driver)
    report.stale_errors = driver.drain_errors()

    snapshot = driver.snapshot(channels=(1, 2))
    report.readings["channels"] = snapshot.get("channels", {})
    report.readings["timebase_s_per_div"] = snapshot.get("timebase_s_per_div")
    report.readings["memory_depth"] = snapshot.get("memory_depth")
    report.readings["sample_rate_hz"] = snapshot.get("sample_rate_hz")
    try:
        report.readings["trigger_status"] = driver.t.query(
            ":TRIGger:STATus?", timeout=driver.timeout
        ).strip()
    except AfeLabError as exc:            # 只读诊断:这一项查不到不影响结论
        report.readings["trigger_status"] = f"查询失败:{exc}"
    return report


def probe_generator(driver: Sdg3162X) -> InstrumentReport:
    """发生器:两路的波形设定与输出状态。输出开着 = 台架正被占用。"""
    report = InstrumentReport(role="generator")
    report.identity = _identity(driver)
    report.latency_ms = measure_latency(driver)
    report.stale_errors = driver.drain_errors()

    waveforms: dict[str, object] = {}
    for channel in (1, 2):
        waveforms[f"CH{channel}"] = driver.get_waveform(channel)
        if driver.get_output(channel).get("on"):
            report.outputs_on.append(f"CH{channel}")
    report.readings["waveform"] = waveforms
    return report


def probe_psu(driver: Dp2031) -> InstrumentReport:
    """电源:三路的设定、保护阈值与**实测值**。输出开着 = 台架正被占用。"""
    report = InstrumentReport(role="psu")
    report.identity = _identity(driver)
    report.latency_ms = measure_latency(driver)
    report.stale_errors = driver.drain_errors()

    channels: dict[str, object] = {}
    for channel in (1, 2, 3):
        entries = {
            "setpoint": driver.get_channel(channel),
            "protection": driver.get_protection(channel),
            "measured": driver.measure(channel),
        }
        channels[f"CH{channel}"] = entries
        if driver.get_output(channel):
            report.outputs_on.append(f"CH{channel}")
    report.readings["channels"] = channels
    return report


def bench_health(
    scope: RigolMHO,
    generator: Sdg3162X,
    psu: Dp2031 | None = None,
    *,
    missing: list[str] | None = None,
) -> BenchReport:
    """跑一遍三台仪器的只读体检。

    某台仪器抛异常时,记成该台的问题,不影响其余两台 ——
    体检的意义是把"哪台出问题"说清楚,不是遇到第一个错误就退出。
    """
    report = BenchReport(missing=list(missing or []))
    for role, driver in (("scope", scope), ("generator", generator), ("psu", psu)):
        if driver is None:
            continue
        runner = {"scope": probe_scope, "generator": probe_generator, "psu": probe_psu}[role]
        try:
            report.instruments.append(runner(driver))
        except AfeLabError as exc:
            failed = InstrumentReport(role=role)
            failed.ok = False
            failed.problems.append(f"{type(exc).__name__}: {exc}")
            report.instruments.append(failed)
    return report


__all__ = [
    "BenchReport",
    "InstrumentReport",
    "ROLE_LABELS",
    "bench_health",
    "measure_latency",
    "probe_generator",
    "probe_psu",
    "probe_scope",
]
