"""Deterministic tests for proxy-slot definitions and account bindings.

Run with: python tests/_test_proxy_slots.py
No network access; everything lives in a temporary directory tree.
"""

import atexit
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-slots-")
atexit.register(_TMP.cleanup)

import wb_accounts as A  # noqa: E402
import wb_settings as S  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


print("[0] normalize_proxy_url handles http/https/socks5/socks5h and auth")
check("empty -> empty", S.normalize_proxy_url("  ") == "")
check("bare host:port gets http://", S.normalize_proxy_url("127.0.0.1:17901") == "http://127.0.0.1:17901")
check("http url trimmed", S.normalize_proxy_url("  http://mihomo:17901  ") == "http://mihomo:17901")
check("https url kept", S.normalize_proxy_url("HTTPS://Proxy.Local:8443") == "https://Proxy.Local:8443")
check("socks5 scheme lowercased", S.normalize_proxy_url("SOCKS5://127.0.0.1:1080") == "socks5://127.0.0.1:1080")
check("socks5h preserved", S.normalize_proxy_url("socks5h://127.0.0.1:1081") == "socks5h://127.0.0.1:1081")
check("user:pass auth preserved",
      S.normalize_proxy_url("socks5://alice:s3cr3t@127.0.0.1:1080")
      == "socks5://alice:s3cr3t@127.0.0.1:1080")
check("explicit socks5 default port kept",
      S.normalize_proxy_url("socks5://alice:s3cr3t@127.0.0.1:1080")
      == "socks5://alice:s3cr3t@127.0.0.1:1080")
check("omitted port stays omitted",
      S.normalize_proxy_url("socks5://alice:s3cr3t@127.0.0.1")
      == "socks5://alice:s3cr3t@127.0.0.1")
check("special chars in password encoded once",
      S.normalize_proxy_url("http://user:p%40ss%3Aword@127.0.0.1:8080")
      == "http://user:p%40ss%3Aword@127.0.0.1:8080")
check("unsupported scheme rejected", S.normalize_proxy_url("ftp://127.0.0.1:21") == "")
check("missing host rejected", S.normalize_proxy_url("http://") == "")
check("bad port rejected", S.normalize_proxy_url("http://127.0.0.1:99999") == "")
check("trailing path/query stripped",
      S.normalize_proxy_url("socks5://user:pass@127.0.0.1:1080/some/path?x=1")
      == "socks5://user:pass@127.0.0.1:1080")

print()
print("[1] proxy_slots: empty by default, cleaned on read")
d = os.path.join(_TMP.name, "default")
check("no key -> empty list", S.proxy_slots(d) == [])

S.save(
    d,
    {
        "proxy_slots": [
            {"id": "slot-1", "name": "槽 1", "url": "http://a:17901", "enabled": True},
            {"id": "", "name": "auto", "url": "socks5://b:1080"},
            {"id": "slot-2", "url": "  "},
            {"id": "slot-3", "name": "", "url": "socks5h://c:1081", "enabled": False},
            "junk",
        ]
    },
)
slots = S.proxy_slots(d)
check(
    "junk/empty-url entries dropped",
    [s["url"] for s in slots] == ["http://a:17901", "socks5://b:1080", "socks5h://c:1081"],
    slots,
)
check("blank id auto-assigned", slots[1]["id"] == "slot-2", slots[1]["id"])
check("missing enabled defaults True", slots[1]["enabled"] is True)
check("name preserved when present", slots[1]["name"] == "auto", slots[1]["name"])
check("a blank name stays blank", slots[2]["name"] == "", slots[2]["name"])
check("enabled False preserved", slots[2]["enabled"] is False)

print()
print("[2] set_proxy_slots: assigns ids, dedupes, persists")
saved = S.set_proxy_slots(
    d,
    [
        {"name": "one", "url": "http://x:17901"},
        {"name": "two", "url": "socks5://x:1080"},
        {"name": "dup", "url": "http://x:17901"},
    ],
)
check("two unique slots kept", len(saved) == 2, saved)
check("ids auto-assigned", all(s["id"].startswith("slot-") for s in saved), saved)
check("ids unique", len({s["id"] for s in saved}) == 2, saved)
again = S.proxy_slots(d)
check("persisted and reloaded",
      [s["url"] for s in again] == ["http://x:17901", "socks5://x:1080"], again)

print()
print("[3] new ids never collide with existing ones")
saved2 = S.set_proxy_slots(d, again + [{"name": "three", "url": "http://x:17903"}])
ids = [s["id"] for s in saved2]
check("existing ids stable", ids[0] == again[0]["id"] and ids[1] == again[1]["id"], ids)
check("new id is fresh", len(set(ids)) == 3, ids)
check("finds by id", (S.find_proxy_slot(d, saved2[0]["id"]) or {}).get("url") == "http://x:17901")
check("unknown id -> None", S.find_proxy_slot(d, "slot-999") is None)
check("empty id -> None", S.find_proxy_slot(d, "") is None)

print()
print("[4] Account: proxySlot persisted, proxy is resolved runtime value")
d2 = os.path.join(_TMP.name, "account")
S.set_proxy_slots(d2, [{"id": "slot-1", "name": "one", "url": "http://slot:17901"}])

acc = A.Account(
    {
        "uid": "u-1",
        "domain": "www.workbuddy.ai",
        "realm": "intl",
        "proxySlot": "slot-1",
        "proxy": "http://legacy:9000",
    }
)
check("proxy_slot loaded", acc.proxy_slot == "slot-1", acc.proxy_slot)
check("proxy_legacy loaded", acc.proxy_legacy == "http://legacy:9000", acc.proxy_legacy)
check("proxy starts as legacy before apply", acc.proxy == "http://legacy:9000", acc.proxy)

acc_snake = A.Account({"uid": "u-snake", "proxy_slot": "slot-1"})
check("snake_case proxy_slot accepted on input", acc_snake.proxy_slot == "slot-1", acc_snake.proxy_slot)
check("snake_case not persisted", "proxy_slot" not in acc_snake.to_dict())

pool = A.AccountPool(d2, log=lambda m: None)
pool.add(acc)
pool.apply_proxy_slots()
check("apply resolves slot url", acc.proxy == "http://slot:17901", acc.proxy)
view = acc.public()
check("public exposes proxySlot", view.get("proxySlot") == "slot-1", view.get("proxySlot"))
check("public exposes legacy proxy (resolved proxy stays on account.proxy)",
      view.get("proxy") == "http://legacy:9000", view.get("proxy"))
check("public has no proxyNode", "proxyNode" not in view, view.keys())
check("to_dict has no proxyNode", "proxyNode" not in acc.to_dict(), acc.to_dict().keys())

print()
print("[5] resolution priority: enabled slot > legacy > direct")
S.set_proxy_slots(
    d2, [{"id": "slot-1", "name": "one", "url": "http://slot:17901", "enabled": False}]
)
pool.apply_proxy_slots()
check("disabled slot falls back to legacy", acc.proxy == "http://legacy:9000", acc.proxy)

S.set_proxy_slots(
    d2, [{"id": "slot-1", "name": "one", "url": "http://slot:17901", "enabled": True}]
)
pool.apply_proxy_slots()
check("re-enabled slot wins again", acc.proxy == "http://slot:17901", acc.proxy)

acc_nolegacy = A.Account(
    {"uid": "u-2", "domain": "www.workbuddy.ai", "realm": "intl", "proxySlot": "slot-1"}
)
pool.add(acc_nolegacy)
S.set_proxy_slots(d2, [])
pool.apply_proxy_slots()
check("no slot + no legacy -> direct", acc_nolegacy.proxy == "", acc_nolegacy.proxy)
check("legacy-only account keeps legacy", acc.proxy == "http://legacy:9000", acc.proxy)

print()
print("[6] set_proxy_slot validates, persists, and re-resolves")
S.set_proxy_slots(d2, [{"id": "slot-2", "name": "two", "url": "http://slot:17902"}])
check("nonexistent slot -> None and no mutation",
      pool.set_proxy_slot("u-2", "slot-does-not-exist") is None and acc_nolegacy.proxy_slot == "slot-1")
view2 = pool.set_proxy_slot("u-2", "slot-2")
check("set_proxy_slot returns view", (view2 or {}).get("proxySlot") == "slot-2", view2)
check("runtime proxy updated", acc_nolegacy.proxy == "http://slot:17902", acc_nolegacy.proxy)
reloaded_pool = A.AccountPool(d2, log=lambda m: None)
reloaded_pool.load()
r2 = reloaded_pool.get("u-2")
check("proxySlot survives reload", r2 and r2.proxy_slot == "slot-2", r2.proxy_slot if r2 else None)
check("resolved after reload", r2 and r2.proxy == "http://slot:17902", r2.proxy if r2 else None)
check("unknown uid -> None", pool.set_proxy_slot("nope", "slot-2") is None)
check("empty slot id clears binding",
      (pool.set_proxy_slot("u-2", "") or {}).get("proxySlot") == "")

print()
print("[7] deleting a slot via drop_missing_bindings unbinds and keeps legacy proxy")
S.set_proxy_slots(d2, [{"id": "slot-2", "name": "two", "url": "http://slot:17902"}])
pool.set_proxy_slot("u-1", "slot-2")
pool.set_proxy_slot("u-2", "slot-2")
acc_nolegacy.proxy_legacy = "http://legacy-for-2:9000"
pool.apply_proxy_slots()
S.set_proxy_slots(d2, [])
dropped = S.drop_missing_bindings(pool, [])
check("two bindings dropped", dropped == 2, dropped)
check("u-1 proxy_slot cleared and falls back to legacy", acc.proxy_slot == "" and acc.proxy == "http://legacy:9000")
check("u-2 falls back to its legacy proxy", acc_nolegacy.proxy == "http://legacy-for-2:9000", acc_nolegacy.proxy)
reloaded_pool = A.AccountPool(d2, log=lambda m: None)
reloaded_pool.load()
check("cleared bindings persisted on disk",
      all(a.proxy_slot == "" for a in reloaded_pool.accounts),
      [a.proxy_slot for a in reloaded_pool.accounts])

print()
print("[8] selecting direct clears stale legacy proxy; set_proxy replaces slot")
d4 = os.path.join(_TMP.name, "direct")
S.set_proxy_slots(d4, [{"id": "slot-1", "name": "one", "url": "socks5://127.0.0.1:1080"}])
stale = A.Account({"uid": "u-stale", "proxy": "http://stale-host:17901"})
pool4 = A.AccountPool(d4, log=lambda m: None)
pool4.add(stale)
pool4.set_proxy_slot("u-stale", "slot-1")
check("socks5 slot resolves", stale.proxy == "socks5://127.0.0.1:1080", stale.proxy)
check("legacy kept as fallback while slot bound", stale.proxy_legacy == "http://stale-host:17901")
pool4.set_proxy_slot("u-stale", "")
check("unbinding slot falls back to legacy proxy",
      stale.proxy_legacy == "http://stale-host:17901"
      and stale.proxy == "http://stale-host:17901",
      (stale.proxy_legacy, stale.proxy))

pool4.set_proxy_slot("u-stale", "slot-1")
v_set = pool4.set_proxy("u-stale", "http://manual:8888")
check("set_proxy clears slot binding so manual proxy takes effect",
      v_set.get("proxySlot") == "" and v_set.get("proxy") == "http://manual:8888", v_set)
pool4.set_proxy("u-stale", "")
check("set_proxy('') resets to direct", stale.proxy == "" and stale.proxy_slot == "")

print()
print("[9] disabling an account keeps its exit binding; load resolves it")
pool4.set_proxy_slot("u-stale", "slot-1")
pool4.set_enabled("u-stale", False)
check("disabled account keeps proxySlot and slot url",
      stale.proxy_slot == "slot-1" and stale.proxy == "socks5://127.0.0.1:1080", stale.proxy)
pool4b = A.AccountPool(d4, log=lambda m: None)
pool4b.load()
m = pool4b.get("u-stale")
check("load() already resolves slot url without explicit apply",
      m.proxy_slot == "slot-1" and m.proxy == "socks5://127.0.0.1:1080", m.proxy)

print()
print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
