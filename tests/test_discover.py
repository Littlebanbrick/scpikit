"""仪器发现:按 *IDN? 的型号认角色,不按 IP、不按端口。

测试用本机临时端口起一个只会回 ``*IDN?`` 的假仪器 —— 真网络不需要。
"""

from __future__ import annotations

import pathlib
import socket
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.discover import (  # noqa: E402
    discover,
    parse_endpoint,
    probe,
    resolve_bench,
    role_of_model,
)
from scpikit.errors import AfeLabError  # noqa: E402

SCOPE_IDN = "RIGOL TECHNOLOGIES,MHO954,MHO9B282504504,00.01.00"
GEN_IDN = "Siglent Technologies,SDG3162X,SDG00000000001,1.1.1.7R3"
PSU_IDN = "RIGOL TECHNOLOGIES,DP2031,DP000000000002,00.01.02.00.07"
STRANGER_IDN = "ACME,ROUTER-9000,X1,1.0"


class FakeScpiServer:
    """只会答 *IDN? 的最小 SCPI 服务器,监听本机临时端口。"""

    def __init__(self, idn: str) -> None:
        self.idn = idn
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> "FakeScpiServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=1.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(0.5)
                try:
                    data = conn.recv(1024)
                except OSError:
                    continue
                if b"*IDN?" in data.upper():
                    conn.sendall(self.idn.encode("ascii") + b"\n")


def closed_port() -> int:
    """拿一个确定没人监听的端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestRoleOfModel(unittest.TestCase):
    def test_known_models(self) -> None:
        self.assertEqual(role_of_model("MHO954"), "scope")
        self.assertEqual(role_of_model("SDG3162X"), "generator")
        self.assertEqual(role_of_model("DP2031"), "psu")

    def test_same_series_other_model_falls_back_to_prefix(self) -> None:
        """换一台同系列别的型号,不该因为没写进表就认不出来。"""
        self.assertEqual(role_of_model("MHO920"), "scope")
        self.assertEqual(role_of_model("DP2031A"), "psu")

    def test_unknown_model_is_not_guessed(self) -> None:
        self.assertEqual(role_of_model("ROUTER-9000"), "unknown")
        self.assertEqual(role_of_model(""), "unknown")


class TestProbe(unittest.TestCase):
    def test_probe_reads_identity_and_classifies(self) -> None:
        with FakeScpiServer(SCOPE_IDN) as server:
            endpoint = probe("127.0.0.1", server.port, timeout=0.5)
        self.assertIsNotNone(endpoint)
        assert endpoint is not None
        self.assertEqual(endpoint.role, "scope")
        self.assertEqual(endpoint.model, "MHO954")
        self.assertEqual(endpoint.serial, "MHO9B282504504")
        self.assertEqual(endpoint.firmware, "00.01.00")
        self.assertEqual(endpoint.address, f"127.0.0.1:{server.port}")

    def test_probe_returns_none_when_nothing_listens(self) -> None:
        self.assertIsNone(probe("127.0.0.1", closed_port(), timeout=0.2))

    def test_stranger_device_is_listed_as_unknown(self) -> None:
        """答话但不是我们的仪器 —— 也要列出来,那本身是信息。"""
        with FakeScpiServer(STRANGER_IDN) as server:
            endpoint = probe("127.0.0.1", server.port, timeout=0.5)
        assert endpoint is not None
        self.assertEqual(endpoint.role, "unknown")
        self.assertEqual(endpoint.model, "ROUTER-9000")


class TestDiscover(unittest.TestCase):
    def test_scope_and_generator_on_different_ports(self) -> None:
        """示波器与电源都在 5555 上答话,角色只能靠型号区分,不能靠端口。"""
        with FakeScpiServer(SCOPE_IDN) as scope, FakeScpiServer(GEN_IDN) as gen:
            found = discover(hosts=["127.0.0.1"], ports=(scope.port, gen.port),
                             timeout=0.5, workers=4)
        self.assertEqual(found.require("scope").port, scope.port)
        self.assertEqual(found.require("generator").port, gen.port)
        self.assertIsNone(found.for_role("psu"))

    def test_missing_role_error_tells_you_what_to_do(self) -> None:
        with FakeScpiServer(SCOPE_IDN) as scope:
            found = discover(hosts=["127.0.0.1"], ports=(scope.port,), timeout=0.5)
        with self.assertRaises(AfeLabError) as ctx:
            found.require("psu")
        message = str(ctx.exception)
        self.assertIn("电源", message)
        self.assertIn("--scope", message)      # 给出显式覆盖的办法

    def test_summary_lists_missing_roles(self) -> None:
        with FakeScpiServer(PSU_IDN) as psu:
            found = discover(hosts=["127.0.0.1"], ports=(psu.port,), timeout=0.5)
        summary = found.summary()
        self.assertEqual(summary["missing"], ["scope", "generator"])
        self.assertEqual(len(summary["found"]), 1)


class TestResolve(unittest.TestCase):
    def test_parse_endpoint_with_and_without_port(self) -> None:
        self.assertEqual(parse_endpoint("192.168.1.2", 5555), ("192.168.1.2", 5555))
        self.assertEqual(parse_endpoint("192.168.1.171:6000", 5555),
                         ("192.168.1.171", 6000))

    def test_explicit_address_does_not_scan(self) -> None:
        """给了地址就不该去扫网段 —— 扫网段要几秒,而且是多余动作。"""
        resolved, found = resolve_bench(
            {"scope": "10.0.0.5", "generator": "10.0.0.6:5025", "psu": ""})
        self.assertIsNone(found)
        self.assertEqual(resolved["scope"], ("10.0.0.5", 5555))
        self.assertEqual(resolved["generator"], ("10.0.0.6", 5025))
        self.assertNotIn("psu", resolved)      # 空字符串 = 这台不参与

    def test_auto_scans_once_and_fills_every_role(self) -> None:
        with FakeScpiServer(SCOPE_IDN) as scope, FakeScpiServer(GEN_IDN) as gen:
            resolved, found = resolve_bench(
                {"scope": "auto", "generator": "auto"},
                hosts=["127.0.0.1"], ports=(scope.port, gen.port), timeout=0.5)
        self.assertIsNotNone(found)
        self.assertEqual(resolved["scope"], ("127.0.0.1", scope.port))
        self.assertEqual(resolved["generator"], ("127.0.0.1", gen.port))


if __name__ == "__main__":
    unittest.main()
