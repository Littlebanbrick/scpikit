#!/usr/bin/env python3
"""RIGOL DP2031 原语探测:先问清"它会怎么回话",再写驱动。

已确认该机有 raw socket(5555),所以和另两台一样走 ``TcpTransport``。
``*IDN?`` 实测回:``Rigol Technologies,DP2031,DP2A284801144,00.01.02.00.07``。

**默认只读,一个字节都不写。** 三档:

    不带参数         只读:身份、错误队列、三通道设定/测量/输出状态 + 候选查询清单
    --apply          用 0.5 V / 0.1 A 的低值试设定语法,并试超范围值看是否静默钳位
    --enable-output  额外测输出开关(需二次确认)

无论哪档,结束时都保证输出为关;``--apply`` 之后会把 CH1 压回 0 V 并说明改动。

用法::

    python3 scripts/psu_probe.py --host 192.168.1.171
    python3 scripts/psu_probe.py --host 192.168.1.171 --apply
"""

from __future__ import annotations

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

CHANNELS = ("CH1", "CH2", "CH3")

QUERIES = [
    "*IDN?",
    "*OPC?",
    ":SYSTem:ERRor?",
    ":INSTrument:NSELect?",
    ":APPLy? CH1",
    ":APPLy? CH2",
    ":APPLy? CH3",
    ":SOURce1:VOLTage?",
    ":SOURce1:CURRent?",
    ":OUTPut:STATe? CH1",
    ":OUTPut:OVP:VALue? CH1",
    ":OUTPut:OCP:VALue? CH1",
    ":MEASure:VOLTage? CH1",
    ":MEASure:CURRent? CH1",
    ":MEASure:POWEr? CH1",
]


def drain(t) -> list[str]:
    errors = []
    for _ in range(50):
        try:
            reply = t.query(":SYSTem:ERRor?", timeout=3.0).strip()
        except AfeLabError:
            return errors + ["(:SYSTem:ERRor? 无回应)"]
        if reply.startswith("0") or not reply:
            return errors
        errors.append(reply)
    return errors


def ask_safe(t, command: str, timeout: float = 3.0) -> tuple[str | None, str]:
    """发一条只读查询。返回 (回读值或 None, 判定说明)。

    空回读**不算成功** —— 上一轮在另一台机器上,14 条空回读被我判成了 ✅。
    """
    drain(t)
    try:
        reply = t.query(command, timeout=timeout).strip()
    except AfeLabError as exc:
        drain(t)
        return None, f"❌ 无回应({type(exc).__name__})"
    errors = drain(t)
    if errors:
        return None, f"❌ 被拒绝:{errors[-1]}"
    if not reply:
        return None, "⚠️ 接受但回读为空"
    return reply, f"✅ {reply!r}"


def probe_queries(t) -> None:
    print("=" * 70)
    print("一、只读探测:哪些查询被接受、回读长什么样")
    print("=" * 70)
    for cmd in QUERIES:
        _value, note = ask_safe(t, cmd)
        print(f"  {cmd:26s} → {note}")


def probe_channels(t) -> None:
    print("\n" + "=" * 70)
    print("二、三通道的设定值与测量值")
    print("=" * 70)
    for ch in CHANNELS:
        parts = []
        for label, cmd in (
            ("APPLy", f":APPLy? {ch}"),
            ("V", f":MEASure:VOLTage? {ch}"),
            ("A", f":MEASure:CURRent? {ch}"),
            ("OUT", f":OUTPut:STATe? {ch}"),
        ):
            value, note = ask_safe(t, cmd)
            parts.append(f"{label}={'∅' if value is None else value!r}")
        print(f"  {ch:4s} " + "  ".join(parts))


def probe_apply(t) -> None:
    print("\n" + "=" * 70)
    print("三、设定语法与静默钳位(0.5 V / 0.1 A,输出保持关)")
    print("=" * 70)

    def attempt(label: str, command: str) -> None:
        drain(t)
        try:
            t.write(command, timeout=5.0)
        except AfeLabError as exc:
            print(f"  {label:32s} → ❌ 写入失败:{exc}")
            return
        errors = drain(t)
        back, note = ask_safe(t, ":APPLy? CH1")
        mark = f"❌ {errors[-1]}" if errors else note
        print(f"  {label:32s} → {mark}")

    attempt("APPLy CH1,0.5,0.1", ":APPLy CH1,0.5,0.1")
    attempt("APPLy CH1,0.5", ":APPLy CH1,0.5")
    attempt("电压命令 :VOLTage CH1,0.5", ":VOLTage CH1,0.5")
    attempt("限流命令 :CURRent CH1,0.1", ":CURRent CH1,0.1")
    attempt("超范围:CH1 设 40 V", ":APPLy CH1,40,0.1")
    attempt("超范围:CH1 限流 5 A", ":APPLy CH1,0.5,5")

    drain(t)
    t.write(":APPLy CH1,0,0.1", timeout=5.0)
    drain(t)
    print("  已把 CH1 设回 0 V / 0.1 A")


def probe_output(t) -> None:
    print("\n" + "=" * 70)
    print("四、输出开关(CH1,0.5 V / 0.1 A,端子空载)")
    print("=" * 70)
    drain(t)
    t.write(":APPLy CH1,0.5,0.1", timeout=5.0)
    drain(t)
    for cmd in (":OUTPut CH1,ON", ":OUTPut CH1,OFF"):
        drain(t)
        try:
            t.write(cmd, timeout=5.0)
            errors = drain(t)
            print(f"  {cmd:26s} → " + (f"❌ {errors[-1]}" if errors else "✅ 接受"))
        except AfeLabError as exc:
            print(f"  {cmd:26s} → ❌ {exc}")
    for label, cmd in (("OUT状态", ":OUTPut:STATe? CH1"),
                       ("电压回读", ":MEASure:VOLTage? CH1"),
                       ("电流回读", ":MEASure:CURRent? CH1")):
        value, note = ask_safe(t, cmd)
        print(f"  {label:10s} {cmd:26s} → {note}")


def shutdown(t, touched: bool) -> None:
    print("\n" + "=" * 70)
    print("收尾" + (":关输出、CH1 归零" if touched else ":(只读模式,未做任何修改)"))
    print("=" * 70)
    if touched:
        for cmd in (":OUTPut CH1,OFF", ":APPLy CH1,0,0.1"):
            try:
                t.write(cmd, timeout=5.0)
                drain(t)
            except AfeLabError:
                pass
    for label, cmd in (("三通道输出状态", ":OUTPut:STATe? CH1"),
                       ("CH1 设定", ":APPLy? CH1")):
        value, note = ask_safe(t, cmd)
        print(f"  {label:14s} → {note}")
    if touched:
        print("  已关闭 CH1 输出并压回 0 V。若原来有别的设定,需在面板上恢复。")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="RIGOL DP2031 原语探测(默认只读)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--host", required=True, metavar="HOST", help="电源地址")
    p.add_argument("--port", type=int, default=5555, help="SCPI 端口")
    p.add_argument("--apply", action="store_true", help="额外尝试低值设定并回读")
    p.add_argument("--enable-output", action="store_true",
                   help="额外测输出开关(需二次确认)")
    args = p.parse_args(argv)

    try:
        transport = TcpTransport(args.host, port=args.port)
    except AfeLabError as exc:
        print(f"连接失败:{exc}", file=sys.stderr)
        return 2

    with transport as t:
        try:
            idn = t.query("*IDN?", timeout=5.0).strip()
        except AfeLabError as exc:
            print(f"读 *IDN? 失败:{exc}", file=sys.stderr)
            return 3
        print(f"电源:{idn}")
        stale = drain(t)
        if stale:
            print(f"  ! 清掉 {len(stale)} 条历史错误:{stale[-1]}")

        probe_queries(t)
        probe_channels(t)

        if args.apply:
            probe_apply(t)

        if args.enable_output:
            print("\n⚠️ 即将测试输出开关。请确认 CH1 输出端**没有接任何负载**,")
            print("   电压将设为 0.5 V、限流 0.1 A。")
            try:
                input("   确认无误请回车;Ctrl-C 可中止…")
            except (EOFError, KeyboardInterrupt):
                print("   已跳过输出测试")
            else:
                probe_output(t)

        shutdown(t, touched=args.apply or args.enable_output)
        left = drain(t)
        print("\n错误队列干净。" if not left else f"\n错误队列仍有:{left[-1]}")
        print("把上面的输出整段贴回来。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
