"""命令行入口:示波器探针。

一条命令验证链路 + 打印一行 trial 摘要。这就是"终端里能看见数据在流"
的那个东西 —— 不做波形显示,只打印结构化的一行一条。

用法::

    scope-probe --fake                                   # 自检,不需要硬件
    scope-probe --usb /dev/usbtmc1                        # USB USBTMC
    scope-probe --lan 192.168.1.50                        # LAN raw socket
    scope-probe --scan 192.168.1.                         # 扫网段找仪器
    scope-probe --usb /dev/usbtmc1 --capture --freq 1000  # 完整测量
"""

from __future__ import annotations

import argparse
import sys
import time

from ...errors import AfeLabError, InvalidMeasurement
from ...features import measure_gain
from .fake import FakeRigolTransport
from .mho954 import RigolMHO
from ...transport import TcpTransport, UsbtmcTransport
from ...transport.tcp import scan_subnet


def build_transport(args: argparse.Namespace):
    if args.fake:
        base = args.fake_amplitude
        return FakeRigolTransport(
            memory_depth=args.depth,
            timebase_scale=args.timebase,
            channel_scale=args.scale,
            signal_freq=args.freq,
            amplitude_v=base,
            # 假仪器里让 CH2 是 CH1 的 4 倍,好让摘要里看到真实增益
            channel_amplitudes={1: base, 2: base * 4.0},
        )
    if args.usb:
        return UsbtmcTransport(args.usb)
    if args.lan:
        return TcpTransport(args.lan, port=args.port)
    raise AfeLabError("必须给出 --fake / --usb / --lan 之一")


def do_scan(prefix: str, port: int) -> int:
    print(f"扫描 {prefix}1~254:{port} …")
    found = scan_subnet(prefix, port=port)
    if not found:
        print("没有发现监听 SCPI 端口的主机。检查网线、网段与示波器 LAN 设置。")
        return 1
    for host in found:
        try:
            with TcpTransport(host, port=port) as transport:
                idn = transport.query("*IDN?", timeout=3.0)
            print(f"  {host}:{port}  {idn}")
        except AfeLabError as exc:
            print(f"  {host}:{port}  端口开放但查询失败:{exc}")
    return 0


def run_capture(driver: RigolMHO, args: argparse.Namespace) -> int:
    channels = tuple(int(c) for c in args.channels.split(",") if c.strip())
    started = time.monotonic()

    snapshot = driver.configure_for_measurement(
        channels=channels,
        vertical_scale=args.scale,
        timebase_scale=args.timebase,
        memory_depth=args.depth,
        coupling=args.coupling,
        probe=args.probe,
        bwlimit=args.bwlimit,
    )
    driver.single_capture(timeout=args.trigger_timeout)

    waves = {
        ch: driver.read_waveform(ch, raw=args.raw, chunk_points=args.chunk)
        for ch in channels
    }
    elapsed = time.monotonic() - started
    first = waves[channels[0]]

    head = (
        f"[trial] ch={','.join(map(str, channels))} "
        f"scale={args.scale:g}V/div tb={args.timebase:g}s/div "
        f"depth={snapshot['memory_depth']} "
        f"fs={first.sample_rate / 1e6:.3f}MSa/s pts={first.points}"
    )

    if len(channels) >= 2:
        try:
            measurement = measure_gain(waves[channels[0]], waves[channels[1]], args.freq)
            body = (
                f"gain={measurement.gain:.4f} ({measurement.gain_db:+.2f}dB) "
                f"phase={measurement.phase_deg:+.1f}deg THD={measurement.thd_percent:.2f}% "
                f"Vin={measurement.input_amplitude_v * 1e3:.1f}mVpk "
                f"Vout={measurement.output_amplitude_v * 1e3:.1f}mVpk"
            )
            flag = "valid" if measurement.valid else f"INVALID ({measurement.invalid_reason})"
        except ValueError as exc:
            body, flag = f"measure failed: {exc}", "INVALID"
    else:
        stats = first.stats()
        body = f"mean={stats['mean_v']:.4f}V pp={stats['pp_v']:.4f}V rms={stats['rms_v']:.4f}V"
        flag = "valid"

    print(f"{head} | {body} | {flag} | {elapsed:.2f}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scope-probe",
        description="RIGOL MHO954 探针:验证链路、打印 trial 摘要",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    source = parser.add_argument_group("连接方式")
    source.add_argument("--fake", action="store_true", help="用假示波器自检,不接硬件")
    source.add_argument("--usb", metavar="NODE", help="USB USBTMC 设备节点")
    source.add_argument("--lan", metavar="HOST", help="LAN 地址,如 192.168.1.50")
    source.add_argument("--port", type=int, default=5555, help="SCPI raw socket 端口")
    parser.add_argument("--scan", metavar="PREFIX", help="扫描网段,如 192.168.1.")

    parser.add_argument("--capture", action="store_true", help="执行一次完整测量")
    parser.add_argument("--channels", default="1,2", help="使用的通道")
    parser.add_argument("--scale", type=float, default=0.5, help="垂直档位 V/div")
    parser.add_argument("--timebase", type=float, default=1e-3, help="时基 s/div")
    parser.add_argument("--depth", type=int, default=100_000, help="存储深度(点数)")
    parser.add_argument("--coupling", default="DC", help="耦合方式")
    parser.add_argument("--probe", type=float, default=1.0, help="探头倍率")
    parser.add_argument("--bwlimit", default=None, help="带宽限制,如 20M")
    parser.add_argument("--freq", type=float, default=1_000.0, help="激励频率 Hz")
    parser.add_argument("--raw", action="store_true", help="读取全部存储深度而非屏幕数据")
    parser.add_argument("--chunk", type=int, default=100_000, help="RAW 模式每块点数")
    parser.add_argument("--trigger-timeout", type=float, default=5.0, help="等触发超时 s")
    parser.add_argument("--fake-amplitude", type=float, default=0.2, help="--fake 时的信号幅值")
    args = parser.parse_args(argv)

    if args.scan:
        return do_scan(args.scan, args.port)

    try:
        transport = build_transport(args)
    except AfeLabError as exc:
        print(f"连接失败:{exc}", file=sys.stderr)
        return 2

    with transport:
        driver = RigolMHO(transport)
        try:
            ident = driver.identify()
            print(f"*IDN?  {ident.raw}")
            print(f"       model={ident.model} serial={ident.serial} fw={ident.firmware}")
            print(f"error  {driver.check_errors()}")
            if args.capture:
                return run_capture(driver, args)
        except InvalidMeasurement as exc:
            print(f"采集无效:{exc}", file=sys.stderr)
            return 3
        except AfeLabError as exc:
            print(f"仪器通信失败:{exc}", file=sys.stderr)
            return 4
    return 0
