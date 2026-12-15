#!/usr/bin/env python3
"""跑一次(或 N 次)完整 trial:电源供偏置 → 发生器给激励 → 示波器测量 → 记录。

这是整套台架的样板动作。每次 trial 打印一行,人能一眼看出有没有在做事情::

    [00001] 1.000 kHz 0.200 Vpp | bias 3.30 V | gain 4.0123 (+12.07 dB) THD 0.42% | valid | 0.87 s

用法::

    python3 scripts/trial_demo.py --scope 192.168.1.2 --gen 192.168.1.123
    python3 scripts/trial_demo.py --scope 192.168.1.2 --gen 192.168.1.123 \\
        --psu 192.168.1.171 --bias-voltage 3.3 --bias-current 0.1 --repeat 5
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.bench import (  # noqa: E402
    Acquisition,
    Bench,
    Bias,
    Budget,
    Stimulus,
    TrialConfig,
)
from scpikit.discover import resolve_bench  # noqa: E402
from scpikit.errors import AfeLabError, BudgetExhausted, ConfigRejected  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.psu.dp2031 import Dp2031  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.store import WaveformStore  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402


def summary_line(index: int, record) -> str:
    cfg = record.config
    stimulus = cfg["stimulus"]
    f = record.features
    bits = [f"[{index:05d}]",
            f"{stimulus['freq_hz'] / 1e3:.3f} kHz",
            f"{stimulus['amplitude_vpp']:.3f} Vpp"]
    if "bias" in cfg:
        bits.append(f"bias {cfg['bias']['voltage']:.2f} V")
    if f.get("gain") is not None:
        bits.append(f"gain {f['gain']:.4f} ({f['gain_db']:+.2f} dB)")
        bits.append(f"THD {f['thd_percent']:.2f}%")
    flag = "valid" if record.valid else f"INVALID {record.invalid_reason[:40]}"
    bits.append(flag)
    bits.append(f"{record.duration_s:.2f} s")
    return " | ".join(bits)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="跑一次完整 trial(样板动作)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    # 地址默认 "auto":上架先扫网段按 *IDN? 认设备。DHCP 会把 IP 换掉,
    # 写死地址迟早指到空处;端口也一样,是被探测的对象,不是假设。
    p.add_argument("--scope", default="auto", metavar="auto|HOST[:PORT]")
    p.add_argument("--gen", default="auto", metavar="auto|HOST[:PORT]")
    p.add_argument("--psu", default="", metavar="auto|HOST[:PORT]",
                   help="空则不加偏置")
    p.add_argument("--subnet", default="192.168.1.", help='"auto" 时扫的网段前缀')
    p.add_argument("--freq", type=float, default=1_000.0, help="激励频率 Hz")
    p.add_argument("--vpp", type=float, default=0.2, help="激励峰峰值 V")
    p.add_argument("--mirror", action="store_true",
                   help="把同一激励同时送到发生器另一个通道(自环验证用,增益应≈1.000)")
    p.add_argument("--vin-channel", type=int, default=1)
    p.add_argument("--vout-channel", type=int, default=2)
    p.add_argument("--depth", type=int, default=10_000, help="存储深度(会自动吸附到合法档)")
    p.add_argument("--bias-channel", type=int, default=1)
    p.add_argument("--bias-voltage", type=float, default=0.0)
    p.add_argument("--bias-current", type=float, default=0.1)
    p.add_argument("--hardware", action="append", default=[], metavar="K=V",
                   help="电路侧参数,本层只记录不执行;可重复")
    p.add_argument("--repeat", type=int, default=1, help="跑几次 trial")
    p.add_argument("--out", default="data/trials", help="数据目录")
    p.add_argument("--save-waveforms", choices=("auto", "always", "never"), default="auto")
    args = p.parse_args(argv)

    hardware: dict[str, object] = {}
    for item in args.hardware:
        key, sep, value = item.partition("=")
        if not sep:
            print(f"--hardware 需要 K=V 形式,收到 {item!r}", file=sys.stderr)
            return 2
        try:
            hardware[key.strip()] = float(value) if "." in value or "e" in value.lower() else int(value)
        except ValueError:
            hardware[key.strip()] = value.strip()

    try:
        addresses, found = resolve_bench(
            {"scope": args.scope, "generator": args.gen, "psu": args.psu},
            subnet=args.subnet)
    except AfeLabError as exc:
        print(f"没找到仪器:{exc}", file=sys.stderr)
        return 2
    for endpoint in (found.endpoints if found else []):
        print(f"发现 {endpoint.role:9s} {endpoint.address:22s} {endpoint.model}")
    if "scope" not in addresses or "generator" not in addresses:
        print("缺示波器或发生器,无法实验", file=sys.stderr)
        return 2
    transports = [TcpTransport(*addresses["scope"]), TcpTransport(*addresses["generator"])]
    if "psu" in addresses:
        transports.append(TcpTransport(*addresses["psu"]))

    with transports[0] as st, transports[1] as gt:
        psu_transport = transports[2] if len(transports) > 2 else None
        try:
            bench = Bench(
                RigolMHO(st),
                Sdg3162X(gt),
                Dp2031(psu_transport) if psu_transport is not None else None,
                WaveformStore(args.out),
                budget=Budget(max_trials=args.repeat),
                save_waveforms=args.save_waveforms,
            )
            print(f"示波器 {bench.scope.identify().model} | 发生器 {bench.generator.identify().model}"
                  + (f" | 电源 {bench.psu.identify().model}" if bench.psu else ""))
            for driver in (bench.scope, bench.generator, bench.psu):
                if driver is None:
                    continue
                stale = driver.drain_errors()
                if stale:
                    print(f"  ! {driver.identify().model} 清掉 {len(stale)} 条历史错误")

            config = TrialConfig(
                stimulus=Stimulus(
                    freq_hz=args.freq, amplitude_vpp=args.vpp,
                    mirror_channel=(2 if args.mirror else None),
                ),
                acquisition=Acquisition(
                    channels=(args.vin_channel, args.vout_channel), memory_depth=args.depth
                ),
                bias=Bias(channel=args.bias_channel, voltage=args.bias_voltage,
                          current=args.bias_current) if args.psu else None,
                hardware=hardware,
            )

            started = time.monotonic()
            done = 0
            while True:
                try:
                    record = bench.run_trial(config)
                except BudgetExhausted:
                    break
                except ConfigRejected as exc:
                    print(f"配置被拒绝:{exc}", file=sys.stderr)
                    return 3
                done += 1
                print(summary_line(done, record))
            print(f"\n完成 {done} 次 trial,总耗时 {time.monotonic() - started:.2f} s")
            print(f"数据目录:{pathlib.Path(args.out).resolve()}")
        except AfeLabError as exc:
            print(f"失败:{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            try:
                bench.close()
            except (AfeLabError, NameError):
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
