#!/usr/bin/env python3
"""探头检查:验证探头倍率设置、探头补偿,以及驱动对 10:1 的处理是否正确。

接线(不需要三通)::

    探头针尖   → 勾住示波器前面板的「探头补偿」方波端子
    鳄鱼夹地线 → 夹住旁边的接地柱
    探头 BNC   → 插示波器 CHn

做法:
  1. 用 PROBe=1 测一次,再用 PROBe=10 测一次 —— 两次读数应差**恰好 10 倍**。
     这条自洽性检查能确认驱动把探头倍率交给了仪器,而不是自己在软件里瞎乘。
  2. 由方波的过冲与上升沿判断补偿是否调好:过冲大 → 过补偿;边沿圆钝 → 欠补偿。
     用随机附带的小螺丝刀调探头上的小孔,调到最平再跑一次。

用法::

    python3 scripts/probe_check.py --scope 192.168.1.148
    python3 scripts/probe_check.py --scope 192.168.1.148 --channel 2 --probe 10
"""

from __future__ import annotations

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.instruments.scope.characterize import read_state, restore_state  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

LADDER = (1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 1e-1, 2e-2, 0.5, 1.0, 2.0, 5.0, 10.0)
TIMEBASES = (2e-4, 5e-4, 1e-3, 2e-3, 5e-3)


def pick(value: float, ladder) -> float:
    for step in sorted(ladder):
        if step >= value * (1.0 - 1e-9):
            return step
    return sorted(ladder)[-1]

def capture(scope: RigolMHO, channel: int, probe: float, vertical: float, timebase: float):
    """配好通道与时基后采一次。

    触发电平不猜:先让驱动自由采集看一眼波形,把电平设到高低中点。
    探头补偿方波是 0→3 V 这种不对称波形,电平设 0 会永远等不到触发。
    """
    scope.set_channel(channel, scale=vertical, offset=0.0, probe=probe, coupling="DC")
    scope.set_acquire(memory_depth=10_000)
    scope.set_timebase(timebase)

    # 不用 :SINGle —— 拿不到触发时它会清空缓冲(实测)。改用不依赖触发的采集。
    info = scope.auto_trigger_level(channel)
    if info["amplitude_v"] < 0.05:
        raise AfeLabError(
            "CH%d 上只有噪声:峰峰值 %.4f V,而探头补偿方波应在 1~3 V 量级。"
            "请检查:前面板是否有探头补偿方波端子(画方波符号的 BNC 座)与接地柱;"
            "针尖是否勾住端子、鳄鱼夹是否夹在接地柱;探头 BNC 是否插紧在 CH%d 上。"
            % (channel, info["amplitude_v"], channel)
        )
    scope.acquire_screen(channel)          # 触发电平已设好,再正式采一次
    return scope.read_waveform(channel, raw=True)


def square_metrics(volts: list[float], sample_rate: float) -> dict[str, float]:
    """方波的三项形状指标:高低电平、峰峰值、过冲、上升时间。"""
    ordered = sorted(volts)
    n = len(ordered)
    # 用分位数代替极值,避开单点毛刺
    low = ordered[int(n * 0.02)]
    high = ordered[int(n * 0.98) - 1]
    amplitude = high - low
    if amplitude <= 0:
        return {"vpp": 0.0, "low": low, "high": high, "overshoot_pct": 0.0, "rise_s": 0.0}

    peak = max(volts)
    overshoot = max(0.0, (peak - high) / amplitude * 100.0)

    # 上升时间:取第一个跨越 10%→90% 的边沿
    lo_th = low + amplitude * 0.1
    hi_th = low + amplitude * 0.9
    rise_samples = 0
    started = None
    for i, value in enumerate(volts):
        if started is None and value <= lo_th:
            started = i
        elif started is not None and value >= hi_th:
            rise_samples = i - started
            break
    return {
        "vpp": amplitude,
        "low": low,
        "high": high,
        "overshoot_pct": overshoot,
        "rise_s": rise_samples / sample_rate if sample_rate else 0.0,
    }


def auto_capture(scope: RigolMHO, channel: int, probe: float):
    """先自由采集看幅度,再按幅度选合适档位正式采。"""
    scope.set_channel(channel, scale=2.0, offset=0.0, probe=probe, coupling="DC")
    scope.set_acquire(memory_depth=10_000)
    scope.set_timebase(pick(1e-3, TIMEBASES))
    probe_info = scope.auto_trigger_level(channel)
    if probe_info["amplitude_v"] < 0.05:
        raise AfeLabError(
            "CH%d 上只有噪声:峰峰值 %.4f V —— 探头补偿方波应在 1~3 V 量级"
            % (channel, probe_info["amplitude_v"])
        )
    peak = max(abs(probe_info["low_v"]), abs(probe_info["high_v"]))
    vertical = pick(max(peak / 2.5, 1e-3), LADDER)
    return capture(scope, channel, probe, vertical, pick(1e-3, TIMEBASES)), vertical


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="探头检查:倍率设置与补偿",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", required=True, metavar="HOST", help="示波器地址")
    p.add_argument("--port", type=int, default=5555, help="SCPI 端口")
    p.add_argument("--channel", type=int, default=1, help="通道")
    p.add_argument("--probe", type=float, default=10.0, help="探头倍率(10 = 10:1)")
    args = p.parse_args(argv)

    with TcpTransport(args.scope, port=args.port) as transport:
        scope = RigolMHO(transport)
        print(f"示波器 {scope.identify().model} @ {args.scope}")
        scope.drain_errors()

        saved = read_state(scope)
        failure = 0
        try:
            print("\n--- 1) 倍率自洽性:同一信号在 PROBe=1 与 PROBe=%g 下的读数应差 10 倍 ---"
                  % args.probe)
            wave1, vscale = auto_capture(scope, args.channel, 1.0)
            m1 = square_metrics(wave1.volts, wave1.sample_rate)
            wave_r, _ = auto_capture(scope, args.channel, args.probe)
            mr = square_metrics(wave_r.volts, wave_r.sample_rate)
            print(f"  PROBe=1   : Vpp = {m1['vpp']:.4f} V")
            print(f"  PROBe={args.probe:g} : Vpp = {mr['vpp']:.4f} V")
            if m1["vpp"] < 0.05 or mr["vpp"] < 0.05:
                print("  ❌ 两次读数都在噪声量级(< 50 mV),比值无意义 —— 探头上没有信号")
                failure += 1
            elif m1["vpp"] > 1e-6:
                ratio = mr["vpp"] / m1["vpp"]
                print(f"  比值 = {ratio:.3f}(期望约 {args.probe:g})")
                if abs(ratio - args.probe) > args.probe * 0.05:
                    print("  ❌ 比值不符 —— 探头倍率没有正确交给仪器,或信号在变")
                    failure += 1
                else:
                    print("  ✅ 倍率设置正确")

            print(f"\n--- 2) 补偿判断(探头倍率按 {args.probe:g} 显示)---")
            print(f"  峰峰值   : {mr['vpp']:.4f} V")
            print(f"  低/高电平: {mr['low']:.4f} / {mr['high']:.4f} V")
            print(f"  过冲     : {mr['overshoot_pct']:.1f}%")
            print(f"  上升时间 : {mr['rise_s'] * 1e9:.0f} ns")
            if mr["vpp"] < 1e-4:
                print("  ❌ 几乎没信号 —— 确认探头针尖勾住了补偿端子、地夹夹住了接地柱")
                failure += 1
            elif mr["overshoot_pct"] > 8.0:
                print("  ⚠️ 过冲偏大 → **过补偿**,用小螺丝刀按逆时针微调后再测")
            elif mr["rise_s"] > 5e-6:
                print("  ⚠️ 边沿偏钝 → **欠补偿**,用小螺丝刀按顺时针微调后再测")
            else:
                print("  ✅ 方波平顶、过冲小,补偿良好")
        except AfeLabError as exc:
            print(f"失败:{exc}")
            failure += 1
        finally:
            restore = restore_state(scope, saved)
            print("\n示波器设置已还原" if not restore else f"⚠️ 未完全还原:{restore}")
            err = scope.drain_errors()
            if err:
                print(f"  ! 错误队列:{err[-1]}", file=sys.stderr)
    return 1 if failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
