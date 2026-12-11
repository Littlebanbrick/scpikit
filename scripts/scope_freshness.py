#!/usr/bin/env python3
"""检查"读到的到底是不是新采集":连续采集同一通道,看数据有没有真的变化。

背景:做通道匹配时出现怪事——CH1 上明明没接线,却读到了和上一步一模一样的
500.8 mV。嫌疑是 ``acquire_screen`` 只检查"点数 > 0",而**旧缓冲同样点数 > 0**,
于是陈旧数据被当成新采集返回。

用法::

    # 把示波器两个通道的线全部拔掉,然后:
    python3 scripts/scope_freshness.py --scope 192.168.1.2

判读:
  * 两次读数**逐位相同** → 读到的是同一帧,说明没在重新采集(这是 bug);
  * 读数各不相同(噪声) → 每次都是新采集,采集没问题。
"""

from __future__ import annotations

import argparse
import hashlib
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.features import project_tone  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402


def signature(wave) -> str:
    """一串码的指纹。同一帧重复读会给出相同指纹。"""
    return hashlib.sha1(bytes(str(wave.codes[:256]), "ascii")).hexdigest()[:12]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="检查采集是否新鲜")
    p.add_argument("--scope", required=True, metavar="HOST")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--rounds", type=int, default=6)
    p.add_argument("--channels", default="1,2")
    args = p.parse_args(argv)

    channels = tuple(int(c) for c in args.channels.split(","))
    with TcpTransport(args.scope, port=args.port) as transport:
        scope = RigolMHO(transport)
        print(f"示波器 {scope.identify().model} @ {args.scope}")
        print("请先确认:两个通道上的线都已拔掉。\n")
        scope.drain_errors()
        scope.configure_for_measurement(
            channels=channels, vertical_scale=0.2, timebase_scale=1e-3, memory_depth=10_000
        )

        seen: dict[int, list[str]] = {ch: [] for ch in channels}
        for round_index in range(args.rounds):
            line = [f"第 {round_index + 1} 轮:"]
            for ch in channels:
                scope.acquire_screen(ch)
                wave = scope.read_waveform(ch, raw=True)
                amp, _ = project_tone(wave.volts, wave.sample_rate, 1000.0)
                sig = signature(wave)
                seen[ch].append(sig)
                rms = (sum(v * v for v in wave.volts) / max(len(wave.volts), 1)) ** 0.5
                line.append(f" CH{ch} {amp * 1e3:8.3f} mV 峰  rms {rms * 1e3:7.3f} mV  帧={sig}")
            print("".join(line))

        print()
        stale = False
        for ch in channels:
            unique = len(set(seen[ch]))
            repeat = dict((s, seen[ch].count(s)) for s in set(seen[ch]))
            worst = max(repeat.values())
            print(f"  CH{ch}: {args.rounds} 次采集里有 {unique} 个不同的帧指纹,"
                  f"最多重复 {worst} 次")
            if unique < args.rounds:
                stale = True
        print()
        if stale:
            print("  ❌ 有重复帧 → 读数没有刷新,`acquire_screen` 返回了旧缓冲")
        else:
            print("  ✅ 每轮都是不同的帧 → 采集是新鲜的")
        print()
        print("  注意:即使这里全部通过,也要看**第 1 轮**——")
        print("  连接后第一次读取时缓冲区里可能还躺着上一轮的旧帧。")
        print("  驱动现在会为首次读取先采一次丢弃,保证返回的帧有基线可比。")
        print("  若第 1 轮数值明显偏离后续几轮,说明那一次的基线校验没生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
