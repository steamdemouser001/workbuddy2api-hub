"""内置 mihomo 代理：订阅、节点、账号分配、配置生成与进程托管。

账号不再绑定「代理槽」，而是直接分配到订阅里的任意节点。网关把选中的
节点各映射到一个本地 HTTP 监听端口（默认 127.0.0.1:17901 起），账号的
运行期出口（Account.proxy）由这里解析出来；mihomo 作为网关的子进程运行，
配置文件、订阅缓存与状态都落在 `accounts/mihomo/` 下，随 accounts 卷持久化。

订阅格式支持：
  * Clash YAML（交给 mihomo 的 proxy-providers 解析，网关负责拉取与写入）；
  * V2Ray base64 / 明文 URI 列表（网关解析成内联 proxies）。

只使用 Python 标准库，兼容 Python 3.9。
"""

import base64
import binascii
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import wb_ipintel

# 内置 mihomo 的本地监听端口池：每个被账号使用的节点占一个端口。
PORT_BASE_DEFAULT = 17901
PORT_COUNT_DEFAULT = 60
API_PORT_DEFAULT = 19091
# 判活 / 测速用的目标：与真实用途一致（HTTPS 到上游）。
TEST_URL = "https://www.workbuddy.ai/"
TEST_TIMEOUT_MS = 5000
# 订阅刷新间隔（分钟）。
DEFAULT_INTERVAL_MIN = 60
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 7 * 24 * 60
MAX_SUBSCRIPTIONS = 20
# provider 自己不再定时拉取（网关负责拉取后写入 provider 文件并重载），
# 这个值只用于满足 mihomo 的配置要求。
PROVIDER_INTERVAL_SEC = 864000
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_SUBSCRIPTION_BYTES = 8 * 1024 * 1024

_LOCK = threading.RLock()

_CLASH_KEY_RE = re.compile(
    r"(?m)^\s*(proxies|proxy-providers|proxy-groups|mixed-port|port|"
    r"socks-port|redir-port|tproxy-port|allow-lan)\s*:")
_SUB_ID_RE = re.compile(r"^sub-(\d+)$")

# 这些类型是 mihomo 的控制项，不是真实节点。
_CONTROL_TYPES = {
    "direct", "reject", "rejectdrop", "compatible", "pass",
    "selector", "urltest", "fallback", "loadbalance", "relay",
}

SUPPORTED_TYPES = {"ss", "vmess", "vless", "trojan", "hysteria", "hysteria2", "tuic"}
SKIP_URI_TYPES = {"ssr", "snell", "wireguard", "http", "socks", "vmess-aead"}

_TYPE_NAMES = {
    "shadowsocks": "SS", "ss": "SS", "vmess": "VMess", "vless": "VLESS",
    "trojan": "Trojan", "hysteria": "Hysteria", "hysteria2": "Hysteria2",
    "tuic": "TUIC", "wireguard": "WireGuard", "socks5": "SOCKS5",
    "http": "HTTP", "anytls": "AnyTLS", "snell": "Snell", "ssh": "SSH",
    "mieru": "Mieru", "juicity": "Juicity",
}

_NODE_INFO_FIELDS = ("delay_ms", "exit_ip", "country", "country_code",
                     "ip_type", "isp", "asn", "probed_at")


# ---------------------------------------------------------------------------
# 路径与端口
# ---------------------------------------------------------------------------
def data_dir(accounts_dir):
    return os.path.join(accounts_dir, "mihomo")


def state_path(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "state.json")


def config_path(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "config.yaml")


def provider_dir(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "providers")


def sub_dir(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "subs")


def log_path(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "mihomo.log")


def secret_path(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "secret")


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


def api_port():
    return _env_int("WB_MIHOMO_API_PORT", API_PORT_DEFAULT)


def port_base():
    return _env_int("WB_MIHOMO_PORT_BASE", PORT_BASE_DEFAULT)


def port_count():
    n = _env_int("WB_MIHOMO_PORT_COUNT", PORT_COUNT_DEFAULT)
    return n if n > 0 else PORT_COUNT_DEFAULT


def find_binary():
    """Locate the mihomo executable: env override, beside the app, PATH, /usr/local/bin."""
    env = os.environ.get("WB_MIHOMO_BIN") or ""
    if env:
        return env if os.path.isfile(env) else ""
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("mihomo.exe", "mihomo"):
        candidate = os.path.join(here, name)
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("mihomo")
    if found:
        return found
    if os.name != "nt" and os.path.isfile("/usr/local/bin/mihomo"):
        return "/usr/local/bin/mihomo"
    return ""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _short_error(exc, limit=200):
    text = str(exc or "").strip()
    return text[:limit]


def _write_bytes_atomic(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp-%d-%d" % (os.getpid(), threading.get_ident())
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _write_text_atomic(path, text):
    _write_bytes_atomic(path, text.encode("utf-8"))


def load_secret(accounts_dir):
    path = secret_path(accounts_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            return value
    except OSError:
        pass
    value = os.urandom(16).hex()
    _write_text_atomic(path, value + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


def append_log(accounts_dir, message):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    path = log_path(accounts_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.getsize(path) > MAX_LOG_BYTES:
                with open(path, "rb") as fh:
                    fh.seek(-MAX_LOG_BYTES // 2, os.SEEK_END)
                    tail = fh.read()
                _write_bytes_atomic(path, tail)
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def log_tail(accounts_dir, limit=200, max_bytes=65536):
    path = log_path(accounts_dir)
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
        lines = data.decode("utf-8", "replace").splitlines()
        return "\n".join(lines[-limit:])
    except OSError:
        return ""


def normalize_type(value):
    raw = str(value or "").strip()
    return _TYPE_NAMES.get(raw.lower(), raw)


_REGEX_META = set(".^$*+?()[]{}|\\")


def _regex_escape(text):
    """Escape a node name for mihomo's regexp2 filter (space stays literal)."""
    return "".join(("\\" + ch) if ch in _REGEX_META else ch for ch in str(text or ""))


def node_key(sub_id, name):
    return "%s::%s" % (sub_id, name)


def node_group_name(key):
    """Stable proxy-group name for one node.

    mihomo's REST API only exposes config-level proxies/groups under
    /proxies/{name}; provider nodes are not addressable there, so every node
    gets a one-node selector group whose name the delay test and the listener
    can both use.
    """
    digest = hashlib.sha1(str(key or "").encode("utf-8")).hexdigest()[:10]
    return "wb-n-" + digest


def split_node_key(key):
    sid, _, name = str(key or "").partition("::")
    return sid, name


# ---------------------------------------------------------------------------
# 订阅解析（V2Ray base64 URI 列表）
# ---------------------------------------------------------------------------
def _b64(data):
    data = data.strip().replace("-", "+").replace("_", "/")
    data += "=" * (-len(data) % 4)
    return base64.b64decode(data)


def _qs(url):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return {k: v[0] for k, v in q.items() if v}


def _clean_proxy(item):
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    server = str(item.get("server") or "").strip()
    ntype = str(item.get("type") or "").strip().lower()
    if not name or not server or not ntype:
        return None
    if ntype in SKIP_URI_TYPES or ntype not in SUPPORTED_TYPES:
        return None
    for field in ("username", "password"):
        if str(item.get(field) or "").strip().lower() in ("null", "none", ""):
            item.pop(field, None)
    for key in list(item.keys()):
        if str(item[key]).strip().lower() in ("null", "none"):
            item.pop(key, None)
    return item


def _net_opts(params):
    out = {}
    net = (params.get("type") or params.get("network") or "tcp").lower()
    path = params.get("path") or "/"
    host = params.get("host") or params.get("sni") or params.get("peer") or ""
    if net in ("ws", "httpupgrade"):
        out["network"] = "ws"
        opts = {"path": urllib.parse.unquote(path)}
        if host:
            opts["headers"] = {"Host": host}
        out["ws-opts"] = opts
    elif net == "grpc":
        out["network"] = "grpc"
        svc = params.get("serviceName") or params.get("servicename") or ""
        if svc:
            out["grpc-opts"] = {"grpc-service-name": svc}
    elif net in ("h2", "http"):
        out["network"] = "h2"
        h2 = {"path": urllib.parse.unquote(path)}
        if host:
            h2["host"] = [host]
        out["h2-opts"] = h2
    sec = (params.get("security") or "").lower()
    if sec in ("tls", "reality") or sec == "xtls":
        out["tls"] = True
        sni = params.get("sni") or params.get("peer") or ""
        if sni:
            out["servername"] = sni
        if params.get("fp"):
            out["client-fingerprint"] = params["fp"]
        if sec == "reality":
            ro = {}
            if params.get("pbk"):
                ro["public-key"] = params["pbk"]
            if params.get("sid"):
                ro["short-id"] = params["sid"]
            if ro:
                out["reality-opts"] = ro
        if str(params.get("allowInsecure") or params.get("insecure") or "") in ("1", "true"):
            out["skip-cert-verify"] = True
    elif str(params.get("allowInsecure") or params.get("insecure") or "") in ("1", "true"):
        out["skip-cert-verify"] = True
    if net == "tcp" and params.get("headerType") == "http":
        out["network"] = "http"
    return out


def convert_uri(uri):
    """Convert one vmess:// / vless:// / trojan:// / ss:// / hysteria2:// / tuic:// URI."""
    uri = (uri or "").strip()
    if not uri or "://" not in uri:
        return None
    scheme, rest = uri.split("://", 1)
    scheme = scheme.lower()

    if scheme == "vmess":
        try:
            doc = json.loads(_b64(rest).decode("utf-8", "replace"))
        except Exception:
            return None
        if not doc.get("add") or not doc.get("port"):
            return None
        net = str(doc.get("net") or "tcp").lower()
        item = {
            "name": str(doc.get("ps") or ("VMESS-" + str(doc.get("add")))).strip(),
            "type": "vmess",
            "server": str(doc["add"]).strip(),
            "port": int(doc["port"]),
            "uuid": str(doc.get("id") or "").strip(),
            "alterId": int(doc.get("aid") or 0),
            "cipher": str(doc.get("scy") or "auto"),
            "udp": True,
        }
        if not item["uuid"]:
            return None
        if str(doc.get("tls") or "").lower() in ("tls", "true", "1"):
            item["tls"] = True
            if doc.get("sni"):
                item["servername"] = str(doc["sni"])
            if doc.get("host"):
                item.setdefault("servername", str(doc["host"]))
        host = str(doc.get("host") or "")
        path = str(doc.get("path") or "/")
        if net == "ws":
            item["network"] = "ws"
            opts = {"path": path}
            if host:
                opts["headers"] = {"Host": host}
            item["ws-opts"] = opts
        elif net == "grpc":
            item["network"] = "grpc"
            if path:
                item["grpc-opts"] = {"grpc-service-name": path}
        elif net == "h2":
            item["network"] = "h2"
            item["h2-opts"] = {"path": path, "host": [host] if host else []}
        elif net == "tcp" and str(doc.get("type") or "") == "http":
            item["network"] = "http"
        return _clean_proxy(item)

    if scheme in ("vless", "trojan"):
        try:
            split = urllib.parse.urlsplit(uri)
        except Exception:
            return None
        if not split.hostname or not split.port:
            return None
        params = _qs(uri)
        name = urllib.parse.unquote(split.fragment) or scheme.upper()
        item = {
            "name": name.strip(),
            "type": scheme,
            "server": split.hostname,
            "port": int(split.port),
            "udp": True,
        }
        ident = urllib.parse.unquote(split.username or "")
        if scheme == "vless":
            item["uuid"] = ident
            if params.get("flow"):
                item["flow"] = params["flow"]
        else:
            item["password"] = ident or urllib.parse.unquote(split.password or "")
        item.update(_net_opts(params))
        return _clean_proxy(item)

    if scheme == "ss":
        try:
            split = urllib.parse.urlsplit(uri)
        except Exception:
            return None
        name = urllib.parse.unquote(split.fragment) or "SS"
        if split.hostname and split.port:
            userinfo = split.username or ""
            if ":" not in userinfo:
                try:
                    userinfo = _b64(userinfo).decode("utf-8", "replace")
                except Exception:
                    return None
            if ":" not in userinfo:
                return None
            method, _, password = userinfo.partition(":")
            item = {
                "name": name.strip(), "type": "ss", "server": split.hostname,
                "port": int(split.port), "cipher": method, "password": password,
                "udp": True,
            }
            params = _qs(uri)
            if params.get("plugin"):
                item["plugin"] = params["plugin"]
                if params.get("plugin-opts"):
                    item["plugin-opts"] = params["plugin-opts"]
            return _clean_proxy(item)
        try:
            body = _b64(split.netloc or "").decode("utf-8", "replace")
        except Exception:
            return None
        body = body.split("#", 1)[0]
        if "@" not in body:
            return None
        cred, _, hostport = body.rpartition("@")
        method, _, password = cred.partition(":")
        host, _, port = hostport.rpartition(":")
        if not host or not port.isdigit():
            return None
        return _clean_proxy({
            "name": name.strip(), "type": "ss", "server": host, "port": int(port),
            "cipher": method, "password": password, "udp": True,
        })

    if scheme in ("hysteria2", "hy2"):
        try:
            split = urllib.parse.urlsplit(uri)
        except Exception:
            return None
        if not split.hostname or not split.port:
            return None
        params = _qs(uri)
        item = {
            "name": (urllib.parse.unquote(split.fragment) or "HY2").strip(),
            "type": "hysteria2",
            "server": split.hostname,
            "port": int(split.port),
            "password": urllib.parse.unquote(split.username or "") or urllib.parse.unquote(split.password or ""),
        }
        if params.get("sni"):
            item["sni"] = params["sni"]
        if str(params.get("insecure") or "") in ("1", "true"):
            item["skip-cert-verify"] = True
        if params.get("obfs"):
            item["obfs"] = params["obfs"]
            if params.get("obfs-password"):
                item["obfs-password"] = params["obfs-password"]
        return _clean_proxy(item)

    if scheme == "tuic":
        try:
            split = urllib.parse.urlsplit(uri)
        except Exception:
            return None
        if not split.hostname or not split.port:
            return None
        params = _qs(uri)
        item = {
            "name": (urllib.parse.unquote(split.fragment) or "TUIC").strip(),
            "type": "tuic",
            "server": split.hostname,
            "port": int(split.port),
            "uuid": urllib.parse.unquote(split.username or ""),
            "password": urllib.parse.unquote(split.password or ""),
        }
        if params.get("sni"):
            item["sni"] = params["sni"]
        if str(params.get("allow_insecure") or params.get("insecure") or "") in ("1", "true"):
            item["skip-cert-verify"] = True
        return _clean_proxy(item)

    return None


def parse_uris(text):
    blob = (text or "").strip()
    if not blob:
        return []
    body = blob
    if "://" not in blob[:2000]:
        try:
            body = _b64(blob).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            return []
    out, seen, names = [], set(), {}
    for line in body.splitlines():
        line = line.strip()
        if "://" not in line:
            continue
        try:
            item = convert_uri(line)
        except Exception:
            item = None
        if not item:
            continue
        key = (item.get("server"), item.get("port"), item.get("type"))
        if key in seen:
            continue
        seen.add(key)
        base = str(item.get("name") or "").strip() or "node"
        count = names.get(base, 0) + 1
        names[base] = count
        if count > 1:
            item["name"] = "%s (%d)" % (base, count)
        out.append(item)
    return out


def _looks_like_clash(text):
    return bool(_CLASH_KEY_RE.search(text or ""))


def parse_subscription(text):
    """Detect the subscription format and parse it.

    Returns (format, nodes, error): format is "clash" (nodes is empty; mihomo
    parses the provider file itself) or "v2ray" (nodes are parsed proxy dicts).
    """
    raw = str(text or "").strip()
    if raw.startswith("\ufeff"):
        raw = raw[1:].strip()
    if not raw:
        return "", [], "订阅内容为空"
    head = raw[:1024].lower()
    if "<html" in head or "<!doctype" in head:
        return "", [], "订阅返回了 HTML 页面（可能被拦截、需要鉴权或链接已失效）"
    if _looks_like_clash(raw):
        if not re.search(r"(?m)^\s*proxies\s*:", raw):
            return "", [], "Clash 订阅缺少 proxies 段"
        return "clash", [], ""
    nodes = parse_uris(raw)
    if nodes:
        return "v2ray", nodes, ""
    return "", [], "无法识别的订阅格式（支持 Clash YAML 与 V2Ray base64 链接）"


def fetch_url(url, timeout=20):
    """Download a subscription body. Never log the URL: it usually carries a token."""
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("订阅地址必须是 http(s) 链接")
    req = urllib.request.Request(url, headers={
        "User-Agent": "clash.meta",
        "Accept": "*/*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(MAX_SUBSCRIPTION_BYTES + 1)
    if len(body) > MAX_SUBSCRIPTION_BYTES:
        raise ValueError("订阅内容超过 %d MB 上限" % (MAX_SUBSCRIPTION_BYTES // (1024 * 1024)))
    return body.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 状态存取
# ---------------------------------------------------------------------------
def _clean_node_entry(raw):
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    return {
        "key": str(raw.get("key") or "").strip(),
        "name": name,
        "type": normalize_type(raw.get("type")),
    }


def _clean_sub_entry(raw):
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or "").strip()
    if not url:
        return None
    sid = str(raw.get("id") or "").strip()
    try:
        interval = int(raw.get("interval_min") or DEFAULT_INTERVAL_MIN)
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL_MIN
    interval = max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, interval))
    fmt = str(raw.get("format") or "").strip().lower()
    if fmt not in ("clash", "v2ray"):
        fmt = ""
    nodes = []
    for item in raw.get("nodes") or []:
        entry = _clean_node_entry(item)
        if entry:
            if not entry["key"]:
                entry["key"] = node_key(sid, entry["name"])
            nodes.append(entry)
    try:
        updated_at = int(raw.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated_at = 0
    return {
        "id": sid,
        "name": str(raw.get("name") or "").strip(),
        "url": url,
        "enabled": raw.get("enabled", True) is not False,
        "interval_min": interval,
        "format": fmt,
        "updated_at": updated_at,
        "node_count": len(nodes),
        "error": str(raw.get("error") or "").strip()[:240],
        "nodes": nodes,
    }


def _clean_node_info(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    try:
        out["delay_ms"] = max(0, int(raw.get("delay_ms") or 0))
    except (TypeError, ValueError):
        out["delay_ms"] = 0
    for field in ("exit_ip", "country", "country_code", "ip_type", "isp", "asn"):
        out[field] = str(raw.get(field) or "").strip()
    if out["country_code"]:
        out["country_code"] = out["country_code"].upper()
    if out["ip_type"]:
        out["ip_type"] = out["ip_type"].lower()
    try:
        out["probed_at"] = int(raw.get("probed_at") or 0)
    except (TypeError, ValueError):
        out["probed_at"] = 0
    return out


def _clean_state(raw):
    raw = raw if isinstance(raw, dict) else {}
    seq = 0
    try:
        seq = max(0, int(raw.get("seq") or 0))
    except (TypeError, ValueError):
        seq = 0
    subs = []
    seen_ids = set()
    for item in raw.get("subscriptions") or []:
        entry = _clean_sub_entry(item)
        if not entry or entry["id"] in seen_ids:
            continue
        seen_ids.add(entry["id"])
        match = _SUB_ID_RE.match(entry["id"])
        if match:
            seq = max(seq, int(match.group(1)))
        subs.append(entry)
    assignments = {}
    raw_assign = raw.get("assignments")
    if isinstance(raw_assign, dict):
        for uid, key in raw_assign.items():
            uid = str(uid or "").strip()
            key = str(key or "").strip()
            if uid and key:
                assignments[uid] = key
    base, count = port_base(), port_count()
    ports = set(range(base, base + count))
    port_map = {}
    raw_ports = raw.get("port_map")
    if isinstance(raw_ports, dict):
        for key, port in raw_ports.items():
            key = str(key or "").strip()
            try:
                port = int(port)
            except (TypeError, ValueError):
                continue
            if key and port in ports:
                port_map[key] = port
    node_info = {}
    raw_info = raw.get("node_info")
    if isinstance(raw_info, dict):
        for key, info in raw_info.items():
            key = str(key or "").strip()
            cleaned = _clean_node_info(info)
            if key and cleaned:
                node_info[key] = cleaned
    return {
        "enabled": raw.get("enabled") is True,
        "seq": seq,
        "subscriptions": subs,
        "assignments": assignments,
        "port_map": port_map,
        "node_info": node_info,
    }


def load_state(accounts_dir):
    try:
        with open(state_path(accounts_dir), encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        raw = {}
    return _clean_state(raw)


def save_state(accounts_dir, state):
    with _LOCK:
        path = state_path(accounts_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write_text_atomic(path, json.dumps(state, ensure_ascii=False, indent=2))


def runtime_proxy_map(accounts_dir):
    """Resolve (assignments, port_map, labels) for the account pool.

    Empty when the built-in mihomo is off or its binary is missing: accounts
    then fall back to their legacy proxy (or direct).
    """
    state = load_state(accounts_dir)
    if not state.get("enabled") or not find_binary():
        return {}, {}, {}
    labels = {}
    for sub in state.get("subscriptions") or []:
        if not sub.get("enabled"):
            continue
        for node in sub.get("nodes") or []:
            key = node.get("key") or node_key(sub["id"], node.get("name") or "")
            labels[key] = node.get("name") or ""
    return dict(state.get("assignments") or {}), dict(state.get("port_map") or {}), labels


def _replace_subscriptions(state, raw):
    existing = {s["id"]: s for s in state.get("subscriptions") or []}
    seq = int(state.get("seq") or 0)
    for sid in existing:
        match = _SUB_ID_RE.match(sid)
        if match:
            seq = max(seq, int(match.group(1)))
    out, seen_urls, seen_ids = [], set(), set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        if not re.match(r"^https?://", url, re.I):
            raise ValueError("订阅地址必须是 http(s) 链接")
        if url in seen_urls:
            continue
        seen_urls.add(url)
        sid = str(item.get("id") or "").strip()
        if not sid or sid in seen_ids or not _SUB_ID_RE.match(sid):
            seq += 1
            sid = "sub-%d" % seq
        seen_ids.add(sid)
        name = str(item.get("name") or "").strip() or ("订阅 %s" % sid.split("-")[-1])
        enabled = item.get("enabled", True) is not False
        try:
            interval = int(item.get("interval_min") or DEFAULT_INTERVAL_MIN)
        except (TypeError, ValueError):
            interval = DEFAULT_INTERVAL_MIN
        interval = max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, interval))
        old = existing.get(sid)
        if old and old.get("url") == url:
            entry = dict(old)
            entry.update({
                "name": name, "url": url, "enabled": enabled,
                "interval_min": interval,
            })
        else:
            entry = {
                "id": sid, "name": name, "url": url, "enabled": enabled,
                "interval_min": interval, "format": "", "updated_at": 0,
                "node_count": 0, "error": "", "nodes": [],
            }
        out.append(entry)
    if len(out) > MAX_SUBSCRIPTIONS:
        raise ValueError("订阅数量超过上限（%d）" % MAX_SUBSCRIPTIONS)
    return out, seq


def compute_port_map(assignments, existing=None):
    """Stable node -> port mapping: keep known ports, allocate lowest free ones."""
    existing = existing if isinstance(existing, dict) else {}
    used = []
    for uid in sorted(assignments or {}):
        key = str((assignments or {}).get(uid) or "").strip()
        if key and key not in used:
            used.append(key)
    base, count = port_base(), port_count()
    ports = list(range(base, base + count))
    port_set = set(ports)
    out, taken = {}, set()
    for key in used:
        try:
            port = int(existing.get(key))
        except (TypeError, ValueError):
            continue
        if port in port_set and port not in taken:
            out[key] = port
            taken.add(port)
    for key in used:
        if key in out:
            continue
        for port in ports:
            if port not in taken:
                out[key] = port
                taken.add(port)
                break
    return out


# ---------------------------------------------------------------------------
# YAML 输出（只为生成 mihomo 配置，纯标准库）
# ---------------------------------------------------------------------------
def _yaml_scalar(value):
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _yaml_kv(lines, indent, key, value):
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            lines.append(pad + key + ": {}")
        else:
            lines.append(pad + key + ":")
            _yaml_dict(lines, indent + 1, value)
    elif isinstance(value, list):
        if not value:
            lines.append(pad + key + ": []")
        else:
            lines.append(pad + key + ":")
            _yaml_list(lines, indent + 1, value)
    else:
        lines.append(pad + key + ": " + _yaml_scalar(value))


def _yaml_dict(lines, indent, obj):
    for key, value in obj.items():
        _yaml_kv(lines, indent, str(key), value)


def _yaml_list(lines, indent, items):
    pad = "  " * indent
    for item in items:
        if isinstance(item, dict) and item:
            entries = list(item.items())
            first_k, first_v = entries[0]
            if isinstance(first_v, (dict, list)):
                if first_v:
                    lines.append(pad + "- " + str(first_k) + ":")
                    if isinstance(first_v, dict):
                        _yaml_dict(lines, indent + 2, first_v)
                    else:
                        _yaml_list(lines, indent + 2, first_v)
                else:
                    lines.append(pad + "- " + str(first_k) + ": " +
                                 ("{}" if isinstance(first_v, dict) else "[]"))
            else:
                lines.append(pad + "- " + str(first_k) + ": " + _yaml_scalar(first_v))
            for k, v in entries[1:]:
                _yaml_kv(lines, indent + 1, str(k), v)
        elif isinstance(item, (dict, list)):
            lines.append(pad + "- " + ("{}" if isinstance(item, dict) else "[]"))
        else:
            lines.append(pad + "- " + _yaml_scalar(item))


def _load_inline_proxies(accounts_dir, sub_id):
    path = os.path.join(sub_dir(accounts_dir), sub_id + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _node_index(state):
    """node key -> {sub, config_name, provider, type} for enabled subscriptions."""
    index = {}
    for sub in state.get("subscriptions") or []:
        if not sub.get("enabled"):
            continue
        sid = sub["id"]
        fmt = sub.get("format") or ""
        for node in sub.get("nodes") or []:
            name = str(node.get("name") or "").strip()
            if not name:
                continue
            key = node.get("key") or node_key(sid, name)
            entry = {"sub": sid, "config_name": name if fmt == "clash" else key,
                     "provider": sid if fmt == "clash" else "",
                     "type": node.get("type") or "",
                     "group": node_group_name(key)}
            index[key] = entry
    return index


def build_config(accounts_dir, state):
    """Render the mihomo config.yaml for the current state."""
    secret = load_secret(accounts_dir)
    providers, proxies, groups, listeners = {}, [], [], []
    for sub in state.get("subscriptions") or []:
        if not sub.get("enabled"):
            continue
        sid = sub["id"]
        fmt = sub.get("format") or ""
        if fmt == "clash":
            pfile = os.path.join(provider_dir(accounts_dir), sid + ".yaml")
            if not os.path.isfile(pfile):
                continue
            providers[sid] = {
                "type": "http",
                "url": sub["url"],
                "path": "./providers/%s.yaml" % sid,
                "interval": PROVIDER_INTERVAL_SEC,
                "header": {"User-Agent": ["clash.meta"]},
            }
        elif fmt == "v2ray":
            for item in _load_inline_proxies(accounts_dir, sid):
                if str(item.get("name") or "").strip():
                    proxies.append(item)

    index = _node_index(state)
    for key, info in index.items():
        group = {"name": info["group"], "type": "select"}
        if info.get("provider"):
            group["use"] = [info["provider"]]
            group["filter"] = "^" + _regex_escape(info["config_name"]) + "$"
        else:
            group["proxies"] = [info["config_name"]]
        groups.append(group)

    used = []
    assignments = state.get("assignments") or {}
    for uid in sorted(assignments):
        key = str(assignments.get(uid) or "").strip()
        if key and key in index and key not in used:
            used.append(key)
    port_map = state.get("port_map") or {}
    for key in used:
        try:
            port = int(port_map.get(key))
        except (TypeError, ValueError):
            continue
        info = index[key]
        listeners.append({
            "name": "wb-slot-%d" % port,
            "type": "http",
            "port": port,
            "listen": "127.0.0.1",
            "proxy": info["group"],
        })

    lines = []
    _yaml_dict(lines, 0, {
        "mixed-port": 0,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "warning",
        "ipv6": False,
        "external-controller": "127.0.0.1:%d" % api_port(),
        "secret": secret,
        "profile": {"store-selected": False, "store-fake-ip": False},
    })
    if providers:
        _yaml_kv(lines, 0, "proxy-providers", providers)
    if proxies:
        _yaml_kv(lines, 0, "proxies", proxies)
    if groups:
        _yaml_kv(lines, 0, "proxy-groups", groups)
    if listeners:
        _yaml_kv(lines, 0, "listeners", listeners)
    _yaml_kv(lines, 0, "rules", ["MATCH,DIRECT"])
    return "\n".join(lines) + "\n"


def validate_config(accounts_dir, config_text, binary):
    """Run `mihomo -t` against a candidate config; returns (ok, output)."""
    d = data_dir(accounts_dir)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, "config.check.yaml")
    try:
        _write_text_atomic(tmp, config_text)
        kwargs = {
            "capture_output": True, "text": True, "encoding": "utf-8",
            "errors": "replace", "timeout": 25,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run([binary, "-t", "-d", d, "-f", tmp], **kwargs)
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode == 0, output
    except Exception as exc:
        return False, str(exc)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 出口探测（复用 wb_ipintel）
# ---------------------------------------------------------------------------
def probe_proxy_exit(proxy_url, timeout=12):
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        req = urllib.request.Request("https://api.ipify.org", method="GET")
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace").strip(), ""
    except Exception as exc:
        return "", _short_error(exc, 160)


def probe_proxy_intel(proxy_url, timeout=12):
    started = time.time()
    exit_ip, error = probe_proxy_exit(proxy_url, timeout=timeout)
    latency_ms = int((time.time() - started) * 1000)
    intel = wb_ipintel.lookup(exit_ip) if exit_ip else wb_ipintel.empty()
    intel_ok = any(str(intel.get(field) or "").strip() for field in wb_ipintel.FIELDS)
    return {
        "ok": not error,
        "exit_ip": exit_ip,
        "latency_ms": latency_ms,
        "error": error,
        "intel_ok": intel_ok,
        "country": intel["country"],
        "country_code": intel["country_code"],
        "ip_type": intel["ip_type"],
        "isp": intel["isp"],
        "asn": intel["asn"],
    }


# ---------------------------------------------------------------------------
# 进程与操作管理
# ---------------------------------------------------------------------------
class Manager(object):
    """Owns the mihomo child process and the high-level subscription/assignment ops."""

    def __init__(self, accounts_dir, log=None):
        self.accounts_dir = accounts_dir
        self._log = log
        self._lock = threading.RLock()
        self._op_lock = threading.RLock()
        self._proc = None
        self._log_fh = None
        self._stop_event = threading.Event()
        self._watchdog = None
        self._last_error = ""
        self._last_restart = 0.0

    # ---- logging ----
    def _emit(self, message, level=None):
        append_log(self.accounts_dir, message)
        if self._log is not None:
            try:
                self._log(message, level=level, tag="mihomo")
            except TypeError:
                try:
                    self._log(message)
                except Exception:
                    pass
            except Exception:
                pass

    # ---- process ----
    def binary(self):
        return find_binary()

    def is_running(self):
        proc = self._proc
        return proc is not None and proc.poll() is None

    def api(self, method, path, body=None, timeout=20):
        secret = load_secret(self.accounts_dir)
        url = "http://127.0.0.1:%d%s" % (api_port(), path)
        data = None
        headers = {"Authorization": "Bearer " + secret}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace").strip()
            except Exception:
                pass
            raise RuntimeError("HTTP %d %s%s" % (
                exc.code, exc.reason, (": " + detail[:200]) if detail else ""))
        return json.loads(raw) if raw.strip() else {}

    def wait_ready(self, seconds=10):
        deadline = time.time() + max(0.0, seconds)
        while time.time() < deadline:
            if self.is_running():
                try:
                    self.api("GET", "/version", timeout=2)
                    return True
                except Exception:
                    pass
            time.sleep(0.25)
        return False

    def start(self):
        with self._lock:
            if self.is_running():
                return True
            binary = self.binary()
            if not binary:
                self._last_error = "未找到 mihomo 可执行文件"
                return False
            d = data_dir(self.accounts_dir)
            os.makedirs(d, exist_ok=True)
            if not os.path.exists(config_path(self.accounts_dir)):
                state = load_state(self.accounts_dir)
                ok, err = self._generate_and_write(state)
                if not ok:
                    self._last_error = err
                    return False
            try:
                if self._log_fh is None:
                    self._log_fh = open(log_path(self.accounts_dir), "ab")
                kwargs = {
                    "stdout": self._log_fh, "stderr": subprocess.STDOUT,
                    "stdin": subprocess.DEVNULL, "cwd": d,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                self._proc = subprocess.Popen(
                    [binary, "-d", d, "-f", config_path(self.accounts_dir)], **kwargs)
            except Exception as exc:
                self._last_error = _short_error(exc)
                return False
            self._emit("mihomo started (pid %d)" % self._proc.pid)
            if not self.wait_ready(10):
                self._last_error = "mihomo API 未就绪"
                self._emit(self._last_error)
                return False
            self._last_error = ""
            return True

    def stop(self):
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
            if self._log_fh is not None:
                try:
                    self._log_fh.close()
                except Exception:
                    pass
                self._log_fh = None

    def restart(self):
        with self._lock:
            self.stop()
            return self.start()

    def _reload_running(self):
        try:
            self.api("PUT", "/configs?force=true",
                     {"path": config_path(self.accounts_dir)}, timeout=20)
        except Exception as exc:
            self._emit("reload failed (%s); restarting" % _short_error(exc, 120))
            self.stop()
            if not self.start():
                return False
        if not self.wait_ready(8):
            return False
        return True

    def start_watchdog(self):
        with self._lock:
            if self._watchdog is not None and self._watchdog.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(target=self._watchdog_loop,
                                      name="wb-mihomo-watchdog", daemon=True)
            self._watchdog = thread
            thread.start()

    def shutdown(self):
        self._stop_event.set()
        self.stop()

    def bootstrap(self):
        """Start mihomo if enabled, then keep it supervised in the background."""
        self.start_watchdog()
        state = load_state(self.accounts_dir)
        if not state.get("enabled"):
            return
        if not self.binary():
            self._emit("mihomo binary not found; built-in proxy idle")
            return
        if not os.path.exists(config_path(self.accounts_dir)):
            with self._op_lock:
                ok, err = self._apply_state(state)
                if ok:
                    save_state(self.accounts_dir, state)
                else:
                    self._emit("initial config failed: " + err)
                    return
        if not self.start():
            self._emit("mihomo start failed: " + (self._last_error or "unknown"))

    # ---- snapshots / rollback ----
    def _snapshot_tree(self):
        files = {}
        d = data_dir(self.accounts_dir)
        config = config_path(self.accounts_dir)
        if os.path.isfile(config):
            with open(config, "rb") as fh:
                files[config] = fh.read()
        for folder in (provider_dir(self.accounts_dir), sub_dir(self.accounts_dir)):
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                path = os.path.join(folder, name)
                if os.path.isfile(path):
                    try:
                        with open(path, "rb") as fh:
                            files[path] = fh.read()
                    except OSError:
                        pass
        return files

    def _restore_tree(self, snapshot):
        config = config_path(self.accounts_dir)
        if config not in snapshot:
            try:
                os.remove(config)
            except OSError:
                pass
        for path, data in snapshot.items():
            try:
                _write_bytes_atomic(path, data)
            except OSError:
                pass
        for folder in (provider_dir(self.accounts_dir), sub_dir(self.accounts_dir)):
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                path = os.path.join(folder, name)
                if os.path.isfile(path) and path not in snapshot:
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    # ---- config ----
    def _generate_and_write(self, state):
        state["port_map"] = compute_port_map(
            state.get("assignments") or {}, state.get("port_map") or {})
        config_text = build_config(self.accounts_dir, state)
        binary = self.binary()
        if binary:
            ok, output = validate_config(self.accounts_dir, config_text, binary)
            if not ok:
                tail = " / ".join(line for line in output.splitlines()[-3:] if line.strip())
                return False, "mihomo 配置校验失败: " + (tail or output[:240])
        _write_text_atomic(config_path(self.accounts_dir), config_text)
        return True, ""

    def _apply_state(self, state):
        ok, err = self._generate_and_write(state)
        if not ok:
            return False, err
        if not state.get("enabled"):
            if self.is_running():
                self.stop()
            return True, ""
        binary = self.binary()
        if not binary:
            self._last_error = "未找到 mihomo 可执行文件"
            return True, ""
        if self.is_running():
            if not self._reload_running():
                return False, self._last_error or "mihomo 重载配置失败"
        else:
            if not self.start():
                return False, self._last_error or "mihomo 启动失败"
        return True, ""

    # ---- subscriptions ----
    def _refresh_sub(self, state, sub):
        try:
            text = fetch_url(sub["url"])
        except Exception as exc:
            sub["error"] = "拉取失败: " + _short_error(exc, 160)
            return False, sub["error"]
        fmt, nodes, err = parse_subscription(text)
        if err:
            sub["error"] = err
            return False, err
        sid = sub["id"]
        if fmt == "clash":
            _write_text_atomic(
                os.path.join(provider_dir(self.accounts_dir), sid + ".yaml"),
                text)
            sub["format"] = "clash"
            sub["nodes"] = []
            sub["node_count"] = 0
        else:
            proxies, meta = [], []
            for node in nodes:
                display = str(node.get("name") or "").strip()
                if not display:
                    continue
                key = node_key(sid, display)
                item = dict(node)
                item["name"] = key
                proxies.append(item)
                meta.append({
                    "key": key,
                    "name": display,
                    "type": normalize_type(node.get("type")),
                })
            if not proxies:
                sub["error"] = "订阅没有可用节点"
                return False, sub["error"]
            _write_text_atomic(
                os.path.join(sub_dir(self.accounts_dir), sid + ".json"),
                json.dumps(proxies, ensure_ascii=False))
            sub["format"] = "v2ray"
            sub["nodes"] = meta
            sub["node_count"] = len(meta)
        sub["updated_at"] = int(time.time())
        sub["error"] = ""
        return True, ""

    def _sync_provider_nodes(self, state):
        if not self.is_running():
            return
        try:
            data = self.api("GET", "/providers/proxies", timeout=15)
        except Exception:
            return
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, dict):
            return
        for sub in state.get("subscriptions") or []:
            if sub.get("format") != "clash" or not sub.get("enabled"):
                continue
            entry = providers.get(sub["id"])
            if not isinstance(entry, dict):
                continue
            raw = entry.get("proxies")
            if not isinstance(raw, list):
                continue
            nodes = []
            for proxy in raw:
                if not isinstance(proxy, dict):
                    continue
                name = str(proxy.get("name") or "").strip()
                ptype = str(proxy.get("type") or "").strip()
                if not name or ptype.lower() in _CONTROL_TYPES:
                    continue
                nodes.append({
                    "key": node_key(sub["id"], name),
                    "name": name,
                    "type": normalize_type(ptype),
                })
            if nodes:
                sub["nodes"] = nodes
                sub["node_count"] = len(nodes)
            elif not sub.get("nodes"):
                sub["node_count"] = 0

    def _node_list(self, state):
        nodes = []
        for sub in state.get("subscriptions") or []:
            if not sub.get("enabled"):
                continue
            for node in sub.get("nodes") or []:
                key = node.get("key") or node_key(sub["id"], node.get("name") or "")
                info = (state.get("node_info") or {}).get(key) or {}
                nodes.append({
                    "key": key,
                    "name": node.get("name") or key.partition("::")[2],
                    "type": node.get("type") or "",
                    "sub_id": sub["id"],
                    "sub_name": sub.get("name") or "",
                    "delay_ms": int(info.get("delay_ms") or 0),
                    "exit_ip": info.get("exit_ip") or "",
                    "country": info.get("country") or "",
                    "country_code": info.get("country_code") or "",
                    "ip_type": info.get("ip_type") or "",
                    "isp": info.get("isp") or "",
                    "asn": info.get("asn") or "",
                    "probed_at": int(info.get("probed_at") or 0),
                })
        return nodes

    def _reconcile_state(self, state):
        known, unknown_prefixes = {}, set()
        for sub in state.get("subscriptions") or []:
            if not sub.get("enabled"):
                continue
            sid = sub["id"]
            nodes = sub.get("nodes") or []
            if sub.get("format") == "clash" and not nodes:
                unknown_prefixes.add(sid)
            for node in nodes:
                key = node.get("key") or node_key(sid, node.get("name") or "")
                if key:
                    known[key] = node
        changed = False
        new_assign = {}
        for uid, key in (state.get("assignments") or {}).items():
            if key in known:
                new_assign[uid] = key
            elif key.partition("::")[0] in unknown_prefixes:
                new_assign[uid] = key
            else:
                changed = True
                self._emit("node gone: assignment %s -> %s cleared" % (uid[:8], key))
        if new_assign != (state.get("assignments") or {}):
            state["assignments"] = new_assign
            changed = True
        new_ports = compute_port_map(state.get("assignments") or {},
                                     state.get("port_map") or {})
        if new_ports != (state.get("port_map") or {}):
            state["port_map"] = new_ports
            changed = True
        new_info = {}
        for key, info in (state.get("node_info") or {}).items():
            if key in known or key.partition("::")[0] in unknown_prefixes:
                new_info[key] = info
        if new_info != (state.get("node_info") or {}):
            state["node_info"] = new_info
            changed = True
        return changed

    def _post_apply(self, state):
        """After a successful apply: refresh node caches, reconcile, maybe re-apply."""
        if state.get("enabled") and self.is_running():
            self._sync_provider_nodes(state)
        if self._reconcile_state(state):
            ok, err = self._apply_state(state)
            if not ok:
                return False, err
            if state.get("enabled") and self.is_running():
                self._sync_provider_nodes(state)
        return True, ""

    def _cleanup_orphan_files(self, state):
        keep = {s["id"] for s in state.get("subscriptions") or []}
        for folder, suffix in ((provider_dir(self.accounts_dir), ".yaml"),
                               (sub_dir(self.accounts_dir), ".json")):
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                if not name.endswith(suffix):
                    continue
                if name[:-len(suffix)] in keep:
                    continue
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass

    def save_settings(self, payload):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            if "enabled" in payload:
                state["enabled"] = bool(payload.get("enabled"))
            if "subscriptions" in payload:
                raw = payload.get("subscriptions")
                if not isinstance(raw, list):
                    return False, "subscriptions 必须是数组"
                try:
                    state["subscriptions"], state["seq"] = _replace_subscriptions(state, raw)
                except ValueError as exc:
                    return False, str(exc)
            snapshot = self._snapshot_tree()
            errors = []
            for sub in state["subscriptions"]:
                if not sub.get("enabled"):
                    continue
                if not sub.get("format") or not sub.get("updated_at"):
                    ok, err = self._refresh_sub(state, sub)
                    if not ok:
                        errors.append("%s: %s" % (sub.get("name") or sub["id"], err))
            ok, err = self._apply_state(state)
            if not ok:
                self._restore_tree(snapshot)
                return False, err
            ok, err = self._post_apply(state)
            if not ok:
                self._restore_tree(snapshot)
                return False, err
            save_state(self.accounts_dir, state)
            self._cleanup_orphan_files(state)
            if errors:
                self._emit("subscription refresh errors: " + "; ".join(errors))
            return True, ""

    def update_subscriptions(self, sub_id=None):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            if sub_id and not any(s["id"] == sub_id for s in state["subscriptions"]):
                return False, "订阅不存在"
            snapshot = self._snapshot_tree()
            errors, changed = [], False
            for sub in state["subscriptions"]:
                if not sub.get("enabled") and not sub_id:
                    continue
                if sub_id and sub["id"] != sub_id:
                    continue
                ok, err = self._refresh_sub(state, sub)
                if ok:
                    changed = True
                else:
                    errors.append("%s: %s" % (sub.get("name") or sub["id"], err))
            if changed:
                ok, err = self._apply_state(state)
                if not ok:
                    self._restore_tree(snapshot)
                    return False, err
                ok, err = self._post_apply(state)
                if not ok:
                    self._restore_tree(snapshot)
                    return False, err
            else:
                if self._reconcile_state(state):
                    ok, err = self._apply_state(state)
                    if not ok:
                        self._restore_tree(snapshot)
                        return False, err
            save_state(self.accounts_dir, state)
            if errors:
                return False, "; ".join(errors)
            return True, ""

    def assign(self, mapping):
        with self._op_lock:
            if not isinstance(mapping, dict):
                return False, "assignments 必须是对象"
            state = load_state(self.accounts_dir)
            if self.is_running():
                self._sync_provider_nodes(state)
            index = {n["key"]: n for n in self._node_list(state)}
            for uid, key in mapping.items():
                uid = str(uid or "").strip()
                if not uid:
                    continue
                key = str(key or "").strip()
                if key and key not in index:
                    return False, "节点不存在: %s" % key
                if key:
                    state["assignments"][uid] = key
                else:
                    state["assignments"].pop(uid, None)
            state["port_map"] = compute_port_map(
                state.get("assignments") or {}, state.get("port_map") or {})
            distinct = set((state.get("assignments") or {}).values())
            if len(state["port_map"]) < len(distinct):
                return False, "分配的节点数超过内置端口上限（%d）" % port_count()
            snapshot = self._snapshot_tree()
            ok, err = self._apply_state(state)
            if not ok:
                self._restore_tree(snapshot)
                return False, err
            save_state(self.accounts_dir, state)
            return True, ""

    def reload_from_state(self):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            snapshot = self._snapshot_tree()
            ok, err = self._apply_state(state)
            if not ok:
                self._restore_tree(snapshot)
                return False, err
            ok, err = self._post_apply(state)
            if not ok:
                self._restore_tree(snapshot)
                return False, err
            save_state(self.accounts_dir, state)
            return True, ""

    def restart_service(self):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            if not state.get("enabled"):
                return False, "内置 mihomo 未启用"
            self.stop()
            ok = self.start()
            if not ok:
                return False, self._last_error or "mihomo 启动失败"
            self._last_error = ""
            return True, ""

    def test_nodes(self, keys=None, timeout_ms=TEST_TIMEOUT_MS):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            if self.is_running():
                self._sync_provider_nodes(state)
            nodes = self._node_list(state)
            index = {n["key"]: n for n in nodes}
            if keys is None:
                targets = list(nodes)
            elif isinstance(keys, str):
                targets = [index[keys]] if keys in index else []
            else:
                targets = [index[k] for k in keys if k in index]
            if keys is not None and not targets:
                return False, "节点不存在", []
            if not targets:
                return True, "", []
            if not self.is_running():
                return False, "mihomo 未运行", []
            def one(node):
                cname = node_group_name(node["key"])
                path = "/proxies/%s/delay?timeout=%d&url=%s" % (
                    urllib.parse.quote(cname, safe=""), int(timeout_ms),
                    urllib.parse.quote(TEST_URL, safe=""))
                try:
                    data = self.api("GET", path, timeout=(timeout_ms / 1000.0) + 6)
                    delay = int(data.get("delay") or 0)
                    if delay <= 0:
                        return node["key"], 0, "no delay"
                    return node["key"], delay, ""
                except Exception as exc:
                    return node["key"], 0, _short_error(exc, 120)

            workers = min(8, max(1, len(targets)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                outs = list(pool.map(one, targets))
            port_by_key = state.get("port_map") or {}
            results = []
            for key, delay, err in outs:
                info = dict((state.get("node_info") or {}).get(key) or {})
                info["delay_ms"] = delay
                info["probed_at"] = int(time.time())
                if delay and port_by_key.get(key):
                    probe = probe_proxy_intel(
                        "http://127.0.0.1:%d" % int(port_by_key[key]))
                    if probe.get("ok"):
                        info["exit_ip"] = probe.get("exit_ip") or info.get("exit_ip") or ""
                        if probe.get("intel_ok"):
                            for field in wb_ipintel.FIELDS:
                                info[field] = probe.get(field) or info.get(field) or ""
                state.setdefault("node_info", {})[key] = info
                results.append({
                    "key": key, "ok": bool(delay),
                    "delay_ms": delay, "error": err,
                })
            save_state(self.accounts_dir, state)
            return True, "", results

    # ---- views ----
    def view(self, pool=None):
        state = load_state(self.accounts_dir)
        if self.is_running():
            self._sync_provider_nodes(state)
        nodes = self._node_list(state)
        assigned_counts = {}
        for key in (state.get("assignments") or {}).values():
            assigned_counts[key] = assigned_counts.get(key, 0) + 1
        for node in nodes:
            node["assigned"] = assigned_counts.get(node["key"], 0)
        accounts = []
        if pool is not None:
            for account in list(getattr(pool, "accounts", []) or []):
                accounts.append({
                    "uid": account.uid,
                    "nickname": account.nickname or account.uid[:8],
                    "realm": getattr(account, "realm", "intl"),
                    "enabled": bool(getattr(account, "enabled", True)),
                    "node": (state.get("assignments") or {}).get(account.uid) or "",
                    "proxy": getattr(account, "proxy", "") or "",
                })
        binary = self.binary()
        api_ok, version = False, ""
        if self.is_running():
            try:
                data = self.api("GET", "/version", timeout=3)
                api_ok = True
                version = str(data.get("version") or "")
            except Exception:
                api_ok = False
        subs = []
        for sub in state.get("subscriptions") or []:
            subs.append({
                "id": sub["id"],
                "name": sub.get("name") or "",
                "url": sub.get("url") or "",
                "enabled": sub.get("enabled", True) is not False,
                "interval_min": sub.get("interval_min") or DEFAULT_INTERVAL_MIN,
                "format": sub.get("format") or "",
                "updated_at": sub.get("updated_at") or 0,
                "node_count": len(sub.get("nodes") or []),
                "error": sub.get("error") or "",
            })
        view = {
            "enabled": bool(state.get("enabled")),
            "running": self.is_running(),
            "pid": self._proc.pid if self.is_running() else 0,
            "api_ok": api_ok,
            "version": version,
            "binary": {"found": bool(binary), "path": binary or ""},
            "subscriptions": subs,
            "nodes": nodes,
            "assignments": dict(state.get("assignments") or {}),
            "accounts": accounts,
            "port_base": port_base(),
            "port_count": port_count(),
            "api_port": api_port(),
            "log_path": log_path(self.accounts_dir),
            "config_path": config_path(self.accounts_dir),
        }
        if self._last_error:
            view["error"] = self._last_error
        return view

    # ---- watchdog ----
    def _periodic_refresh(self):
        with self._op_lock:
            old_state = load_state(self.accounts_dir)
            state = copy.deepcopy(old_state)
            now = time.time()
            snapshot = self._snapshot_tree()
            changed = False
            for sub in state.get("subscriptions") or []:
                if not sub.get("enabled"):
                    continue
                interval = max(MIN_INTERVAL_MIN, int(sub.get("interval_min") or DEFAULT_INTERVAL_MIN)) * 60
                if now - int(sub.get("updated_at") or 0) < interval:
                    continue
                ok, err = self._refresh_sub(state, sub)
                if ok:
                    changed = True
                else:
                    self._emit("auto refresh %s failed: %s" % (sub.get("name") or sub["id"], err))
            if changed:
                ok, err = self._apply_state(state)
                if not ok:
                    self._restore_tree(snapshot)
                    self._emit("auto apply failed: " + err)
                    return
                ok, err = self._post_apply(state)
                if not ok:
                    self._restore_tree(snapshot)
                    self._emit("auto reconcile failed: " + err)
                    return
            elif self._reconcile_state(state):
                ok, err = self._apply_state(state)
                if not ok:
                    self._emit("reconcile apply failed: " + err)
                    return
            if state != old_state:
                save_state(self.accounts_dir, state)

    def _watchdog_loop(self):
        last_periodic = 0.0
        while not self._stop_event.wait(10):
            try:
                state = load_state(self.accounts_dir)
                if not state.get("enabled"):
                    if self.is_running():
                        self.stop()
                    continue
                if not self.binary():
                    continue
                if not self.is_running():
                    now = time.time()
                    if now - self._last_restart >= 5:
                        self._last_restart = now
                        if not self.start():
                            self._emit("mihomo restart failed: " + (self._last_error or "unknown"))
                    continue
                if time.time() - last_periodic < 30:
                    continue
                last_periodic = time.time()
                self._periodic_refresh()
            except Exception as exc:
                self._emit("watchdog error: %s" % _short_error(exc, 160))
