---
name: chatgpt-pro-orchestrator
description: Orchestrate parallel inference shards through one authenticated ChatGPT desktop app (Pro chats via CDP/UI). Reuse or launch a single app, open up to 3 worker windows, attach source-only zip packs, poll without interrupting generation, collect result envelopes, reconcile and apply locally. Use only when explicitly invoked.
---

# ChatGPT Pro Orchestrator

Drive **one** ChatGPT desktop app as parallel Pro **windows** (not multiple apps, not HTTP APIs). Codex owns planning, filesystem, validation, edits, and completion claims. Chat output is **advisory inference only**.

## Hard rules

1. **Drive the app; never replace it** — CDP + native UI only; no ChatGPT HTTP/WS clients.
2. **One main process** — reuse running ChatGPT; else launch one with CDP. Never a second concurrent copy. Running without CDP → relaunch that single instance with CDP.
3. **≤3 worker windows** — parallelism is windows inside that app. Budget ≈ **1 host + ≤3 workers**.
4. **Window hygiene** — prune orphans before `open-worker`; **close worker after collect** (default).
5. **Completion signal** — `generating` ⇔ visible **Stop** ([completion-signals.md](references/completion-signals.md)).
6. **CDP blips are transient** — `cdp_unavailable` → retry; permanent stale only when target missing while CDP is up.
7. **Non-interruptive checks** — `status` / `watch` / `targets` / `health` only while generating.
8. **Codebase = source-only zip attach** — `pack-codebase` denylist; **short assignment in composer + `--attach` zip**. Never paste multi-hundred-KB trees. Details: [codebase-packs.md](references/codebase-packs.md).

Read [contracts.md](references/contracts.md), [operations.md](references/operations.md), [codebase-packs.md](references/codebase-packs.md). Bug audits: [bug-audit.md](references/bug-audit.md).

## Context delivery (scale)

| Tree size | Delivery |
|---|---|
| Tiny excerpt (< ~80 KB total prompt) | Optional markdown paste |
| Normal app / library | **`pack-codebase --format zip` + `add-shard --attach`** |
| Large monorepo | Path-scoped **multi-shard zips** (map/reduce) |

Paste soft limit ~**80 KB**; hard refuse ~**450 KB** without `--attach` / `--allow-large-paste`. Attachments default to **require UI confirm** (chip ready, not stuck on Uploading).

## Canonical workflow

```bash
SKILL=<path-to>/skills/chatgpt-pro-orchestrator
PY=$SKILL/scripts/pro_orchestrator.py
CDP=$SKILL/scripts/pro_chat_cdp.mjs
ROOT=<ledger workspace>          # .codex/pro-chat-runs lives here
TARGET=<codebase under review>   # may differ from ROOT
RUN=<run-id>
OWNER=<orchestrator-id>

mkdir -p .codex/pro-chat-runs/$RUN/packs

# 0) Source-only zip (not markdown dump)
python3 $PY pack-codebase --repo-root "$TARGET" \
  --out .codex/pro-chat-runs/$RUN/packs/s1.zip \
  --format zip --paths src,package.json,README.md --max-bytes 8000000

# 1) Ledger + short assignment only (no codebase body in prompt)
python3 $PY init --root "$ROOT" --run-id "$RUN" --objective-file objective.md
python3 $PY add-shard --root "$ROOT" --run-id "$RUN" --shard-id s1 \
  --title "..." --prompt-file assignment.md \
  --attach .codex/pro-chat-runs/$RUN/packs/s1.zip \
  --envelope findings   # bug audits; omit for default research envelope

# 2) One app + dispatch + poll
python3 $PY bind-app --root "$ROOT" --run-id "$RUN" --port 9237
python3 $PY prune-orphans --root "$ROOT" --run-id "$RUN"
python3 $PY run-all --root "$ROOT" --run-id "$RUN" --lease-owner "$OWNER" \
  --concurrency 1 --port 9237 --interval-minutes 2 --max-hours 2
```

### Monitor / recover

```bash
python3 $PY status --root "$ROOT" --run-id "$RUN"
python3 $PY watch --root "$ROOT" --run-id "$RUN"
node $CDP targets --port 9237

python3 $PY clear-stale --root "$ROOT" --run-id "$RUN" --lease-owner "$OWNER"
python3 $PY rebind --root "$ROOT" --run-id "$RUN" --shard-id s1 --lease-owner "$OWNER" --close-old
python3 $PY cancel-shard --root "$ROOT" --run-id "$RUN" --shard-id s1 \
  --lease-owner "$OWNER" --close --release
python3 $PY prune-orphans --root "$ROOT" --run-id "$RUN"
```

| `watch` advice | Meaning |
|---|---|
| `leave_alone_generating` | Stop visible — do not touch |
| `safe_to_collect` | Stop gone — poll/collect OK |
| `target_gone_rebind` | Window missing — rebind |
| `done` | Collected |

## Driver (`pro_chat_cdp.mjs`)

```bash
node $CDP targets|health|inspect-ui|open-worker|dispatch|attach-files|collect|follow-up|stop|close-target --port 9237 ...
```

- **dispatch** — model select → **attach zips first** → type short prompt → wait Send → click Send  
- **attach-files** — attach without sending (debug)  
- **collect** — exit 10 if generating / template-only; prefers chat dialog text  
- **health/targets** — read-only; `generating` from Stop control  

## Poll cycle (default 10 min; use 2 min for interactive audits)

1. Ensure app (unless `--no-ensure`)  
2. Health each open target  
3. `cdp_unavailable` → retry (not permanent stale)  
4. `target_missing` → stale → rebind  
5. Generating → leave alone  
6. Else collect + validate envelope; close window (unless `--keep-windows`)  
7. At most one format follow-up if envelope bad  
8. Append `poll-log.jsonl`  

## Bug audit + fix

Full recipe: [bug-audit.md](references/bug-audit.md).

```bash
python3 $PY add-shard ... --attach packs/src.zip --envelope findings
# After collect: host-reconcile.md — tag confirmed|likely|rejected; fix confirmed; run tests.
```

`--envelope findings` requires ranked `findings:` with concrete `severity` values.

## Reconcile before apply (mandatory)

1. Re-read cited paths in the real tree  
2. Tag `confirmed` / `likely` / `rejected` / `out_of_scope`  
3. Edit only confirmed (or high-confidence likely with local proof)  
4. Independent verification (tests / typecheck / repro)  
5. Never treat chat text as completion proof  

## Anti-patterns

| Don't | Do |
|---|---|
| Second ChatGPT process | `bind-app` / ensure reuse |
| 10+ floating worker windows | Prune; max 3; close on collect |
| Permanent-stale on CDP blip | Retry as `cdp_unavailable` |
| Collect while Stop visible | `watch` / wait |
| Accept prompt template as result | Placeholder reject + one format follow-up |
| Paste whole codebase | Zip + `--attach` |
| Free-form bugs, default envelope | `--envelope findings` |
| Apply all proposed_changes | Host confirm + tests |
| Ship `node_modules` / `dist` / `extracted` | `pack-codebase` denylist |

## Confidence / residual risk

**Proven (live):** source-only zip pack; CDP attach + upload wait; Pro dispatch; Stop poll; findings envelope collect; host apply after confirm.

**Residual:** ChatGPT UI drift (attach control labels); slow/huge upload timeouts; model may skim large zips (prefer path shards); Temporary Chat often unavailable (visible-chat fallback OK); multi-worker attach less exercised than single-shard.

## Tests

```bash
cd $SKILL/scripts && python3 -m unittest test_pro_orchestrator.py
./test_primitives_smoke.sh              # unit only
LIVE=1 ./test_primitives_smoke.sh       # + CDP doctor
```
