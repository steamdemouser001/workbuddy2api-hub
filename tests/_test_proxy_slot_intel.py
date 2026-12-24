"""Exit-intel fields on proxy slots: ip / country / country_code / ip_type /
isp / asn / probed_at survive storage, partial merges, and label derivation.

No network access: lookup and proxy probe are both stubbed or pure local.

Run with: python tests/_test_proxy_slot_intel.py
"""

import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-slots-intel-")

import wb_ipintel as I  # noqa: E402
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


def slot_label(entry):
    """Same labelling rule as the panel: name > country+kind > id."""
    name = str((entry or {}).get("name") or "").strip()
    if name:
        return name
    auto = I.slot_name(entry.get("country"), entry.get("ip_type"))
    return auto or str((entry or {}).get("id") or "")


print("[1] wb_ipintel.classify normalises a lookup reply")
residential = I.classify({
    "status": "success", "country": "美国", "countryCode": "us",
    "isp": "Comcast Cable", "org": "Comcast", "as": "AS7922 Comcast Cable",
    "hosting": False, "proxy": False, "mobile": False,
})
check("hosting=no -> residential", residential["ip_type"] == I.RESIDENTIAL, residential)
check("type label 住宅", I.type_label(residential["ip_type"]) == "住宅", residential)
check("country code upper-cased", residential["country_code"] == "US", residential)
check("asn kept", residential["asn"].startswith("AS7922"), residential)

datacenter = I.classify({
    "status": "success", "country": "美国", "countryCode": "US",
    "isp": "Google LLC", "as": "AS15169 Google LLC", "hosting": True,
})
check("hosting=yes -> datacenter", datacenter["ip_type"] == I.DATACENTER, datacenter)

for label, payload in (
    ("failed status", {"status": "fail", "message": "reserved range"}),
    ("empty body", {}),
    ("non-object", "nope"),
    ("None", None),
):
    got = I.classify(payload)
    check("%s -> empty intel" % label, got == I.empty(), got)


class FakeResponse(object):
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


print("[2] lookup() is stubbed and handles failures safely")
seen = {}


def answering(request, timeout):
    seen["url"] = request.full_url
    return FakeResponse(b'{"status":"success","country":"US","countryCode":"us","hosting":false}')


with mock.patch.object(I, "_open", answering):
    found = I.lookup("1.2.3.4")
check("lookup queries the ip", "1.2.3.4" in seen.get("url", ""), seen)
check("lookup classifies result", found["ip_type"] == I.RESIDENTIAL, found)

with mock.patch.object(I, "_open", lambda request, timeout: (_ for _ in ()).throw(OSError("blocked"))):
    check("lookup error -> empty, no raise", I.lookup("1.2.3.4") == I.empty())

print("[3] slot store keeps probed exit fields and normalises case")
d = os.path.join(_TMP.name, "store")
S.set_proxy_slots(d, [{
    "id": "slot-1", "name": "美国 住宅", "url": "http://127.0.0.1:17901",
    "ip": "1.2.3.4", "country": "美国", "country_code": "us",
    "ip_type": "residential", "isp": "Comcast", "asn": "AS7922 Comcast",
    "probed_at": 1800000000,
}])
entry = S.proxy_slots(d)[0]
check("exit ip survives", entry["ip"] == "1.2.3.4", entry)
check("country survives", entry["country"] == "美国", entry)
check("country_code upper-cased", entry["country_code"] == "US", entry)
check("ip_type survives", entry["ip_type"] == "residential", entry)
check("asn survives", entry["asn"].startswith("AS7922"), entry)
check("probed_at survives", entry["probed_at"] == 1800000000, entry)

S.save(d, {"proxy_slots": [{"id": "slot-9", "url": "http://127.0.0.1:17909"}]})
legacy = S.proxy_slots(d)[0]
check("legacy slot has blank intel fields",
      legacy["ip"] == "" and legacy["country"] == "" and legacy["ip_type"] == "", legacy)
check("legacy blank name stays blank", legacy["name"] == "", legacy)

print("[4] label rule: name -> exit -> id")
check("named slot uses name",
      slot_label({"name": "香港落地", "country": "美国", "ip_type": "residential", "id": "slot-1"}) == "香港落地")
check("unnamed uses country + kind",
      slot_label({"name": "", "country": "美国", "ip_type": "datacenter", "id": "slot-1"}) == "美国 机房")
check("neither -> id",
      slot_label({"name": "", "country": "", "ip_type": "", "id": "slot-7"}) == "slot-7")

print("[5] update_proxy_slot merges fields and only fills empty defaults")
d3 = os.path.join(_TMP.name, "merge")
S.set_proxy_slots(d3, [
    {"id": "slot-1", "name": "", "url": "socks5://127.0.0.1:17901"},
    {"id": "slot-2", "name": "已命名", "url": "http://127.0.0.1:17902"},
])
merged = S.update_proxy_slot(d3, "slot-1", {"ip": "1.2.3.4", "country": "美国", "ip_type": "residential"},
                             defaults={"name": "美国 住宅"})
check("merge returns updated slot", merged["ip"] == "1.2.3.4", merged)
check("default fills empty name", merged["name"] == "美国 住宅", merged)
check("other slot untouched", S.proxy_slots(d3)[1]["name"] == "已命名", S.proxy_slots(d3))

kept = S.update_proxy_slot(d3, "slot-2", {"ip": "5.6.7.8"}, defaults={"name": "不该覆盖"})
check("default never overwrites existing value", kept["name"] == "已命名", kept)
check("explicit field still lands", kept["ip"] == "5.6.7.8", kept)
check("unknown slot updates nothing",
      S.update_proxy_slot(d3, "slot-404", {"ip": "9.9.9.9"}) is None)
check("empty slot id returns None", S.update_proxy_slot(d3, "", {"ip": "9.9.9.9"}) is None)

# Simulate the handler's partial-probe merge (intel_ok=False keeps prior geo fields).
stored1 = S.find_proxy_slot(d3, "slot-1")
fields = {"ip": "9.9.9.9", "probed_at": 1800000500}
updated = S.update_proxy_slot(d3, "slot-1", fields)
check("ip-only update keeps existing geo intel",
      updated["ip"] == "9.9.9.9" and updated["country"] == "美国"
      and updated["name"] == "美国 住宅", updated)
check("label follows country/kind when name is empty",
      slot_label(dict(updated, name="")) == "美国 住宅", updated)

print()
print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
