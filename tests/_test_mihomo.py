"""Deterministic tests for the standalone mihomo manager (no network, no docker).

Covers live node import from the mihomo REST API, runtime config merging,
port mapping, assignment persistence/rollback, legacy key migration, node
tests, and how the account pool resolves its runtime proxy.
"""

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts
import wb_mihomo as M

PASS = 0
FAIL = 0


def check(label, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [PASS] %s" % label)
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (label, detail))


TMP = tempfile.mkdtemp(prefix="wb-mihomo-test-")
UNSET = object()
_OLD_ENV = {}


def set_env(**values):
    for key, value in values.items():
        if key not in _OLD_ENV:
            _OLD_ENV[key] = os.environ.get(key, UNSET)
        if value is UNSET:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def restore_env():
    for key, value in _OLD_ENV.items():
        if value is UNSET:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _OLD_ENV.clear()


def new_dir(name):
    path = os.path.join(TMP, name)
    os.makedirs(path, exist_ok=True)
    return path


BASE_CONFIG = """external-controller: 0.0.0.0:19091
secret: "abc123"
proxies:
  - name: Inline A
    type: ss
    server: 1.1.1.1
    port: 443
    cipher: aes-128-gcm
    password: x
proxy-providers:
  sub1:
    type: http
    url: https://sub.example/clash
    path: ./providers/sub1.yaml
proxy-groups:
  - name: Proxy
    type: select
    proxies:
      - Inline A
rules:
  - MATCH,Proxy
"""


def make_env(name, base_text=BASE_CONFIG):
    accounts_dir = new_dir(name)
    shared = new_dir(name + "-shared")
    with open(os.path.join(shared, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(base_text)
    set_env(WB_MIHOMO_SHARED_DIR=shared,
            WB_MIHOMO_API_URL="http://mihomo:19091",
            WB_MIHOMO_REMOTE_CONFIG_DIR="/root/.config/mihomo",
            WB_MIHOMO_PROXY_HOST=UNSET,
            WB_MIHOMO_SECRET=UNSET,
            WB_MIHOMO_PORT_BASE=UNSET,
            WB_MIHOMO_PORT_COUNT=UNSET)
    return accounts_dir, shared


class FakeAPI(object):
    def __init__(self):
        self.calls = []
        self.provider_nodes = [
            {"name": "US 01", "type": "Vmess"},
            {"name": "HK 01", "type": "Trojan"},
        ]
        self.inline_nodes = [
            {"name": "Inline A", "type": "Shadowsocks"},
        ]
        self.fail_config = False
        self.delay = 88
        self.last_config_path = ""
        self.active_runtime = False

    def groups(self):
        names = []
        for name in [n["name"] for n in self.provider_nodes]:
            names.append(M.node_group_name(M.node_key("sub1", name)))
        for name in [n["name"] for n in self.inline_nodes]:
            names.append(M.node_group_name(M.node_key("", name)))
        return names

    def __call__(self, method, path, body=None, timeout=20):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/providers/proxies":
            return {"providers": {"sub1": {"name": "sub1", "proxies": self.provider_nodes}}}
        if method == "GET" and path == "/proxies":
            proxies = {
                "DIRECT": {"name": "DIRECT", "type": "Direct"},
                "REJECT": {"name": "REJECT", "type": "Reject"},
                "Proxy": {"name": "Proxy", "type": "Selector"},
            }
            for item in self.inline_nodes:
                proxies[item["name"]] = dict(item)
            if self.active_runtime:
                for name in self.groups():
                    proxies[name] = {"name": name, "type": "Selector"}
            return {"proxies": proxies}
        if method == "GET" and path == "/version":
            return {"version": "v1.19.35"}
        if method == "PUT" and path.startswith("/configs"):
            if self.fail_config:
                raise RuntimeError("HTTP 400 Bad Request: bad config")
            self.last_config_path = str((body or {}).get("path") or "")
            self.active_runtime = self.last_config_path.endswith("wb-runtime.yaml")
            return {}
        if method == "GET" and path.startswith("/proxies/") and "/delay?" in path:
            return {"delay": self.delay}
        raise RuntimeError("unexpected api call: %s %s" % (method, path))


# ---------------------------------------------------------------------------
print("[1] extract_nodes: providers + inline, skips control/group types")
proxies_data = {"proxies": {
    "Inline A": {"name": "Inline A", "type": "Shadowsocks"},
    "DIRECT": {"name": "DIRECT", "type": "Direct"},
    "REJECT": {"name": "REJECT", "type": "Reject"},
    "GLOBAL": {"name": "GLOBAL", "type": "Selector"},
    "Proxy": {"name": "Proxy", "type": "Selector"},
    "Auto": {"name": "Auto", "type": "URLTest"},
    "PASS-RULE": {"name": "PASS-RULE", "type": "PassRule"},
}}
providers_data = {"providers": {
    "sub1": {"name": "sub1", "proxies": [
        {"name": "US 01", "type": "Vmess"},
        {"name": "HK 01", "type": "Trojan"},
        {"name": "Inline A", "type": "Vmess"},
    ]},
    "empty": {"name": "empty", "proxies": []},
    "Compat": {"name": "Compat", "vehicleType": "Compatible",
                "proxies": [{"name": "Inline A", "type": "Shadowsocks"}]},
}}
nodes, providers = M.extract_nodes(proxies_data, providers_data)
keys = [n["key"] for n in nodes]
check("provider nodes imported", keys[:3] == ["p:sub1::US 01", "p:sub1::HK 01", "p:sub1::Inline A"], keys)
check("provider list keeps empty provider", providers == ["sub1", "empty"], providers)
check("control/group types skipped", not any(n["name"] in ("DIRECT", "REJECT", "GLOBAL", "Proxy", "Auto", "PASS-RULE") for n in nodes), keys)
check("compatible pseudo-provider skipped", providers == ["sub1", "empty"], providers)
check("inline node imported once via provider dedupe", "i::Inline A" not in keys, keys)
check("type normalized", all(n["type"] for n in nodes), [n["type"] for n in nodes])
check("provider and source labels", nodes[0]["provider"] == "sub1" and nodes[0]["source"] == "sub1", nodes[0])

nodes2, providers2 = M.extract_nodes(
    {"proxies": {"Inline A": {"name": "Inline A", "type": "Shadowsocks"}}}, {})
check("inline-only import", len(nodes2) == 1 and nodes2[0]["key"] == "i::Inline A"
      and nodes2[0]["source"] == "配置内联", nodes2)
check("empty providers tolerated", providers2 == [])

# ---------------------------------------------------------------------------
print()
print("[2] compute_port_map: stable, lowest free, drops unused")
assign = {"u1": "p:sub1::A", "u2": "p:sub1::B", "u3": "p:sub1::A"}
ports = M.compute_port_map(assign, {})
check("two distinct nodes get two ports", sorted(ports.values()) == [17901, 17902], ports)
kept = M.compute_port_map({"u1": "p:sub1::A", "u2": "p:sub1::C"},
                          {"p:sub1::A": 17901, "p:sub1::B": 17902})
check("existing port kept and freed port reused",
      kept == {"p:sub1::A": 17901, "p:sub1::C": 17902}, kept)
check("empty assignments -> empty map", M.compute_port_map({}, {"p:sub1::A": 17901}) == {})

# ---------------------------------------------------------------------------
print()
print("[3] base config: secret reading and runtime config merge")
accounts_dir, shared = make_env("merge")
check("secret read from base config", M.load_secret(accounts_dir) == "abc123", M.load_secret(accounts_dir))
set_env(WB_MIHOMO_SECRET="env-secret")
check("env secret overrides base config", M.load_secret(accounts_dir) == "env-secret")
set_env(WB_MIHOMO_SECRET=UNSET)

nodes = [
    {"key": M.node_key("sub1", "US 01"), "name": "US 01", "type": "VMess", "provider": "sub1", "source": "sub1"},
    {"key": M.node_key("", "Inline A"), "name": "Inline A", "type": "SS", "provider": "", "source": "配置内联"},
]
st = {"enabled": True, "assignments": {"u1": nodes[0]["key"], "u2": nodes[1]["key"]}, "port_map": {}, "node_info": {}}
st["port_map"] = M.compute_port_map(st["assignments"], {})
cfg = M.build_runtime_config(BASE_CONFIG, nodes, st)
g0 = M.node_group_name(nodes[0]["key"])
g1 = M.node_group_name(nodes[1]["key"])
check("existing base group preserved", "- name: Proxy" in cfg and "MATCH,Proxy" in cfg, cfg)
check("provider node group uses use + filter",
      ('- name: "%s"' % g0) in cfg and 'use:' in cfg and '- "sub1"' in cfg and '"^US 01$"' in cfg, cfg)
check("inline node group uses proxies", ('- name: "%s"' % g1) in cfg and '- "Inline A"' in cfg, cfg)
check("listeners generated for assigned nodes",
      "listeners:" in cfg and "port: 17901" in cfg and "port: 17902" in cfg
      and 'proxy: "%s"' % g0 in cfg and 'proxy: "%s"' % g1 in cfg, cfg)
st_empty = {"enabled": True, "assignments": {}, "port_map": {}, "node_info": {}}
cfg_empty = M.build_runtime_config(BASE_CONFIG, nodes, st_empty)
check("no listener without assignment", "listeners:" not in cfg_empty, cfg_empty)
check("groups still generated for testing all nodes", g0 in cfg_empty and g1 in cfg_empty)

base_empty_sections = "external-controller: 0.0.0.0:19091\nsecret: x\nproxy-groups: []\nlisteners: []\nrules:\n  - MATCH,DIRECT\n"
cfg2 = M.build_runtime_config(base_empty_sections, nodes, st)
check("inline empty sections replaced cleanly",
      "proxy-groups: []" not in cfg2 and "listeners: []" not in cfg2
      and "- name: Proxy" not in cfg2 and g0 in cfg2 and "port: 17901" in cfg2, cfg2)
base_no_sections = "external-controller: 0.0.0.0:19091\nsecret: x\nrules:\n  - MATCH,DIRECT\n"
cfg3 = M.build_runtime_config(base_no_sections, nodes, st)
check("missing sections appended", "proxy-groups:" in cfg3 and "listeners:" in cfg3 and g0 in cfg3, cfg3)

# ---------------------------------------------------------------------------
print()
print("[4] Manager: live import, assign, reload, rollback, legacy migration")
accounts_dir, shared = make_env("manager")
mgr = M.Manager(accounts_dir)
fake = FakeAPI()
mgr.api = fake

ok, err = mgr.save_settings({"enabled": True})
check("enable succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("enabled persisted", state["enabled"] is True, state)
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("runtime config written with all node groups", g0 in runtime and g1 in runtime, runtime[:200])
check("reload call uses runtime path", fake.last_config_path == "/root/.config/mihomo/wb-runtime.yaml", fake.last_config_path)
check("no listeners before assignment", "listeners:" not in runtime, runtime)

ok, err = mgr.assign({"uid-1": nodes[0]["key"]})
check("assign provider node succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("assignment persisted", state["assignments"].get("uid-1") == nodes[0]["key"], state["assignments"])
check("port allocated", state["port_map"].get(nodes[0]["key"]) == 17901, state["port_map"])
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("listener generated for provider node",
      "port: 17901" in runtime and 'proxy: "%s"' % g0 in runtime, runtime)

ok, err = mgr.assign({"uid-2": nodes[1]["key"]})
check("assign inline node succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("second node gets next port", state["port_map"].get(nodes[1]["key"]) == 17902, state["port_map"])
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("inline listener generated", "port: 17902" in runtime and 'proxy: "%s"' % g1 in runtime, runtime)

ok, err = mgr.assign({"uid-1": "p:sub1::missing"})
check("unknown node rejected", not ok and "节点不存在" in err, err)
check("state unchanged after bad assign",
      M.load_state(accounts_dir)["assignments"].get("uid-1") == nodes[0]["key"])

assignments, port_map, labels = M.runtime_proxy_map(accounts_dir)
check("runtime map exposes assignment", assignments.get("uid-1") == nodes[0]["key"], assignments)
check("runtime map exposes port", port_map.get(nodes[0]["key"]) == 17901, port_map)
check("runtime map exposes label", labels.get(nodes[0]["key"]) == "US 01", labels)
check("proxy url uses API host", M.proxy_url(17901) == "http://mihomo:17901", M.proxy_url(17901))

# reload failure rolls state and runtime file back
before_runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
fake.fail_config = True
ok, err = mgr.assign({"uid-3": "p:sub1::HK 01"})
check("failed reload reported", not ok and "重载" in err, err)
check("failed assign rolled back",
      "uid-3" not in M.load_state(accounts_dir)["assignments"],
      M.load_state(accounts_dir)["assignments"])
check("runtime config restored", open(M.runtime_config_path(accounts_dir), encoding="utf-8").read() == before_runtime)
fake.fail_config = False

# node testing
orig_probe = M.probe_proxy_intel
probed = []
M.probe_proxy_intel = lambda url, timeout=12: (probed.append(url) or {
    "ok": True, "exit_ip": "9.9.9.9", "latency_ms": 50, "error": "",
    "intel_ok": True, "country": "美国", "country_code": "US",
    "ip_type": "residential", "isp": "Example", "asn": "AS1",
})
try:
    calls_before = len(fake.calls)
    ok, err, results = mgr.test_nodes(nodes[0]["key"])
    check("node test uses per-node group",
          ok and results and results[0]["delay_ms"] == 88
          and any(g0 in c[1] and "/delay?" in c[1] for c in fake.calls[calls_before:]),
          (ok, err, results, fake.calls[-3:]))
    check("assigned node probes exit info", probed and probed[0] == "http://mihomo:17901", probed)
    state = M.load_state(accounts_dir)
    info = state["node_info"].get(nodes[0]["key"]) or {}
    check("node_info stored by new key",
          info.get("delay_ms") == 88 and info.get("exit_ip") == "9.9.9.9", info)

    ok, err, results = mgr.test_nodes("missing-key")
    check("missing node test rejected", not ok and "节点不存在" in err, err)

    mgr.save_settings({"enabled": True})
    ok, err, results = mgr.test_nodes(None)
    check("test all nodes", ok and len(results) == 3, (ok, err, results))
finally:
    M.probe_proxy_intel = orig_probe

# disable keeps assignments and reloads base config
fake.active_runtime = True
ok, err = mgr.save_settings({"enabled": False})
check("disable succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("disable preserves assignments", state["enabled"] is False
      and state["assignments"].get("uid-1") == nodes[0]["key"], state)
check("disable reloads base config", fake.last_config_path == "/root/.config/mihomo/config.yaml", fake.last_config_path)
check("runtime map empty when disabled", M.runtime_proxy_map(accounts_dir) == ({}, {}, {}))

ok, err = mgr.save_settings({"enabled": True})
check("re-enable succeeds", ok and not err, err)
check("re-enable reloads runtime config", fake.last_config_path.endswith("wb-runtime.yaml"), fake.last_config_path)

# legacy assignment keys remapped by node name
state = M.load_state(accounts_dir)
state["assignments"] = {"uid-old": "sub-88::US 01"}
state["port_map"] = {}
state["node_info"] = {"sub-88::US 01": {"delay_ms": 55, "exit_ip": ""}}
M.save_state(accounts_dir, state)
ok, err = mgr.reload_from_state()
check("reload with legacy keys succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("legacy assignment remapped", state["assignments"].get("uid-old") == nodes[0]["key"], state["assignments"])
check("legacy node_info remapped", (state["node_info"].get(nodes[0]["key"]) or {}).get("delay_ms") == 55, state["node_info"])

# vanished node clears assignment
fake.provider_nodes = [{"name": "HK 01", "type": "Trojan"}]
ok, err = mgr.reload_from_state()
check("reload after node vanished succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("vanished node assignment cleared", "uid-old" not in state["assignments"], state["assignments"])
check("vanished node info cleared", nodes[0]["key"] not in state["node_info"], state["node_info"])
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("vanished node listener removed",
      not ("port: 17901" in runtime and 'proxy: "%s"' % g0 in runtime), runtime)

# view
view = mgr.view()
check("view reports live service", view["api_ok"] and view["running"]
      and view["version"] == "v1.19.35", view)
check("view returns live nodes", len(view["nodes"]) == 2
      and any(n["key"] == nodes[1]["key"] and n["source"] == "配置内联" for n in view["nodes"]),
      view["nodes"])
check("view exposes providers", view["providers"] == ["sub1"], view["providers"])
check("view has no binary/subscriptions fields",
      "binary" not in view and "subscriptions" not in view, list(view.keys()))


def boom_api(method, path, body=None, timeout=20):
    raise RuntimeError("connection refused")


M.save_state(accounts_dir, {
    "enabled": True, "assignments": {"uid-keep": "p:sub1::HK 01"},
    "port_map": {"p:sub1::HK 01": 17901}, "node_info": {},
})
mgr.api = boom_api
view = mgr.view()
check("unreachable view still works",
      view["api_ok"] is False and "不可达" in view.get("error", "")
      and view["nodes"] == [] and view["assignments"].get("uid-keep") == "p:sub1::HK 01",
      (view.get("error"), view.get("assignments")))
ok, err = mgr.assign({"uid-9": nodes[1]["key"]})
check("assign reports unreachable service", not ok and "不可达" in err, err)

# ---------------------------------------------------------------------------
print()
print("[5] Account pool resolves proxy from mihomo state")
d3 = new_dir("pool")
M.save_state(d3, {
    "enabled": True,
    "assignments": {"uid-a": "p:sub1::US 01"},
    "port_map": {"p:sub1::US 01": 17901},
    "node_info": {},
})
with open(os.path.join(d3, "uid-a.json"), "w", encoding="utf-8") as fh:
    json.dump({"uid": "uid-a", "nickname": "a", "domain": "www.workbuddy.ai",
               "realm": "intl", "accessToken": "", "proxy": "http://legacy:1"}, fh)
with open(os.path.join(d3, "uid-b.json"), "w", encoding="utf-8") as fh:
    json.dump({"uid": "uid-b", "nickname": "b", "domain": "www.workbuddy.ai",
               "realm": "intl", "accessToken": "", "proxy": "http://legacy:2"}, fh)
pool = wb_accounts.AccountPool(d3)
pool.load()
a = pool.get("uid-a")
b = pool.get("uid-b")
check("assigned account uses standalone mihomo host", a.proxy == "http://mihomo:17901", a.proxy)
check("assigned account exposes node label", a.proxy_node == "US 01", a.proxy_node)
pub = a.public()
check("public has proxyNode, no proxySlot",
      pub.get("proxyNode") == "US 01" and "proxySlot" not in pub, pub.get("proxyNode"))
check("unassigned account falls back to legacy", b.proxy == "http://legacy:2", b.proxy)
check("unassigned account node empty", b.proxy_node == "")
M.save_state(d3, {"enabled": False, "assignments": {"uid-a": "p:sub1::US 01"},
                  "port_map": {"p:sub1::US 01": 17901}, "node_info": {}})
pool.apply_mihomo_proxies()
check("disabled proxy falls back to legacy", a.proxy == "http://legacy:1", a.proxy)

# ---------------------------------------------------------------------------
print()
print("[6] log_tail")
os.makedirs(M.data_dir(d3), exist_ok=True)
with open(M.log_path(d3), "w", encoding="utf-8") as fh:
    fh.write("\n".join("line-%d" % i for i in range(300)))
tail = M.log_tail(d3, limit=5)
check("tail keeps last lines", tail.splitlines() == ["line-295", "line-296", "line-297", "line-298", "line-299"], tail)
check("missing log returns empty", M.log_tail(new_dir("nolog")) == "")

restore_env()
shutil.rmtree(TMP, ignore_errors=True)
print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
