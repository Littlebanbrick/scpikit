"""Siglent SDG3162X 信号发生器驱动。

实测身份(经 LAN raw socket)::

    Siglent Technologies,SDG3162X,SDG3XA0Q900122,1.1.1.7R3

**Siglent 的指令风格与 RIGOL 不同**:不是"一条指令一个参数",而是
**逗号串起来的键值对**::

    C1:BSWV WVTP,SINE,FRQ,1000HZ,AMP,1V,OFST,0V,PHSE,0
    C1:OUTP ON,LOAD,HZ,PLRT,NOR

所以这个驱动只能复用 ``BaseTransport``,指令层要按本型号重写。

三个必须记住的陷阱:

1. **``AMP`` 是峰峰值(Vpp),不是幅度(peak)。** 实测 ``AMP,1V`` 对应
   ``HLEV,0.5V / LLEV,-0.5V / AMPVRMS,0.353553Vrms``。按"幅度"理解会让
   激励小一半,**所有增益读数大一半,而且每次都错得一样**。
2. **幅度超范围会被静默钳位。** 设 ``0.001V`` 回读 ``0.002V``(高阻负载最小值),
   而错误队列仍是 ``0,"No error"``。所以必须回读校验。
3. **负载阻抗设错,幅度差两倍。** ``LOAD,HZ``(高阻)与 ``LOAD,50`` 必须显式指定并回读。
"""

from __future__ import annotations

import re

from ...errors import InstrumentError, SettingMismatch
from ...transport.base import DEFAULT_TIMEOUT
from ..base import Identity, Instrument

# 回读值带单位:`1000HZ`、`1V`、`1e-06HZ`、`-0S`、`1.41421Vrms`、`20V`
_VALUE = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)")

# 各型号的最大输出幅度(高阻),用于校验;实测值同时从回读中取
DEFAULT_MAX_VPP = 20.0


def _num(text: str, what: str = "") -> float:
    """从带单位的回读值里取出数字。``1000HZ`` → 1000,``1e-06HZ`` → 1e-06。"""
    match = _VALUE.match(str(text).strip())
    if not match:
        raise InstrumentError(f"无法从 {text!r} 解析数值{f'({what})' if what else ''}")
    return float(match.group(1))


def _pairs(reply: str, prefix: str) -> dict[str, str]:
    """把 ``PREFIX KEY,VALUE,KEY,VALUE`` 解析成字典(键统一大写)。"""
    body = reply.strip()
    if not body.upper().startswith(prefix.upper()):
        raise InstrumentError(f"回读不以 {prefix!r} 开头:{reply!r}")
    tokens = [tok.strip() for tok in body[len(prefix) :].split(",")]
    if len(tokens) < 2:
        raise InstrumentError(f"{prefix} 回读没有键值对:{reply!r}")
    pairs: dict[str, str] = {}
    for i in range(0, len(tokens) - 1, 2):
        pairs[tokens[i].upper()] = tokens[i + 1]
    return pairs


def _require(pairs: dict[str, str], key: str, raw: str) -> float:
    if key not in pairs:
        raise InstrumentError(f"回读里缺少字段 {key}:{raw!r}")
    return _num(pairs[key], key)


class Sdg3162X(Instrument):
    """Siglent SDG3000X 系列(本项目为 SDG3162X)驱动。"""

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
        """读一条仪器错误。空队列返回 ``'0,"No error"'``。

        鼎阳会把**出错的指令原样带回**,例如
        ``-113,"Undefined header;C1:PHAS?"``,定位很方便。
        """
        return self.t.query("SYST:ERR?", timeout=self.timeout)

    def drain_errors(self, limit: int = 100) -> list[str]:
        """清空错误队列。判断"当前是否干净"必须清到空,理由见示波器驱动同名方法。"""
        errors: list[str] = []
        for _ in range(limit):
            reply = self.check_errors().strip()
            if reply.startswith("0,") or not reply:
                return errors
            errors.append(reply)
        return errors + ["(错误条数超过上限,可能仍在持续产生错误)"]

    def wait_ready(self) -> None:
        """等仪器把上一条指令执行完(``*OPC?`` 返回 ``1``)。"""
        if self.t.query("*OPC?", timeout=self.timeout).strip() != "1":
            raise InstrumentError("*OPC? 未返回 1,仪器可能仍在执行")

    # ------------------------------------------------------------- 波形
    def get_waveform(self, channel: int = 1) -> dict[str, float | str]:
        """读回一路的完整波形参数。

        ``amplitude_vpp`` 是**峰峰值**;``max_output_vpp`` 是当前负载下的上限。
        """
        raw = self.t.query(f"C{channel}:BSWV?", timeout=self.timeout)
        pairs = _pairs(raw, f"C{channel}:BSWV")
        return {
            "channel": channel,
            "wave": pairs.get("WVTP", ""),
            "freq_hz": _require(pairs, "FRQ", raw),
            "amplitude_vpp": _require(pairs, "AMP", raw),
            "amplitude_vrms": _require(pairs, "AMPVRMS", raw) if "AMPVRMS" in pairs else float("nan"),
            "offset_v": _require(pairs, "OFST", raw),
            "phase_deg": _require(pairs, "PHSE", raw) if "PHSE" in pairs else float("nan"),
            "max_output_vpp": _require(pairs, "MAX_OUTPUT_AMP", raw)
            if "MAX_OUTPUT_AMP" in pairs
            else DEFAULT_MAX_VPP,
            "high_v": _require(pairs, "HLEV", raw) if "HLEV" in pairs else float("nan"),
            "low_v": _require(pairs, "LLEV", raw) if "LLEV" in pairs else float("nan"),
        }

    def set_waveform(
        self,
        channel: int = 1,
        *,
        wave: str = "SINE",
        freq_hz: float,
        amplitude_vpp: float,
        offset_v: float = 0.0,
        phase_deg: float = 0.0,
        verify: bool = True,
    ) -> dict[str, float | str]:
        """设置波形。**``amplitude_vpp`` 是峰峰值** —— 单位见模块文档的陷阱一。"""
        if amplitude_vpp <= 0:
            raise ValueError(f"峰峰值必须为正,收到 {amplitude_vpp}")
        self.t.write(
            f"C{channel}:BSWV WVTP,{wave.upper()},FRQ,{freq_hz:.12g},"
            f"AMP,{amplitude_vpp:.12g},OFST,{offset_v:.12g},PHSE,{phase_deg:.12g}",
            timeout=self.timeout,
        )
        if not verify:
            return {}
        state = self.get_waveform(channel)
        self._verify(state["freq_hz"], freq_hz, f"CH{channel} 频率")
        self._verify(state["amplitude_vpp"], amplitude_vpp, f"CH{channel} 峰峰值")
        self._verify(state["offset_v"], offset_v, f"CH{channel} 直流偏置", absolute_tol=5e-3)
        return state

    # ------------------------------------------------------------- 输出
    def get_output(self, channel: int = 1) -> dict[str, object]:
        raw = self.t.query(f"C{channel}:OUTP?", timeout=self.timeout)
        body = raw.strip()
        prefix = f"C{channel}OUTP"
        if not body.upper().startswith(prefix):
            raise InstrumentError(f"输出回读格式异常:{raw!r}")
        tokens = [tok.strip() for tok in body[len(prefix) :].split(",") if tok.strip()]
        if not tokens:
            raise InstrumentError(f"输出回读为空:{raw!r}")
        on = tokens[0].upper() == "ON"
        pairs = {}
        for i in range(1, len(tokens) - 1, 2):
            pairs[tokens[i].upper()] = tokens[i + 1]
        load = pairs.get("LOAD", "")
        return {
            "channel": channel,
            "on": on,
            "load": None if load.upper() == "HZ" else _num(load, "LOAD"),
            "load_raw": load,
        }

    def set_output(self, channel: int = 1, on: bool = True) -> dict[str, object]:
        self.t.write(f"C{channel}:OUTP {'ON' if on else 'OFF'}", timeout=self.timeout)
        return self.get_output(channel)

    def set_load(self, channel: int = 1, ohms: float | None = None) -> dict[str, object]:
        """设定负载阻抗。``ohms=None`` 表示高阻(High-Z)。

        **这一项设错,实际输出幅度会差两倍**,而波形看上去完全正常。
        """
        token = "HZ" if ohms is None else f"{ohms:g}"
        self.t.write(f"C{channel}:OUTP LOAD,{token}", timeout=self.timeout)
        state = self.get_output(channel)
        expected = None if ohms is None else float(ohms)
        if state["load"] is None and expected is None:
            return state
        if state["load"] is None or expected is None or abs(float(state["load"]) - expected) > 1.0:
            raise SettingMismatch(
                f"CH{channel} 负载阻抗未生效:设定 {token},回读 {state['load_raw']!r}。"
                "幅度会因此成倍偏离,必须查清再测。"
            )
        return state

    def snapshot(self, *, channels: tuple[int, ...] = (1, 2)) -> dict[str, object]:
        """当前状态快照 —— 每个 trial 都要存一份,否则"可复现"是空话。"""
        ident = self.identity
        snap: dict[str, object] = {
            "idn": ident.raw,
            "model": ident.model,
            "serial": ident.serial,
            "firmware": ident.firmware,
            "channels": {},
        }
        for channel in channels:
            merged: dict[str, object] = {}
            merged.update(self.get_waveform(channel))
            merged.update(self.get_output(channel))
            snap["channels"][str(channel)] = merged
        return snap

    def safe_off(self) -> list[str]:
        """关掉所有通道的输出。**设置波形之前应先调用一次。**"""
        problems: list[str] = []
        for channel in (1, 2):
            try:
                self.set_output(channel, False)
            except InstrumentError as exc:
                problems.append(f"CH{channel}: {exc}")
        return problems

    # ------------------------------------------------------------- 内部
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
        if not ok:
            message = f"{what}回读不符:设定 {expected:g},回读 {actual:g}"
            if self.strict:
                raise SettingMismatch(
                    message
                    + " —— 该型号会静默把超范围的值改成边界值(例如峰峰值下限 2 mVpp),"
                    "所以这个偏差往往意味着设定值本身越界了"
                )


__all__ = ["Sdg3162X"]
