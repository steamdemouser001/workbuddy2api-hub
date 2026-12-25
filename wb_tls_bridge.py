# -*- coding: utf-8 -*-
"""出站 TLS 指纹桥（Go/uTLS）的进程管理与路由选择。

背景：请求头与请求体再像官方客户端，TLS 握手在 HTTP 之前就完成了；Go/Python
默认 TLS 栈的 ClientHello 与官方 Node/OpenSSL 不同。这里启动一个只监听回环的
本地 HTTP CONNECT 桥（tools/wb-tls-bridge），由它用 uTLS 复刻官方 ClientHello，
Python 侧继续负责 HTTP 请求构造、连接池复用、请求头顺序与 SSE 读取。

环境变量：
  WB_TLS_FINGERPRINT=auto|node|python  默认 auto：桥可用则用，不可用回退 Python/OpenSSL；
                                       node：强制桥，桥不可用直接报错；
                                       python/off/false/no/native/stdlib：关闭桥。
  WB_TLS_BRIDGE=auto|off|host:port     默认 auto：自动查找内置二进制；host:port 使用
                                       外部已启动的桥（需 WB_TLS_BRIDGE_SECRET）；
                                       off/0/false/no/none 显式关闭。
  WB_TLS_BRIDGE_SECRET=<secret>        外部桥的认证 secret（至少 32 字符）。
  WB_TLS_BRIDGE_BIN=/path/to/bridge    显式指定内置桥二进制路径。

安全：桥只监听 127.0.0.1/::1，CONNECT 必须带 stdin 下发的随机 secret；secret
不写日志、不进池键明文（池键只放 sha256 前 16 位）。
"""
import atexit
import hashlib
import logging
import os
import platform
import queue
import secrets
import subprocess
import threading

_LOG = logging.getLogger("wb_tls_bridge")

_TLS_FINGERPRINT_MODES = ("auto", "node", "python")
_TLS_BRIDGE_OFF = ("0", "off", "false", "no", "none")
_TLS_PYTHON_OFF = ("python", "0", "off", "false", "no", "native", "stdlib")
_BRIDGE_START_TIMEOUT = 8.0
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class TlsBridgeUnavailable(RuntimeError):
    """桥不可用（二进制缺失、启动失败、运行中退出等）。"""

    def __init__(self, reason="unavailable", message=""):
        self.reason = str(reason or "unavailable")
        self.message = str(message or self.reason)
        RuntimeError.__init__(self, self.message)


class TlsBridgeConnectError(Exception):
    """本地桥的 CONNECT 在发出任何上游 HTTP 字节之前失败。"""

    def __init__(self, reason="bridge_connect_failed", bridge_unavailable=True):
        self.reason = str(reason or "bridge_connect_failed")
        # True: 本地桥不可达/退出/认证失败，auto 模式应停用桥并回退。
        # False: 桥本身健康，只是上游/代理握手失败，仅本次请求回退。
        self.bridge_unavailable = bool(bridge_unavailable)
        Exception.__init__(self, "TLS bridge connect failed: %s" % self.reason)


_LOCK = threading.Lock()
_START_EVENT = threading.Event()
_PROC = None
_ADDRESS = None
_SECRET = ""
_GENERATION = 0
_STATE = "off"              # off | starting | ready | external | disabled
_DISABLED_REASON = ""
_AUTO_ATTEMPTED = False


def _stop_process(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass
    except Exception:
        pass
    for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None),
                   getattr(proc, "stderr", None)):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def _shutdown():
    global _PROC, _ADDRESS, _SECRET, _STATE
    with _LOCK:
        proc = _PROC
        _PROC = None
        _ADDRESS = None
        _SECRET = ""
        if _STATE in ("ready", "external"):
            _STATE = "off"
    _stop_process(proc)


atexit.register(_shutdown)


def tls_fingerprint_mode():
    """返回 auto / node / python；非法值抛 ValueError。"""
    raw = os.environ.get("WB_TLS_FINGERPRINT", "auto")
    value = str(raw or "").strip().lower()
    if not value:
        return "auto"
    if value in _TLS_PYTHON_OFF:
        return "python"
    if value in ("auto", "node"):
        return value
    raise ValueError(
        "WB_TLS_FINGERPRINT must be auto, node or python (got %r)" % raw)


def bridge_setting():
    return str(os.environ.get("WB_TLS_BRIDGE", "") or "").strip()


def bridge_explicitly_off():
    return bridge_setting().lower() in _TLS_BRIDGE_OFF


def bridge_secret_setting():
    return str(os.environ.get("WB_TLS_BRIDGE_SECRET", "") or "")


def parse_bridge_address(raw):
    """解析 host:port / [::1]:port，只接受回环地址；非法返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("["):
        host, sep, rest = text[1:].partition("]")
        if not sep or not rest.startswith(":"):
            return None
        port_text = rest[1:]
    elif ":" in text:
        host, _, port_text = text.rpartition(":")
    else:
        return None
    host = host.strip().lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    if not port_text.isdigit():
        return None
    port = int(port_text)
    if not (1 <= port <= 65535):
        return None
    return host, port


def _bridge_arch():
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("aarch64", "arm64"):
        return "arm64"
    if machine in ("i386", "i686", "x86"):
        return "386"
    return machine or "amd64"


def _bridge_suffix():
    return ".exe" if os.name == "nt" else ""


def bridge_binary_candidates():
    """按优先级返回内置桥二进制的候选路径。"""
    explicit = str(os.environ.get("WB_TLS_BRIDGE_BIN", "") or "").strip()
    if explicit:
        return [os.path.abspath(os.path.expanduser(explicit))]
    root = os.path.dirname(os.path.abspath(__file__))
    system = platform.system().lower()
    arch = _bridge_arch()
    suffix = _bridge_suffix()
    names = (
        "wb-tls-bridge-%s-%s%s" % (system, arch, suffix),
        "wb-tls-bridge%s" % suffix,
    )
    candidates = []
    for name in names:
        candidates.append(os.path.join(root, "bin", name))
    for name in names:
        candidates.append(os.path.join(root, "tools", "wb-tls-bridge", name))
    return candidates


def _drain_stream(stream, log_prefix=None):
    try:
        for line in iter(stream.readline, ""):
            if log_prefix:
                _LOG.debug("%s %s", log_prefix, line.rstrip())
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _read_first_line(proc, timeout):
    """在超时内读子进程 stdout 第一行（兼容 Windows 管道不能 select 的限制）。"""
    result = queue.Queue()

    def reader():
        try:
            result.put(proc.stdout.readline())
        except Exception:
            result.put("")

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        line = result.get(timeout=timeout)
    except queue.Empty:
        raise TlsBridgeUnavailable("start_timeout")
    if not line:
        raise TlsBridgeUnavailable("start_exited")
    # 第一行之后 stdout 不再有协议数据，后台排空避免管道写满。
    threading.Thread(target=_drain_stream, args=(proc.stdout,), daemon=True).start()
    return line.strip()


def _spawn_bridge(binary):
    """启动一个桥子进程，返回 (proc, secret, (host, port))。"""
    secret = secrets.token_urlsafe(32)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            [binary, "--parent-watch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise TlsBridgeUnavailable("start_failed", "cannot start %s: %s" % (binary, exc))
    try:
        if proc.stdin is None:
            raise TlsBridgeUnavailable("start_failed", "bridge stdin unavailable")
        proc.stdin.write(secret + "\n")
        proc.stdin.flush()
        line = _read_first_line(proc, _BRIDGE_START_TIMEOUT)
        if not line.startswith("LISTEN "):
            raise TlsBridgeUnavailable("start_failed", "unexpected bridge output: %r" % line)
        address = parse_bridge_address(line[len("LISTEN "):])
        if address is None:
            raise TlsBridgeUnavailable("start_failed", "bridge did not bind loopback: %r" % line)
        threading.Thread(target=_drain_stream, args=(proc.stderr, "bridge stderr:"),
                         daemon=True).start()
        return proc, secret, address
    except Exception:
        _stop_process(proc)
        raise


def _binary_exists(path):
    if not os.path.isfile(path):
        return False
    if os.name != "nt" and not os.access(path, os.X_OK):
        return False
    return True


def _start_bundled_bridge(mode):
    """启动（或复用）内置桥；失败时抛 TlsBridgeUnavailable。"""
    global _PROC, _ADDRESS, _SECRET, _GENERATION, _STATE
    global _DISABLED_REASON, _AUTO_ATTEMPTED

    while True:
        with _LOCK:
            if _PROC is not None and _PROC.poll() is None and _ADDRESS is not None:
                return _ADDRESS, _SECRET, _GENERATION
            if _STATE == "starting":
                event = _START_EVENT
                state = None
            else:
                event = None
                state = _STATE
                if _STATE == "disabled":
                    raise TlsBridgeUnavailable(_DISABLED_REASON or "unavailable")
                _STATE = "starting"
                _START_EVENT.clear()
                _AUTO_ATTEMPTED = True
                break
        # 另一个线程正在启动：等它完成，再重新检查。
        if event is not None:
            if not event.wait(_BRIDGE_START_TIMEOUT + 1.0):
                raise TlsBridgeUnavailable("start_in_progress")
            continue
        if state == "disabled":
            raise TlsBridgeUnavailable(_DISABLED_REASON or "unavailable")

    proc = None
    try:
        candidates = [p for p in bridge_binary_candidates() if _binary_exists(p)]
        if not candidates:
            raise TlsBridgeUnavailable("binary_missing",
                                       "no wb-tls-bridge binary found")
        last = None
        for path in candidates:
            try:
                proc, secret, address = _spawn_bridge(path)
                break
            except TlsBridgeUnavailable as exc:
                last = exc
        if proc is None:
            raise last or TlsBridgeUnavailable("start_failed")
        with _LOCK:
            _PROC = proc
            _ADDRESS = address
            _SECRET = secret
            _GENERATION += 1
            _STATE = "ready"
            _DISABLED_REASON = ""
        _LOG.info("TLS bridge ready on %s:%d (generation %d)", address[0], address[1],
                  _GENERATION)
        return address, secret, _GENERATION
    except Exception as exc:
        if isinstance(exc, TlsBridgeUnavailable):
            reason = exc.reason
        else:
            reason = "start_failed"
        with _LOCK:
            _PROC = None
            _ADDRESS = None
            _SECRET = ""
            _STATE = "disabled"
            _DISABLED_REASON = reason
        if mode == "node":
            _LOG.warning("TLS bridge unavailable (%s); WB_TLS_FINGERPRINT=node "
                         "requires the bridge", reason)
        else:
            _LOG.warning("TLS bridge unavailable (%s); falling back to Python/OpenSSL",
                         reason)
        raise exc if isinstance(exc, TlsBridgeUnavailable) else TlsBridgeUnavailable(reason)
    finally:
        _START_EVENT.set()


def _external_bridge():
    raw = bridge_setting()
    if not raw or raw.lower() == "auto" or raw.lower() in _TLS_BRIDGE_OFF:
        return None
    address = parse_bridge_address(raw)
    if address is None:
        raise ValueError("WB_TLS_BRIDGE must be auto, off or a loopback host:port")
    secret = bridge_secret_setting()
    if len(secret) < 32:
        raise ValueError("WB_TLS_BRIDGE_SECRET must be at least 32 characters for an external bridge")
    return address, secret


def _python_route(mode, reason):
    return {
        "route": "python",
        "reason": reason,
        "mode": mode,
        "address": None,
        "secret": "",
        "generation": _GENERATION,
        "transport_key": ("python", mode),
    }


def _bridge_route(mode, address, secret, generation, external=False):
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]
    return {
        "route": "bridge",
        "reason": "external" if external else "ready",
        "mode": mode,
        "address": address,
        "secret": secret,
        "generation": generation,
        "transport_key": ("bridge", generation, address, digest),
    }


def resolve_route(scheme, host, proxy_info=None):
    """为一条新出站连接选择 bridge 或 python 路由。

    只在连接池新建连接时调用；已有连接复用不重新决策。返回值中的
    transport_key 会进入池键，桥重启后旧连接不会与新连接混用。
    """
    global _PROC, _ADDRESS, _SECRET, _STATE, _GENERATION
    global _AUTO_ATTEMPTED, _DISABLED_REASON

    try:
        mode = tls_fingerprint_mode()
    except ValueError:
        if str(os.environ.get("WB_TLS_FINGERPRINT", "") or "").strip().lower() in (
                "auto", ""):
            return _python_route("auto", "invalid_mode")
        raise

    if mode == "python":
        return _python_route(mode, "explicit_python")
    if bridge_explicitly_off():
        # 文档约定：显式关闭桥时，即使 WB_TLS_FINGERPRINT=node 也回退 Python。
        return _python_route(mode, "explicit_bridge_off")
    if str(scheme or "").lower() != "https":
        return _python_route(mode, "non_https")
    target_host = str(host or "").strip().lower()
    if target_host in _LOOPBACK_HOSTS:
        return _python_route(mode, "loopback_target")

    try:
        external = _external_bridge()
    except ValueError as exc:
        if mode == "auto":
            _LOG.warning("TLS bridge external config invalid: %s", exc)
            return _python_route(mode, "external_invalid")
        raise

    if external is not None:
        address, secret = external
        with _LOCK:
            if _STATE == "disabled":
                if mode == "auto":
                    return _python_route(mode, _DISABLED_REASON or "unavailable")
                raise TlsBridgeUnavailable(_DISABLED_REASON or "unavailable")
            _STATE = "external"
        return _bridge_route(mode, address, secret, _GENERATION, external=True)

    if mode == "node":
        try:
            address, secret, generation = _start_bundled_bridge(mode)
        except TlsBridgeUnavailable:
            raise
        return _bridge_route(mode, address, secret, generation)

    # auto：先看现有子进程是否还活着；死了就停用并回退。
    with _LOCK:
        if _STATE == "disabled":
            return _python_route(mode, _DISABLED_REASON or "unavailable")
        if _PROC is not None and _ADDRESS is not None:
            if _PROC.poll() is None:
                return _bridge_route(mode, _ADDRESS, _SECRET, _GENERATION)
            proc = _PROC
            _PROC = None
            _ADDRESS = None
            _SECRET = ""
            _STATE = "disabled"
            _DISABLED_REASON = "runtime_exited"
        else:
            proc = None
        if _AUTO_ATTEMPTED and _STATE != "ready":
            return _python_route(mode, _DISABLED_REASON or "unavailable")
    if proc is not None:
        _stop_process(proc)
        _LOG.warning("TLS bridge exited; falling back to Python/OpenSSL")
        return _python_route(mode, "runtime_exited")

    try:
        address, secret, generation = _start_bundled_bridge(mode)
    except TlsBridgeUnavailable as exc:
        return _python_route(mode, exc.reason)
    return _bridge_route(mode, address, secret, generation)


def report_bridge_failure(route, exc):
    """记录一次桥 CONNECT 失败；auto 且桥不可用时停用桥，后续请求回退。"""
    global _PROC, _ADDRESS, _SECRET, _STATE, _DISABLED_REASON, _GENERATION
    if not isinstance(route, dict) or route.get("route") != "bridge":
        return
    reason = getattr(exc, "reason", "connect_failed")
    unavailable = bool(getattr(exc, "bridge_unavailable", True))
    if not unavailable:
        # 桥本身健康，只是上游/代理握手失败：只回退本次请求。
        return
    if route.get("mode") != "auto":
        return
    proc = None
    with _LOCK:
        if _STATE == "ready":
            proc = _PROC
            _PROC = None
            _ADDRESS = None
            _SECRET = ""
            _STATE = "disabled"
            _DISABLED_REASON = reason
            _GENERATION += 1
        elif _STATE == "external":
            _STATE = "disabled"
            _DISABLED_REASON = "external_unavailable"
    if proc is not None:
        _stop_process(proc)


def status():
    """诊断快照（不含 secret）。"""
    with _LOCK:
        return {
            "mode": tls_fingerprint_mode() if _safe_mode() else "invalid",
            "state": _STATE,
            "reason": _DISABLED_REASON,
            "address": _ADDRESS,
            "generation": _GENERATION,
        }


def _safe_mode():
    try:
        tls_fingerprint_mode()
        return True
    except ValueError:
        return False


def reset_for_tests():
    """测试清理：停掉桥并清空状态。"""
    global _PROC, _ADDRESS, _SECRET, _STATE, _DISABLED_REASON
    global _AUTO_ATTEMPTED, _GENERATION
    with _LOCK:
        proc = _PROC
        _PROC = None
        _ADDRESS = None
        _SECRET = ""
        _STATE = "off"
        _DISABLED_REASON = ""
        _AUTO_ATTEMPTED = False
        _GENERATION = 0
    _stop_process(proc)
