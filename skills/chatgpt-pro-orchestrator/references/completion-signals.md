# Completion and status signals

How the orchestrator knows a Pro worker is still running vs finished — **without interrupting** generation.

## Policy

- Prefer **read-only** CDP inspection (`targets`, `health`) while workers run.
- Do **not** use Send, Stop, follow-up, New chat, model menu, or `bringToFront` just to check status.
- Parallel workers are **windows/threads inside one ChatGPT app**, each with its own CDP `target_id`.

## Primary signal (authoritative for `generating`)

| State | UI observation | Ledger meaning |
|---|---|---|
| Running | Visible **Stop** control (`aria-label` Stop / stop) | `generating: true` → leave alone |
| Stream settled | Stop **gone** | `generating: false` → safe to `collect` after settle |
| Composer ready | **Send** present again (may be disabled until input) | Secondary confirmation |

`pro_chat_cdp.mjs` `health` / `targets` expose:

- `generating` — derived **only** from visible Stop
- `stop_count`
- `send_present` / `send_disabled`
- `completion_signal: "stop_control"`

Transition model:

```text
generating (Stop visible)
    → Stop disappears
    → optional settle-ms (final tokens paint)
    → collect filled result envelope
```

## What is **not** a reliable completion event

Empirically on the ChatGPT/Codex desktop shell (renderer CDP):

| Candidate | Reality |
|---|---|
| Document / window **title** | Often stays `"Codex"`; do not wait for a title flip |
| macOS **Notification Center** | `Notification.permission` may be `granted`, but the skill does **not** subscribe to delivered notifications; many finishes never toast |
| Dock **badge** | Not available from page CDP |
| `[role=alert]` / `aria-live` | Often empty at completion |
| Progress bars | Usually absent for Pro turns |
| electronBridge “turn complete” API | No stable public completion hook in bridge keys used for drive-only control |

Do **not** design the wait loop around notifications, badges, or title changes.

## Non-interruptive monitoring

```bash
# Ledger bindings (target_id per shard)
python3 <skill>/scripts/pro_orchestrator.py status --root "$PWD" --run-id <run-id>

# All windows: generating + stop/send fields (read-only)
node <skill>/scripts/pro_chat_cdp.mjs targets --port 9237

# One worker
node <skill>/scripts/pro_chat_cdp.mjs health --port 9237 --target-id <target-id>
```

Interpretation:

- `generating: true` → **do not** collect / follow-up / stop (unless user cancels)
- `generating: false` and status still `waiting` → eligible for `collect` on next poll cycle
- target missing from CDP list → stale; rebind, do not invent a result

## Poll interaction

Default poll reviews every **10 minutes** (Pro is slow). Each cycle:

1. `health` (read-only)
2. if `generating` → record waiting; **no collect, no follow-up**
3. if not generating → `collect` (scrape only) with settle-ms
4. template / short summary → at most one format follow-up (only when not generating)

Faster edge detection (Stop true→false) is optional future work; cadence must still respect long Pro runs and must not click the UI.

## One app

Multiple `generating` flags can be true at once on different `target_id`s. That is concurrent **threads**, not concurrent **apps**. Still one ChatGPT main process.
