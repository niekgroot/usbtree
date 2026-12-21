#!/bin/sh
# Offline checks for both platform versions (runs on macOS or Linux; no USB hardware needed).
set -e
cd "$(dirname "$0")/.."
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT

echo "1. shared core is identical in both scripts"
extract() { sed -n '/^# BEGIN SHARED CORE/,/^# END SHARED CORE/p' "$1"; }
extract macos/usbtree > "$T/core_mac"
extract windows/usbtree.py > "$T/core_win"
test -s "$T/core_mac"
diff -u "$T/core_mac" "$T/core_win"

echo "2. macOS analysis of the synthetic fixture"
python3 tests/make_fixture.py > tests/fixture.json
macos/usbtree --input tests/fixture.json -v -a --color never > "$T/mac.txt"
macos/usbtree --input tests/fixture.json --dump-model > "$T/model.json"

echo "3. Windows analysis infers the same alt settings from open pipes"
PYTHONDONTWRITEBYTECODE=1 python3 - "$T/model.json" > "$T/win_model.json" <<'EOF'
import json, sys
sys.path.insert(0, "windows")
import usbtree as w
m = json.load(open(sys.argv[1]))
def conv(d):
    cfg = w.parse_config(bytes.fromhex(d["configs"][0]))
    alts = {int(k): v for k, v in (d["active_alts"] or {}).items()}
    pipes = []
    for num, a in cfg["interfaces"].items():
        alt = a.get(alts.get(num, 0))
        pipes += [{"address": e["address"], "attributes": e["attributes"],
                   "wMaxPacketSize": e["wMaxPacketSize"], "bInterval": e["bInterval"]}
                  for e in alt["endpoints"]]
    d["active_alts"], d["open_pipes"] = None, pipes
    for c in d["children"]:
        conv(c)
for c in m["controllers"]:
    for d in c["children"]:
        conv(d)
json.dump(m, sys.stdout)
EOF
python3 windows/usbtree.py --input "$T/win_model.json" -v -a --color never > "$T/win.txt"
diff -u "$T/mac.txt" "$T/win.txt"

echo "4. Windows collector against mocked hub IOCTLs"
PYTHONDONTWRITEBYTECODE=1 python3 tests/mock_windows.py

echo "all checks passed"
