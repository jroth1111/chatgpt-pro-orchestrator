#!/usr/bin/env bash
# Offline + optional live smoke for skill primitives.
# Usage:
#   ./test_primitives_smoke.sh              # unit tests + pack smoke
#   LIVE=1 ./test_primitives_smoke.sh       # also require CDP (bind-app must succeed)
set -euo pipefail
SK="$(cd "$(dirname "$0")/.." && pwd)"
ROOT="${ROOT:-$SK/../..}"
# Prefer chatgpt-app-new-style root when present
if [[ -d "$SK/../../chatgpt-app-new" ]]; then
  :
fi
if [[ -f "$(cd "$SK/../.." && pwd)/skills/chatgpt-pro-orchestrator/scripts/pro_orchestrator.py" ]]; then
  ROOT="$(cd "$SK/../.." && pwd)"
fi
PY="$SK/scripts/pro_orchestrator.py"
cd "$SK/scripts"
python3 -m unittest test_pro_orchestrator.py -q
python3 -m py_compile pro_orchestrator.py pack_codebase.py
node --check pro_chat_cdp.mjs
echo "unit_ok"

# Offline pack smoke: pack this skill as source-only zip (works without git via filesystem source)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
python3 "$PY" pack-codebase --repo-root "$SK" \
  --out "$TMP/skill.zip" --format zip --source filesystem \
  --paths . --max-bytes 5000000 --json >"$TMP/pack.json"
python3 - <<PY
import json, zipfile
from pathlib import Path
meta=json.loads(Path("$TMP/pack.json").read_text())
z=Path("$TMP/skill.zip")
assert z.is_file() and z.stat().st_size > 0, "zip missing"
assert meta.get("source") == "filesystem", meta
with zipfile.ZipFile(z) as zf:
    names=zf.namelist()
assert names, "zip empty"
banned=("node_modules/","extracted/","runtime-profile/")
hit=[n for n in names if any(b in n.replace('\\\\','/') for b in banned)]
assert not hit, f"banned paths in pack: {hit[:5]}"
# expect skill sources present
assert any("SKILL.md" in n or n.endswith("pro_orchestrator.py") for n in names), names[:20]
print("pack_ok files", len(names), "bytes", z.stat().st_size, "source", meta.get("source"))
PY

if [[ "${LIVE:-0}" != "1" ]]; then
  echo "skip_live (set LIVE=1)"
  exit 0
fi

RUN="smoke-$(date -u +%Y%m%dT%H%M%SZ)"
echo "smoke objective" >"$TMP/obj.md"
python3 "$PY" init --root "$ROOT" --run-id "$RUN" --objective-file "$TMP/obj.md" >/dev/null
python3 "$PY" bind-app --root "$ROOT" --run-id "$RUN" --port "${PORT:-9237}" >/dev/null
python3 "$PY" doctor --root "$ROOT" --run-id "$RUN" >/dev/null
echo "live_doctor_ok run=$RUN"
