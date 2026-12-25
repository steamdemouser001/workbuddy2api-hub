# -*- coding: utf-8 -*-
"""出站 TLS 指纹桥（wb_tls_bridge + wb_upstream_pool 接入）行为套件。

不碰外网：用本机假桥（接受 CONNECT、校验 secret、说 keep-alive HTTP/1.1）验证
Python 连接池确实把 HTTPS 目标交给桥、连接可复用、代理 URL 传给桥，以及桥失败时
auto/node 两种模式的回退/报错语义。
"""
import os
import socket
import sys
import threading
import time
import unittest
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import wb_tls_bridge as bridge  # noqa: E402
import wb_upstream_pool as pool  # noqa: E402


class EnvPatch(object):
    def __init__(self, **values):
        self.values = values
        self.saved = {}

    def __enter__(self):
        for name, value in self.values.items():
            self.saved[name] = os.environ.get(name)
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        return self

    def __exit__(self, exc_type, exc, tb):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class FakeBridge(object):
    """最小本地桥：CONNECT -> 200 -> 明文 HTTP/1.1 keep-alive 假上游。"""

    def __init__(self, secret, body=b'{"ok":true}'):
        self.secret = secret
        self.body = body
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.connects = []
        self.requests = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                break
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            thread.start()
            self._threads.append(thread)

    @staticmethod
    def _read_head(stream):
        lines = []
        while True:
            line = stream.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
            lines.append(line.decode("latin-1").rstrip("\r\n"))
        if not lines:
            return None, {}
        first = lines[0]
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        return first, headers

    def _serve(self, conn):
        stream = conn.makefile("rb")
        try:
            first, headers = self._read_head(stream)
            if not first:
                return
            with self._lock:
                self.connects.append({"line": first, "headers": headers})
            if headers.get("x-wb-bridge-auth") != self.secret:
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            while True:
                first, headers = self._read_head(stream)
                if not first:
                    break
                parts = first.split()
                if len(parts) < 3:
                    break
                method, target, version = parts[0], parts[1], parts[2]
                length = int(headers.get("content-length") or 0)
                body = stream.read(length) if length else b""
                with self._lock:
                    self.requests.append({
                        "method": method, "target": target, "version": version,
                        "headers": headers, "body": body,
                    })
                if target == "/close":
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                                 b"Connection: close\r\n\r\nok")
                    break
                response = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            b"Content-Length: %d\r\nConnection: keep-alive\r\n\r\n%s"
                            % (len(self.body), self.body))
                conn.sendall(response)
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        self._stop.set()
        try:
            self.listener.close()
        except Exception:
            pass
        for thread in self._threads:
            thread.join(timeout=2)
        self._thread.join(timeout=2)


def _request(path, headers=None):
    req = urllib.request.Request("https://www.workbuddy.ai" + path,
                                 headers=headers or {})
    return pool.urlopen(req, timeout=5)


class TestModeAndParsing(unittest.TestCase):
    def tearDown(self):
        bridge.reset_for_tests()
        pool.close_all()

    def test_fingerprint_modes(self):
        with EnvPatch(WB_TLS_FINGERPRINT=None):
            self.assertEqual(bridge.tls_fingerprint_mode(), "auto")
        for value in ("python", "off", "0", "false", "no", "native", "stdlib"):
            with EnvPatch(WB_TLS_FINGERPRINT=value):
                self.assertEqual(bridge.tls_fingerprint_mode(), "python", value)
        for value in ("auto", "node", "NODE"):
            with EnvPatch(WB_TLS_FINGERPRINT=value):
                expected = "node" if value.lower() == "node" else "auto"
                self.assertEqual(bridge.tls_fingerprint_mode(), expected)
        with EnvPatch(WB_TLS_FINGERPRINT="bogus"):
            with self.assertRaises(ValueError):
                bridge.tls_fingerprint_mode()

    def test_parse_bridge_address(self):
        self.assertEqual(bridge.parse_bridge_address("127.0.0.1:54321"),
                         ("127.0.0.1", 54321))
        self.assertEqual(bridge.parse_bridge_address("localhost:1"), ("localhost", 1))
        self.assertEqual(bridge.parse_bridge_address("[::1]:443"), ("::1", 443))
        for bad in ("", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000",
                    "0.0.0.0:8080", "example.com:8080", ":8080"):
            self.assertIsNone(bridge.parse_bridge_address(bad), bad)

    def test_binary_candidates(self):
        with EnvPatch(WB_TLS_BRIDGE_BIN="/tmp/custom-bridge"):
            self.assertEqual(bridge.bridge_binary_candidates(),
                             [os.path.abspath("/tmp/custom-bridge")])
        with EnvPatch(WB_TLS_BRIDGE_BIN=None):
            candidates = bridge.bridge_binary_candidates()
            self.assertTrue(candidates)
            self.assertTrue(any(os.path.basename(p).startswith("wb-tls-bridge")
                                for p in candidates))


class TestRouteSelection(unittest.TestCase):
    def tearDown(self):
        bridge.reset_for_tests()
        pool.close_all()

    def test_python_mode(self):
        with EnvPatch(WB_TLS_FINGERPRINT="python", WB_TLS_BRIDGE=None):
            route = bridge.resolve_route("https", "www.workbuddy.ai")
        self.assertEqual(route["route"], "python")
        self.assertEqual(route["reason"], "explicit_python")

    def test_node_with_bridge_off_falls_back(self):
        with EnvPatch(WB_TLS_FINGERPRINT="node", WB_TLS_BRIDGE="off"):
            route = bridge.resolve_route("https", "www.workbuddy.ai")
        self.assertEqual(route["route"], "python")
        self.assertEqual(route["reason"], "explicit_bridge_off")

    def test_auto_missing_binary_falls_back(self):
        missing = os.path.join(os.path.dirname(__file__), "no-such-bridge")
        with EnvPatch(WB_TLS_FINGERPRINT="auto", WB_TLS_BRIDGE=None,
                      WB_TLS_BRIDGE_BIN=missing):
            route = bridge.resolve_route("https", "www.workbuddy.ai")
        self.assertEqual(route["route"], "python")
        self.assertEqual(route["reason"], "binary_missing")
        self.assertEqual(bridge.status()["state"], "disabled")

    def test_node_missing_binary_raises(self):
        missing = os.path.join(os.path.dirname(__file__), "no-such-bridge")
        with EnvPatch(WB_TLS_FINGERPRINT="node", WB_TLS_BRIDGE=None,
                      WB_TLS_BRIDGE_BIN=missing):
            with self.assertRaises(bridge.TlsBridgeUnavailable):
                bridge.resolve_route("https", "www.workbuddy.ai")

    def test_external_bridge_route(self):
        secret = "s" * 40
        with EnvPatch(WB_TLS_FINGERPRINT="auto", WB_TLS_BRIDGE="127.0.0.1:54321",
                      WB_TLS_BRIDGE_SECRET=secret):
            route = bridge.resolve_route("https", "www.workbuddy.ai")
        self.assertEqual(route["route"], "bridge")
        self.assertEqual(route["reason"], "external")
        self.assertEqual(route["mode"], "auto")
        self.assertEqual(route["address"], ("127.0.0.1", 54321))
        self.assertNotIn(secret, repr(route["transport_key"]))

    def test_external_bridge_invalid_falls_back_in_auto(self):
        with EnvPatch(WB_TLS_FINGERPRINT="auto", WB_TLS_BRIDGE="example.com:54321",
                      WB_TLS_BRIDGE_SECRET="s" * 40):
            route = bridge.resolve_route("https", "www.workbuddy.ai")
        self.assertEqual(route["route"], "python")
        self.assertEqual(route["reason"], "external_invalid")

    def test_loopback_target_uses_python(self):
        with EnvPatch(WB_TLS_FINGERPRINT="node", WB_TLS_BRIDGE=None,
                      WB_TLS_BRIDGE_BIN="/tmp/none"):
            route = bridge.resolve_route("https", "127.0.0.1")
        self.assertEqual(route["route"], "python")
        self.assertEqual(route["reason"], "loopback_target")


class TestBridgePoolIntegration(unittest.TestCase):
    def setUp(self):
        bridge.reset_for_tests()
        pool.close_all()
        self._orig_proxy_bypassed = pool._proxy_bypassed
        pool._proxy_bypassed = lambda host: False
        self.secret = "t" * 40
        self.fake = FakeBridge(self.secret)
        self.env = EnvPatch(
            WB_TLS_FINGERPRINT="node",
            WB_TLS_BRIDGE="127.0.0.1:%d" % self.fake.port,
            WB_TLS_BRIDGE_SECRET=self.secret,
            WB_CA_BUNDLE=None,
        )
        self.env.__enter__()

    def tearDown(self):
        pool.close_all()
        self.env.__exit__(None, None, None)
        self.fake.close()
        pool._proxy_bypassed = self._orig_proxy_bypassed
        bridge.reset_for_tests()

    def test_connect_and_reuse_connection(self):
        before = pool.stats()
        resp = _request("/v1/test", {"X-Test": "abc"})
        body = resp.read()
        resp.close()
        self.assertEqual(body, b'{"ok":true}')
        self.assertEqual(len(self.fake.connects), 1)
        connect = self.fake.connects[0]
        self.assertEqual(connect["line"], "CONNECT www.workbuddy.ai:443 HTTP/1.1")
        self.assertEqual(connect["headers"].get("x-wb-bridge-auth"), self.secret)
        self.assertNotIn("x-wb-upstream-proxy", connect["headers"])
        self.assertEqual(len(self.fake.requests), 1)
        req = self.fake.requests[0]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["target"], "/v1/test")
        self.assertEqual(req["headers"].get("host"), "www.workbuddy.ai")
        self.assertEqual(req["headers"].get("x-test"), "abc")

        resp2 = _request("/v1/test", {"X-Test": "abc"})
        self.assertEqual(resp2.read(), b'{"ok":true}')
        resp2.close()
        self.assertEqual(len(self.fake.connects), 1, "second request should reuse bridge conn")
        self.assertEqual(len(self.fake.requests), 2)
        after = pool.stats()
        self.assertGreaterEqual(after["reused"], before["reused"] + 1)

    def test_proxy_url_is_passed_to_bridge(self):
        req = urllib.request.Request("https://www.workbuddy.ai/v1/test",
                                     headers={"X-Test": "proxy"})
        resp = pool.urlopen(req, timeout=5,
                            proxy="http://user:p%40ss@127.0.0.1:9999")
        self.assertEqual(resp.read(), b'{"ok":true}')
        resp.close()
        self.assertEqual(len(self.fake.connects), 1)
        proxy_header = self.fake.connects[0]["headers"].get("x-wb-upstream-proxy")
        self.assertEqual(proxy_header, "http://user:p%40ss@127.0.0.1:9999")
        # 代理认证头由桥消费，不应出现在源站请求里
        self.assertNotIn("proxy-authorization", self.fake.requests[0]["headers"])


class TestBundledLifecycle(unittest.TestCase):
    def tearDown(self):
        bridge.reset_for_tests()
        pool.close_all()

    def test_auto_starts_bundled_and_falls_back_after_exit(self):
        class FakeProc(object):
            def __init__(self):
                self.returncode = None
                self.stdin = self.stdout = self.stderr = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode if self.returncode is not None else 0

            def kill(self):
                self.returncode = -9

        proc = FakeProc()
        calls = []

        def fake_spawn(path):
            calls.append(path)
            return proc, "s" * 40, ("127.0.0.1", 54321)

        with EnvPatch(WB_TLS_FINGERPRINT="auto", WB_TLS_BRIDGE=None,
                      WB_TLS_BRIDGE_BIN=None):
            with mock.patch.object(bridge, "bridge_binary_candidates",
                                   return_value=["/fake/wb-tls-bridge"]), \
                    mock.patch.object(bridge, "_binary_exists", return_value=True), \
                    mock.patch.object(bridge, "_spawn_bridge", side_effect=fake_spawn):
                route = bridge.resolve_route("https", "www.workbuddy.ai")
                self.assertEqual(route["route"], "bridge")
                self.assertEqual(route["mode"], "auto")
                self.assertEqual(route["address"], ("127.0.0.1", 54321))
                self.assertEqual(calls, ["/fake/wb-tls-bridge"])
                self.assertEqual(bridge.status()["state"], "ready")

                proc.returncode = 1
                route2 = bridge.resolve_route("https", "www.workbuddy.ai")
                self.assertEqual(route2["route"], "python")
                self.assertEqual(route2["reason"], "runtime_exited")
                self.assertEqual(bridge.status()["state"], "disabled")


class TestBridgeFallback(unittest.TestCase):
    def tearDown(self):
        bridge.reset_for_tests()
        pool.close_all()

    def _run_with_fake_pool(self, exc, mode="auto"):
        calls = []
        original = pool._urlopen_pool

        def fake_pool(req, scheme, host, port, selector, proxy_info, proxy_raw,
                      ordered_headers, route, timeout):
            calls.append(route)
            if len(calls) == 1:
                raise exc
            return "fallback-ok"

        pool._urlopen_pool = fake_pool
        try:
            with EnvPatch(WB_TLS_FINGERPRINT=mode,
                          WB_TLS_BRIDGE="127.0.0.1:1",
                          WB_TLS_BRIDGE_SECRET="s" * 40):
                req = urllib.request.Request("https://www.workbuddy.ai/v1/test")
                try:
                    result = pool.urlopen(req, timeout=5)
                    error = None
                except Exception as exc2:
                    result, error = None, exc2
            return calls, result, error
        finally:
            pool._urlopen_pool = original

    def test_auto_falls_back_when_bridge_unavailable(self):
        calls, result, error = self._run_with_fake_pool(
            bridge.TlsBridgeConnectError("bridge_local_unavailable", True), "auto")
        self.assertIsNone(error)
        self.assertEqual(result, "fallback-ok")
        self.assertEqual([c["route"] for c in calls], ["bridge", "python"])
        self.assertIn(calls[1]["reason"], ("bridge_fallback", "external_unavailable"))
        self.assertEqual(bridge.status()["state"], "disabled")

    def test_auto_keeps_bridge_when_upstream_fails(self):
        calls, result, error = self._run_with_fake_pool(
            bridge.TlsBridgeConnectError("bridge_connect_502", False), "auto")
        self.assertIsNone(error)
        self.assertEqual(result, "fallback-ok")
        self.assertEqual([c["route"] for c in calls], ["bridge", "python"])
        self.assertEqual(calls[1]["reason"], "bridge_fallback")
        self.assertEqual(bridge.status()["state"], "external")

    def test_node_mode_does_not_fall_back(self):
        calls, result, error = self._run_with_fake_pool(
            bridge.TlsBridgeConnectError("bridge_local_unavailable", True), "node")
        self.assertIsNone(result)
        self.assertIsInstance(error, bridge.TlsBridgeConnectError)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["route"], "bridge")


if __name__ == "__main__":
    unittest.main(verbosity=2)
