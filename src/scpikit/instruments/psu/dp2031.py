"""RIGOL DP2031 三通道可编程电源驱动。

实测身份(经 LAN raw socket 5555)::

    Rigol Technologies,DP2031,DP2A284801144,00.01.02.00.07

实测过的行为(全部来自真机,不是照手册猜的):

===============  ====================================================
设定              ``:APPLy CH1,<V>,<A>``;**单独给电压也可**(``:APPLy CH1,0.5``)
设定回读          ``:APPLy? CH1`` → ``CH1:32V/3A,0.500,0.1000``
                  —— **回读里自带该通道的额定值**,所以不必在代码里硬编码能力上限
输出开关          ``:OUTPut CH1,ON`` / ``:OUTPut CH1,OFF``
输出状态回读      ``:OUTPut:STATe? CH1`` → ``0`` / ``1``(不是 ON/OFF)
测量回读          ``:MEASure:VOLTage?`` / ``:CURRent?`` / ``:POWEr?``
保护              ``:OUTPut:OVP:VALue?`` / ``:OCP:VALue?``(出厂为额定的 110%)
超范围            **报错** ``-222,"Data out of range"``,不像示波器/发生器那样静默钳位
``:VOLTage CH1,0.5``  **无效**,报 ``-109,"Missing parameter"`` —— 别用这个写法
===============  ====================================================

因为超范围会明确报错,这台比另两台"诚实"。但驱动仍然**写入后回读校验**:
报错只说明设备拒了,回读才说明它当前真的是什么。
"""

from __future__ import annotations

import re

from ...errors import InstrumentError, SettingMismatch
from ...transport.base import DEFAULT_TIMEOUT
from ..base import Identity, Instrument

CHANNELS = (1, 2, 3)

# 失败时作为兜底;正常情况下一律从 :APPLy? 的回读里读真实额定值
FALLBACK_RATING = {1: (32.0, 3.0), 2: (32.0, 3.0), 3: (6.0, 5.0)}

_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _num(text: str, what: str = "") -> float:
    match = _NUMBER.search(str(text))
    if not match:
        raise InstrumentError(f"无法从 {text!r} 解析数值{f'({what})' if what else ''}")
    return float(match.group(0))


def _on_off(value: object) -> bool:
    """``:OUTPut:STATe?`` 回 ``0``/``1``,别当成 ``ON``/``OFF`` 解析。"""
    return str(value).strip().upper() in ("1", "ON", "TRUE")


class Dp2031(Instrument):
    """RIGOL DP2000 系列(本项目为 DP2031)驱动。"""

    def __init__(
        self,
        transport,
        *,
        strict: bool = True,
        readback_tolerance: float = 0.02,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.t = transport
        self.strict = strict
        self.readback_tolerance = readback_tolerance
        self.timeout = timeout
        self._identity: Identity | None = None

    # ------------------------------------------------------------- 基础
    def identify(self) -> Identity:
        self._identity = Identity.parse(self.t.query("*IDN?", timeout=self.timeout))
        return self._identity

    @property
    def identity(self) -> Identity:
        return self._identity if self._identity is not None else self.identify()

    def check_errors(self) -> str:
        return self.t.query(":SYSTem:ERRor?", timeout=self.timeout)

    def drain_errors(self, limit: int = 100) -> list[str]:
        """清空错误队列。判断"当前是否干净"必须清到空,理由同另两台仪器。"""
        errors: list[str] = []
        for _ in range(limit):
            reply = self.check_errors().strip()
            if reply.startswith("0") or not reply:
                return errors
            errors.append(reply)
        return errors + ["(错误条数超上限,可能仍在持续产生错误)"]

    def wait_ready(self) -> None:
        """等指令执行完。``*OPC?`` 实测回 ``+1``(带正号)。"""
        reply = self.t.query("*OPC?", timeout=self.timeout).strip()
        if not reply.lstrip("+").startswith("1"):
            raise InstrumentError(f"*OPC? 回读异常:{reply!r}")

    # ------------------------------------------------------------- 通道设定
    def get_channel(self, channel: int) -> dict[str, float | bool]:
        """读一路的设定值与额定能力。

        ``:APPLy?`` 的回读形如 ``CH1:32V/3A,0.500,0.1000`` ——
        额定值直接来自设备,所以请求越界前就能给出准确的上限。
        """
        self._check_channel(channel)
        raw = self.t.query(f":APPLy? CH{channel}", timeout=self.timeout).strip()
        head, sep, rest = raw.partition(":")
        if not sep or not head.upper().startswith(f"CH{channel}"):
            raise InstrumentError(f"CH{channel} 的设定回读格式异常:{raw!r}")
        rating, _, levels = rest.partition(",")
        rating_v, _, rating_a = rating.partition("/")
        volts_txt, _, amps_txt = levels.partition(",")
        return {
            "channel": channel,
            "voltage": _num(volts_txt, "电压"),
            "current": _num(amps_txt or "nan", "限流"),
            "rating_voltage": _num(rating_v, "额定电压"),
            "rating_current": _num(rating_a, "额定电流"),
            "raw": raw,
        }

    def set_channel(
        self, channel: int, *, voltage: float, current: float | None = None, verify: bool = True
    ) -> dict[str, float | bool]:
        """设定电压与限流。

        **先做越界检查**,用设备自己回报的额定值,而不是代码里写死的数;
        写入后再回读校验。这台虽然会明确报 ``-222``,但"报错"只说明被拒,
        "回读"才说明此刻真的是什么。
        """
        self._check_channel(channel)
        if current is None:
            command = f":APPLy CH{channel},{voltage:.6g}"
        else:
            command = f":APPLy CH{channel},{voltage:.6g},{current:.6g}"

        want = self._check_range(channel, voltage, current)
        self.t.write(command, timeout=self.timeout)
        if not verify:
            return want
        state = self.get_channel(channel)
        self._verify(state["voltage"], voltage, f"CH{channel} 电压", absolute_tol=5e-3)
        if current is not None:
            self._verify(state["current"], current, f"CH{channel} 限流", absolute_tol=5e-3)
        return state

    def _check_range(
        self, channel: int, voltage: float, current: float | None
    ) -> dict[str, float | bool]:
        try:
            state = self.get_channel(channel)
            rating_v = float(state["rating_voltage"])
            rating_a = float(state["rating_current"])
        except (InstrumentError, ValueError):
            rating_v, rating_a = FALLBACK_RATING.get(channel, (32.0, 3.0))
        if abs(voltage) > rating_v + 1e-9:
            raise ValueError(
                f"CH{channel} 电压 {voltage:g} V 超出额定 {rating_v:g} V —— "
                "设备会报 -222,先在本地拦住"
            )
        if current is not None and abs(current) > rating_a + 1e-9:
            raise ValueError(
                f"CH{channel} 限流 {current:g} A 超出额定 {rating_a:g} A"
            )
        return {"channel": channel, "voltage": voltage, "current": current or 0.0,
                "rating_voltage": rating_v, "rating_current": rating_a}

    # ------------------------------------------------------------- 输出
    def get_output(self, channel: int) -> bool:
        self._check_channel(channel)
        return _on_off(self.t.query(f":OUTPut:STATe? CH{channel}", timeout=self.timeout))

    def set_output(self, channel: int, on: bool) -> bool:
        self._check_channel(channel)
        self.t.write(f":OUTPut CH{channel},{'ON' if on else 'OFF'}", timeout=self.timeout)
        actual = self.get_output(channel)
        if actual != on:
            raise SettingMismatch(
                f"CH{channel} 输出状态未生效:请求 {'ON' if on else 'OFF'},回读 {actual}"
            )
        return actual

    # ------------------------------------------------------------- 测量
    def measure(self, channel: int) -> dict[str, float]:
        """回读实际输出电压 / 电流 / 功率。**这是判断"电路是否已跑飞"的第一手证据。**"""
        self._check_channel(channel)
        # 逐条查询。链式查询(`A?;B?`)只在示波器上验证过,DP2031 没测过 ——
        # 不能把没验证的能力写进驱动。电源操作本来也不是性能瓶颈。
        volts = _num(
            self.t.query(f":MEASure:VOLTage? CH{channel}", timeout=self.timeout), "实测电压"
        )
        amps = _num(
            self.t.query(f":MEASure:CURRent? CH{channel}", timeout=self.timeout), "实测电流"
        )
        watts = _num(
            self.t.query(f":MEASure:POWEr? CH{channel}", timeout=self.timeout), "实测功率"
        )
        return {"voltage": volts, "current": amps, "power": watts}

    # ------------------------------------------------------------- 保护
    def get_protection(self, channel: int) -> dict[str, float]:
        self._check_channel(channel)
        ovp = _num(
            self.t.query(f":OUTPut:OVP:VALue? CH{channel}", timeout=self.timeout), "过压保护"
        )
        ocp = _num(
            self.t.query(f":OUTPut:OCP:VALue? CH{channel}", timeout=self.timeout), "过流保护"
        )
        return {"ovp": ovp, "ocp": ocp}

    def set_protection(
        self, channel: int, *, ovp: float | None = None, ocp: float | None = None
    ) -> dict[str, float]:
        """设置过压 / 过流保护阈值。**限流保护要在开输出之前设好。**"""
        self._check_channel(channel)
        if ovp is not None:
            self.t.write(f":OUTPut:OVP:VALue CH{channel},{ovp:.6g}", timeout=self.timeout)
        if ocp is not None:
            self.t.write(f":OUTPut:OCP:VALue CH{channel},{ocp:.6g}", timeout=self.timeout)
        return self.get_protection(channel)

    # ------------------------------------------------------------- 安全与快照
    def safe_off(self) -> list[str]:
        """关掉全部通道输出。每次实验结束都要调,别依赖人工断电。"""
        problems: list[str] = []
        for channel in CHANNELS:
            try:
                self.set_output(channel, False)
            except InstrumentError as exc:
                problems.append(f"CH{channel}: {exc}")
        return problems

    def snapshot(self, *, channels: tuple[int, ...] = CHANNELS) -> dict[str, object]:
        ident = self.identity
        snap: dict[str, object] = {
            "idn": ident.raw,
            "model": ident.model,
            "serial": ident.serial,
            "firmware": ident.firmware,
            "channels": {},
        }
        for channel in channels:
            entry: dict[str, object] = {}
            try:
                entry.update(self.get_channel(channel))
            except InstrumentError as exc:
                entry["error"] = str(exc)
            try:
                entry["output_on"] = self.get_output(channel)
                entry.update(self.measure(channel))
                entry.update(self.get_protection(channel))
            except InstrumentError as exc:
                entry["error"] = str(exc)
            snap["channels"][str(channel)] = entry
        return snap

    # ------------------------------------------------------------- 内部
    @staticmethod
    def _check_channel(channel: int) -> None:
        if channel not in CHANNELS:
            raise ValueError(f"通道号必须是 {CHANNELS},收到 {channel}")

    def _verify(
        self,
        actual: float,
        expected: float,
        what: str,
        *,
        absolute_tol: float | None = None,
    ) -> None:
        if absolute_tol is not None:
            ok = abs(actual - expected) <= absolute_tol + abs(expected) * 1e-6
        elif expected == 0:
            ok = abs(actual) <= 1e-12
        else:
            ok = abs(actual - expected) <= abs(expected) * self.readback_tolerance
        if not ok and self.strict:
            raise SettingMismatch(f"{what}回读不符:设定 {expected:g},回读 {actual:g}")


__all__ = ["Dp2031", "CHANNELS"]
