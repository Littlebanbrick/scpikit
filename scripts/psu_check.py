#!/usr/bin/env python3
"""DP2031 驱动真机验证:把驱动的每个方法都对着真机走一遍。

**安全设计**:

* 全程只用 **1.0 V / 0.1 A** 这种低值;
* 输出默认**不开**;只有你显式确认后才短暂开启 1 秒并立即关闭;
* 无论成败,结束时输出全关、CH1 压回 0 V;
* 结束前打印三通道输出状态,确认没有残留。

用法::

    python3 scripts/psu_check.py --host 192.168.1.171
    python3 scripts/psu_check.py --host 192.168.1.171 --allow-output
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import AfeLabError, SettingMismatch  # noqa: E402
from scpikit.instruments.psu import Dp2031  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

TEST_V = 1.0
TEST_A = 0.1


def step(index: int, title: str) -> None:
    print(f"\n[{index}] {title}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="DP2031 驱动真机验证",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--host", required=True, metavar="HOST")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--allow-output", action="store_true",
                   help="允许短暂开启输出(1.0 V/0.1 A,1 秒)验证 measure()")
    args = p.parse_args(argv)

    failures = 0
    with TcpTransport(args.host, port=args.port) as transport:
        psu = Dp2031(transport)
        ident = psu.identify()
        print(f"电源:{ident.raw}")
        stale = psu.drain_errors()
        if stale:
            print(f"  ! 清掉 {len(stale)} 条历史错误:{stale[-1]}")

        try:
            step(1, "三通道额定值与当前设定(只读)")
            for ch in (1, 2, 3):
                state = psu.get_channel(ch)
                print(
                    f"  CH{ch}  额定 {float(state['rating_voltage']):g} V/"
                    f"{float(state['rating_current']):g} A  "
                    f"设定 {float(state['voltage']):g} V / {float(state['current']):g} A  "
                    f"输出 {'ON' if psu.get_output(ch) else 'OFF'}"
                )

            step(2, f"设定 CH1 = {TEST_V} V / {TEST_A} A 并回读")
            state = psu.set_channel(1, voltage=TEST_V, current=TEST_A)
            print(f"  回读 {float(state['voltage']):g} V / {float(state['current']):g} A  → "
                  + ("✅" if abs(float(state["voltage"]) - TEST_V) < 5e-3 else "❌"))

            step(3, "越界拒绝(本地拦截,不发指令)")
            for kw, label in ((dict(voltage=40.0), "电压 40 V"), (dict(voltage=1.0, current=5.0), "限流 5 A")):
                try:
                    psu.set_channel(1, **kw)
                    print(f"  {label} → ❌ 没拦住")
                    failures += 1
                except ValueError as exc:
                    print(f"  {label} → ✅ {str(exc)[:48]}")

            step(4, "确认设备侧也拒绝非法值(直接发指令,看错误队列)")
            transport.drain()
            psu.drain_errors()
            transport.write(":APPLy CH1,40,0.1")
            time.sleep(0.1)
            errors = psu.drain_errors()
            print("  设备错误队列 → " + (errors[0] if errors else "(空,与预期不符)"))
            if not errors:
                failures += 1
            psu.set_channel(1, voltage=TEST_V, current=TEST_A)

            step(5, "保护阈值读取与设置")
            before = psu.get_protection(1)
            print(f"  当前 OVP={before['ovp']:.3f} V  OCP={before['ocp']:.4f} A")
            psu.set_protection(1, ovp=5.0, ocp=0.5)
            after = psu.get_protection(1)
            ok = abs(after["ovp"] - 5.0) < 0.05 and abs(after["ocp"] - 0.5) < 0.01
            print(f"  设为 5.0 V / 0.5 A → OVP={after['ovp']:.3f} OCP={after['ocp']:.4f} "
                  + ("✅" if ok else "❌"))
            failures += 0 if ok else 1
            psu.set_protection(1, ovp=before["ovp"], ocp=before["ocp"])
            print(f"  已还原为 {before['ovp']:.3f} V / {before['ocp']:.4f} A")

            step(6, "measure() 读回")
            measured = psu.measure(1)
            print(f"  输出关闭时:{measured['voltage']:.4f} V / {measured['current']:.6f} A")

            if args.allow_output:
                step(7, "开输出 1 秒,验证 measure() 真能读到电压")
                try:
                    input("  即将开启 CH1 输出(1.0 V / 0.1 A)。确认输出端空载后回车…")
                except (EOFError, KeyboardInterrupt):
                    print("  已跳过")
                else:
                    psu.set_output(1, True)
                    time.sleep(1.0)
                    live = psu.measure(1)
                    psu.set_output(1, False)
                    print(f"  输出开启时:{live['voltage']:.4f} V / {live['current']:.6f} A")
                    print(f"  关闭后状态:{psu.get_output(1)}")
                    if live["voltage"] < 0.5 * TEST_V:
                        print("  ⚠️ 开启后电压偏低 —— 端子可能被短路,或输出未真正使能")
                        failures += 1
            else:
                step(7, "跳过输出测试(未加 --allow-output)")

        except (AfeLabError, SettingMismatch) as exc:
            print(f"\n失败:{type(exc).__name__}: {exc}")
            failures += 1
        finally:
            problems = psu.safe_off()
            try:
                psu.set_channel(1, voltage=0.0, current=TEST_A)
            except (AfeLabError, ValueError):
                pass
            print("\n" + "=" * 60)
            print("收尾:输出状态")
            for ch in (1, 2, 3):
                try:
                    print(f"  CH{ch} 输出 = {'ON ⚠️' if psu.get_output(ch) else 'OFF ✅'}")
                except AfeLabError as exc:
                    print(f"  CH{ch} 读取失败:{exc}")
            if problems:
                print(f"  ⚠️ 关输出时出错:{problems}")
            left = psu.drain_errors()
            print("错误队列干净" if not left else f"错误队列:{left[-1]}")

    print(f"\n{'全部通过 ✅' if failures == 0 else f'有 {failures} 项未通过 ❌'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
