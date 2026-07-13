# Contracts

## Authority

- **Codex** owns decomposition, context selection, repository reads/writes, validation, synthesis, and completion.
- **Chat workers** perform inference only. No host filesystem, no execution, no external actions.
- **Desktop app** owns authentication, trust, model availability, quota, and server routing.
- Temporary Chats preferred when discoverable; otherwise visible-chat fallback (`temporary_chat=false`).
- Every inference crosses the **visible Chat UI**. CDP may drive/inspect UI only — never reimplement chat APIs, auth, or Pro routing.
- **App lifecycle:** reuse running ChatGPT; else launch one with CDP. Never a second concurrent main process. Without CDP → relaunch that single instance with CDP.
- Collected results come from the **visible transcript** after generation finishes. Prompt templates and placeholder envelopes are never valid results.
- Poll cadence defaults to 10 minutes (use shorter for interactive audits). Long Pro generation is `waiting`, not failure. At most one automatic format follow-up per shard.
- **Generation** ⇔ visible **Stop** control. Title, notifications, dock badge, aria-live are not completion signals ([completion-signals.md](completion-signals.md)).
- While workers run: only read-only status (`status`, `watch`, `targets`, `health`). Mutating UI only for dispatch, post-settle collect, one format follow-up, or user cancel.
- **Window budget:** ≤3 concurrent workers; prune before open; close after successful collect by default.

## Context delivery

Workers cannot read the host disk. Context is only:

1. **Composer text** (short assignment + envelope instructions), and/or  
2. **Attachments** via CDP (`add-shard --attach` / `dispatch --attach`) — **required for real codebases**.

| Mode | Budget | Use |
|---|---|---|
| Paste-only prompt | Soft ~80 KB; hard ~450 KB without attach | Tiny excerpts only |
| Zip attach | Prefer ≤5–10 MB after denylist | Default for audits and multi-file review |
| Multi-shard path zips | One zip per subsystem | Monorepos |

Source-only packing: `pack-codebase` (`git archive` or `gh` zipball) + denylist. Never `node_modules`, `dist`/`build`/`target`/`.next`, `extracted/`, `runtime-profile/`, `*.mitm`, secrets. See [codebase-packs.md](codebase-packs.md).

When a shard has attachments, dispatch **requires attach confirmation** by default (filename chip present; not stuck on Uploading). Escape hatch: `--no-require-attach-confirm` (not recommended).

## Shard admission

Each shard must define:

- stable shard ID;
- bounded objective;
- included/excluded scope;
- context delivery mode (attach paths and/or tiny paste);
- assumptions that may not be changed;
- deliverable shape (`default` or `findings` envelope);
- acceptance checks Codex can perform;
- dependencies and write-scope conflicts;
- explicit instruction not to claim repository execution.

Do not delegate secrets, credentials, private keys, raw cookies/tokens, or unnecessary proprietary context.

## Result envelope

### `default`

```text
<<<CODEX_SHARD_RESULT:<shard-id>>>
status: complete|partial|blocked
summary: ...
evidence:
- ...
recommendations:
- ...
proposed_changes:
- path: ...
  intent: ...
risks:
- ...
unresolved:
- ...
<<<END_CODEX_SHARD_RESULT:<shard-id>>>
```

### `findings` (bug audit)

```text
<<<CODEX_SHARD_RESULT:<shard-id>>>
status: complete|partial|blocked
summary: ...
findings:
- id: F1
  severity: critical|high|medium|low   # one concrete value, not the union
  confidence: high|medium|low
  title: ...
  location: path:line-or-symbol
  evidence: ...
  impact: ...
  fix_intent: ...
proposed_changes:
- path: ...
  intent: ...
  related_finding: F1
risks:
- ...
unresolved:
- ...
<<<END_CODEX_SHARD_RESULT:<shard-id>>>
```

Collector accepts matching shard IDs only. Findings mode rejects template severity unions and missing concrete `severity:` lines. See [bug-audit.md](bug-audit.md).

## Failure semantics

| Status | Meaning |
|---|---|
| `queued` | Registered, not dispatched |
| `dispatched` | Bound to a target |
| `waiting` | No durable complete envelope yet |
| `collected` | Envelope written and hashed |
| `failed` | Worker cannot satisfy contract; reason recorded |
| `superseded` | Orchestrator replaced the shard |

Timeout is not failure. Long Pro work stays `waiting` until deadline or explicit cancel.

## Lease contract

Each active shard has at most one lease: `owner`, `acquired_at`, `expires_at` (UTC); renewable TTL (default 120–180 min on poll); target bound only by lease owner; release after durable collect + close.

Unexpired foreign lease blocks dispatch/result/fail/reassign. Expiry allows takeover but does not imply the old target is safe — inspect, then rebind or close.

## Apply-back gate

Before applying any worker recommendation:

1. Re-read current repository authority for cited files.  
2. Confirm the claim still matches current state.  
3. Check write-scope conflicts with other shards and user changes.  
4. Convert advisory output into a Codex-owned edit plan.  
5. Preserve rollback and external-action rules.  
6. Verify independently (tests / typecheck / repro) — worker text is never completion proof.  

For findings envelopes: tag each finding `confirmed` | `likely` | `rejected` | `out_of_scope` in a host note before editing.
