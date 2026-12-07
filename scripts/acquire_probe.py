#!/usr/bin/env python3
"""采集原语探测:找出这台示波器真正能让它"采一次"的指令组合。

背景:``:RUN`` + 0.4 s + ``:STOP`` 之后,``:WAVeform:DATA?`` 返回**空块**,
说明仪器没有采集。怀疑 ``:RUN`` 被静默忽略(之前吞吐扫描的点数错位也可能是同一个原因,
当时我误判成"等待时间不够")。

本脚本依次尝试四种采集方式,每一步都读错误队列(被拒绝的指令会留下 -113),
并对每次尝试报告:触发状态、点数、数据块长度。哪个能出数据,就用哪个。

用法::

    python3 scripts/acquire_probe.py --scope 192.168.1.148
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402


def drain(t) -> list[str]:
    errors = []
    for _ in range(50):
        reply = t.query(":SYSTem:ERRor?").strip()
        if reply.startswith("0,") or not reply:
            return errors
        errors.append(reply)
    return errors


def read_block_length(t, timeout: float = 5.0) -> tuple[int, int]:
    """读一次 DATA?,返回 (块字节数, 点数)。

    **调用方必须先看错误队列**:指令被拒绝时缓冲区仍是上一次的数据,
    只看字节数会把陈旧数据误判成"成功"(本次探测就踩了这个坑)。
    """
    t.write(":WAVeform:SOURce CHANnel1")
    t.write(":WAVeform:FORMat WORD")
    t.write(":WAVeform:MODE NORMal")
    points = int(float(t.query(":WAVeform:POINts?").strip()))
    try:
        body = t.query_block(":WAVeform:DATA?", timeout=timeout)
        return len(body), points
    except Exception as exc:  # noqa: BLE001
        return -1, points


def try_strategy(name: str, t, action, settle: float) -> bool:
    print(f"\n--- {name} ---")
    before = drain(t)
    if before:
        print(f"  起始错误:{before[-1]}")

    action()
    time.sleep(settle)

    errors = drain(t)
    status = t.query(":TRIGger:STATus?").strip()
    sweep = t.query(":TRIGger:SWEep?").strip()
    size, points = read_block_length(t)
    print(f"  错误队列 : {errors[-1] if errors else '(干净)'}")
    print(f"  扫描/状态: {sweep} / {status}")
    print(f"  点数 {points:>8} | 数据块 {size:>8} 字节" if size >= 0 else f"  点数 {points} | 读数据失败")
    # 判据顺序很重要:指令被拒绝时,读到的很可能是**上一次采集的陈旧缓冲**
    if errors:
        print("  → ❌ 指令被拒绝,此时读到的是陈旧缓冲,不可信")
        return False
    ok = size > 0
    print("  → " + ("✅ 有数据" if ok else "❌ 没有数据"))
    return ok


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="探测这台示波器真正能触发的采集原语",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", required=True, metavar="HOST")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--dwell", type=float, default=0.5, help="每种方式给多少时间")
    args = p.parse_args(argv)

    with TcpTransport(args.scope, port=args.port) as t:
        driver = RigolMHO(t)
        print(f"示波器 {driver.identify().model} @ {args.scope}")
        print(f"存储深度 = {t.query(':ACQuire:MDEPth?').strip()},")
        print(f"时基 = {t.query(':TIMebase:MAIN:SCALe?').strip()} s/div,")
        print(f"CH1 显示 = {t.query(':CHANnel1:DISPlay?').strip()}")
        drain(t)

        results = {}

        def stop_first():
            t.write(":STOP")

        # A. 自由运行
        def a():
            t.write(":TRIGger:SWEep AUTO")
            t.write(":RUN")
            time.sleep(args.dwell)
            t.write(":STOP")

        # B. 强制触发
        def b():
            t.write(":TRIGger:SWEep AUTO")
            t.write(":TRIGger:FORCe")
            time.sleep(args.dwell)
            t.write(":STOP")

        # C. AUTO 扫描下的单次
        def c():
            t.write(":TRIGger:SWEep AUTO")
            t.write(":SINGle")
            for _ in range(int(args.dwell * 20)):
                if t.query(":TRIGger:STATus?").strip().upper() in ("TD", "STOP"):
                    break
                time.sleep(0.05)
            t.write(":STOP")

        # D. 单次 + 强制触发
        def d():
            t.write(":TRIGger:SWEep SINGle")
            t.write(":SINGle")
            time.sleep(0.1)
            t.write(":TRIGger:FORCe")
            time.sleep(args.dwell)
            t.write(":STOP")

        stop_first()
        results["A. RUN/STOP 自由运行"] = try_strategy("A. :RUN → 0.5 s → :STOP", t, a, args.dwell)
        results["B. TRIGger:FORCe"] = try_strategy("B. :TRIGger:FORCe → :STOP", t, b, args.dwell)
        results["C. AUTO + SINGle"] = try_strategy("C. AUTO 扫描下 :SINGle", t, c, args.dwell)
        results["D. SINGle + FORCe"] = try_strategy("D. :SINGle + :TRIGger:FORCe", t, d, args.dwell)

        print("\n" + "=" * 56)
        print("汇总:")
        for name, ok in results.items():
            print(f"  {'✅' if ok else '❌'}  {name}")
        winner = next((k for k, v in results.items() if v), None)
        print("=" * 56)
        if winner:
            print(f"可用的采集原语:**{winner}**  ← 驱动应改用它")
        else:
            print("四种方式都没有数据。下一步检查:")
            print("  1. CH1 上到底有没有信号(探头是否勾住补偿端子、地夹是否接到接地柱)")
            print("  2. 前面板是否处于 STOP,需人工按一下 RUN 再试")
            print("  3. 存储深度/时基是否被设成了异常值")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
