"""假 SDG3162X:按真机回读格式构造应答,用于无硬件开发与回归。

回读格式照抄实测值,包括那些容易踩的细节:值带单位、``AMP`` 是峰峰值、
``PERI``/``AMPVRMS``/``HLEV``/``LLEV`` 是派生量、``DLY`` 会回 ``-0S``。
"""

from __future__ import annotations

import time

from ...errors import TransportError
from ...transport.base import BaseTransport

_SUFFIX = {1: "S"}


class FakeSdg3162X(BaseTransport):
    """一台 Siglent SDG3162X 的软件替身(单命令行、链式不支持)。"""

    def __init__(
        self,
        *,
        idn: str = "Siglent Technologies,SDG3162X,SDG00000000000,1.1.1.7R3",
        max_vpp: float = 20.0,
        min_vpp: float = 0.002,
        honor_amplitude: bool = True,
    ) -> None:
        super().__init__()
        self.idn = idn
        self.max_vpp = max_vpp
        self.min_vpp = min_vpp
        self._honor_amplitude = honor_amplitude
        self.channels = {
            ch: {"wave": "SINE", "freq": 1000.0, "amp": 4.0, "ofst": 0.0,
                 "phse": 0.0, "on": True, "load": "HZ"}
            for ch in (1, 2)
        }
        self.error_queue: list[str] = []
        self.commands: list[str] = []
        self._pending = bytearray()

    # ---------------------------------------------------------------- 钩子
    def _send(self, data: bytes) -> None:
        command = data.decode("ascii", "replace").strip()
        if not command:
            return
        self.commands.append(command)
        self._pending += self._dispatch(command).encode("ascii", "replace")

    def _recv(self, timeout: float) -> bytes:
        if self._pending:
            chunk = bytes(self._pending)
            self._pending.clear()
            return chunk
        time.sleep(min(max(timeout, 0.0), 0.005))
        return b""

    def _close(self) -> None:
        self._pending.clear()

    # ---------------------------------------------------------------- 派发
    def _dispatch(self, command: str) -> str:
        upper = command.upper()

        if upper == "*IDN?":
            return self.idn + "\n"
        if upper == "*OPC?":
            return "1\n"
        if upper.startswith("SYST:ERR"):
            if self.error_queue:
                return self.error_queue.pop(0) + "\n"
            return '0,"No error"\n'

        for ch in (1, 2):
            wave_query = f"C{ch}:BSWV?"
            if upper == wave_query:
                return self._bswv_reply(ch) + "\n"
            if upper.startswith(f"C{ch}:BSWV "):
                self._apply_bswv(ch, command[len(f"C{ch}:BSWV "):])
                return ""
            if upper == f"C{ch}:OUTP?":
                state = self.channels[ch]
                return f"C{ch}OUTP {'ON' if state['on'] else 'OFF'},LOAD,{state['load']},PLRT,NOR\n"
            if upper.startswith(f"C{ch}:OUTP "):
                self._apply_outp(ch, command[len(f"C{ch}:OUTP "):])
                return ""

        # 未知指令:真机会记进错误队列并把指令原样带回
        self.error_queue.append(f'-113,"Undefined header;{command}"')
        raise TransportError(f"未知指令 {command}")

    def _apply_bswv(self, ch: int, payload: str) -> None:
        tokens = [tok.strip() for tok in payload.split(",")]
        pairs = {tokens[i].upper(): tokens[i + 1] for i in range(0, len(tokens) - 1, 2)}
        state = self.channels[ch]
        if "WVTP" in pairs:
            state["wave"] = pairs["WVTP"].upper()
        if "FRQ" in pairs and self._honor_amplitude:
            state["freq"] = _num(pairs["FRQ"])
        if "AMP" in pairs:
            want = _num(pairs["AMP"])
            if self._honor_amplitude:
                # 真机静默钳位到合法范围,错误队列不报错
                state["amp"] = min(max(want, self.min_vpp), self.max_vpp)
        if "OFST" in pairs:
            state["ofst"] = _num(pairs["OFST"])
        if "PHSE" in pairs:
            state["phse"] = _num(pairs["PHSE"])

    def _apply_outp(self, ch: int, payload: str) -> None:
        tokens = [tok.strip() for tok in payload.split(",") if tok.strip()]
        state = self.channels[ch]
        if tokens and tokens[0].upper() in ("ON", "OFF"):
            state["on"] = tokens[0].upper() == "ON"
            tokens = tokens[1:]
        pairs = {tokens[i].upper(): tokens[i + 1] for i in range(0, len(tokens) - 1, 2)}
        if "LOAD" in pairs:
            raw = pairs["LOAD"].upper()
            if raw == "HZ":
                state["load"] = "HZ"
                self.max_vpp = 20.0
            else:
                state["load"] = f"{_num(raw):g}"
                self.max_vpp = 10.0

    def _bswv_reply(self, ch: int) -> str:
        s = self.channels[ch]
        vpp = float(s["amp"])
        vrms = vpp / (2 * 2 ** 0.5)
        half = vpp / 2.0
        period = 1.0 / float(s["freq"]) if s["freq"] else 0.0
        return (
            f"C{ch}:BSWV WVTP,{s['wave']},FRQ,{_fmt(s['freq'])}HZ,PERI,{_fmt(period)}S,"
            f"AMP,{_fmt(vpp)}V,AMPVRMS,{_fmt(vrms)}Vrms,MAX_OUTPUT_AMP,{_fmt(self.max_vpp)}V,"
            f"OFST,{_fmt(s['ofst'])}V,DLY,-0S,DIFF_OFST,0V,"
            f"HLEV,{_fmt(half + s['ofst'])}V,LLEV,{_fmt(-half + s['ofst'])}V,PHSE,{_fmt(s['phse'])}"
        )


def _num(text: str) -> float:
    import re

    match = re.match(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)", str(text).strip())
    if not match:
        raise TransportError(f"无法解析数值:{text!r}")
    return float(match.group(1))


def _fmt(value: float) -> str:
    """按真机风格输出:整数不带小数点,其余用紧凑记数法。"""
    if float(value) == int(float(value)) and abs(float(value)) < 1e9:
        return str(int(float(value)))
    return f"{float(value):.6g}"


__all__ = ["FakeSdg3162X"]
