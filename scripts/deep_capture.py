#!/usr/bin/env python3
"""深存储实测:一次 trial 在 25 Mpts 下到底要多久、多大、吃多少内存。

写它的原因:落盘策略定了"保留全分辨率原始 CSV、不抽点",代价目前只有
**外推值**(100 万点实测 ×25)。这个脚本就是把外推换成实测数字的地方。

一次运行只做一件事:按给定存储深度跑**一个** trial,然后把分阶段耗时、
落盘体积、峰值内存打印出来。三台仪器、两根 BNC 自环
(发生器 CH1→示波器 CH1、CH2→示波器 CH2),不开电源输出。

时基不手填:25 Mpts 配 1 kHz 时,若时基取 1 ms/div,采样率会算成 2.5 GSa/s
—— 超过双通道 2 GSa/s 的上限,仪器只能二者舍一。脚本按"深度 / (10 × 时基)
≤ 2 GSa/s"反推最小合法时基,并在打印里说明。

用法::

    python3 scripts/deep_capture.py --depth 1000000            # 先试 100 万点
    python3 scripts/deep_capture.py --depth 25000000 --yes     # 25 Mpts 实测
    python3 scripts/deep_capture.py --fake --depth 100000      # 彩排
"""

from __future__ import annotations

import argparse
import pathlib
import resource
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.bench import (  # noqa: E402
    Acquisition,
    Bench,
    Budget,
    Stimulus,
    TrialConfig,
)
from scpikit.bench import FS_MAX_TWO_CHANNELS, timebase_for  # noqa: E402
from scpikit.discover import resolve_bench  # noqa: E402
from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.instruments.generator.fake import FakeSdg3162X  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.scope.fake import FakeRigolTransport  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO, snap_memory_depth  # noqa: E402
from scpikit.store import WaveformStore  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="深存储实测:一次 trial 的耗时、体积与内存",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--fake", action="store_true", help="用假仪器(彩排用,大深度会很慢)")
    # 地址默认 "auto":上架先扫网段按 *IDN? 认设备,不写死 IP(DHCP 会换)
    p.add_argument("--scope", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--gen", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--subnet", default="192.168.1.", help='--scope/--gen 为 "auto" 时扫的网段')
    p.add_argument("--depth", type=int, default=1_000_000, help="存储深度")
    p.add_argument("--freq", type=float, default=1_000.0)
    p.add_argument("--amplitude-vpp", type=float, default=0.2)
    p.add_argument("--timebase", type=float, default=None,
                   help="时基 s/div;不填则按深度与 2 GSa/s 上限反推")
    p.add_argument("--out", default="data/deep", help="数据目录")
    p.add_argument("--yes", action="store_true",
                   help="深度 ≥ 1M 时需要显式确认(会吃掉数 GB 内存与数分钟)")
    p.add_argument("--dry-run", action="store_true",
                   help="只打印预测量,不连仪器、不采集")
    args = p.parse_args(argv)

    depth = snap_memory_depth(int(args.depth))
    if depth != args.depth:
        print(f"存储深度 {args.depth:,} 不是合法档位,向上吸附为 {depth:,}")
    if depth >= 1_000_000 and not args.yes:
        print(
            f"深度 {depth:,} 预计要吃掉数 GB 内存、数分钟时间。确认请加 --yes。",
            file=sys.stderr,
        )
        return 2

    # 时基由 bench 的同一个 helper 决定:窗口装得下周期 + 采样率不超上限
    timebase = timebase_for(args.freq, depth, args.timebase)
    fs_expected = depth / (10.0 * timebase)
    window = 10.0 * timebase
    periods = window * args.freq
    chunks = (depth + 99_999) // 100_000          # 驱动按 10 万点分块读
    # 实测 100 万点 × 2 通道的进程峰值 168 MB ≈ 84 字节/点(时间 + 电压 + 码值
    # 三份 Python 列表)。照这个数放大,不用拍脑袋的系数。
    estimate_gb = depth * 2 * 84 / 1e9

    print("#" * 72)
    print("#  深存储实测")
    print("#" * 72)
    print(f"  存储深度      {depth:,} 点 × 2 通道")
    print(f"  时基          {timebase * 1e3:g} ms/div → 窗口 {window * 1e3:g} ms"
          f" = {periods:.1f} 个周期 @ {args.freq:g} Hz")
    print(f"  采样率        {fs_expected / 1e9:.3g} GSa/s"
          f"(双通道上限 2 GSa/s,{'OK' if fs_expected <= FS_MAX_TWO_CHANNELS * 1.001 else '超限!'})")
    print(f"  分块读        {chunks} 块/通道 × 2 = {chunks * 2} 块"
          f"(每块 {min(100_000, depth) * 2 / 1024:.0f} KB)")
    print(f"  预计内存      ~{estimate_gb:.1f} GB(按实测 84 字节/点放大)")
    print(f"  数据目录      {pathlib.Path(args.out).resolve()}")
    if args.dry_run:
        print("\n(--dry-run:到此为止,没有连接任何仪器)")
        return 0

    transports = []
    if args.fake:
        scope_t = FakeRigolTransport(memory_depth=depth, timebase_scale=timebase,
                                     channel_scale=0.2, signal_freq=args.freq,
                                     amplitude_v=args.amplitude_vpp / 2.0)
        gen_t = FakeSdg3162X()
    else:
        try:
            addresses, found = resolve_bench(
                {"scope": args.scope, "generator": args.gen}, subnet=args.subnet)
        except AfeLabError as exc:
            print(f"\n没找到仪器:{exc}", file=sys.stderr)
            return 2
        if found is not None:
            for endpoint in found.endpoints:
                print(f"  发现 {endpoint.role:9s} {endpoint.address:22s} {endpoint.model}")
        scope_t = TcpTransport(*addresses["scope"])
        gen_t = TcpTransport(*addresses["generator"])
        transports += [scope_t, gen_t]

    bench = Bench(RigolMHO(scope_t), Sdg3162X(gen_t), None,
                  WaveformStore(args.out), budget=Budget(max_trials=1))
    code = 0
    try:
        ident = bench.scope.identify()
        print(f"\n示波器 {ident.model} 序列号 {ident.serial} 固件 {ident.firmware}")
        stale = bench.scope.drain_errors()
        if stale:
            print(f"清掉 {len(stale)} 条历史错误:{stale[-1]}")

        print("\n开始采集(单次 trial,自环:发生器 CH1+CH2 → 示波器 CH1+CH2)…")
        start = time.perf_counter()
        record = bench.run_trial(TrialConfig(
            stimulus=Stimulus(freq_hz=args.freq, amplitude_vpp=args.amplitude_vpp,
                              mirror_channel=2),
            acquisition=Acquisition(channels=(1, 2), memory_depth=depth,
                                    timebase=timebase, raw=True),
            bias=None,                      # 不开电源输出:自环实验不需要
            hardware={"loopback": "CH1→CH1, CH2→CH2"},
            note=f"深存储实测 depth={depth}",
        ))
        wall = time.perf_counter() - start

        timings = record.features.get("timings", {})
        phases = [(k, v) for k, v in timings.items()
                  if k not in ("scope_reconfigured", "scope_repair")]
        phases.sort(key=lambda kv: kv[1], reverse=True)

        print(f"\n完成:{record.trial_id}   valid={record.valid}"
              + (f"  ({record.invalid_reason})" if record.invalid_reason else ""))
        for key in ("gain", "gain_db", "thd_percent", "input_amplitude_v",
                    "output_amplitude_v", "input_points", "sample_rate_hz"):
            if record.features.get(key) is not None:
                print(f"  {key:22s} {record.features[key]}")

        print(f"\n耗时合计 {wall:.1f} s,分阶段(从大到小):")
        for name, value in phases:
            print(f"  {name:20s} {value:9.2f} s  ({100.0 * value / wall:5.1f}%)")

        root = pathlib.Path(args.out)
        for name, rel in (record.files or {}).items():
            path = root / rel
            if path.exists():
                print(f"  {name:20s} {path.stat().st_size / 1e6:9.2f} MB  {path}")
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 / 1024
        print(f"\n  进程峰值内存         {peak:9.2f} GB")
        print(f"  每百万点写盘耗时     "
              f"{(timings.get('persist', 0.0) / (depth / 1e6)):.2f} s/Mpts")
        print(f"  每百万点读波形耗时   "
              f"{(timings.get('read_waveforms', 0.0) / (depth / 1e6)):.2f} s/Mpts")
    except AfeLabError as exc:
        print(f"\n失败:{type(exc).__name__}: {exc}", file=sys.stderr)
        code = 1
    finally:
        bench.close()
        for t in transports:
            t.close()
        left = []
        for name, driver in (("示波器", bench.scope), ("发生器", bench.generator)):
            try:
                left.extend(driver.drain_errors())
            except AfeLabError:
                pass
        if left:
            print(f"收尾:错误队列里还有 {len(left)} 条,最近一条:{left[-1]}")
        print("收尾:发生器输出已关闭(本脚本不开电源输出)")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
