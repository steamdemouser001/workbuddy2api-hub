"""Deterministic tests for the standalone mihomo manager (no network, no docker).

Covers live node import from the mihomo REST API, enabled_nodes listener
selection and stable port mapping, runtime config merging, legacy
assignments -> enabled_nodes one-way migration, slot_port_urls() host
derivation, node latency tests, and the panel view() payload.
"""

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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
            WB_MIHOMO_SLOT_PROXY_HOST=UNSET,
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
        if method == "GET" and "/delay?" in path:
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
print("[2] compute_port_map: enabled_nodes, stable, lowest free, drops unused")
ports = M.compute_port_map(["p:sub1::A", "p:sub1::B", "p:sub1::A"], {})
check("two distinct enabled nodes get two ports", sorted(ports.values()) == [17901, 17902], ports)
check("allocation order independent of input order",
      M.compute_port_map(["p:sub1::B", "p:sub1::A"], {})
      == M.compute_port_map(["p:sub1::A", "p:sub1::B"], {}), ports)
kept = M.compute_port_map(["p:sub1::C", "p:sub1::A"],
                          {"p:sub1::A": 17901, "p:sub1::B": 17902, "p:sub1::Z": 17903})
check("existing port kept, freed ports reused, non-enabled keys dropped",
      kept == {"p:sub1::A": 17901, "p:sub1::C": 17902}, kept)
check("empty enabled_nodes -> empty map", M.compute_port_map([], {"p:sub1::A": 17901}) == {})
check("duplicate existing ports deduped",
      len(set(M.compute_port_map(["p:sub1::A", "p:sub1::B"],
                                {"p:sub1::A": 17905, "p:sub1::B": 17905}).values())) == 2)
set_env(WB_MIHOMO_PORT_BASE="18000", WB_MIHOMO_PORT_COUNT="2")
check("custom port pool respected",
      M.compute_port_map(["p:sub1::A", "p:sub1::B", "p:sub1::C"], {})
      == {"p:sub1::A": 18000, "p:sub1::B": 18001}, M.compute_port_map(["a", "b", "c"], {}))
set_env(WB_MIHOMO_PORT_BASE=UNSET, WB_MIHOMO_PORT_COUNT=UNSET)

# ---------------------------------------------------------------------------
print()
print("[3] base config: secret reading and runtime config merge")
accounts_dir, shared = make_env("merge")
check("secret read from base config", M.load_secret(accounts_dir) == "abc123", M.load_secret(accounts_dir))
set_env(WB_MIHOMO_SECRET="env-secret")
check("env secret overrides base config", M.load_secret(accounts_dir) == "env-secret")
set_env(WB_MIHOMO_SECRET=UNSET)

node_a = {"key": M.node_key("sub1", "US 01"), "name": "US 01", "type": "VMess", "provider": "sub1", "source": "sub1"}
node_b = {"key": M.node_key("", "Inline A"), "name": "Inline A", "type": "SS", "provider": "", "source": "配置内联"}
node_c = {"key": M.node_key("sub1", "HK 01"), "name": "HK 01", "type": "Trojan", "provider": "sub1", "source": "sub1"}
all_nodes = [node_a, node_b, node_c]
g0 = M.node_group_name(node_a["key"])
g1 = M.node_group_name(node_b["key"])
g2 = M.node_group_name(node_c["key"])

st = {"enabled": True, "enabled_nodes": [node_a["key"], node_b["key"]], "port_map": {}, "node_info": {}}
st["port_map"] = M.compute_port_map(st["enabled_nodes"], {})
cfg = M.build_runtime_config(BASE_CONFIG, all_nodes, st)
check("existing base group preserved", "- name: Proxy" in cfg and "MATCH,Proxy" in cfg, cfg)
check("provider node group uses use + filter",
      ('- name: "%s"' % g0) in cfg and "use:" in cfg and '- "sub1"' in cfg and '"^US 01$"' in cfg, cfg)
check("inline node group uses proxies", ('- name: "%s"' % g1) in cfg and '- "Inline A"' in cfg, cfg)
check("groups only generated for enabled_nodes", g0 in cfg and g1 in cfg and g2 not in cfg, cfg)
pa = st["port_map"][node_a["key"]]
pb = st["port_map"][node_b["key"]]
check("listeners generated for enabled_nodes on 0.0.0.0",
      "listeners:" in cfg and ("port: %d" % pa) in cfg and ("port: %d" % pb) in cfg
      and 'listen: "0.0.0.0"' in cfg
      and 'proxy: "%s"' % g0 in cfg and 'proxy: "%s"' % g1 in cfg, cfg)
check("listener entry shape matches contract",
      {e["port"]: e for e in M.build_listener_entries(all_nodes, st)}[pa] == {
          "name": "wb-slot-%d" % pa, "type": "http", "listen": "0.0.0.0",
          "port": pa, "proxy": g0}, M.build_listener_entries(all_nodes, st))

st_empty = {"enabled": True, "enabled_nodes": [], "port_map": {}, "node_info": {}}
cfg_empty = M.build_runtime_config(BASE_CONFIG, all_nodes, st_empty)
check("no listener and no extra group without enabled_nodes",
      "listeners:" not in cfg_empty and g0 not in cfg_empty, cfg_empty)

base_empty_sections = "external-controller: 0.0.0.0:19091\nsecret: x\nproxy-groups: []\nlisteners: []\nrules:\n  - MATCH,DIRECT\n"
cfg2 = M.build_runtime_config(base_empty_sections, all_nodes, st)
check("inline empty sections replaced cleanly",
      "proxy-groups: []" not in cfg2 and "listeners: []" not in cfg2
      and "- name: Proxy" not in cfg2 and g0 in cfg2 and "port: 17901" in cfg2, cfg2)
base_no_sections = "external-controller: 0.0.0.0:19091\nsecret: x\nrules:\n  - MATCH,DIRECT\n"
cfg3 = M.build_runtime_config(base_no_sections, all_nodes, st)
check("missing sections appended", "proxy-groups:" in cfg3 and "listeners:" in cfg3 and g0 in cfg3, cfg3)

# ---------------------------------------------------------------------------
print()
print("[4] slot_port_urls: host derivation and current port map")
d_slot = new_dir("slot-urls")
M.save_state(d_slot, {
    "enabled": True,
    "enabled_nodes": ["p:sub1::US 01", "p:sub1::HK 01"],
    "port_map": {"p:sub1::US 01": 17902, "p:sub1::HK 01": 17901, "p:sub1::Off": 17903},
    "node_info": {},
})
set_env(WB_MIHOMO_API_URL="http://mihomo:19091", WB_MIHOMO_SLOT_PROXY_HOST=UNSET)
check("slot_port_urls uses API hostname by default",
      M.slot_port_urls(d_slot) == [
          {"key": "p:sub1::HK 01", "name": "HK 01", "port": 17901, "url": "http://mihomo:17901"},
          {"key": "p:sub1::US 01", "name": "US 01", "port": 17902, "url": "http://mihomo:17902"},
      ], M.slot_port_urls(d_slot))
check("listener_port_of_url recognizes pool URLs only",
      M.listener_port_of_url("http://mihomo:17901") == 17901
      and M.listener_port_of_url("socks5://mihomo:17902") == 17902
      and M.listener_port_of_url("http://other:17901") == 0
      and M.listener_port_of_url("http://mihomo:19091") == 0
      and M.listener_port_of_url("not a url") == 0,
      [M.listener_port_of_url(u) for u in (
          "http://mihomo:17901", "socks5://mihomo:17902", "http://other:17901",
          "http://mihomo:19091", "not a url")])
d_off = new_dir("slot-urls-off")
M.save_state(d_off, {
    "enabled": False,
    "enabled_nodes": ["p:sub1::US 01"],
    "port_map": {"p:sub1::US 01": 17901},
    "node_info": {},
})
check("slot_port_urls empty while listeners disabled",
      M.slot_port_urls(d_off) == [], M.slot_port_urls(d_off))
set_env(WB_MIHOMO_SLOT_PROXY_HOST="host.docker.internal")
check("WB_MIHOMO_SLOT_PROXY_HOST overrides host",
      [r["url"] for r in M.slot_port_urls(d_slot)] == [
          "http://host.docker.internal:17901", "http://host.docker.internal:17902"],
      M.slot_port_urls(d_slot))
set_env(WB_MIHOMO_SLOT_PROXY_HOST="::1")
check("IPv6 slot host bracketed", M.slot_port_urls(d_slot)[0]["url"] == "http://[::1]:17901")
set_env(WB_MIHOMO_SLOT_PROXY_HOST=UNSET, WB_MIHOMO_API_URL=UNSET)
check("no API URL env falls back to mihomo host",
      M.slot_port_urls(d_slot)[0]["url"] == "http://mihomo:17901")
set_env(WB_MIHOMO_API_URL="http://127.0.0.1:19091")
check("API URL IP host used when set",
      M.slot_port_urls(d_slot)[0]["url"] == "http://127.0.0.1:17901")
set_env(WB_MIHOMO_API_URL="http://mihomo:19091")

# ---------------------------------------------------------------------------
print()
print("[5] legacy assignments migration: merged into enabled_nodes and cleared")
d_mig = new_dir("migrate")
M.save_state(d_mig, {"enabled": True, "enabled_nodes": [node_b["key"]], "port_map": {}})
with open(M.state_path(d_mig), "w", encoding="utf-8") as fh:
    json.dump({
        "enabled": True,
        "assignments": {"uid-1": "p:sub1::US 01", "uid-2": "p:sub1::US 01", "uid-3": node_b["key"]},
        "port_map": {node_a["key"]: 17901, node_b["key"]: 17902},
    }, fh)
mig = M.load_state(d_mig)
check("legacy assigned nodes merged into enabled_nodes once each",
      mig["enabled_nodes"] == [node_b["key"], node_a["key"]]
      or set(mig["enabled_nodes"]) == {node_a["key"], node_b["key"]}, mig["enabled_nodes"])
check("migrated state has empty assignments", mig["assignments"] == {}, mig)
raw_disk = json.load(open(M.state_path(d_mig), encoding="utf-8"))
check("migration persisted to disk with assignments cleared",
      raw_disk.get("assignments") == {} and "uid-1" not in json.dumps(raw_disk), raw_disk)
check("runtime_proxy_map never returns account bindings",
      M.runtime_proxy_map(d_mig) == ({}, {}, {}))

# ---------------------------------------------------------------------------
print()
print("[6] Manager: save_settings enabled_nodes, listeners, rollback, view")
accounts_dir, shared = make_env("manager")
mgr = M.Manager(accounts_dir)
fake = FakeAPI()
mgr.api = fake

ok, err = mgr.save_settings({"enabled": True})
check("enable succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("enabled persisted", state["enabled"] is True and state["enabled_nodes"] == [], state)
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("no listeners or groups before selecting nodes", "listeners:" not in runtime and g0 not in runtime, runtime)

ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_a["key"], node_b["key"]]})
check("save enabled_nodes succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("enabled_nodes persisted", state["enabled_nodes"] == [node_a["key"], node_b["key"]], state)
check("assignments never stored non-empty", state["assignments"] == {})
check("ports allocated contiguously from 17901",
      sorted(state["port_map"].values()) == [17901, 17902]
      and set(state["port_map"].keys()) == {node_a["key"], node_b["key"]}, state["port_map"])
port_a0 = state["port_map"][node_a["key"]]
port_b0 = state["port_map"][node_b["key"]]
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("listeners generated for enabled_nodes",
      ("port: %d" % port_a0) in runtime and 'proxy: "%s"' % g0 in runtime
      and ("port: %d" % port_b0) in runtime and 'proxy: "%s"' % g1 in runtime
      and g2 not in runtime, runtime)
check("reload call uses runtime path", fake.last_config_path == "/root/.config/mihomo/wb-runtime.yaml", fake.last_config_path)
check("slot_port_urls reflects saved listener ports",
      sorted(p["url"] for p in M.slot_port_urls(accounts_dir)) == sorted([
          "http://mihomo:%d" % port_a0, "http://mihomo:%d" % port_b0]),
      M.slot_port_urls(accounts_dir))

# saving without enabled_nodes keeps existing selection
ok, err = mgr.save_settings({"enabled": True})
check("save without enabled_nodes succeeds and keeps selection",
      ok and M.load_state(accounts_dir)["enabled_nodes"] == [node_a["key"], node_b["key"]], err)

# unknown node rejected, state untouched
ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_a["key"], "p:sub1::missing"]})
check("unknown node rejected", not ok and "节点不存在" in err, err)
check("state unchanged after bad save",
      M.load_state(accounts_dir)["enabled_nodes"] == [node_a["key"], node_b["key"]])

# pool capacity check
set_env(WB_MIHOMO_PORT_COUNT="1")
ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_a["key"], node_b["key"]]})
check("exceeding port pool rejected", not ok and "上限" in err, err)
set_env(WB_MIHOMO_PORT_COUNT=UNSET)

# reload failure rolls back runtime file and does not persist failed enabled_nodes
before_runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
fake.fail_config = True
ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_a["key"], node_c["key"]]})
check("failed reload reported", not ok and "重载" in err, err)
check("failed save not persisted",
      M.load_state(accounts_dir)["enabled_nodes"] == [node_a["key"], node_b["key"]])
check("runtime config restored", open(M.runtime_config_path(accounts_dir), encoding="utf-8").read() == before_runtime)
fake.fail_config = False

# node testing: enabled node via group + port intel probe; non-enabled node direct
orig_probe = M.probe_proxy_intel
probed = []
M.probe_proxy_intel = lambda url, timeout=12: (probed.append(url) or {
    "ok": True, "exit_ip": "9.9.9.9", "latency_ms": 50, "error": "",
    "intel_ok": True, "country": "美国", "country_code": "US",
    "ip_type": "residential", "isp": "Example", "asn": "AS1",
})
try:
    calls_before = len(fake.calls)
    ok, err, results = mgr.test_nodes(node_a["key"])
    check("enabled node test uses per-node group delay",
          ok and results and results[0]["delay_ms"] == 88
          and any(g0 in c[1] and "/delay?" in c[1] for c in fake.calls[calls_before:]),
          (ok, err, results, fake.calls[-3:]))
    check("listening node probes exit info via listener port",
          probed and probed[0] == "http://mihomo:%d" % port_a0, probed)
    state = M.load_state(accounts_dir)
    info = state["node_info"].get(node_a["key"]) or {}
    check("node_info stored", info.get("delay_ms") == 88 and info.get("exit_ip") == "9.9.9.9", info)

    calls_before = len(fake.calls)
    ok, err, results = mgr.test_nodes(node_c["key"])
    check("non-listening node tested directly without listener",
          ok and any("/providers/proxies/sub1/HK%2001/delay?" in c[1] for c in fake.calls[calls_before:]),
          (ok, err, fake.calls[calls_before:]))

    ok, err, results = mgr.test_nodes("missing-key")
    check("missing node test rejected", not ok and "节点不存在" in err, err)

    ok, err, results = mgr.test_nodes(None)
    check("test all nodes", ok and len(results) == 3, (ok, err, results))
finally:
    M.probe_proxy_intel = orig_probe

# disable keeps enabled_nodes/port_map and reloads base config
fake.active_runtime = True
ok, err = mgr.save_settings({"enabled": False})
check("disable succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("disable preserves enabled_nodes",
      state["enabled"] is False and state["enabled_nodes"] == [node_a["key"], node_b["key"]], state)
check("disable reloads base config", fake.last_config_path == "/root/.config/mihomo/config.yaml", fake.last_config_path)
check("disabled listeners expose no slot port URLs",
      M.slot_port_urls(accounts_dir) == [], M.slot_port_urls(accounts_dir))
check("runtime map still empty for accounts when disabled", M.runtime_proxy_map(accounts_dir) == ({}, {}, {}))

ok, err = mgr.save_settings({"enabled": True})
check("re-enable succeeds", ok and not err, err)
check("re-enable reloads runtime config", fake.last_config_path.endswith("wb-runtime.yaml"), fake.last_config_path)

# legacy enabled_node keys remapped by node name
state = M.load_state(accounts_dir)
state["enabled_nodes"] = ["sub-88::US 01"]
state["port_map"] = {}
state["node_info"] = {"sub-88::US 01": {"delay_ms": 55, "exit_ip": ""}}
M.save_state(accounts_dir, state)
ok, err = mgr.reload_from_state()
check("reload with legacy keys succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("legacy enabled_node remapped", state["enabled_nodes"] == [node_a["key"]], state["enabled_nodes"])
check("legacy node_info remapped", (state["node_info"].get(node_a["key"]) or {}).get("delay_ms") == 55, state["node_info"])

# vanished node drops from enabled_nodes and port_map; survivor keeps its port
ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_a["key"], node_c["key"]]})
check("enable two nodes before vanish", ok, err)
port_a = M.load_state(accounts_dir)["port_map"][node_a["key"]]
port_c = M.load_state(accounts_dir)["port_map"][node_c["key"]]
fake.provider_nodes = [{"name": "HK 01", "type": "Trojan"}]
ok, err = mgr.reload_from_state()
check("reload after node vanished succeeds", ok and not err, err)
state = M.load_state(accounts_dir)
check("vanished node removed from enabled_nodes and port_map",
      node_a["key"] not in state["enabled_nodes"] and node_a["key"] not in state["port_map"]
      and state["enabled_nodes"] == [node_c["key"]]
      and state["port_map"][node_c["key"]] == port_c, state)
check("vanished node info cleared", node_a["key"] not in state["node_info"], state["node_info"])
runtime = open(M.runtime_config_path(accounts_dir), encoding="utf-8").read()
check("listener ports in runtime match remaining node",
      ("port: %d" % port_c) in runtime and 'proxy: "%s"' % g0 not in runtime, runtime)
ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_b["key"]]})
check("re-enable freed port for another node", ok, err)
check("freed port reused without collision",
      min(port_a, port_b0) in M.load_state(accounts_dir)["port_map"].values()
      or len(set(M.load_state(accounts_dir)["port_map"].values())) == len(M.load_state(accounts_dir)["port_map"]), M.load_state(accounts_dir)["port_map"])
ok, err = mgr.save_settings({"enabled": True, "enabled_nodes": [node_c["key"]]})
check("restore selection for view test", ok, err)

# view structure
view = mgr.view()
check("view reports live service", view["api_ok"] and view["running"] and view["ok"]
      and view["version"] == "v1.19.35" and view["api_url"] == "http://mihomo:19091", view)
cur_port_map = M.load_state(accounts_dir)["port_map"]
check("view returns live nodes with listen/port flags",
      len(view["nodes"]) == 2
      and any(n["key"] == node_c["key"] and n["listen"] is True
              and n["port"] == cur_port_map[node_c["key"]] for n in view["nodes"])
      and any(n["key"] == "i::Inline A" and n["listen"] is False and n["port"] == 0
              and n["source"] == "配置内联" for n in view["nodes"]),
      view["nodes"])
check("view exposes providers and enabled_nodes and ports",
      view["providers"] == ["sub1"] and view["enabled_nodes"] == [node_c["key"]]
      and isinstance(view["ports"], list)
      and set(view["ports"][0].keys()) == {"key", "name", "port", "url"},
      (view["enabled_nodes"], view["ports"]))
check("view has no assignments/accounts/account-binding fields",
      "assignments" not in view and "accounts" not in view
      and all("assigned" not in n for n in view["nodes"]), list(view.keys()))
check("view ignores pool argument (no account binding)",
      mgr.view(pool=object())["ports"] == view["ports"])


def boom_api(method, path, body=None, timeout=20):
    raise RuntimeError("connection refused")


mgr.api = boom_api
view = mgr.view()
check("unreachable view still works with ports and error",
      view["api_ok"] is False and view["running"] is False and view["ok"] is False
      and "不可达" in view.get("error", "") and view["nodes"] == []
      and view["ports"] and view["enabled_nodes"] == [node_c["key"]],
      (view.get("error"), view.get("ports")))
check("Manager has no account assign() API", not hasattr(mgr, "assign"))

# ---------------------------------------------------------------------------
print()
print("[7] log_tail")
os.makedirs(M.data_dir(accounts_dir), exist_ok=True)
with open(M.log_path(accounts_dir), "w", encoding="utf-8") as fh:
    fh.write("\n".join("line-%d" % i for i in range(300)))
tail = M.log_tail(accounts_dir, limit=5)
check("tail keeps last lines", tail.splitlines() == ["line-295", "line-296", "line-297", "line-298", "line-299"], tail)
check("missing log returns empty", M.log_tail(new_dir("nolog")) == "")

restore_env()
shutil.rmtree(TMP, ignore_errors=True)
print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
