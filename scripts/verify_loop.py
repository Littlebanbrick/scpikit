#!/usr/bin/env python3
"""闭环验证:用信号发生器的已知激励,核对示波器测到的是什么。

接线(单根 BNC)::

    信号发生器 CH1 输出 ──▶ 示波器 CH1

这一步是整台台架的样板动作:**设定已知条件 → 采集 → 与已知值比对**。
因为没有第二路,算不出"增益";但可以量出一件同样重要的事:

    **激励设定值 与 示波器读回值 的偏差** —— 即幅度精度。

判读要点:偏差在 ±3% 内属正常(信号源 ±(1%+2mV) + 示波器 ±2%);
如果偏差接近 **+100%** 或 **−50%**,先查阻抗——
发生器设 ``LOAD,50`` 而接到高阻示波器上会让实际幅度翻倍。

用法::

    python3 scripts/verify_loop.py --scope 192.168.1.148 --gen 192.168.1.123
    python3 scripts/verify_loop.py --scope 192.168.1.148 --gen 192.168.1.123 --sweep
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.features import (  # noqa: E402
    ac_rms,
    clipping_metrics,
    dc_level,
    flat_top_fraction,
    project_tone,
    thd_percent,
)
from scpikit.instruments.generator import Sdg3162X  # noqa: E402
from scpikit.instruments.scope.characterize import read_state, restore_state  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

# 示波器的垂直档位与时基都按 1-2-5 步进,必须从这张表里挑,否则会被仪器改成最近值
LADDER = (1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 1e-1, 2e-1, 5e-1, 1.0, 2.0, 5.0, 10.0)


def pick_step(value: float, ladder: tuple[float, ...] = LADDER) -> float:
    """取不小于 ``value`` 的最小步进;超出上限就取最大。

    比较时留 1e-9 的相对余量:``1/20000`` 算出来是 ``5.0000000000000004e-05``,
    严格 ``>=`` 会让它跳到下一档(50 µs → 100 µs),观测窗口白白翻倍。
    """
    for step in ladder:
        if step >= value * (1.0 - 1e-9):
            return step
    return ladder[-1]


def measure_channel(scope: RigolMHO, channel: int, freq_hz: float) -> dict[str, float]:
    """采一次并读出该通道的特征量。"""
    scope.single_capture(timeout=5.0, edge_source=channel, edge_level=0.0)
    wave = scope.read_waveform(channel, raw=True)
    peak, phase = project_tone(wave.volts, wave.sample_rate, freq_hz)
    clip = clipping_metrics(wave)
    return {
        "peak_v": peak,
        "vpp_v": peak * 2.0,
        "dc_v": dc_level(wave.volts),
        "rms_v": ac_rms(wave.volts),
        "thd_pct": thd_percent(wave.volts, wave.sample_rate, freq_hz),
        "phase_deg": phase,
        "flat_top": flat_top_fraction(wave),
        "at_ceiling": clip["at_ceiling"],
        "at_floor": clip["at_floor"],
        "points": float(wave.points),
        "sample_rate": wave.sample_rate,
        "v_floor": wave.v_floor,
        "v_ceiling": wave.v_ceiling,
    }


def run_case(
    scope: RigolMHO, gen: Sdg3162X, args: argparse.Namespace, vpp: float, freq_hz: float
) -> dict[str, float]:
    """跑一个工况:设激励 → 配示波器 → 采集 → 比对。"""
    peak_expected = vpp / 2.0

    # 示波器量程按预期峰值留足余量(峰值约占 2.5 格)
    vertical = pick_step(peak_expected / 2.5)
    timebase = pick_step(1.0 / freq_hz, (1e-6, 2e-6, 5e-6, 1e-5, 2e-5, 5e-5, 1e-4, 2e-4,
                                        5e-4, 1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 1e-1))

    gen.set_waveform(1, freq_hz=freq_hz, amplitude_vpp=vpp, offset_v=0.0)
    gen.set_output(1, True)
    time.sleep(0.15)   # 让输出稳定

    scope.configure_for_measurement(
        channels=(args.channel,),
        vertical_scale=vertical,
        timebase_scale=timebase,
        memory_depth=args.depth,
    )
    result = measure_channel(scope, args.channel, freq_hz)
    gen.set_output(1, False)

    result["vpp_set"] = vpp
    result["freq_set"] = freq_hz
    result["peak_expected"] = peak_expected
    result["deviation_pct"] = (
        (result["peak_v"] - peak_expected) / peak_expected * 100.0 if peak_expected else 0.0
    )
    result["vertical_scale"] = vertical
    result["timebase"] = timebase
    return result


def verdict(res: dict[str, float]) -> tuple[bool, str]:
    """给出这一工况是否通过,以及没通过时最可能的原因。"""
    reasons: list[str] = []
    if res["peak_v"] < 1e-4:
        reasons.append("几乎没有信号 —— 检查 BNC 接线、发生器输出是否打开")
    deviation = res["deviation_pct"]
    if abs(deviation) > 3.0:
        hint = ""
        if 80.0 < deviation < 120.0:
            hint = "(偏差约 +100%,先查发生器是否设成 LOAD,50 而接了高阻负载)"
        elif -60.0 < deviation < -40.0:
            hint = "(偏差约 −50%,可能过载或削顶)"
        reasons.append(f"幅值偏差 {deviation:+.1f}% 超出 ±3% {hint}")
    if res["at_ceiling"] > 1e-3 or res["at_floor"] > 1e-3:
        reasons.append(f"撞到量程边界(顶 {res['at_ceiling']:.1%} / 底 {res['at_floor']:.1%})")
    if res["flat_top"] > 0.02:
        reasons.append(f"波形有平顶 {res['flat_top']:.1%},疑似削顶")
    return (not reasons), ";".join(reasons)


def print_result(res: dict[str, float], ok: bool, note: str) -> None:
    flag = "✅ 通过" if ok else f"❌ {note}"
    print(
        f"[{res['freq_set']:>8.0f} Hz | {res['vpp_set']:>5.3f} Vpp] "
        f"测得 {res['vpp_v']:.4f} Vpp  偏差 {res['deviation_pct']:+6.2f}%  "
        f"THD {res['thd_pct']:5.2f}%  直流 {res['dc_v'] * 1e3:+6.2f} mV  "
        f"fs {res['sample_rate'] / 1e6:.2f} MSa/s  {flag}"
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="闭环验证:用已知激励核对示波器读数",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", required=True, metavar="HOST", help="示波器地址")
    p.add_argument("--scope-port", type=int, default=5555, help="示波器 SCPI 端口")
    p.add_argument("--gen", required=True, metavar="HOST", help="发生器地址")
    p.add_argument("--gen-port", type=int, default=5025, help="发生器 SCPI 端口")
    p.add_argument("--channel", type=int, default=1, help="示波器通道")
    p.add_argument("--freq", type=float, default=1_000.0, help="激励频率 Hz")
    p.add_argument("--vpp", type=float, default=1.0, help="激励峰峰值 V")
    p.add_argument("--depth", type=int, default=10_000,
                   help="存储深度(点数);驱动会自动吸附到合法档位")
    p.add_argument("--sweep", action="store_true",
                   help="扫一组幅度与频率,给出精度与平坦度表")
    args = p.parse_args(argv)

    scope_t = TcpTransport(args.scope, port=args.scope_port)
    try:
        gen_t = TcpTransport(args.gen, port=args.gen_port)
    except AfeLabError:
        scope_t.close()
        raise

    with scope_t, gen_t:
        scope = RigolMHO(scope_t)
        gen = Sdg3162X(gen_t)
        print(f"示波器 {scope.identify().model} @ {args.scope}:{args.scope_port}")
        print(f"发生器 {gen.identify().model} @ {args.gen}:{args.gen_port}")
        for name, driver in (("示波器", scope), ("发生器", gen)):
            stale = driver.drain_errors()
            if stale:
                print(f"  ! {name}清除了 {len(stale)} 条历史错误:{stale[-1]}")

        saved = read_state(scope)
        failures = 0
        try:
            gen.safe_off()
            out = gen.set_load(1, None)          # 高阻:示波器输入 1 MΩ,不能设 50 Ω
            print(f"发生器 CH1 负载 = {out['load_raw']}(高阻)")

            cases = (
                [(v, args.freq) for v in (0.05, 0.1, 0.5, 1.0, 2.0, 5.0)]
                + [(1.0, f) for f in (100.0, 500.0, 1_000.0, 5_000.0, 20_000.0)]
                if args.sweep
                else [(args.vpp, args.freq)]
            )
            for vpp, freq in cases:
                try:
                    res = run_case(scope, gen, args, vpp, freq)
                except AfeLabError as exc:
                    print(f"[{freq:>8.0f} Hz | {vpp:>5.3f} Vpp] 失败:{exc}")
                    failures += 1
                    continue
                ok, note = verdict(res)
                failures += 0 if ok else 1
                print_result(res, ok, note)

            print()
            if args.sweep and not failures:
                print("幅度精度与带内平坦度都在 ±3% 内,激励链路可用。")
            elif failures:
                print(f"有 {failures} 个工况未通过,先解决再往下走。")
        finally:
            problems = gen.safe_off()
            if problems:
                print(f"⚠️ 发生器关输出出现问题:{problems}", file=sys.stderr)
            restore = restore_state(scope, saved)
            print("示波器设置已还原" if not restore else f"⚠️ 示波器未完全还原:{restore}")
            for name, driver in (("示波器", scope), ("发生器", gen)):
                err = driver.drain_errors()
                if err:
                    print(f"  ! {name}报错:{err[-1]}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
