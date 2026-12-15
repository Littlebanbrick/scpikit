#!/usr/bin/env python3
"""台架演示:一次跑完"三台仪器 → 一次试验 → 一条记录"。

面向现场演示,按固定节奏输出六段,每段都能指着屏幕讲::

    1. 连接三台仪器            —— 型号、序列号、固件
    2. 可调参数                —— 配置空间白名单
    3. 连续试验                —— 一行一条,设配置 → 采集 → 判定 → 记录
    4. 一条试验记录长什么样     —— 配置、快照、特征、落盘文件
    5. 非法参数会被拒绝         —— 白名单挡在代码里,不在文档里
    6. 安全收尾                —— 三台输出全部关闭

接线(自环):发生器 CH1→示波器 CH1、发生器 CH2→示波器 CH2,两根 BNC。
同一激励送两路,增益应≈1.000 —— 没有电路板时这是唯一能跑出 valid trial 的接法。

用法::

    python3 scripts/bench_demo.py --fake                 # 彩排,不需要硬件
    python3 scripts/bench_demo.py                        # 真机(默认地址见下)
    python3 scripts/bench_demo.py --mirror               # 两根线,自环
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.discover import resolve_bench  # noqa: E402
from scpikit.bench import (  # noqa: E402
    Acquisition,
    Bench,
    Bias,
    Budget,
    Stimulus,
    TrialConfig,
)
from scpikit.errors import AfeLabError, BudgetExhausted, ConfigRejected  # noqa: E402
from scpikit.instruments.generator.fake import FakeSdg3162X  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.psu.dp2031 import Dp2031  # noqa: E402
from scpikit.instruments.psu.fake import FakeDp2031  # noqa: E402
from scpikit.instruments.scope.fake import FakeRigolTransport  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.store import WaveformStore  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

def header(title: str, index: int) -> None:
    print()
    print("=" * 72)
    print(f"[{index}] {title}")
    print("=" * 72)


def one_line(index: int, record) -> str:
    cfg = record.config["stimulus"]
    f = record.features
    bits = [f"{cfg['freq_hz'] / 1e3:.2f} kHz",
            f"{cfg['amplitude_vpp']:.3f} Vpp"]
    if f.get("gain") is not None:
        bits.append(f"gain {f['gain']:.4f} ({f['gain_db']:+.2f} dB)")
        bits.append(f"THD {f['thd_percent']:.2f}%")
    bits.append("valid" if record.valid else f"INVALID: {record.invalid_reason[:44]}")
    bits.append(f"{record.duration_s:.2f} s")
    return f"[{index}] " + " | ".join(bits)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="台架演示:三台仪器 → 一次试验 → 一条记录",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--fake", action="store_true", help="用假仪器彩排,不接硬件")
    # 地址默认 "auto":上架先扫网段按 *IDN? 认设备。DHCP 会把 IP 换掉,
    # 写死的地址迟早指到空处 —— 或者更糟,指到另一台仪器上。
    p.add_argument("--scope", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--gen", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--psu", default="auto", help='"auto" 扫网段,或 IP[:端口];空字符串则不接电源')
    p.add_argument("--subnet", default="192.168.1.", help='--scope/--gen 为 "auto" 时扫的网段')
    p.add_argument("--mirror", action="store_true",
                   help="两根 BNC 自环:同一激励同时送两路,增益应≈1.000")
    p.add_argument("--freq", type=float, default=1_000.0)
    p.add_argument("--out", default="data/demo", help="数据目录")
    args = p.parse_args(argv)

    print("#" * 72)
    print("#  AI 自主实验平台 · 软件与数据 · 台架演示")
    print("#" * 72)

    # ---------------------------------------------------------------- 连接
    transports = []
    if args.fake:
        scope_t = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3,
                                     channel_scale=0.2, signal_freq=args.freq,
                                     amplitude_v=0.1)
        gen_t = FakeSdg3162X()
        psu_t = FakeDp2031()
        label = "(假仪器)"
    else:
        print("\n寻找仪器(扫网段按 *IDN? 认设备;也可用 --scope/--gen/--psu 显式给地址)…")
        try:
            addresses, found = resolve_bench(
                {"scope": args.scope, "generator": args.gen, "psu": args.psu},
                subnet=args.subnet,
            )
        except AfeLabError as exc:
            print(f"\n没找到仪器:{exc}", file=sys.stderr)
            return 2
        if found is not None:
            for endpoint in found.endpoints:
                print(f"  {endpoint.role:9s} {endpoint.address:22s} {endpoint.model}")
            if found.for_role("psu") is None:
                print("  电源        没找到 —— 本次不带偏置")
        if "scope" not in addresses or "generator" not in addresses:
            print("缺示波器或发生器,无法实验", file=sys.stderr)
            return 2
        scope_t = TcpTransport(*addresses["scope"])
        transports.append(scope_t)
        gen_t = TcpTransport(*addresses["generator"])
        transports.append(gen_t)
        psu_t = TcpTransport(*addresses["psu"]) if "psu" in addresses else None
        if psu_t is not None:
            transports.append(psu_t)
        label = ""

    bench = Bench(
        RigolMHO(scope_t),
        Sdg3162X(gen_t),
        Dp2031(psu_t) if psu_t is not None else None,
        WaveformStore(args.out),
        budget=Budget(max_trials=6),
    )
    failures = 0
    try:
        header(f"连接三台仪器 {label}".strip(), 1)
        def _where(transport) -> str:
            if args.fake:
                return ""
            return f"  @ {transport.host}:{transport.port}"

        rows = [("示波器", bench.scope, scope_t), ("发生器", bench.generator, gen_t)]
        if bench.psu is not None:
            rows.append(("电源", bench.psu, psu_t))
        for name, driver, transport in rows:
            ident = driver.identify()
            where = _where(transport)
            print(f"  {name:4s}  {ident.model:12s} 序列号 {ident.serial:16s} "
                  f"固件 {ident.firmware}{where}")
            stale = driver.drain_errors()
            if stale:
                print(f"        (清掉 {len(stale)} 条历史错误:{stale[-1]})")

        header("可调参数(配置空间白名单)", 2)
        space = bench.config_space()
        for key, spec in space["stimulus"].items():
            print(f"  stimulus.{key:14s} {spec['min']:g} ~ {spec['max']:g}")
        print(f"  stimulus.channel          {space['stimulus_channel']['allowed']}")
        print(f"  acquisition.channels      {space['acquisition']['channels']['allowed']}"
              f" 取 2 个不同通道")
        depths = space["acquisition"]["memory_depth"]["allowed"]
        print(f"  acquisition.memory_depth  {depths[0]} … {depths[-1]}(仅这些档位)")
        if "bias" in space:
            print(f"  bias.channel              {space['bias']['channel']['allowed']}")
            v = space["bias"]["voltage"]
            print(f"  bias.voltage              {v['min']:g} ~ {v['max']:g} V")
        print(f"  hardware                  电路侧参数(本层只记录不执行)")

        header("连续试验:每次「设配置 → 采集 → 判定 → 记录」", 3)
        print(f"  接法:{'自环(两根 BNC,增益应≈1.000)' if args.mirror else '单路(第二路无信号 → 会判 INVALID)'}")
        print(f"  预算:最多 {bench.budget.max_trials} 次\n")

        def fake_wire(freq: float, amp: float, mirror: bool) -> None:
            """让假仪器跟着接线走:没有第二根线,第二路就没有信号。

            假仪器若不管接线都返回两路正弦,演示里"接错线"这一拍就演不出来。
            """
            if not args.fake:
                return
            peak = amp / 2.0     # 发生器给的 Vpp,示波器看到的是峰值
            scope_t.signal["freq"] = freq
            scope_t.signal["amplitude"] = peak
            scope_t.signal["amplitudes"] = {1: peak, 2: peak} if mirror else {1: peak}
            scope_t.signal["channels"] = {1, 2} if mirror else {1}

        points = [(args.freq, 0.2), (args.freq * 2, 0.2),
                  (args.freq * 5, 0.2), (args.freq, 1.0)]
        first_record = None
        done = 0
        for freq, amp in points:
            fake_wire(freq, amp, args.mirror)
            config = TrialConfig(
                stimulus=Stimulus(freq_hz=freq, amplitude_vpp=amp,
                                  mirror_channel=(2 if args.mirror else None)),
                acquisition=Acquisition(memory_depth=10_000),
                bias=Bias(channel=1, voltage=3.3, current=0.1) if bench.psu else None,
                hardware={"gain_code": 4, "filter_code": 2},
            )
            record = bench.run_trial(config)
            done += 1
            first_record = first_record or record
            print("  " + one_line(done, record))
            failures += 0 if record.valid else 1

        # 故意不接第二路:看系统怎么处理"没有数据"和"数据不可信"
        fake_wire(args.freq, 0.2, False)
        bad = bench.run_trial(TrialConfig(
            stimulus=Stimulus(freq_hz=args.freq, amplitude_vpp=0.2, mirror_channel=None),
            acquisition=Acquisition(memory_depth=10_000),
            hardware={"gain_code": 4, "filter_code": 2},
        ))
        done += 1
        print("  " + one_line(done, bad))
        print("      ↑ 第二路没有激励时系统拒绝给增益,而不是把噪声当数据")
        print(f"  config[{done}].hardware 原样记录电路侧参数,本层不执行也不解释")

        header("一条试验记录长什么样", 4)
        if first_record is not None:
            print(f"  trial_id   {first_record.trial_id}")
            print(f"  valid      {first_record.valid}"
                  + (f"  ({first_record.invalid_reason})" if first_record.invalid_reason else ""))
            print(f"  config     {json.dumps(first_record.config['hardware'], ensure_ascii=False)}"
                  "  ← 电路侧参数原样记录")
            keys = [k for k in ("gain", "gain_db", "thd_percent", "input_amplitude_v")
                    if first_record.features.get(k) is not None]
            print("  features   " + ", ".join(
                f"{k}={first_record.features[k]:.4g}" for k in keys))
            print(f"  instrument 两套快照:改动前一份、设完回读一份")
            before = first_record.instrument.get("generator", {})
            after = first_record.instrument.get("applied", {}).get("generator", {})

            def _amp(snapshot: dict) -> float | None:
                channels = snapshot.get("channels", {})
                for key in (1, "1"):
                    try:
                        return float(channels[key]["amplitude_vpp"])
                    except (KeyError, TypeError, ValueError):
                        continue
                return None

            b, a = _amp(before), _amp(after)
            if b is not None and a is not None:
                print(f"             例如发生器 CH1:{b:g} Vpp → {a:g} Vpp"
                      " ← 改完回读,不是假设它生效了")
            root = pathlib.Path(args.out)
            for name, rel in (first_record.files or {}).items():
                path = root / rel
                size = path.stat().st_size if path.exists() else 0
                print(f"  {name:9s}  {path}  ({size / 1024:.1f} KB)")
            print(f"  duration   {first_record.duration_s} s")
            print(f"  数据目录   {pathlib.Path(args.out).resolve()}")

        header("配置校验:非法参数在代码里被拒,并给出合法范围", 5)
        try:
            bench.run_trial(TrialConfig(
                stimulus=Stimulus(freq_hz=1e9, amplitude_vpp=0.2)))
            print("  ❌ 越界参数没有被拦住")
            failures += 1
        except ConfigRejected as exc:
            print(f"  ✓ 已拒绝:{exc}")
        print("  (被拒绝的配置不消耗实验预算 —— 它没有真的做过一次实验)")
    except AfeLabError as exc:
        print(f"\n失败:{type(exc).__name__}: {exc}", file=sys.stderr)
        failures += 1
    finally:
        print()
        print("=" * 72)
        print("[6] 安全收尾:输出状态")
        print("=" * 72)
        for name, driver in (("发生器", bench.generator), ("电源", bench.psu)):
            if driver is None:
                continue
            try:
                if name == "发生器":
                    states = [f"CH{ch}={'ON' if driver.get_output(ch)['on'] else 'OFF'}"
                              for ch in (1, 2)]
                else:
                    states = [f"CH{ch}={'ON' if driver.get_output(ch) else 'OFF'}"
                              for ch in (1, 2, 3)]
                print(f"  {name}  " + "  ".join(states))
            except AfeLabError as exc:
                print(f"  {name}  读取失败:{exc}")
        bench.close()
        for t in transports:
            t.close()
        for name, driver in (("示波器", bench.scope), ("发生器", bench.generator),
                             ("电源", bench.psu)):
            if driver is None:
                continue
            try:
                left = driver.drain_errors()
                if left:
                    print(f"  ! {name}错误队列:{left[-1]}")
            except AfeLabError:
                pass
        print()
        print(f"演示结束:{'全部通过 ✅' if failures == 0 else f'{failures} 项未通过 ❌'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
