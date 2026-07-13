# Bug audit → fix (Pro workers)

Use this when the user wants a **bug audit and fix** of a real codebase via ChatGPT Pro shards. Codex owns packing, dispatch, reconcile, edits, and verification. Pro returns **findings only** (advisory).

## Scale rule (non-negotiable)

| Deliver | How |
|---|---|
| Assignment + findings rubric | Short text in the **composer** |
| Codebase | **Source-only zip** via **`--attach`** |
| Huge trees | Path-scoped **multi-shard zips**, not one mega-paste |

Do **not** concatenate the pack into the prompt. Paste-only fails as repos grow (size caps, dispatch latency, attention).

## Goals

1. Ship a **source-only** pack (no `node_modules` / build artifacts).
2. Force a **findings envelope** (`--envelope findings`).
3. Host **re-reads** every cited path, classifies `confirmed` / `likely` / `rejected`, applies only confirmed (or high-confidence likely with local proof).
4. **Verify** independently. Worker text is never completion proof.

## Host workflow

```bash
SKILL=<path-to>/skills/chatgpt-pro-orchestrator
PY=$SKILL/scripts/pro_orchestrator.py
ROOT=<orchestrator-workspace>
TARGET=<codebase-under-audit>
RUN=YYYY-MM-DD-bug-audit-<name>
OWNER=<orchestrator-id>

mkdir -p "$ROOT/.codex/pro-chat-runs/$RUN/packs"

# 1) Zip pack from TARGET (scales; not markdown dump)
python3 $PY pack-codebase --repo-root "$TARGET" \
  --out "$ROOT/.codex/pro-chat-runs/$RUN/packs/src.zip" \
  --format zip --paths src,package.json,README.md \
  --max-bytes 8000000

# 2) Short assignment ONLY (no pack body)
cat > /tmp/bug-audit-assignment.md <<'EOF'
# Bug audit assignment

You are reviewing the **attached source-only zip** of this project.
No host filesystem, no network, no execution beyond the attachment.

## Deliverable
Ranked bug audit of real defects (correctness, security, data loss, races, protocol bugs).

## Findings (in the findings envelope)
List 4–10 findings. Each MUST include:
- id (F1, F2, …)
- severity: critical | high | medium | low  (one value)
- confidence: high | medium | low
- title, location, evidence (from the attachment), impact, fix_intent

Prefer security / data loss / protocol / silent failure over style nits.
Do not invent line numbers. Do not claim you applied fixes.
EOF

# 3) Ledger + attach + findings
printf '%s\n' "Bug audit and fix of $(basename "$TARGET") via Pro (zip attach + findings)." \
  > /tmp/objective.md
python3 $PY init --root "$ROOT" --run-id "$RUN" --objective-file /tmp/objective.md
python3 $PY add-shard --root "$ROOT" --run-id "$RUN" --shard-id audit-1 \
  --title "Bug audit $(basename "$TARGET")" \
  --prompt-file /tmp/bug-audit-assignment.md \
  --attach "$ROOT/.codex/pro-chat-runs/$RUN/packs/src.zip" \
  --envelope findings

# 4) One app, dispatch, poll
python3 $PY bind-app --root "$ROOT" --run-id "$RUN" --port 9237
python3 $PY prune-orphans --root "$ROOT" --run-id "$RUN"
python3 $PY run-all --root "$ROOT" --run-id "$RUN" --lease-owner "$OWNER" \
  --concurrency 1 --port 9237 --interval-minutes 2 --max-hours 2
```

### Large monorepo

```bash
# Example: three path shards, each with its own zip
for pair in "core:src/core,src/lib" "io:src/io,src/files" "sec:src/security,src/auth"; do
  id=${pair%%:*}; paths=${pair#*:}
  python3 $PY pack-codebase --repo-root "$TARGET" \
    --out packs/${id}.zip --format zip --paths "$paths"
  python3 $PY add-shard ... --shard-id "audit-$id" --attach packs/${id}.zip --envelope findings
done
```

## Apply-back (mandatory)

After `collected`:

1. Read `results/<shard>.md`.
2. For each finding, open the real file in `$TARGET` and verify.
3. Tag: `confirmed` | `likely` | `rejected` | `out_of_scope`.
4. Fix **confirmed** (and maybe high-confidence `likely`) with minimal diffs.
5. Run the project’s tests/typecheck for the touched surface.
6. Write `host-reconcile.md` under the run dir (template below).

### `host-reconcile.md` template

```markdown
# Host reconcile — <target> bug audit

**Run:** <run-id>
**Delivery:** zip attach (`src.zip`) + findings envelope

| ID | Severity | Host verdict | Action |
|---|---|---|---|
| F1 | critical | confirmed | <what changed or why deferred> |

## Residual
- …

## Verification
- command → exit / summary
```

## Findings envelope

See [contracts.md](contracts.md) (`--envelope findings`). Collector rejects template severity unions and missing concrete `severity:` lines.

## Anti-patterns

| Don't | Do |
|---|---|
| Paste 200KB+ source into the prompt | Zip + `--attach` |
| Free-form “find bugs” with default envelope | `--envelope findings` |
| Apply all proposed_changes blindly | Confirm each location; tests after edit |
| One giant monorepo paste | Path-scoped multi-shard zips |
| Treat Pro prose as “fixed” | Host edits + independent verification |
