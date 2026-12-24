"""独立 mihomo 服务客户端：实时导入节点、测速、为选中节点开启独立监听端口。

mihomo 作为独立 Docker 服务运行，订阅与基础配置由它自己的 config.yaml 维护。
网关不再内置 mihomo 二进制、不再拉取或缓存订阅，也不再把账号直接绑定到节点；
账号出口统一走标准「代理槽」（proxySlot）。本模块只做四件事：

  * 通过 mihomo REST API（/providers/proxies 与 /proxies）实时读取节点；
  * 按 enabled_nodes（要开监听端口的节点 key 列表）生成一个节点一个的 select
    分组与 HTTP listener（0.0.0.0:<port>），合并进 base config 的副本
    （wb-runtime.yaml），再调用 reload API 生效；
  * 持久化稳定的节点 -> 监听端口映射（port_map）；
  * 通过 slot_port_urls(accounts_dir) 提供监听端口代理 URL 列表，供
    POST /proxy/slots/import-mihomo 登记为标准代理槽。

配置通过环境变量指定：
  WB_MIHOMO_API_URL           mihomo external-controller 地址（compose 中为 http://mihomo:19091）
  WB_MIHOMO_SECRET            API secret（未设时从 base config 的 secret 读取）
  WB_MIHOMO_SHARED_DIR        两容器共享的 mihomo 配置目录（默认 accounts/mihomo）
  WB_MIHOMO_REMOTE_CONFIG_DIR mihomo 容器内的配置目录（默认 /root/.config/mihomo）
  WB_MIHOMO_SLOT_PROXY_HOST   代理槽连接 mihomo 监听器使用的主机名
                              （默认取 WB_MIHOMO_API_URL 的主机名，未设时为 mihomo）
  WB_MIHOMO_PROXY_HOST        节点测速出口探测主机名（默认取 API URL 的主机名）
  WB_MIHOMO_PORT_BASE / WB_MIHOMO_PORT_COUNT  监听端口池（默认 17901 / 60）

只使用 Python 标准库，兼容 Python 3.9。
"""

import concurrent.futures
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import wb_ipintel

# 节点监听端口的 HTTP listener 端口池：每个开启监听的节点占一个端口。
PORT_BASE_DEFAULT = 17901
PORT_COUNT_DEFAULT = 60
API_PORT_DEFAULT = 19091
# 判活 / 测速用的目标：与真实用途一致（HTTPS 到上游）。
TEST_URL = "https://www.workbuddy.ai/"
TEST_TIMEOUT_MS = 5000
MAX_LOG_BYTES = 2 * 1024 * 1024
# 后台同步间隔（秒）：节点集合、base config 或 mihomo 外部重启都会被发现。
SYNC_INTERVAL_SEC = 15
RUNTIME_CONFIG_NAME = "wb-runtime.yaml"

_LOCK = threading.RLock()

# 这些类型是 mihomo 的控制项/分组，不是真实节点。
_CONTROL_TYPES = {
    "direct", "reject", "rejectdrop", "compatible", "pass", "passrule",
    "selector", "urltest", "fallback", "loadbalance", "relay",
}
_CONTROL_NAMES = {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "PASS-RULE", "COMPATIBLE", "GLOBAL"}

_TYPE_NAMES = {
    "shadowsocks": "SS", "ss": "SS", "vmess": "VMess", "vless": "VLESS",
    "trojan": "Trojan", "hysteria": "Hysteria", "hysteria2": "Hysteria2",
    "tuic": "TUIC", "wireguard": "WireGuard", "socks5": "SOCKS5",
    "http": "HTTP", "anytls": "AnyTLS", "snell": "Snell", "ssh": "SSH",
    "mieru": "Mieru", "juicity": "Juicity",
}

_NODE_INFO_FIELDS = ("delay_ms", "exit_ip", "country", "country_code",
                     "ip_type", "isp", "asn", "probed_at")

_SECRET_RE = re.compile(r"(?m)^secret\s*:\s*(.*?)\s*$")


# ---------------------------------------------------------------------------
# 路径、地址与环境变量
# ---------------------------------------------------------------------------
def data_dir(accounts_dir):
    return os.path.join(accounts_dir, "mihomo")


def state_path(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "state.json")


def log_path(accounts_dir):
    return os.path.join(data_dir(accounts_dir), "mihomo.log")


def shared_dir(accounts_dir):
    return os.environ.get("WB_MIHOMO_SHARED_DIR") or data_dir(accounts_dir)


def base_config_path(accounts_dir):
    return os.path.join(shared_dir(accounts_dir), "config.yaml")


def runtime_config_path(accounts_dir):
    return os.path.join(shared_dir(accounts_dir), RUNTIME_CONFIG_NAME)


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


def api_port():
    return _env_int("WB_MIHOMO_API_PORT", API_PORT_DEFAULT)


def api_url():
    env = (os.environ.get("WB_MIHOMO_API_URL") or "").strip()
    if env:
        return env.rstrip("/")
    return "http://127.0.0.1:%d" % api_port()


def proxy_host():
    env = (os.environ.get("WB_MIHOMO_PROXY_HOST") or "").strip()
    if env:
        return env
    parsed = urllib.parse.urlsplit(api_url())
    return parsed.hostname or "127.0.0.1"


def proxy_url(port):
    host = proxy_host()
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    return "http://%s:%d" % (host, int(port))


def slot_proxy_host():
    """Host that the gateway uses to reach mihomo's per-node listener ports."""
    env = (os.environ.get("WB_MIHOMO_SLOT_PROXY_HOST") or "").strip()
    if env:
        return env
    raw = (os.environ.get("WB_MIHOMO_API_URL") or "").strip()
    if raw:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "http://" + raw)
        if parsed.hostname:
            return parsed.hostname
    return "mihomo"


def slot_proxy_url(port):
    host = slot_proxy_host()
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    return "http://%s:%d" % (host, int(port))


def remote_config_dir():
    return (os.environ.get("WB_MIHOMO_REMOTE_CONFIG_DIR") or "/root/.config/mihomo").rstrip("/")


def remote_runtime_path():
    return remote_config_dir() + "/" + RUNTIME_CONFIG_NAME


def remote_base_path():
    return remote_config_dir() + "/config.yaml"


def port_base():
    return _env_int("WB_MIHOMO_PORT_BASE", PORT_BASE_DEFAULT)


def port_count():
    n = _env_int("WB_MIHOMO_PORT_COUNT", PORT_COUNT_DEFAULT)
    return n if n > 0 else PORT_COUNT_DEFAULT


def listener_port_of_url(url):
    """Return the listener port when `url` targets this mihomo listener pool.

    Slots created from mihomo listeners use slot_proxy_url(port). Recognizing
    the listener host + port-pool range lets stale-slot pruning drop only those
    slots while leaving manually configured proxies untouched. Returns 0 for
    any URL that does not point at the listener pool.
    """
    raw = str(url or "").strip()
    if not raw:
        return 0
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
        port = int(parsed.port or 0)
    except (TypeError, ValueError):
        return 0
    if not host or host != slot_proxy_host().lower():
        return 0
    base = port_base()
    if base <= port < base + port_count():
        return port
    return 0


def _unquote_yaml_scalar(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if text[0] in ("'", '"'):
        quote = text[0]
        end = text.find(quote, 1)
        if end > 0:
            inner = text[1:end]
            if quote == '"':
                try:
                    return json.loads('"' + inner + '"')
                except Exception:
                    return inner
            return inner.replace("''", "'")
        return text[1:]
    # 去掉未加引号值后面的行内注释（空白后的 #）。
    return re.split(r"\s+#", text, 1)[0].strip()


def config_secret(accounts_dir):
    """Read the top-level `secret:` from the mihomo base config."""
    try:
        with open(base_config_path(accounts_dir), encoding="utf-8") as fh:
            text = fh.read(256 * 1024)
    except OSError:
        return ""
    match = _SECRET_RE.search(text)
    if not match:
        return ""
    return _unquote_yaml_scalar(match.group(1))


def load_secret(accounts_dir):
    env = os.environ.get("WB_MIHOMO_SECRET")
    if env is not None and str(env).strip():
        return str(env).strip()
    return config_secret(accounts_dir)


# ---------------------------------------------------------------------------
# 日志与小工具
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


def append_log(accounts_dir, message):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    try:
        path = log_path(accounts_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.isfile(path) and os.path.getsize(path) > MAX_LOG_BYTES:
            try:
                with open(path, "rb") as fh:
                    fh.seek(-MAX_LOG_BYTES // 2, os.SEEK_END)
                    tail = fh.read()
                with open(path, "wb") as fh:
                    fh.write(tail)
            except OSError:
                pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def log_tail(accounts_dir, limit=200, max_bytes=65536):
    path = log_path(accounts_dir)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
    except OSError:
        return ""
    lines = raw.decode("utf-8", "replace").splitlines()
    if limit and limit > 0:
        lines = lines[-int(limit):]
    return "\n".join(lines)


def normalize_type(value):
    raw = str(value or "").strip()
    return _TYPE_NAMES.get(raw.lower(), raw)


_REGEX_META = set(".^$*+?()[]{}|\\")


def _regex_escape(text):
    """Escape a node name for mihomo's regexp2 filter (space stays literal)."""
    return "".join(("\\" + ch) if ch in _REGEX_META else ch for ch in str(text or ""))


def node_key(provider, name):
    """Stable node key. Provider nodes are p:<provider>::<name>, inline i::<name>."""
    provider = str(provider or "").strip()
    name = str(name or "").strip()
    if provider:
        return "p:%s::%s" % (provider, name)
    return "i::%s" % name


def node_name_of(key):
    return str(key or "").partition("::")[2]


def node_group_name(key):
    """Stable proxy-group name for one node.

    mihomo's REST API only exposes config-level proxies/groups under
    /proxies/{name}; provider nodes are not addressable there, so every node
    gets a one-node selector group whose name the delay test and the listener
    can both use.
    """
    digest = hashlib.sha1(str(key or "").encode("utf-8")).hexdigest()[:10]
    return "wb-n-" + digest


def _unique_keys(values):
    out = []
    if isinstance(values, dict):
        values = list(values.values())
    if isinstance(values, str):
        values = [values]
    for value in values or []:
        key = str(value or "").strip()
        if key and key not in out:
            out.append(key)
    return out


def compute_port_map(enabled_nodes, existing=None):
    """Stable node-key -> port mapping for enabled listener nodes.

    Known keys keep their previous port when still in the pool and not claimed
    twice; remaining keys (sorted for determinism) get the lowest free ports.
    Keys that are not in enabled_nodes never appear in the result, so a freed
    port is never handed to a second node at the same time.
    """
    existing = existing if isinstance(existing, dict) else {}
    keys = sorted(_unique_keys(enabled_nodes))
    base, count = port_base(), port_count()
    ports = list(range(base, base + count))
    port_set = set(ports)
    out, taken = {}, set()
    for key in keys:
        try:
            port = int(existing.get(key))
        except (TypeError, ValueError):
            continue
        if port in port_set and port not in taken:
            out[key] = port
            taken.add(port)
    for key in keys:
        if key in out:
            continue
        for port in ports:
            if port not in taken:
                out[key] = port
                taken.add(port)
                break
    return out


# ---------------------------------------------------------------------------
# YAML 输出（只为生成派生路由配置，纯标准库）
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


def _section_entries(entries, indent=2):
    """Render list entries as YAML lines indented under a top-level key."""
    lines = []
    _yaml_list(lines, 0, entries)
    prefix = " " * indent
    return [prefix + line if line else line for line in lines]


def _section_bounds(lines, key):
    """Locate a top-level `key:` block; returns (header_idx, end_idx, inline_value)."""
    pattern = re.compile(r"^" + re.escape(key) + r"\s*:(.*)$")
    for idx, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        rest = match.group(1).strip()
        if rest and not rest.startswith("#"):
            return idx, idx + 1, rest
        end = idx + 1
        while end < len(lines):
            cur = lines[end]
            if cur and not cur[0].isspace() and not cur.startswith("#"):
                break
            end += 1
        return idx, end, ""
    return -1, -1, ""


def _append_section_list(text, key, entries):
    """Append entries to a top-level YAML list section, preserving existing items."""
    if not entries:
        return text
    lines = text.splitlines()
    block = _section_entries(entries)
    header, end, inline = _section_bounds(lines, key)
    if header < 0:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(key + ":")
        lines.extend(block)
    elif inline:
        if inline in ("[]", "{}", "null", "~"):
            lines[header] = key + ":"
            lines[header + 1:header + 1] = block
        else:
            raise ValueError("基础配置的 %s 不是块列表，无法合并路由配置" % key)
    else:
        insert_at = end
        while insert_at > header + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines[insert_at:insert_at] = block
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 节点实时导入（来自 mihomo REST API）
# ---------------------------------------------------------------------------
def _clean_node_type(value):
    raw = str(value or "").strip()
    if raw.lower() in _CONTROL_TYPES:
        return ""
    return normalize_type(raw)


def extract_nodes(proxies_data, providers_data):
    """Build (nodes, providers) from mihomo /proxies and /providers/proxies payloads."""
    nodes, providers, provider_names, provider_node_names = [], [], [], set()
    seen = set()

    payload = providers_data if isinstance(providers_data, dict) else {}
    raw_providers = payload.get("providers")
    if isinstance(raw_providers, dict):
        for raw_name, entry in raw_providers.items():
            if not isinstance(entry, dict):
                continue
            pname = str(entry.get("name") or raw_name or "").strip()
            if not pname:
                continue
            # mihomo 为内联 proxies/proxy-groups 生成 vehicleType=Compatible 的
            # 伪 provider，它们不是订阅源，跳过避免重复导入同一批内联节点。
            vehicle = str(entry.get("vehicleType") or "").strip().lower()
            if vehicle == "compatible":
                continue
            if pname not in provider_names:
                provider_names.append(pname)
            for proxy in entry.get("proxies") or []:
                if not isinstance(proxy, dict):
                    continue
                name = str(proxy.get("name") or "").strip()
                if not name or name.upper() in _CONTROL_NAMES:
                    continue
                ntype = _clean_node_type(proxy.get("type"))
                if not ntype:
                    continue
                key = node_key(pname, name)
                if key in seen:
                    continue
                seen.add(key)
                provider_node_names.add(name)
                nodes.append({
                    "key": key, "name": name, "type": ntype,
                    "provider": pname, "source": pname,
                })

    top = proxies_data if isinstance(proxies_data, dict) else {}
    raw_proxies = top.get("proxies")
    if isinstance(raw_proxies, dict):
        for raw_name, proxy in raw_proxies.items():
            if not isinstance(proxy, dict):
                continue
            name = str(proxy.get("name") or raw_name or "").strip()
            if not name or name.upper() in _CONTROL_NAMES:
                continue
            if name in provider_node_names:
                continue
            ntype = _clean_node_type(proxy.get("type"))
            if not ntype:
                continue
            key = node_key("", name)
            if key in seen:
                continue
            seen.add(key)
            nodes.append({
                "key": key, "name": name, "type": ntype,
                "provider": "", "source": "配置内联",
            })

    return nodes, provider_names


# ---------------------------------------------------------------------------
# 状态存取
# ---------------------------------------------------------------------------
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
    # One-way migration from the old account->node model: keep the distinct node
    # keys that used to be assigned so their listeners stay up, and never keep
    # per-account assignments again.
    enabled_nodes = _unique_keys(raw.get("enabled_nodes"))
    raw_assign = raw.get("assignments")
    if isinstance(raw_assign, dict):
        for key in raw_assign.values():
            key = str(key or "").strip()
            if key and key not in enabled_nodes:
                enabled_nodes.append(key)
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
        "enabled_nodes": enabled_nodes,
        "port_map": port_map,
        "node_info": node_info,
        "assignments": {},
    }


def load_state(accounts_dir):
    try:
        with open(state_path(accounts_dir), encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        raw = {}
    state = _clean_state(raw)
    if isinstance(raw, dict) and raw.get("assignments"):
        # Persist the migration once so legacy assignments cannot resurrect.
        try:
            save_state(accounts_dir, state)
        except OSError:
            pass
    return state


def save_state(accounts_dir, state):
    with _LOCK:
        path = state_path(accounts_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = dict(state or {})
        payload["assignments"] = {}
        _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2))


def slot_port_urls(accounts_dir):
    """Return the current listener port mappings as proxy-slot URLs.

    Each item is {"key", "name", "port", "url"} sorted by port. Used by the
    /proxy/slots/import-mihomo route to register mihomo listeners as slots.
    """
    state = load_state(accounts_dir)
    if not state.get("enabled"):
        # With listening switched off mihomo reloads its base config, so none
        # of the pool ports are actually listening.
        return []
    port_map = state.get("port_map") or {}
    enabled = set(state.get("enabled_nodes") or [])
    rows = []
    for key, port in port_map.items():
        if key in enabled:
            rows.append({
                "key": key,
                "name": node_name_of(key),
                "port": int(port),
                "url": slot_proxy_url(port),
            })
    rows.sort(key=lambda item: (item["port"], item["key"]))
    return rows


def runtime_proxy_map(accounts_dir):
    """Deprecated compatibility stub: account exits now bind proxy slots.

    Kept returning empty maps so an old caller never resurrects account->node
    bindings from stale on-disk state.
    """
    return {}, {}, {}


def reconcile_state(state, nodes, emit=None):
    """Remap legacy node keys, drop enabled_nodes/info for vanished nodes."""
    index = {n["key"]: n for n in nodes}
    by_name = {}
    for node in nodes:
        by_name.setdefault(node["name"], []).append(node["key"])
    changed = False

    def remap_key(key):
        key = str(key or "").strip()
        if not key or key in index:
            return key
        name = node_name_of(key)
        matches = by_name.get(name) or []
        if len(matches) == 1:
            return matches[0]
        return ""

    if state.get("assignments"):
        state["assignments"] = {}
        changed = True

    new_enabled = []
    for raw_key in state.get("enabled_nodes") or []:
        key = remap_key(raw_key)
        if not key:
            changed = True
            if emit:
                emit("node gone: listener node %s cleared" % raw_key)
            continue
        if key != raw_key:
            changed = True
        if key not in new_enabled:
            new_enabled.append(key)
    if new_enabled != (state.get("enabled_nodes") or []):
        state["enabled_nodes"] = new_enabled
        changed = True

    new_ports = compute_port_map(state.get("enabled_nodes") or [],
                                 state.get("port_map") or {})
    if new_ports != (state.get("port_map") or {}):
        state["port_map"] = new_ports
        changed = True

    new_info = {}
    for raw_key, info in (state.get("node_info") or {}).items():
        key = remap_key(raw_key)
        if not key:
            changed = True
            continue
        if key != raw_key:
            changed = True
        new_info[key] = info
    if new_info != (state.get("node_info") or {}):
        state["node_info"] = new_info
        changed = True
    return changed


# ---------------------------------------------------------------------------
# 派生路由配置：基础配置 + 监听节点分组 + 每启用节点一个 HTTP listener
# ---------------------------------------------------------------------------
def build_group_entries(nodes):
    """One-node `select` groups (wb-n-<hash>) for the given node list.

    Groups are named with the same wb-n- prefix as before. build_runtime_config
    passes only enabled_nodes here so we do not emit a group for every
    subscription node; non-listening nodes can still be delay-tested directly
    through mihomo's provider/proxy delay endpoints (see Manager.test_nodes).
    """
    entries = []
    for node in nodes:
        entry = {"name": node_group_name(node["key"]), "type": "select"}
        if node.get("provider"):
            entry["use"] = [node["provider"]]
            entry["filter"] = "^" + _regex_escape(node["name"]) + "$"
        else:
            entry["proxies"] = [node["name"]]
        entries.append(entry)
    return entries


def build_listener_entries(nodes, state):
    index = {n["key"]: n for n in nodes}
    port_map = state.get("port_map") or {}
    ordered = []
    for key in _unique_keys(state.get("enabled_nodes")):
        if key not in index:
            continue
        try:
            port = int(port_map.get(key))
        except (TypeError, ValueError):
            continue
        ordered.append((port, key))
    ordered.sort()
    entries = []
    for port, key in ordered:
        entries.append({
            "name": "wb-slot-%d" % port,
            "type": "http",
            "listen": "0.0.0.0",
            "port": port,
            "proxy": node_group_name(key),
        })
    return entries


def build_runtime_config(base_text, nodes, state):
    """Merge enabled-node groups and listeners into a copy of the base config."""
    base_text = str(base_text or "")
    if base_text and not base_text.endswith("\n"):
        base_text += "\n"
    enabled = set(state.get("enabled_nodes") or [])
    group_nodes = [n for n in nodes if n["key"] in enabled]
    text = _append_section_list(base_text, "proxy-groups", build_group_entries(group_nodes))
    text = _append_section_list(text, "listeners", build_listener_entries(nodes, state))
    return text


# ---------------------------------------------------------------------------
# 出口探测（复用 wb_ipintel）
# ---------------------------------------------------------------------------
def probe_proxy_exit(proxy_url_value, timeout=12):
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url_value, "https": proxy_url_value}))
        req = urllib.request.Request("https://api.ipify.org", method="GET")
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace").strip(), ""
    except Exception as exc:
        return "", _short_error(exc, 160)


def probe_proxy_intel(proxy_url_value, timeout=12):
    started = time.time()
    exit_ip, error = probe_proxy_exit(proxy_url_value, timeout=timeout)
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
# 外部 mihomo 客户端与监听端口管理
# ---------------------------------------------------------------------------
class Manager(object):
    """Talks to the standalone mihomo service and manages node listener ports."""

    def __init__(self, accounts_dir, log=None, on_change=None):
        self.accounts_dir = accounts_dir
        self._log = log
        self._on_change = on_change
        self._lock = threading.RLock()
        self._op_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._sync_thread = None
        self._last_error = ""
        self._last_error_at = 0.0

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

    def _set_error(self, message):
        """Record an error; emit only when it changes to avoid log spam."""
        message = str(message or "").strip()
        self._last_error = message
        self._last_error_at = time.time() if message else 0.0
        return message

    def _notify_change(self):
        if self._on_change is None:
            return
        try:
            self._on_change()
        except Exception:
            pass

    # ---- REST API ----
    def api(self, method, path, body=None, timeout=20):
        secret = load_secret(self.accounts_dir)
        url = api_url() + path
        data = None
        headers = {}
        if secret:
            headers["Authorization"] = "Bearer " + secret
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
        except Exception as exc:
            raise RuntimeError(_short_error(exc, 160) or "mihomo API 请求失败")
        return json.loads(raw) if raw.strip() else {}

    def _live_nodes(self):
        try:
            providers_payload = self.api("GET", "/providers/proxies", timeout=15)
        except Exception as exc:
            raise RuntimeError("读取 providers 失败: " + _short_error(exc, 140))
        proxies_data = self.api("GET", "/proxies", timeout=15)
        return extract_nodes(proxies_data, providers_payload)

    def _read_base_config(self):
        path = base_config_path(self.accounts_dir)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            raise RuntimeError("无法读取共享 mihomo 配置 %s（%s）" % (path, _short_error(exc, 100)))
        if not text.strip():
            raise RuntimeError("共享 mihomo 配置为空: %s" % path)
        return text

    def _apply_runtime(self, state, nodes):
        """Write wb-runtime.yaml from base config and reload mihomo."""
        if not state.get("enabled"):
            return True, ""
        try:
            base_text = self._read_base_config()
            desired = build_runtime_config(base_text, nodes, state)
        except Exception as exc:
            return False, _short_error(exc, 200) or "生成路由配置失败"
        path = runtime_config_path(self.accounts_dir)
        try:
            with open(path, encoding="utf-8") as fh:
                old = fh.read()
        except OSError:
            old = None
        if old == desired:
            # File is current; make sure mihomo actually loaded it (it may have
            # been restarted with its base config in the meantime).
            enabled = set(state.get("enabled_nodes") or [])
            groups = [node_group_name(n["key"]) for n in nodes if n["key"] in enabled]
            try:
                data = self.api("GET", "/proxies", timeout=10)
                live = data.get("proxies") if isinstance(data, dict) else {}
                if not isinstance(live, dict):
                    return False, "mihomo API 返回异常"
                if groups:
                    if groups[0] in live:
                        return True, ""
                elif not any(str(name).startswith("wb-n-") for name in live):
                    return True, ""
            except Exception as exc:
                return False, "mihomo API 不可达: " + _short_error(exc, 140)
        try:
            _write_text_atomic(path, desired)
        except OSError as exc:
            return False, "写入路由配置失败: " + _short_error(exc, 140)
        try:
            self.api("PUT", "/configs?force=true",
                     {"path": remote_runtime_path()}, timeout=25)
        except Exception as exc:
            if old is None:
                try:
                    os.remove(path)
                except OSError:
                    pass
            else:
                try:
                    _write_text_atomic(path, old)
                except OSError:
                    pass
            return False, "mihomo 重载路由配置失败: " + _short_error(exc, 160)
        return True, ""

    def _apply_disabled(self):
        """When the listener switch is off, reload mihomo's base config."""
        try:
            data = self.api("GET", "/proxies", timeout=8)
        except Exception:
            return True, ""
        live = data.get("proxies") if isinstance(data, dict) else {}
        present = isinstance(live, dict) and any(
            str(name).startswith("wb-n-") for name in live)
        if not present:
            return True, ""
        try:
            self.api("PUT", "/configs?force=true",
                     {"path": remote_base_path()}, timeout=20)
        except Exception as exc:
            return False, "还原基础配置失败: " + _short_error(exc, 160)
        return True, ""

    def _prepare(self, state, nodes):
        """Reconcile enabled_nodes with live nodes, then apply runtime config."""
        changed = reconcile_state(state, nodes, emit=self._emit)
        if state.get("enabled"):
            ok, err = self._apply_runtime(state, nodes)
        else:
            ok, err = self._apply_disabled()
        return changed, ok, err

    # ---- jobs ----
    def _sync_once(self):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            if not state.get("enabled"):
                return True, ""
            try:
                nodes, _ = self._live_nodes()
            except Exception as exc:
                err = "mihomo 服务不可达: " + _short_error(exc, 160)
                if err != self._last_error:
                    self._emit(err)
                self._set_error(err)
                return False, err
            changed, ok, err = self._prepare(state, nodes)
            if not ok:
                if err != self._last_error:
                    self._emit(err)
                self._set_error(err)
                return False, err
            if changed:
                save_state(self.accounts_dir, state)
                self._notify_change()
            self._set_error("")
            return True, ""

    # ---- public ops ----
    def bootstrap(self):
        """Start the background sync thread and apply routing config on boot."""
        self.start_sync()
        try:
            self._sync_once()
        except Exception as exc:
            self._emit("bootstrap sync failed: " + _short_error(exc, 160))

    def start_sync(self):
        with self._lock:
            if self._sync_thread is not None and self._sync_thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(target=self._sync_loop,
                                      name="wb-mihomo-sync", daemon=True)
            self._sync_thread = thread
            thread.start()

    def shutdown(self):
        self._stop_event.set()
        thread = self._sync_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

    def save_settings(self, payload):
        payload = payload if isinstance(payload, dict) else {}
        with self._op_lock:
            state = load_state(self.accounts_dir)
            has_enabled = "enabled" in payload
            has_nodes = "enabled_nodes" in payload
            if not has_enabled and not has_nodes:
                return True, ""
            if has_nodes and not isinstance(payload.get("enabled_nodes"), list):
                return False, "enabled_nodes 必须是节点 key 列表"
            if has_enabled:
                state["enabled"] = bool(payload.get("enabled"))
            if has_nodes:
                state["enabled_nodes"] = _unique_keys(payload.get("enabled_nodes"))
            try:
                nodes, _ = self._live_nodes()
            except Exception as exc:
                if state.get("enabled") and has_nodes:
                    return False, "mihomo 服务不可达: " + _short_error(exc, 160)
                if not state.get("enabled"):
                    ok, err = self._apply_disabled()
                    if not ok:
                        self._emit(err)
                    save_state(self.accounts_dir, state)
                    self._set_error("")
                    return True, ""
                return False, "mihomo 服务不可达: " + _short_error(exc, 160)

            index = {n["key"]: n for n in nodes}
            if has_nodes:
                by_name = {}
                for node in nodes:
                    by_name.setdefault(node["name"], []).append(node["key"])
                resolved = []
                for key in state["enabled_nodes"]:
                    if key in index:
                        real = key
                    else:
                        matches = by_name.get(node_name_of(key)) or []
                        real = matches[0] if len(matches) == 1 else ""
                    if not real:
                        return False, "节点不存在: %s" % key
                    if real not in resolved:
                        resolved.append(real)
                state["enabled_nodes"] = resolved

            reconcile_state(state, nodes, emit=self._emit)
            state["port_map"] = compute_port_map(state["enabled_nodes"], state["port_map"])
            if len(state["port_map"]) < len(state["enabled_nodes"]):
                return False, "监听节点数超过出口端口上限（%d）" % port_count()

            if state.get("enabled"):
                ok, err = self._apply_runtime(state, nodes)
            else:
                ok, err = self._apply_disabled()
            if not ok:
                self._emit(err)
                self._set_error(err)
                return False, err
            save_state(self.accounts_dir, state)
            self._set_error("")
            return True, ""

    def reload_from_state(self):
        with self._op_lock:
            state = load_state(self.accounts_dir)
            if not state.get("enabled"):
                return True, ""
            try:
                nodes, _ = self._live_nodes()
            except Exception as exc:
                return False, "mihomo 服务不可达: " + _short_error(exc, 160)
            _, ok, err = self._prepare(state, nodes)
            if not ok:
                return False, err
            save_state(self.accounts_dir, state)
            self._set_error("")
            return True, ""

    def test_nodes(self, keys=None, timeout_ms=TEST_TIMEOUT_MS):
        with self._op_lock:
            try:
                nodes, _ = self._live_nodes()
            except Exception as exc:
                return False, "mihomo 服务不可达: " + _short_error(exc, 160), []
            state = load_state(self.accounts_dir)
            _, ok, err = self._prepare(state, nodes)
            if not ok:
                return False, err, []
            index = {n["key"]: n for n in nodes}
            if keys is None:
                targets = list(nodes)
            elif isinstance(keys, str):
                targets = [index[keys]] if keys in index else []
                if not targets:
                    # Compatibility: allow a node name in place of a stale key.
                    matches = [n for n in nodes if n["name"] == node_name_of(keys)]
                    if len(matches) == 1:
                        targets = matches
            else:
                targets = [index[k] for k in keys if k in index]
            if keys is not None and not targets:
                return False, "节点不存在", []
            if not targets:
                return True, "", []

            enabled = set(state.get("enabled_nodes") or [])
            query = "timeout=%d&url=%s" % (
                int(timeout_ms), urllib.parse.quote(TEST_URL, safe=""))

            def one(node):
                # Listening nodes have a one-node select group in wb-runtime.yaml;
                # other nodes are probed directly via mihomo's native endpoints so
                # testing never requires opening a listener for them.
                if node["key"] in enabled and state.get("enabled"):
                    path = "/proxies/%s/delay?%s" % (
                        urllib.parse.quote(node_group_name(node["key"]), safe=""), query)
                elif node.get("provider"):
                    path = "/providers/proxies/%s/%s/delay?%s" % (
                        urllib.parse.quote(node["provider"], safe=""),
                        urllib.parse.quote(node["name"], safe=""), query)
                else:
                    path = "/proxies/%s/delay?%s" % (
                        urllib.parse.quote(node["name"], safe=""), query)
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
            port_by_key = state.get("port_map") or {} if state.get("enabled") else {}
            results = []
            for key, delay, err_text in outs:
                info = dict((state.get("node_info") or {}).get(key) or {})
                info["delay_ms"] = delay
                info["probed_at"] = int(time.time())
                if delay and port_by_key.get(key):
                    probe = probe_proxy_intel(proxy_url(port_by_key[key]))
                    if probe.get("ok"):
                        info["exit_ip"] = probe.get("exit_ip") or info.get("exit_ip") or ""
                        if probe.get("intel_ok"):
                            for field in wb_ipintel.FIELDS:
                                info[field] = probe.get(field) or info.get(field) or ""
                state.setdefault("node_info", {})[key] = info
                results.append({
                    "key": key, "ok": bool(delay),
                    "delay_ms": delay, "error": err_text,
                })
            save_state(self.accounts_dir, state)
            return True, "", results

    # ---- views ----
    def _node_list(self, nodes, state):
        out = []
        for node in nodes:
            info = (state.get("node_info") or {}).get(node["key"]) or {}
            out.append({
                "key": node["key"],
                "name": node["name"],
                "type": node["type"],
                "provider": node.get("provider") or "",
                "source": node.get("source") or node.get("provider") or "配置内联",
                "delay_ms": int(info.get("delay_ms") or 0),
                "exit_ip": info.get("exit_ip") or "",
                "country": info.get("country") or "",
                "country_code": info.get("country_code") or "",
                "ip_type": info.get("ip_type") or "",
                "isp": info.get("isp") or "",
                "asn": info.get("asn") or "",
                "probed_at": int(info.get("probed_at") or 0),
            })
        return out

    def view(self, pool=None):
        # `pool` is accepted for call compatibility with mihomo_status_view()
        # but never read: account exits are bound to proxy slots, not nodes.
        state = load_state(self.accounts_dir)
        nodes, providers = [], []
        api_ok, version, error = False, "", ""
        try:
            data = self.api("GET", "/version", timeout=3)
            api_ok = True
            version = str(data.get("version") or "") if isinstance(data, dict) else ""
            nodes, providers = self._live_nodes()
            self._set_error("")
        except Exception as exc:
            api_ok = False
            error = "mihomo 服务不可达: " + _short_error(exc, 160)
        port_map = state.get("port_map") or {}
        enabled_set = set(state.get("enabled_nodes") or [])
        node_rows = self._node_list(nodes, state)
        for node in node_rows:
            node["listen"] = node["key"] in enabled_set
            node["port"] = int(port_map[node["key"]]) if node["listen"] and node["key"] in port_map else 0
        return {
            "enabled": bool(state.get("enabled")),
            "running": api_ok,
            "ok": api_ok,
            "api_ok": api_ok,
            "version": version,
            "api_url": api_url(),
            "service": {
                "url": api_url(),
                "shared_dir": shared_dir(self.accounts_dir),
                "base_config_path": base_config_path(self.accounts_dir),
                "runtime_config_path": runtime_config_path(self.accounts_dir),
                "remote_config_dir": remote_config_dir(),
            },
            "providers": providers,
            "nodes": node_rows,
            "ports": slot_port_urls(self.accounts_dir),
            "enabled_nodes": list(state.get("enabled_nodes") or []),
            "port_base": port_base(),
            "port_count": port_count(),
            "api_port": api_port(),
            "log_path": log_path(self.accounts_dir),
            "config_path": runtime_config_path(self.accounts_dir),
            "base_config_path": base_config_path(self.accounts_dir),
            "error": error or self._last_error or "",
        }

    # ---- background sync ----
    def _sync_loop(self):
        while not self._stop_event.wait(SYNC_INTERVAL_SEC):
            try:
                self._sync_once()
            except Exception as exc:
                err = "sync error: " + _short_error(exc, 160)
                if err != self._last_error:
                    self._emit(err)
                self._set_error(err)
