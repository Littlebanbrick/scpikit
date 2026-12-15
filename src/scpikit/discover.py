"""上架前先找仪器:**不要写死 IP,也不要写死端口**。

台架路由器按 DHCP 分配地址:仪器断电重连、租约到期、换了路由器,
地址都可能变。所以"上次示波器是 192.168.1.2"不是可以依赖的事实。

这里按 ``*IDN?`` 的**型号**归类,不按 IP 猜角色 —— 示波器和电源都在 5555
端口上答话,光看端口分不出谁是谁,只有让它们自己报型号才靠得住。

端口本身也是被探测的对象,不是假设:默认扫 5555 与 5025 两个,
将来接了端口的仪器只要是 SCPI-over-LAN,扫到的就是它。

纯标准库,线程池并发。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .errors import AfeLabError, TransportError
from .transport.tcp import TcpTransport

DEFAULT_SUBNET = "192.168.1."
DEFAULT_PORTS: tuple[int, ...] = (5555, 5025)      # RIGOL 标准端口 / Siglent 端口

#: 每个角色默认用哪个端口 —— 只在显式给了 IP(没扫)时用得上。
ROLE_PORTS = {"scope": 5555, "generator": 5025, "psu": 5555}

#: 型号 → 角色。先精确匹配,再按前缀兜底(换同系列别的型号时不用改代码)。
MODEL_ROLES = {"MHO954": "scope", "SDG3162X": "generator", "DP2031": "psu"}
MODEL_PREFIXES = {"MHO": "scope", "SDG": "generator", "DP": "psu"}

ROLE_LABELS = {"scope": "示波器", "generator": "发生器", "psu": "电源", "unknown": "未知设备"}


def role_of_model(model: str) -> str:
    """按型号判角色。认不出来就返回 ``unknown`` —— 不要猜。"""
    upper = model.strip().upper()
    if upper in MODEL_ROLES:
        return MODEL_ROLES[upper]
    for prefix, role in MODEL_PREFIXES.items():
        if upper.startswith(prefix):
            return role
    return "unknown"


@dataclass(frozen=True)
class Endpoint:
    """一台扫描到的台架设备。"""

    role: str
    host: str
    port: int
    idn: str = ""
    model: str = ""
    serial: str = ""
    firmware: str = ""

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def as_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "host": self.host,
            "port": self.port,
            "model": self.model,
            "serial": self.serial,
            "firmware": self.firmware,
            "idn": self.idn,
        }


@dataclass
class Discovery:
    """一次扫描的结果。"""

    subnet: str
    ports: tuple[int, ...] = DEFAULT_PORTS
    endpoints: list[Endpoint] = field(default_factory=list)

    def for_role(self, role: str) -> Endpoint | None:
        for endpoint in self.endpoints:
            if endpoint.role == role:
                return endpoint
        return None

    def require(self, role: str) -> Endpoint:
        endpoint = self.for_role(role)
        if endpoint is None:
            label = ROLE_LABELS.get(role, role)
            raise AfeLabError(
                f"网段 {self.subnet}0/24 上没有找到{label}(按 *IDN? 的型号识别)。"
                f"已扫端口 {list(self.ports)};已找到:"
                f"{[e.address + ' ' + e.model for e in self.endpoints] or '无'}。"
                f"确认网线、网段,或用显式地址覆盖(例如 --scope 192.168.1.2)。"
            )
        return endpoint

    def summary(self) -> dict[str, object]:
        return {
            "subnet": self.subnet,
            "ports": list(self.ports),
            "found": [e.as_dict() for e in self.endpoints],
            "missing": [
                role for role in ("scope", "generator", "psu")
                if self.for_role(role) is None
            ],
        }


def probe(host: str, port: int, *, timeout: float = 0.4) -> Endpoint | None:
    """问一句 ``*IDN?``。答了就返回设备信息,没人答就返回 None。

    端口开着但答的不是 SCPI(或答非所问),role 记为 ``unknown`` ——
    照样列出来,因为那也是一条信息("这个地址上有东西,但不是我们的仪器")。
    """
    try:
        with TcpTransport(host, port=port, connect_timeout=timeout) as transport:
            idn = transport.query("*IDN?", timeout=timeout).strip()
    except (TransportError, AfeLabError):
        return None
    if not idn:
        return None
    fields = [part.strip() for part in idn.split(",")]
    model = fields[1] if len(fields) > 1 else ""
    serial = fields[2] if len(fields) > 2 else ""
    firmware = fields[3] if len(fields) > 3 else ""
    return Endpoint(
        role=role_of_model(model), host=host, port=port,
        idn=idn, model=model, serial=serial, firmware=firmware,
    )


def discover(
    hosts: list[str] | None = None,
    *,
    subnet: str = DEFAULT_SUBNET,
    ports: tuple[int, ...] = DEFAULT_PORTS,
    timeout: float = 0.4,
    workers: int = 64,
    first: int = 1,
    last: int = 254,
) -> Discovery:
    """扫网段,把答话的仪器按角色归类。

    ``hosts`` 给定时只扫这些地址(测试用;也可以用来只查几台已知设备)。
    并发上限 64:不设上限时一次会开出 500 个线程,而其中 480 个都在等超时。
    """
    targets = hosts if hosts is not None else [f"{subnet}{i}" for i in range(first, last + 1)]
    pairs = [(host, port) for host in targets for port in ports]

    endpoints: list[Endpoint] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for endpoint in pool.map(lambda pair: probe(pair[0], pair[1], timeout=timeout), pairs):
            if endpoint is not None:
                endpoints.append(endpoint)

    # 同一角色若有两台设备答话,优先型号精确匹配的那台,并保持地址顺序稳定
    endpoints.sort(key=lambda e: (e.role == "unknown", e.host, e.port))
    return Discovery(subnet=subnet, ports=tuple(ports), endpoints=endpoints)


def parse_endpoint(value: str, default_port: int) -> tuple[str, int]:
    """把 ``192.168.1.2`` / ``192.168.1.2:5555`` 解析成 (host, port)。"""
    text = value.strip()
    if not text:
        raise AfeLabError("地址为空")
    if ":" in text and text.count(":") == 1:
        host, _, port_text = text.partition(":")
        try:
            return host.strip(), int(port_text)
        except ValueError as exc:
            raise AfeLabError(f"端口不是数字:{value!r}") from exc
    return text, default_port


def resolve_bench(
    spec: dict[str, str | None],
    *,
    hosts: list[str] | None = None,
    subnet: str = DEFAULT_SUBNET,
    ports: tuple[int, ...] = DEFAULT_PORTS,
    timeout: float = 0.4,
) -> tuple[dict[str, tuple[str, int]], Discovery | None]:
    """把命令行上的一堆地址解析成 (host, port)。

    三种取值:

    * ``"auto"`` —— 扫网段,按型号认角色(**上架实验的默认值**);
    * ``"192.168.1.2"`` 或 ``"192.168.1.2:5555"`` —— 显式指定,不扫描;
    * ``""`` / ``None`` —— 这台仪器不参与本次实验(例如不带电源)。

    返回 ``({role: (host, port)}, 发现结果或 None)``。
    只在**需要**扫描时扫一次,拿到结果复用到所有角色。
    """
    needs_scan = any((value or "").strip().lower() == "auto" for value in spec.values())
    found = (
        discover(hosts=hosts, subnet=subnet, ports=ports, timeout=timeout)
        if needs_scan else None
    )

    resolved: dict[str, tuple[str, int]] = {}
    for role, value in spec.items():
        text = (value or "").strip()
        if not text:
            continue
        if text.lower() == "auto":
            assert found is not None
            endpoint = found.require(role)
            resolved[role] = (endpoint.host, endpoint.port)
        else:
            resolved[role] = parse_endpoint(text, ROLE_PORTS.get(role, 5555))
    return resolved, found


__all__ = [
    "DEFAULT_PORTS",
    "DEFAULT_SUBNET",
    "Discovery",
    "Endpoint",
    "MODEL_ROLES",
    "ROLE_LABELS",
    "ROLE_PORTS",
    "discover",
    "parse_endpoint",
    "probe",
    "resolve_bench",
    "role_of_model",
]
