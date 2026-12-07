#!/usr/bin/env python3
"""RIGOL DP1308A 原语探测:先问清"它会怎么回话",再写驱动。

写这个脚本的直接原因:今天在示波器上连错了四次,根子是**用一个没验证过的仪器行为模型
去写代码**。电源比示波器更危险 —— 它能让电压、电流真的加到东西上,所以更不能靠猜。

**默认只做只读探测,不改变任何输出状态。** 三档开关:

    不带参数            → 只读:身份、错误队列、各通道设定值、测量值、输出状态
    --apply             → 额外尝试低值设定(0.5 V / 0.1 A)并回读,验证设定语法与静默钳位
    --enable-output      → 额外测"开输出/关输出"(需二次确认,电压已压到很低)

无论哪个档位,**结束时都会把输出关掉、电压设回 0 V**,并在最后再查一次错误队列。

用法::

    python3 scripts/psu_probe.py --host 192.168.1.<n>
    python3 scripts/psu_probe.py --host 192.168.1.<n> --apply
"""

from __future__ import annotations

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

CHANNELS = ("P6V", "P25V", "N25V")

# 候选查询:逐条试,看哪些被接受。被拒绝的会在错误队列里留下痕迹。
QUERIES = [
    "*IDN?",
    "*OPC?",
    ":SYSTem:ERRor?",
    ":INSTrument:NSELect?",
    ":APPLy?",
    ":APPLy? P6V",
    ":SOURce1:VOLTage?",
    ":SOURce1:CURRent?",
    ":SOURce2:VOLTage?",
    ":OUTPut:STATe?",
    ":OUTPut:OVP?",
    ":OUTPut:OCP?",
    ":MEASure:VOLTage?",
    ":MEASure:CURRent?",
    ":MEASure:POWEr?",
]


def drain(t) -> list[str]:
    errors = []
    for _ in range(50):
        try:
            reply = t.query(":SYSTem:ERRor?", timeout=3.0).strip()
        except AfeLabError:
            return errors + ["(:SYSTem:ERRor? 本身不可用)"]
        if reply.startswith("0") or not reply:
            return errors
        errors.append(reply)
    return errors


def probe_queries(t) -> dict[str, str]:
    """逐条试查询,记录回读值或被拒绝的方式。"""
    print("=" * 66)
    print("一、只读探测:哪些指令被接受、回读长什么样")
    print("=" * 66)
    results: dict[str, str] = {}
    for cmd in QUERIES:
        drain(t)
        try:
            reply = t.query(cmd, timeout=3.0).strip()
            errors = drain(t)
            if errors:
                results[cmd] = f"❌ 被拒绝:{errors[-1]}"
            else:
                results[cmd] = f"✅ {reply!r}"
        except AfeLabError as exc:
            drain(t)
            results[cmd] = f"❌ 无回应:{type(exc).__name__}"
        print(f"  {cmd:26s} → {results[cmd]}")
    return results


def probe_channels(t) -> None:
    print("\n" + "=" * 66)
    print("二、三个通道的设定值与测量值(输出应为关)")
    print("=" * 66)
    for ch in CHANNELS:
        parts = []
        for cmd in (f":APPLy? {ch}", f":MEASure:VOLTage? {ch}", f":MEASure:CURRent? {ch}"):
            try:
                parts.append(f"{cmd.split(':')[-1].split('?')[0]}={t.query(cmd, timeout=3.0).strip()!r}")
            except AfeLabError:
                parts.append(f"{cmd.split(':')[-1].split('?')[0]}=<无回应>")
        drain(t)
        print(f"  {ch:5s} " + "  ".join(parts))


def probe_apply(t) -> dict[str, str]:
    """尝试低值设定,验证设定语法与"超范围是否静默钳位"。"""
    print("\n" + "=" * 66)
    print("三、设定语法与静默钳位(电压压到 0.5 V、限流 0.1 A,输出保持关)")
    print("=" * 66)
    out: dict[str, str] = {}

    def attempt(label: str, cmd: str) -> None:
        drain(t)
        t.write(cmd, timeout=5.0)
        errors = drain(t)
        try:
            back = t.query(f":APPLy? P6V", timeout=3.0).strip()
        except AfeLabError:
            back = "<无回读>"
        mark = f"❌ {errors[-1]}" if errors else "✅"
        out[label] = f"{mark} | 回读 {back!r}"
        print(f"  {label:34s} → {out[label]}")

    attempt("APPLy P6V,0.5,0.1", ":APPLy P6V,0.5,0.1")
    attempt("APPLy P6V,0.5", ":APPLy P6V,0.5")
    attempt("超范围:P6V 设 30 V", ":APPLy P6V,30,0.1")
    attempt("超范围:P6V 限流 10 A", ":APPLy P6V,0.5,10")

    # 还原:电压回 0,限流保持 0.1 A
    drain(t)
    t.write(":APPLy P6V,0,0.1", timeout=5.0)
    drain(t)
    print("  已把 P6V 设回 0 V / 0.1 A")
    return out


def probe_output(t) -> None:
    """测开/关输出 —— 只在显式要求时执行。"""
    print("\n" + "=" * 66)
    print("四、输出开关(P6V,0.5 V / 0.1 A;端子空载)")
    print("=" * 66)
    for cmd in (":OUTPut P6V,ON", ":OUTPut:STATe P6V,ON", ":OUTPut P6V,OFF"):
        drain(t)
        t.write(cmd, timeout=5.0)
        errors = drain(t)
        print(f"  {cmd:26s} → " + (f"❌ {errors[-1]}" if errors else "✅ 接受"))
    for cmd in (":OUTPut:STATe? P6V", ":MEASure:VOLTage? P6V", ":MEASure:CURRent? P6V"):
        try:
            print(f"  {cmd:26s} → {t.query(cmd, timeout=3.0).strip()!r}")
        except AfeLabError:
            print(f"  {cmd:26s} → <无回应>")
        drain(t)


def shutdown(t, touched: bool) -> None:
    """收尾。

    ``touched=False``(默认只读模式)**一个字节都不写** —— 只报告当前状态,
    不替用户改任何设定。否则"只读探测"这个承诺就是假的。

    ``touched=True`` 时说明前面改过设定:先把输出全部关掉(安全优先),
    再把 P6V 电压压回 0 V,并明确告诉用户改了什么。
    """
    print("\n" + "=" * 66)
    print("收尾" + (":关输出、P6V 电压归零" if touched else ":(只读模式,未做任何修改)"))
    print("=" * 66)

    if touched:
        for cmd in (":OUTPut P6V,OFF", ":OUTPut:STATe OFF", ":APPLy P6V,0,0.1"):
            try:
                t.write(cmd, timeout=5.0)
                drain(t)
            except AfeLabError:
                pass

    for cmd in (":OUTPut:STATe?", ":APPLy?"):
        try:
            print(f"  {cmd:20s} → {t.query(cmd, timeout=3.0).strip()!r}")
        except AfeLabError:
            print(f"  {cmd:20s} → <无回应>")
    drain(t)
    if touched:
        print("  已把 P6V 设为 0 V / 0.1 A 并关闭输出。若原来有别的设定,需在面板上恢复。")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="RIGOL DP1308A 原语探测(默认只读)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--host", required=True, metavar="HOST", help="电源地址")
    p.add_argument("--port", type=int, default=5555, help="SCPI 端口")
    p.add_argument("--apply", action="store_true", help="额外尝试低值设定并回读")
    p.add_argument("--enable-output", action="store_true",
                   help="额外测输出开关(电压 0.5 V/限流 0.1 A,需二次确认)")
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
        drain(t)

        probe_queries(t)
        probe_channels(t)

        if args.apply:
            probe_apply(t)

        if args.enable_output:
            print("\n⚠️ 即将测试输出开关。请确认 P6V 输出端**没有接任何负载**,")
            print("   电压将设为 0.5 V、限流 0.1 A。")
            try:
                input("   确认无误请回车;直接 Ctrl-C 可中止…")
            except (EOFError, KeyboardInterrupt):
                print("   已跳过输出测试")
            else:
                if not args.apply:
                    drain(t)
                    t.write(":APPLy P6V,0.5,0.1", timeout=5.0)
                    drain(t)
                probe_output(t)

        shutdown(t, touched=args.apply or args.enable_output)
        stale = drain(t)
        if stale:
            print(f"\n收尾后错误队列仍有 {len(stale)} 条:{stale[-1]}")
        else:
            print("\n错误队列干净。")
        print("\n把上面的输出整段贴回来,据此写驱动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
