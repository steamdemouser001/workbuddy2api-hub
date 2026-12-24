"""Tests for wb_socks5 (RFC 1928 / RFC 1929) and wb_accounts integration.

Every socket lives on 127.0.0.1 loopback. Domain destinations sent by the
client are resolved/answered by our fake SOCKS5 server itself so no external
DNS or internet request is ever made.

Run with: python tests/_test_socks5.py
"""

import ast
import json
import os
import socket
import struct
import sys
import threading
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts as A  # noqa: E402
import wb_socks5 as S  # noqa: E402


def _recv_exact(conn, n):
    out = bytearray()
    while len(out) < n:
        chunk = conn.recv(n - len(out))
        if not chunk:
            raise ConnectionError("peer closed")
        out.extend(chunk)
    return bytes(out)


def _pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_WR)
            except OSError:
                pass


class FakeSocks5Server(object):
    """Minimal threaded RFC1928/1929 CONNECT server bound to loopback."""

    def __init__(self, require_auth=False, user="u1", password="p1",
                 domain_map=None, force_reply_atyp=None):
        self.require_auth = require_auth
        self.user = user
        self.password = password
        self.domain_map = domain_map or {}
        self.force_reply_atyp = force_reply_atyp
        self.connects = []  # list of (atyp, host, port)
        self.auth_attempts = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self.port = self._srv.getsockname()[1]
        self._closed = threading.Event()
        self._threads = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _accept_loop(self):
        while not self._closed.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                break
            t = threading.Thread(target=self._serve_client, args=(conn,), daemon=True)
            t.start()
            self._threads.append(t)

    def _serve_client(self, conn):
        try:
            conn.settimeout(10)
            ver, nmethods = _recv_exact(conn, 2)
            if ver != 5:
                return
            methods = _recv_exact(conn, nmethods)
            if self.require_auth:
                if 0x02 not in methods:
                    conn.sendall(b"\x05\xff")
                    return
                conn.sendall(b"\x05\x02")
                aver, ulen = _recv_exact(conn, 2)
                user = _recv_exact(conn, ulen).decode("utf-8")
                plen = _recv_exact(conn, 1)[0]
                pwd = _recv_exact(conn, plen).decode("utf-8")
                self.auth_attempts.append((user, pwd))
                if aver != 1 or user != self.user or pwd != self.password:
                    conn.sendall(b"\x01\x01")
                    return
                conn.sendall(b"\x01\x00")
            else:
                if 0x00 not in methods:
                    conn.sendall(b"\x05\xff")
                    return
                conn.sendall(b"\x05\x00")

            ver, cmd, rsv, atyp = _recv_exact(conn, 4)
            if cmd != 1 or ver != 5:
                return
            if atyp == 0x01:
                dest_host = socket.inet_ntoa(_recv_exact(conn, 4))
            elif atyp == 0x04:
                dest_host = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
            elif atyp == 0x03:
                dlen = _recv_exact(conn, 1)[0]
                dest_host = _recv_exact(conn, dlen).decode("idna")
            else:
                return
            dest_port = struct.unpack("!H", _recv_exact(conn, 2))[0]
            self.connects.append((atyp, dest_host, dest_port))

            target_ip = self.domain_map.get(dest_host, dest_host)
            try:
                upstream = socket.create_connection((target_ip, dest_port), timeout=10)
            except OSError:
                conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                return

            if self.force_reply_atyp == "domain":
                name = b"socks-ok"
                reply = b"\x05\x00\x00\x03" + bytes((len(name),)) + name + b"\x00\x50"
            elif self.force_reply_atyp == "ipv6":
                reply = b"\x05\x00\x00\x04" + b"\x00" * 16 + b"\x00\x50"
            else:
                reply = b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"
            conn.sendall(reply)

            t1 = threading.Thread(target=_pipe, args=(conn, upstream), daemon=True)
            t1.start()
            _pipe(upstream, conn)
            try:
                upstream.close()
            except OSError:
                pass
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._closed.set()
        try:
            self._srv.close()
        except OSError:
            pass


class HttpBackend(object):
    def __init__(self, body=b'{"hello":"world"}'):
        self.body = body
        self.requests = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self.port = self._srv.getsockname()[1]
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._closed.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                break
            t = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            t.start()

    def _handle(self, conn):
        try:
            conn.settimeout(5)
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                raw += chunk
            first_line = raw.split(b"\r\n", 1)[0].decode("latin1", "replace")
            self.requests.append(first_line)
            body = self.body
            hdr = ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                   "Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)).encode("latin1")
            conn.sendall(hdr + body)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._closed.set()
        try:
            self._srv.close()
        except OSError:
            pass


class Socks5UrlTests(unittest.TestCase):
    def test_is_socks5_proxy(self):
        self.assertTrue(S.is_socks5_proxy("socks5://127.0.0.1:1080"))
        self.assertTrue(S.is_socks5_proxy("SOCKS5H://localhost:1080"))
        self.assertFalse(S.is_socks5_proxy("http://127.0.0.1:8080"))
        self.assertFalse(S.is_socks5_proxy("127.0.0.1:1080"))
        self.assertFalse(S.is_socks5_proxy(""))
        self.assertFalse(S.is_socks5_proxy(None))

    def test_parse_socks5_url(self):
        info = S.parse_socks5_url("socks5h://alice:s%40cr3t@127.0.0.1:1081/path")
        self.assertEqual(info["scheme"], "socks5h")
        self.assertEqual(info["user"], "alice")
        self.assertEqual(info["password"], "s@cr3t")
        self.assertEqual(info["host"], "127.0.0.1")
        self.assertEqual(info["port"], 1081)
        self.assertIsNone(S.parse_socks5_url("http://127.0.0.1:8080"))

    def test_parse_ipv6_and_default_port(self):
        info = S.parse_socks5_url("socks5://[::1]:9050")
        self.assertEqual(info["host"], "::1")
        self.assertEqual(info["port"], 9050)
        self.assertEqual(S.parse_socks5_url("socks5://127.0.0.1")["port"], 1080)

    def test_invalid_urls_raise_socks5_error(self):
        for bad in ("socks5://:1080", "socks5://127.0.0.1:0",
                    "socks5://127.0.0.1:99999", "socks5://127.0.0.1:abc"):
            with self.assertRaises(S.Socks5Error, msg=bad):
                S.parse_socks5_url(bad)
        # Error messages must never include credentials.
        try:
            S.parse_socks5_url("socks5://alice:secretpw@127.0.0.1:99999")
        except S.Socks5Error as exc:
            self.assertNotIn("secretpw", str(exc))


class Python39AstTests(unittest.TestCase):
    def test_socks5_module_parses_as_py39(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "wb_socks5.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src, feature_version=(3, 9))
        # No PEP 604 `X | Y` annotations and no `match` statements.
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp):
                self.assertNotIsInstance(node.op, ast.BitOr)
            self.assertNotIsInstance(node, getattr(ast, "Match", ()))


class Socks5IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = HttpBackend()

    @classmethod
    def tearDownClass(cls):
        cls.backend.close()

    def test_no_auth_ipv4_connect(self):
        srv = FakeSocks5Server()
        try:
            proxy = "socks5://127.0.0.1:%d" % srv.port
            req = urllib.request.Request("http://127.0.0.1:%d/hello" % self.backend.port)
            with S.build_opener(proxy).open(req, timeout=5) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"hello": "world"})
            self.assertEqual(len(srv.connects), 1)
            self.assertEqual(srv.connects[0][0], 0x01)  # ATYP IPv4
            self.assertEqual(srv.connects[0][2], self.backend.port)
        finally:
            srv.close()

    def test_user_password_auth_ok_and_wrong_password(self):
        srv = FakeSocks5Server(require_auth=True, user="alice", password="s3cr3t")
        try:
            proxy = "socks5://alice:s3cr3t@127.0.0.1:%d" % srv.port
            req = urllib.request.Request("http://127.0.0.1:%d/auth" % self.backend.port)
            with S.build_opener(proxy).open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
            self.assertEqual(srv.auth_attempts, [("alice", "s3cr3t")])

            bad_proxy = "socks5://alice:wrongpw@127.0.0.1:%d" % srv.port
            req2 = urllib.request.Request("http://127.0.0.1:%d/auth" % self.backend.port)
            with self.assertRaises(Exception) as ctx:
                S.build_opener(bad_proxy).open(req2, timeout=5)
            # urllib wraps OSError in URLError, or raises Socks5Error (an OSError).
            self.assertNotIn("wrongpw", str(ctx.exception))
            self.assertNotIn("s3cr3t", str(ctx.exception))
        finally:
            srv.close()

    def test_socks5h_domain_sent_to_proxy_as_atyp_domain(self):
        # Remote DNS: give the SOCKS5 server a domain map for a .invalid name
        # that the local OS cannot resolve. Success proves the domain string
        # reached the SOCKS5 server via ATYP=0x03.
        srv = FakeSocks5Server(domain_map={"wb-test.internal.invalid": "127.0.0.1"})
        try:
            proxy = "socks5h://127.0.0.1:%d" % srv.port
            req = urllib.request.Request(
                "http://wb-test.internal.invalid:%d/remote-dns" % self.backend.port)
            with S.build_opener(proxy).open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
            self.assertTrue(any(c[0] == 0x03 and c[1] == "wb-test.internal.invalid"
                                for c in srv.connects), srv.connects)
        finally:
            srv.close()

    def test_domain_also_sent_as_atyp_domain_for_socks5_scheme(self):
        srv = FakeSocks5Server(domain_map={"wb-test5.internal.invalid": "127.0.0.1"})
        try:
            proxy = "socks5://127.0.0.1:%d" % srv.port
            req = urllib.request.Request(
                "http://wb-test5.internal.invalid:%d/remote-dns5" % self.backend.port)
            with S.build_opener(proxy).open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
            self.assertTrue(any(c[0] == 0x03 and c[1] == "wb-test5.internal.invalid"
                                for c in srv.connects), srv.connects)
        finally:
            srv.close()

    def test_reply_atyp_domain_and_ipv6_parsed(self):
        for atyp in ("domain", "ipv6"):
            srv = FakeSocks5Server(force_reply_atyp=atyp)
            try:
                proxy = "socks5://127.0.0.1:%d" % srv.port
                req = urllib.request.Request("http://127.0.0.1:%d/atyp" % self.backend.port)
                with S.build_opener(proxy).open(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    resp.read()
            finally:
                srv.close()

    def test_wb_accounts_urlopen_socks5_end_to_end(self):
        srv = FakeSocks5Server()
        try:
            proxy = "socks5://127.0.0.1:%d" % srv.port
            req = urllib.request.Request("http://127.0.0.1:%d/via-accounts" % self.backend.port)
            with A.urlopen(req, timeout=5, proxy=proxy) as resp:
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"hello": "world"})
            self.assertEqual(len(srv.connects), 1, srv.connects)
            # opener_for_proxy caches per proxy URL
            self.assertIs(A.opener_for_proxy(proxy), A.opener_for_proxy(proxy))

            # http_json also routes through SOCKS5
            data = A.http_json("http://127.0.0.1:%d/json" % self.backend.port,
                               method="GET", retries=1, proxy=proxy)
            self.assertEqual(data, {"hello": "world"})
            self.assertGreaterEqual(len(srv.connects), 2)
        finally:
            srv.close()

    def test_wb_accounts_urlopen_socks5h_remote_dns(self):
        srv = FakeSocks5Server(domain_map={"wb-acc.internal.invalid": "127.0.0.1"})
        try:
            proxy = "socks5h://127.0.0.1:%d" % srv.port
            req = urllib.request.Request(
                "http://wb-acc.internal.invalid:%d/remote" % self.backend.port)
            with A.urlopen(req, timeout=5, proxy=proxy) as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
            self.assertTrue(any(c[0] == 0x03 and c[1] == "wb-acc.internal.invalid"
                                for c in srv.connects), srv.connects)
        finally:
            srv.close()

    def test_create_socks5_socket_ipv6_literal_encoding(self):
        # Encoding check without needing an IPv6 socket: ATYP=0x04 for ::1.
        addr = S._encode_dest_addr("::1", 8080)
        self.assertEqual(addr[0], 0x04)
        self.assertEqual(len(addr), 1 + 16 + 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
