#!/usr/bin/env python3
"""通道匹配测量:量出 CH1 与 CH2 之间的增益失配。

**为什么必须测**:增益 = Vout/Vin,两路都由同一台示波器测。若两通道本身的增益
不一样,失配会**原样进入每一次增益测量**,而且每次都偏一样多 —— 它不会随机抵消,
也不会被"AI 与网格搜索用同一台仪器"这件事抹平。它直接压死了能分辨的最小差别,
也就是项目核心指标「参数精度」的天花板。

**一根 BNC 线怎么办**:不需要同时接两个通道。分三阶段测量,用几何平均抵消信号源漂移::

    阶段 A:线在 CH1 → 测 N 次           A1前
    阶段 B:线移到 CH2 → 测 N 次         A2
    阶段 C:线移回 CH1 → 测 N 次         A1后

    失配 = A2 / sqrt(A1前 × A1后) − 1

CH1 的前后两次夹住了信号源在那段时间的漂移,所以漂移是共模的、会被约掉。

用法(需要人工换两次线)::

    python3 scripts/channel_match.py --scope 192.168.1.148 --gen 192.168.1.123
"""

from __future__ import annotations

import argparse
import pathlib
import statistics
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.features import project_tone  # noqa: E402
from scpikit.instruments.generator import Sdg3162X  # noqa: E402
from scpikit.instruments.scope.characterize import read_state, restore_state  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

LADDER = (1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 1e-1, 2e-1, 5e-1, 1.0, 2.0, 5.0, 10.0)


def pick(value: float) -> float:
    for step in LADDER:
        if step >= value * (1.0 - 1e-9):
            return step
    return LADDER[-1]


def sample(driver: RigolMHO, channels: tuple[int, ...], freq_hz: float, n: int) -> dict:
    """在给定通道上重复采集,返回每个通道的幅值统计。"""
    readings: dict[int, list[float]] = {ch: [] for ch in channels}
    for _ in range(n):
        for ch in channels:
            wave = driver.acquire_screen(ch)
            wave = driver.read_waveform(ch, raw=True)
            amp, _ = project_tone(wave.volts, wave.sample_rate, freq_hz)
            readings[ch].append(amp)
    return {
        ch: {
            "median": statistics.median(vals),
            "min": min(vals),
            "max": max(vals),
            "spread_pct": (max(vals) - min(vals)) / statistics.median(vals) * 100.0
            if statistics.median(vals) else 0.0,
            "n": len(vals),
        }
        for ch, vals in readings.items()
    }


def phase(
    driver: RigolMHO, label: str, hot: int, freq_hz: float, n: int, quiet: tuple[int, ...]
) -> dict:
    """跑一个阶段:hot 通道接线,quiet 通道应只看到噪声(顺带做自检)。"""
    stats = sample(driver, (hot, *quiet), freq_hz, n)
    hot_stat = stats[hot]
    print(f"  [{label}] CH{hot}: 中位 {hot_stat['median'] * 1e3:8.3f} mV "
          f"(波动 {hot_stat['spread_pct']:.2f}%)")
    for ch in quiet:
        other = stats[ch]
        ratio = (other["median"] / hot_stat["median"] * 100.0) if hot_stat["median"] else 0.0
        print(f"         CH{ch}(应无信号): {other['median'] * 1e3:8.3f} mV "
              f"= 热通道的 {ratio:.1f}%")
        if ratio > 20.0:
            print(f"         ⚠️ CH{ch} 也看到了 {ratio:.0f}% 的信号 —— 线路可能串到了别的通道")
    return stats


def ask(prompt: str) -> None:
    try:
        input(f"\n>>> {prompt}\n>>> 完成后按回车继续…")
    except EOFError:
        print("(非交互环境,跳过等待)")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="测量示波器 CH1/CH2 增益失配(一根 BNC 线即可,需人工换线两次)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", required=True, metavar="HOST")
    p.add_argument("--scope-port", type=int, default=5555)
    p.add_argument("--gen", required=True, metavar="HOST")
    p.add_argument("--gen-port", type=int, default=5025)
    p.add_argument("--freq", type=float, default=1_000.0, help="激励频率 Hz")
    p.add_argument("--vpp", type=float, default=1.0, help="激励峰峰值 V")
    p.add_argument("--samples", type=int, default=12, help="每个阶段采集次数")
    p.add_argument("--ch-a", type=int, default=1, help="通道 A")
    p.add_argument("--ch-b", type=int, default=2, help="通道 B")
    args = p.parse_args(argv)

    a, b = args.ch_a, args.ch_b
    scale = pick(args.vpp / 2.0 / 2.5)

    with TcpTransport(args.scope, port=args.scope_port) as st:
        scope = RigolMHO(st)
        with TcpTransport(args.gen, port=args.gen_port) as gt:
            gen = Sdg3162X(gt)
            print(f"示波器 {scope.identify().model} @ {args.scope}")
            print(f"发生器 {gen.identify().model} @ {args.gen}")
            for name, drv in (("示波器", scope), ("发生器", gen)):
                stale = drv.drain_errors()
                if stale:
                    print(f"  ! {name}清了 {len(stale)} 条历史错误:{stale[-1]}")

            saved = read_state(scope)
            try:
                gen.safe_off()
                gen.set_load(1, None)
                gen.set_waveform(1, freq_hz=args.freq, amplitude_vpp=args.vpp, offset_v=0.0)
                gen.set_output(1, True)

                # 两个通道必须用**完全相同**的设置,否则测的是配置差异而不是通道差异
                for ch in (a, b):
                    scope.set_channel(ch, scale=scale, offset=0.0, probe=1.0,
                                      coupling="DC", display=True)
                scope.set_acquire(memory_depth=10_000)
                scope.set_timebase(pick(1.0 / args.freq))
                print(f"两通道统一设置:{scale:g} V/div、探头 1×、DC、时基 "
                      f"{pick(1.0 / args.freq):g} s/div")
                print(f"激励:{args.freq:g} Hz / {args.vpp:g} Vpp / 高阻")

                quiet = (b,)
                ask(f"请把 BNC 线接到示波器 CH{a}(另一端在发生器输出)")
                st_a1 = phase(scope, "阶段 A:线在 CH%d" % a, a, args.freq,
                              args.samples, quiet)

                ask(f"请把 BNC 线从 CH{a} 移到 CH{b},发生器输出保持不动")
                st_b = phase(scope, "阶段 B:线在 CH%d" % b, b, args.freq,
                             args.samples, (a,))

                ask(f"请把 BNC 线从 CH{b} 移回 CH{a}")
                st_a2 = phase(scope, "阶段 C:线回 CH%d" % a, a, args.freq,
                              args.samples, quiet)

                a1 = st_a1[a]["median"]
                a2 = st_a2[a]["median"]
                v1 = st_b[b]["median"]
                if min(a1, a2, v1) <= 0:
                    print("\n有阶段幅值为 0,无法计算。检查接线与输出。")
                    return 1

                a_ref = (a1 * a2) ** 0.5
                ratio = v1 / a_ref
                drift = (a2 / a1 - 1.0) * 100.0
                mismatch = (ratio - 1.0) * 100.0

                print("\n" + "=" * 62)
                print(f"CH{a}(前){a1 * 1e3:9.4f} mV   CH{b}{v1 * 1e3:9.4f} mV   "
                      f"CH{a}(后){a2 * 1e3:9.4f} mV")
                print(f"CH{a} 前后漂移:{drift:+.3f}%(用几何平均抵消)")
                print(f"CH{a} 参考值(几何平均):{a_ref * 1e3:.4f} mV")
                print("-" * 62)
                print(f"**CH{b}/CH{a} = {ratio:.5f}   失配 {mismatch:+.3f}%**")
                print("=" * 62)
                if abs(mismatch) < 0.1:
                    print("失配 < 0.1%:可忽略,不必校正。")
                elif abs(mismatch) < 1.0:
                    print("失配在 0.1%~1%:建议作为校准常数,每次测量后除掉。")
                else:
                    print("失配 > 1%:偏大。先确认两通道设置一致、线没接错,再考虑校正。")
                print(f"\n校正方式:真实增益 = 测得增益 × {1.0 / ratio:.6f}")
                print("(若以后交换通道接线,校正系数取倒数)")
                print(f"\n注意:本次只在 {scale:g} V/div 下测。若换档位,失配可能不同,")
                print("      正式实验应固定在同一个垂直档位上。")
            except AfeLabError as exc:
                print(f"\n失败:{exc}")
                return 1
            finally:
                problems = gen.safe_off()
                if problems:
                    print(f"⚠️ 发生器关输出有问题:{problems}", file=sys.stderr)
                restore = restore_state(scope, saved)
                print("示波器设置已还原" if not restore else f"⚠️ 未完全还原:{restore}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
