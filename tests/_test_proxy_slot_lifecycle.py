"""Slot ids must never be recycled onto a different slot, and account
imports/exports/re-logins must preserve proxySlot bindings.

Run with: python tests/_test_proxy_slot_lifecycle.py
"""

import base64
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-slotlife-")

import wb_accounts  # noqa: E402
import wb_settings  # noqa: E402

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


def make_store():
    return tempfile.mkdtemp(prefix="slots-", dir=_TMP.name)


def fake_jwt(uid):
    def seg(obj):
        raw = json.dumps(obj).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return "%s.%s.%s" % (seg({"alg": "none"}), seg({"sub": uid}), seg({"exp": 4102444800}))


def account(uid, slot):
    return wb_accounts.Account({
        "uid": uid, "nickname": uid, "domain": "www.workbuddy.ai",
        "realm": "intl", "accessToken": fake_jwt(uid), "refreshToken": "r",
        "expiresAt": 4102444800, "enabled": True, "proxySlot": slot,
    })


print("[1] deleting a slot releases the accounts bound to it")
work = make_store()
slots = wb_settings.set_proxy_slots(work, [
    {"id": "", "name": "A", "url": "http://10.0.0.1:17901", "enabled": True},
    {"id": "", "name": "B", "url": "http://10.0.0.2:17902", "enabled": True},
])
ids = [s["id"] for s in slots]
check("ids were assigned", ids == ["slot-1", "slot-2"], repr(ids))

pool = wb_accounts.AccountPool(work)
pool.add(account("u1", "slot-2"))
pool.apply_proxy_slots(slots)
check("account bound to slot-2 uses its url",
      pool.accounts[0].proxy == "http://10.0.0.2:17902", pool.accounts[0].proxy)

remaining = wb_settings.set_proxy_slots(work, [slots[0]])
dropped = wb_settings.drop_missing_bindings(pool, remaining)
check("the stale binding was dropped", dropped == 1, str(dropped))
check("account fell back to direct", pool.accounts[0].proxy == "", pool.accounts[0].proxy)
check("binding cleared on disk and in memory", pool.accounts[0].proxy_slot == "")

print("[2] a freed id is not reused by a newly added slot")
work = make_store()
wb_settings.set_proxy_slots(work, [
    {"id": "", "name": "A", "url": "http://10.0.0.1:17901", "enabled": True},
    {"id": "", "name": "B", "url": "http://10.0.0.2:17902", "enabled": True},
])
pool = wb_accounts.AccountPool(work)
pool.add(account("u1", "slot-2"))

new_list = wb_settings.set_proxy_slots(work, [
    {"id": "slot-1", "name": "A", "url": "http://10.0.0.1:17901", "enabled": True},
    {"id": "", "name": "C", "url": "http://10.0.0.9:17909", "enabled": True},
])
new_ids = [s["id"] for s in new_list]
check("new slot did not take the freed id", "slot-2" not in new_ids, repr(new_ids))

dropped = wb_settings.drop_missing_bindings(pool, new_list)
check("the stale binding was dropped", dropped == 1, str(dropped))
check("account is direct", pool.accounts[0].proxy == "", pool.accounts[0].proxy)

print("[3] the counter is persisted and only grows")
work = make_store()
first = wb_settings.set_proxy_slots(work, [
    {"id": "", "name": "A", "url": "http://10.0.0.1:17901", "enabled": True},
])
check("first id is slot-1", first[0]["id"] == "slot-1", first[0]["id"])
seen = {first[0]["id"]}
for n in range(3):
    again = wb_settings.set_proxy_slots(work, [
        {"id": "", "name": "N%d" % n,
         "url": "http://10.0.0.%d:17999" % (n + 5), "enabled": True},
    ])
    seen.add(again[0]["id"])
check("every generation got a distinct id", len(seen) == 4, repr(sorted(seen)))
check("proxy_slot_seq stored in settings.json",
      wb_settings.load(work).get("proxy_slot_seq") >= 4, wb_settings.load(work))

print("[4] set-all-disabled keeps the bindings")
work = make_store()
slots = wb_settings.set_proxy_slots(work, [
    {"id": "", "name": "A", "url": "http://10.0.0.1:17901", "enabled": True},
])
pool = wb_accounts.AccountPool(work)
pool.add(account("u1", slots[0]["id"]))
pool.add(account("u2", slots[0]["id"]))
pool.apply_proxy_slots(slots)
check("both accounts use the slot",
      all(a.proxy == "http://10.0.0.1:17901" for a in pool.accounts))

pool.set_all_enabled(False)
check("bindings survive bulk disable",
      all(a.proxy_slot == slots[0]["id"] for a in pool.accounts),
      repr([a.proxy_slot for a in pool.accounts]))
check("runtime proxy unchanged",
      all(a.proxy == "http://10.0.0.1:17901" for a in pool.accounts))

print("[5] export / normalise_import_row / import_rows round-trip proxySlot and legacy proxy")
work = make_store()
S_slots = wb_settings.set_proxy_slots(work, [
    {"id": "", "name": "出口A", "url": "socks5h://127.0.0.1:1080", "enabled": True},
])
sid = S_slots[0]["id"]
src = wb_accounts.AccountPool(work)
src.add(account("u-exp", sid))
src.get("u-exp").proxy_legacy = "http://fallback:7890"
src.apply_proxy_slots()

doc = wb_accounts.build_export_document(src.accounts)
row = doc["accounts"][0] if isinstance(doc, dict) and "accounts" in doc else doc["rows"][0]
check("export carries proxySlot", row.get("proxySlot") == sid, row)
check("export carries legacy proxy", row.get("proxy") == "http://fallback:7890", row)
check("export has no proxyNode", "proxyNode" not in row)

norm = wb_accounts.normalise_import_row(row)
check("normalise_import_row passes proxySlot", norm.get("proxySlot") == sid, norm)
check("normalise_import_row passes proxy legacy", norm.get("proxy") == "http://fallback:7890", norm)

norm_snake = wb_accounts.normalise_import_row(dict(row, proxy_slot=sid, **{"proxySlot": ""}))
check("normalise_import_row accepts proxy_slot fallback", norm_snake.get("proxySlot") == sid, norm_snake)

dst_dir = make_store()
wb_settings.set_proxy_slots(dst_dir, [
    {"id": sid, "name": "出口A", "url": "socks5h://127.0.0.1:1080", "enabled": True},
])
dst = wb_accounts.AccountPool(dst_dir)
rep = dst.import_rows([row])
imported = dst.get("u-exp")
check("import_rows imported the account", rep["added"] == ["u-exp"] and imported is not None, rep)
check("imported account resolves slot url",
      imported.proxy_slot == sid and imported.proxy == "socks5h://127.0.0.1:1080",
      (imported.proxy_slot, imported.proxy))
check("imported public() has proxySlot and no proxyNode",
      imported.public().get("proxySlot") == sid and "proxyNode" not in imported.public())

print("[6] re-login (add with fresh token) preserves proxySlot and legacy proxy")
rel = account("u-exp", "")
rel.access_token = fake_jwt("u-exp-2")[:-3] + "abc"  # still replaced object with same uid
rel.uid = "u-exp"
rel.proxy_legacy = ""
dst.add(rel)
check("re-login keeps existing proxySlot", rel.proxy_slot == sid, rel.proxy_slot)
check("re-login keeps existing legacy proxy", rel.proxy_legacy == "http://fallback:7890", rel.proxy_legacy)
check("re-login runtime proxy still from slot", rel.proxy == "socks5h://127.0.0.1:1080", rel.proxy)

print()
print("SUMMARY: PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
