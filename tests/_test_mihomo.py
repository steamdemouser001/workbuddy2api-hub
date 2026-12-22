"""Deterministic tests for the built-in mihomo manager (no network, no real binary).

Covers subscription detection/parsing, config generation, port mapping,
assignment persistence, rollback on reload failure, node tests, and how the
account pool resolves its runtime proxy from the mihomo state.
"""

import base64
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


def new_dir(name):
    path = os.path.join(TMP, name)
    os.makedirs(path, exist_ok=True)
    return path


def fake_manager(accounts_dir):
    mgr = M.Manager(accounts_dir)
    mgr.is_running = lambda: True
    mgr._reload_running = lambda: True
    mgr._sync_provider_nodes = lambda state: None
    return mgr


# ---------------------------------------------------------------------------
print("[1] parse_subscription: Clash YAML, V2Ray base64, errors")
fmt, nodes, err = M.parse_subscription("proxies:\n  - name: a\n    type: ss\n")
check("Clash YAML detected", fmt == "clash" and nodes == [] and not err, (fmt, err))
fmt, nodes, err = M.parse_subscription("proxies: []\n")
check("empty proxies list is still Clash", fmt == "clash" and not err, (fmt, err))
fmt, nodes, err = M.parse_subscription("<html>blocked</html>")
check("HTML page rejected", fmt == "" and "HTML" in err, err)
fmt, nodes, err = M.parse_subscription("not a subscription")
check("garbage rejected", fmt == "" and err, err)

ss = "ss://" + base64.b64encode(b"aes-128-gcm:pass").decode() + "@1.2.3.4:443#HK%2001"
vmess_obj = {"v": "2", "ps": "US 01", "add": "5.6.7.8", "port": "443",
             "id": "11111111-1111-1111-1111-111111111111", "aid": "0",
             "net": "ws", "host": "cdn.example.com", "path": "/ws", "tls": "tls"}
vmess = "vmess://" + base64.b64encode(json.dumps(vmess_obj).encode()).decode()
blob = base64.b64encode((ss + "\n" + vmess + "\n").encode()).decode()
fmt, nodes, err = M.parse_subscription(blob)
check("V2Ray base64 detected", fmt == "v2ray" and not err, (fmt, err))
check("both nodes parsed", len(nodes) == 2, len(nodes))
names = sorted(n["name"] for n in nodes)
check("node names kept", names == ["HK 01", "US 01"], names)
vm = [n for n in nodes if n["name"] == "US 01"][0]
check("vmess fields converted",
      vm["type"] == "vmess" and vm["server"] == "5.6.7.8" and vm["tls"] is True
      and vm.get("ws-opts", {}).get("path") == "/ws"
      and vm.get("ws-opts", {}).get("headers", {}).get("Host") == "cdn.example.com",
      vm)

# ---------------------------------------------------------------------------
print()
print("[2] compute_port_map: stable, lowest free, drops unused")
assign = {"u1": "sub-1::A", "u2": "sub-1::B", "u3": "sub-1::A"}
ports = M.compute_port_map(assign, {})
check("two distinct nodes get two ports", sorted(ports.values()) == [17901, 17902], ports)
kept = M.compute_port_map({"u1": "sub-1::A", "u2": "sub-1::C"},
                          {"sub-1::A": 17901, "sub-1::B": 17902})
check("existing port kept and freed port reused",
      kept == {"sub-1::A": 17901, "sub-1::C": 17902}, kept)
check("empty assignments -> empty map", M.compute_port_map({}, {"sub-1::A": 17901}) == {})

# ---------------------------------------------------------------------------
print()
print("[3] Manager.save_settings: V2Ray subscription, config, assignment")
d = new_dir("v2ray")
mgr = fake_manager(d)
orig_fetch = M.fetch_url
orig_validate = M.validate_config
orig_binary = M.find_binary
orig_probe = M.probe_proxy_intel
M.fetch_url = lambda url, timeout=20: blob
M.validate_config = lambda accounts_dir, text, binary: (True, "ok")
M.find_binary = lambda: "/fake/mihomo"
try:
    ok, err = mgr.save_settings({
        "enabled": True,
        "subscriptions": [{"name": "机场A", "url": "https://sub.example/x",
                           "enabled": True, "interval_min": 30}],
    })
    check("save_settings succeeds", ok and not err, err)
    state = M.load_state(d)
    check("one subscription stored", len(state["subscriptions"]) == 1, state)
    sub = state["subscriptions"][0]
    check("v2ray format + 2 nodes", sub["format"] == "v2ray" and len(sub["nodes"]) == 2, sub)
    check("interval kept", sub["interval_min"] == 30, sub["interval_min"])
    config = open(M.config_path(d), encoding="utf-8").read()
    check("inline proxies in config", "proxies:" in config and "sub-1::US 01" in config, config[:200])
    check("no listeners before assignment", "listeners:" not in config, config)
    key = M.node_key(sub["id"], "US 01")
    ok, err = mgr.assign({"uid-1": key})
    check("assign succeeds", ok and not err, err)
    state = M.load_state(d)
    check("assignment persisted", state["assignments"].get("uid-1") == key, state["assignments"])
    check("port allocated", state["port_map"].get(key) == 17901, state["port_map"])
    config = open(M.config_path(d), encoding="utf-8").read()
    gname = M.node_group_name(key)
    check("listener generated", 'port: 17901' in config and gname in config, config)
    check("group selects inline proxy", gname in config and '- "sub-1::US 01"' in config, config)

    ok, err = mgr.assign({"uid-1": "sub-1::missing"})
    check("unknown node rejected", not ok and "节点不存在" in err, err)
    check("state unchanged after bad assign",
          M.load_state(d)["assignments"].get("uid-1") == key)

    # runtime map for the account pool
    assignments, port_map, labels = M.runtime_proxy_map(d)
    check("runtime map exposes assignment", assignments.get("uid-1") == key, assignments)
    check("runtime map exposes port", port_map.get(key) == 17901, port_map)
    check("runtime map exposes label", labels.get(key) == "US 01", labels)

    # rollback when reload fails
    mgr._reload_running = lambda: False
    mgr._last_error = "reload boom"
    ok, err = mgr.assign({"uid-2": key})
    check("failed reload reported", not ok and "reload boom" in err, err)
    check("failed assign rolled back",
          M.load_state(d)["assignments"] == {"uid-1": key},
          M.load_state(d)["assignments"])
    check("config restored",
          'port: 17901' in open(M.config_path(d), encoding="utf-8").read()
          and 'port: 17902' not in open(M.config_path(d), encoding="utf-8").read())
    mgr._reload_running = lambda: True

    # removing the subscription clears assignments and listeners
    ok, err = mgr.save_settings({"subscriptions": []})
    check("subscription removal succeeds", ok and not err, err)
    state = M.load_state(d)
    check("assignment cleared with subscription", state["assignments"] == {}, state["assignments"])
    check("no listener after removal",
          "listeners:" not in open(M.config_path(d), encoding="utf-8").read())

    # disabled mihomo -> runtime map empty
    mgr.save_settings({"enabled": False})
    check("runtime map empty when disabled", M.runtime_proxy_map(d) == ({}, {}, {}))
finally:
    M.fetch_url = orig_fetch
    M.validate_config = orig_validate
    M.find_binary = orig_binary
    M.probe_proxy_intel = orig_probe

# ---------------------------------------------------------------------------
print()
print("[4] Clash subscription: provider file + provider group")
d2 = new_dir("clash")
mgr2 = fake_manager(d2)
clash_text = "proxies:\n  - name: US 01\n    type: ss\n    server: 1.1.1.1\n    port: 443\n    cipher: aes-128-gcm\n    password: x\n"
M.fetch_url = lambda url, timeout=20: clash_text
M.validate_config = lambda accounts_dir, text, binary: (True, "ok")
M.find_binary = lambda: "/fake/mihomo"
try:
    ok, err = mgr2.save_settings({
        "enabled": True,
        "subscriptions": [{"name": "ClashA", "url": "https://sub.example/clash"}],
    })
    check("clash save succeeds", ok and not err, err)
    state = M.load_state(d2)
    sub = state["subscriptions"][0]
    check("clash format stored", sub["format"] == "clash", sub)
    pfile = os.path.join(M.provider_dir(d2), sub["id"] + ".yaml")
    check("provider file written", os.path.isfile(pfile))
    config = open(M.config_path(d2), encoding="utf-8").read()
    check("proxy-providers in config", "proxy-providers:" in config and "providers/%s.yaml" % sub["id"] in config, config[:400])
    check("provider interval is gateway-driven", "interval: %d" % M.PROVIDER_INTERVAL_SEC in config)

    # provider nodes appear via API, then assignment uses a filter group
    state["subscriptions"][0]["nodes"] = [{
        "key": M.node_key(sub["id"], "US 01"), "name": "US 01", "type": "SS"}]
    M.save_state(d2, state)
    calls = []
    def fake_api(method, path, body=None, timeout=20):
        calls.append(path)
        return {"delay": 88}
    mgr2.api = fake_api
    key = M.node_key(sub["id"], "US 01")
    ok, err = mgr2.assign({"uid-c": key})
    check("clash node assign succeeds", ok and not err, err)
    config = open(M.config_path(d2), encoding="utf-8").read()
    gname = M.node_group_name(key)
    check("provider group uses use + filter",
          gname in config and "use:" in config and "filter:" in config and "US 01" in config, config)
    check("no DIRECT fallback in provider group", "- DIRECT" not in config, config)

    ok, err, results = mgr2.test_nodes(key)
    check("node test uses per-node group",
          ok and results and results[0]["delay_ms"] == 88
          and calls and gname in calls[-1], (ok, err, results, calls))
finally:
    M.fetch_url = orig_fetch
    M.validate_config = orig_validate
    M.find_binary = orig_binary
    M.probe_proxy_intel = orig_probe

# ---------------------------------------------------------------------------
print()
print("[5] Account pool resolves proxy from mihomo state")
d3 = new_dir("pool")
M.save_state(d3, {
    "enabled": True, "seq": 1,
    "subscriptions": [{
        "id": "sub-1", "name": "A", "url": "https://x", "enabled": True,
        "format": "v2ray", "updated_at": 1,
        "nodes": [{"key": "sub-1::US 01", "name": "US 01", "type": "SS"}],
    }],
    "assignments": {"uid-a": "sub-1::US 01"},
    "port_map": {"sub-1::US 01": 17901},
    "node_info": {},
})
with open(os.path.join(d3, "uid-a.json"), "w", encoding="utf-8") as fh:
    json.dump({"uid": "uid-a", "nickname": "a", "domain": "www.workbuddy.ai",
               "realm": "intl", "accessToken": "", "proxy": "http://legacy:1"}, fh)
with open(os.path.join(d3, "uid-b.json"), "w", encoding="utf-8") as fh:
    json.dump({"uid": "uid-b", "nickname": "b", "domain": "www.workbuddy.ai",
               "realm": "intl", "accessToken": "", "proxy": "http://legacy:2"}, fh)
M.find_binary = lambda: "/fake/mihomo"
try:
    pool = wb_accounts.AccountPool(d3)
    pool.load()
    a = pool.get("uid-a")
    b = pool.get("uid-b")
    check("assigned account uses local listener", a.proxy == "http://127.0.0.1:17901", a.proxy)
    check("assigned account exposes node label", a.proxy_node == "US 01", a.proxy_node)
    pub = a.public()
    check("public has proxyNode, no proxySlot",
          pub.get("proxyNode") == "US 01" and "proxySlot" not in pub, pub.get("proxyNode"))
    check("unassigned account falls back to legacy", b.proxy == "http://legacy:2", b.proxy)
    check("unassigned account node empty", b.proxy_node == "")
    M.find_binary = lambda: ""
    pool.apply_mihomo_proxies()
    check("missing binary falls back to legacy", a.proxy == "http://legacy:1", a.proxy)
finally:
    M.find_binary = orig_binary

# ---------------------------------------------------------------------------
print()
print("[6] log_tail")
os.makedirs(M.data_dir(d3), exist_ok=True)
with open(M.log_path(d3), "w", encoding="utf-8") as fh:
    fh.write("\n".join("line-%d" % i for i in range(300)))
tail = M.log_tail(d3, limit=5)
check("tail keeps last lines", tail.splitlines() == ["line-295", "line-296", "line-297", "line-298", "line-299"], tail)
check("missing log returns empty", M.log_tail(new_dir("nolog")) == "")

shutil.rmtree(TMP, ignore_errors=True)
print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
