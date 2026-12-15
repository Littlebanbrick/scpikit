#!/usr/bin/env python3
"""上架体检:三台仪器一次问完 —— **只读,不改任何状态**。

和 ``find_bench.py`` 的分工:

* ``find_bench.py`` —— 谁在哪个地址上(DHCP 会换,每次上架先跑它);
* ``bench_probe.py`` —— 三台现在能不能用、状态干不干净、**有没有人正在用**。

**只读的含义**:不设档位、不开输出、不启动采集。台架上常常有人接着电路板
在跑实验,体检不能把别人的实验搅了 —— 相反,发现输出还开着时它要如实说出来
(那说明台架正被占用),而不是把"占用"当成故障。

只读的例外是清错误队列:队列是累积的(实测积过 17 条陈年旧账),不清掉的话
下一次真出错时会看到一条旧错误,把人带偏。

用法::

    python3 scripts/bench_probe.py                    # 扫网段 + 三台体检
    python3 scripts/bench_probe.py --json             # 机器可读
    python3 scripts/bench_probe.py --scope 192.168.1.2 --gen 192.168.1.123

退出码:0 = 三台都在且无问题(有人占用不算问题);1 = 有仪器报错;2 = 缺仪器 / 连不上。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.diagnostics import bench_health  # noqa: E402
from scpikit.discover import discover, resolve_bench  # noqa: E402
from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.psu.dp2031 import Dp2031  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402


def header(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def render(report) -> None:
    """体检结果的可读输出。"""
    header("占用状态")
    busy = [f"{r.label} {'、'.join(r.outputs_on)}" for r in report.instruments if r.outputs_on]
    if busy:
        print("  ⚠ 输出还开着:" + ";".join(busy))
        print("    台架正在被使用。本脚本只读,没有改动任何输出。")
    else:
        print("  三台输出全部关闭 —— 没有人占用台架")

    header("逐台检查")
    for item in report.instruments:
        ident = item.identity
        latency = f"往返 {item.latency_ms} ms" if item.latency_ms is not None else "往返未测到"
        print(f"\n  {item.label}  {ident.get('model', '?')}  序列号 {ident.get('serial', '?')}"
              f"  固件 {ident.get('firmware', '?')}  {latency}")
        if item.stale_errors:
            print(f"    历史错误  清掉 {len(item.stale_errors)} 条,最近一条:{item.stale_errors[-1]}")
        else:
            print("    历史错误  0 条")

        readings = item.readings
        if item.role == "scope":
            for channel, info in (readings.get("channels") or {}).items():
                print(f"    CH{channel}       {info.get('scale_v_per_div')} V/div  "
                      f"{info.get('coupling')}  探头 {info.get('probe')}×  "
                      f"显示 {info.get('display')}")
            print(f"    时基        {readings.get('timebase_s_per_div')} s/div")
            print(f"    存储深度    {readings.get('memory_depth')} 点")
            print(f"    采样率      {readings.get('sample_rate_hz')} Sa/s")
            print(f"    触发状态    {readings.get('trigger_status')}")
        elif item.role == "generator":
            for name, wave in (readings.get("waveform") or {}).items():
                on = "ON" if name in item.outputs_on else "OFF"
                print(f"    {name}         {wave.get('wave')}  {wave.get('freq_hz')} Hz  "
                      f"{wave.get('amplitude_vpp')} Vpp  偏置 {wave.get('offset_v')} V  输出 {on}")
        elif item.role == "psu":
            for name, entries in (readings.get("channels") or {}).items():
                setpoint = entries.get("setpoint") or {}
                measured = entries.get("measured") or {}
                on = "ON" if name in item.outputs_on else "OFF"
                print(f"    {name}         设定 {setpoint.get('voltage')} V / 限流 "
                      f"{setpoint.get('current')} A  实测 {measured.get('voltage')} V "
                      f"{measured.get('current')} A  输出 {on}")

        for problem in item.problems:
            print(f"    ❌ {problem}")

    header("结论")
    if report.problems:
        for problem in report.problems:
            print(f"  ❌ {problem}")
    elif report.busy:
        print("  ✅ 三台都正常,但台架正被占用(输出开着)—— 等它空下来再上实验")
    else:
        print("  ✅ 三台都正常,台架空闲,可以上实验")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="台架体检:三台仪器只读检查(不改参数、不开输出、不采集)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--gen", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--psu", default="auto", help='"auto" 扫网段,或 IP[:端口];空字符串则不查电源')
    p.add_argument("--subnet", default="192.168.1.", help='"auto" 时扫的网段')
    p.add_argument("--json", action="store_true", help="输出 JSON")
    args = p.parse_args(argv)

    if not args.json:
        print("台架体检(只读:不改参数、不开输出、不启动采集)")

    spec = {"scope": args.scope, "generator": args.gen, "psu": args.psu}
    try:
        addresses, found = resolve_bench(spec, subnet=args.subnet)
    except AfeLabError as exc:
        print(f"没找到仪器:{exc}", file=sys.stderr)
        return 2

    if found is not None and not args.json:
        print("寻找仪器:")
        for endpoint in found.endpoints:
            print(f"  {endpoint.role:9s} {endpoint.address:22s} {endpoint.model}")
    # 只报告"用户点名要查、但没找到"的仪器:显式传空字符串表示这台不参与本次体检。
    # 例如今晚只查示波器和电源:`--gen ""`
    missing = [role for role, value in spec.items() if value.strip() and role not in addresses]
    if not addresses:
        print("一台仪器都没找到,无法体检", file=sys.stderr)
        return 2

    transports: dict[str, TcpTransport] = {}
    for role, address in addresses.items():
        transports[role] = TcpTransport(*address)

    report = None
    try:
        report = bench_health(
            RigolMHO(transports["scope"]) if "scope" in transports else None,   # type: ignore[arg-type]
            Sdg3162X(transports["generator"]) if "generator" in transports else None,  # type: ignore[arg-type]
            Dp2031(transports["psu"]) if "psu" in transports else None,
            missing=missing,
        )
    except AfeLabError as exc:
        print(f"体检失败:{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        for transport in transports.values():
            transport.close()

    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        render(report)

    if report.missing:
        return 2
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
