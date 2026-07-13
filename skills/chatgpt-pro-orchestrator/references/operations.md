# Operations

## Prerequisites

- macOS default; Node 22+ and Python 3.10+.
- This skill **drives** the desktop app only (no chat API reimplementation).
- **App lifecycle:** always check for a running ChatGPT → **reuse if present**, **launch if not**. Never a second concurrent copy.
- CDP port commonly `9237` (or `9229` if already live).
- Account authenticated; Pro visible in the model selector.
- Temporary Chat preferred when discoverable; otherwise visible-chat fallback is allowed.
- **Concurrency policy:** exactly **one** ChatGPT main process; parallel workers = up to **3 windows/threads**. Prefer `prune-orphans` over quitting the app.
- **Window budget:** after prune, keep roughly **1 host + N workers (N≤3)**. Collected shards close their windows by default. Leftover pages from old runs are fossils — clear target bindings and close them.

## Preflight / ensure app

```bash
python3 <skill>/scripts/pro_orchestrator.py doctor --root "$PWD" --run-id <run-id>
python3 <skill>/scripts/pro_orchestrator.py doctor --root "$PWD" --run-id <run-id> --ensure
python3 <skill>/scripts/pro_orchestrator.py bind-app --root "$PWD" --run-id <run-id> --port 9237
# ensure-app is an alias of bind-app
```

`bind-app` / `ensure-app`:

| Situation | Action |
|---|---|
| CDP already listening | Reuse that app/port; do not launch |
| ChatGPT process up, no CDP | Relaunch **that** single instance with CDP |
| Nothing running | Launch one ChatGPT with CDP + `runtime-profile` |

Records binding on `run.json` (`ensure_action`, `port`, `launched`, …). `run-shard` / `run-all` / `poll` call ensure automatically unless `--no-ensure`.

## Recommended loop

1. Optional: `pack-codebase` source-only context (see [codebase-packs.md](codebase-packs.md)).
2. `init` + `add-shard` for every shard (include pack markdown in prompt body when needed).
3. `bind-app` / `ensure-app` (or let `run-*` do it).
4. Prefer `run-all --concurrency 3` (or `run-shard` per id).
5. Leave the 10-minute `poll` loop running (or use the poll embedded in `run-*`).
6. After `all_collected`, close targets, reconcile, apply, verify.

## Codebase packs

```bash
# Preferred (scales): zip + attach
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$TARGET" --out packs/s1.zip \
  --format zip --paths src --max-bytes 8000000
python3 <skill>/scripts/pro_orchestrator.py add-shard \
  --root "$PWD" --run-id "$RUN" --shard-id s1 \
  --title "..." --prompt-file assignment.md --attach packs/s1.zip

# Tiny contexts only: markdown paste
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$PWD" --out packs/s1.context.md \
  --format markdown --paths skills/chatgpt-pro-orchestrator --max-bytes 80000
```

- Default source: **`git archive`** (local; respects `export-ignore`).
- Alternative: **`--source gh-zipball --ref main`** for a pushed GitHub ref.
- Always strips banned artifact paths; fails if pack is still artifact-heavy or over `--max-bytes`.
- **Dispatch attaches** shard `attachments` via CDP (`input[type=file]` / “Add files and more”). Prompt stays short.
- Soft paste budget ~80 KB; hard refuse ~450 KB without `--attach` / `--allow-large-paste`.
- Attachments **require UI confirm by default** (chip ready; not Uploading). Escape: `--no-require-attach-confirm`.
- `status` reports `envelope`, `attachment_count`, and attachment basenames per shard.

## Window open path

Before opening, `run-shard` / `run-all` call **prune-orphans** for this run (unless `--no-prune`).

`open-worker` drives process `ChatGPT`:

1. File → New Window when present, else Cmd+Shift+N.
2. Click sidebar **Chat** (often `Chat⌥⌘N`).
3. New chat when available; Temporary Chat if uniquely confirmable.

After collect, poll **closes the worker window** unless `--keep-windows`. This prevents 10+ stacked Chat windows looking like “many apps.”

## Long waits

Pro is slow — often tens of minutes. Expected.

- Default cadence: **one review every 10 minutes** via `poll`.
- First review is immediate unless `--sleep-first`.
- Do not navigate a worker while generating.
- Missing sentinel / Stop visible → `waiting`, not failed.
- Leases renew each cycle (default TTL 180 minutes).
- Log: `.codex/pro-chat-runs/<run-id>/poll-log.jsonl`.

## Completion / status updates (non-interruptive)

See [completion-signals.md](completion-signals.md).

**What the app changes when a turn completes (usable):**

- **Stop** control disappears → `generating` flips false in `health` / `targets`.
- **Send** often reappears in the composer.

**What not to rely on:**

- Window/document title (often remains `"Codex"`).
- macOS Notification Center (not wired; not guaranteed even if permission is granted).
- Dock badge, aria-live toasts, progress bars.

**While multiple threads run**, find them and check status without interrupting:

```bash
python3 <skill>/scripts/pro_orchestrator.py status --root "$PWD" --run-id <run-id>
node <skill>/scripts/pro_chat_cdp.mjs targets --port 9237
```

Match ledger `target_id` to CDP page `id`. If `generating: true`, do not collect or follow-up.

## Recovery

- **CDP blip** (`fetch failed` / port down): poll records `cdp_unavailable` and **retries next cycle**. It must **not** permanently mark shards stale.
- **Stale target** (target id gone while CDP is up): mark stale; use `clear-stale` after recovery or `rebind --close-old` to redispatch.
- If a background poll was started with the old permanent-stale bug, stop it, `clear-stale`, restore CDP on the **same single app**, then `poll` again.
- **Expired lease**: inspect target before takeover.
- **Quota / Pro unavailable**: preserve shard; do not downgrade model.
- **Prose without envelope**: poll sends at most one format `follow-up`, then waits another cycle.
- **Template-only envelope**: never `record-result`; stay waiting.
- **Attach not confirmed**: dispatch fails when chip missing / still Uploading; re-pack smaller or fix UI path; only then consider `--no-require-attach-confirm`.
- **Cancel**: `stop` then `cancel-shard --close --release`.

## Concurrency

Default **3**, hard max **3** worker windows. One conversation per shard. Target IDs, shard IDs, and result paths stay 1:1.

## Watch (non-interruptive)

```bash
python3 <skill>/scripts/pro_orchestrator.py watch --root "$PWD" --run-id <run-id>
```

Returns per-shard `health` + `advice` (`leave_alone_generating` | `safe_to_collect` | `target_gone_rebind` | …) without collecting or clicking.

## Collect semantics

- Prefer `section[role=dialog]` text over full page body.
- Reject `status: complete|partial|blocked` templates and `summary: ...`.
- Require concrete status + minimum summary length.
- Optional `--settle-ms` after Stop disappears (default 3000 in poll).
- Exit code 10 = not ready.
