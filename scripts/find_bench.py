#!/usr/bin/env python3
"""上架前先找仪器:扫网段,报告哪台在哪个地址上答话。

**每次上架实验之前先跑这个。** 台架路由器按 DHCP 分配地址,仪器断电重连、
租约到期、换了路由器,IP 都可能变 —— 脚本里写死的地址迟早会指到空处,
或者更糟:指到另一台仪器上。

识别靠 ``*IDN?`` 的型号,不靠 IP 也不靠端口(示波器和电源都在 5555 上答话)。

用法::

    python3 scripts/find_bench.py                       # 扫 192.168.1.0/24
    python3 scripts/find_bench.py --subnet 10.0.0.     # 换网段
    python3 scripts/find_bench.py --hosts 192.168.1.2,192.168.1.171
    python3 scripts/find_bench.py --json                # 机器可读

退出码:三台都找到 → 0;缺台 → 1;一台都没有 → 2。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.discover import (  # noqa: E402
    DEFAULT_PORTS,
    DEFAULT_SUBNET,
    ROLE_LABELS,
    discover,
)

ROLES = ("scope", "generator", "psu")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="扫描网段,找出台架上的示波器 / 发生器 / 电源",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--subnet", default=DEFAULT_SUBNET, help="网段前缀(/24)")
    p.add_argument("--ports", type=int, nargs="+", default=list(DEFAULT_PORTS),
                   help="要试的端口")
    p.add_argument("--hosts", default=None,
                   help="只查这些地址,逗号分隔(不扫整个网段)")
    p.add_argument("--timeout", type=float, default=0.4, help="每个地址的连接超时 s")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    args = p.parse_args(argv)

    hosts = [h.strip() for h in args.hosts.split(",")] if args.hosts else None
    target = f"{','.join(hosts)}" if hosts else f"{args.subnet}1~254"
    if not args.json:
        print(f"扫描 {target}(端口 {args.ports},超时 {args.timeout:g} s)…")

    found = discover(hosts=hosts, subnet=args.subnet, ports=tuple(args.ports),
                     timeout=args.timeout)

    if args.json:
        print(json.dumps(found.summary(), ensure_ascii=False, indent=2))
    else:
        if not found.endpoints:
            print("没有任何设备应答 *IDN?。检查网线、网段与仪器 LAN 设置。")
        for endpoint in found.endpoints:
            label = ROLE_LABELS.get(endpoint.role, endpoint.role)
            print(f"  {label:6s} {endpoint.address:22s} {endpoint.model:12s}"
                  f" 序列号 {endpoint.serial:16s} 固件 {endpoint.firmware}")
        missing = [r for r in ROLES if found.for_role(r) is None]
        if missing:
            print("\n缺少:" + "、".join(ROLE_LABELS[r] for r in missing))
            print("(如果这台仪器本来就不参与本次实验,忽略即可)")
        else:
            print("\n三台齐全。可以在脚本里直接传 --scope auto / --gen auto / --psu auto。")

    if not found.endpoints:
        return 2
    return 1 if any(found.for_role(r) is None for r in ROLES) else 0


if __name__ == "__main__":
    raise SystemExit(main())
