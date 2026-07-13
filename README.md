# chatgpt-app-new

## Intent

**Steer the official macOS ChatGPT app** — drive it as a real UI client (CDP + native controls), do not replace it with unofficial HTTP/WebSocket clients or reimplemented auth.

Coding agents use this skill to:

- open Pro chats in **one** running ChatGPT desktop process
- send assignments (and source-only zip attachments)
- wait for generation using the **Stop** control as the completion signal
- collect structured result envelopes, then **reconcile and apply changes themselves**

ChatGPT remains the inference runtime. Local agents own planning, filesystem, verification, and completion claims.

## Public

| Path | Description |
|---|---|
| [`skills/chatgpt-pro-orchestrator`](skills/chatgpt-pro-orchestrator/) | Orchestrate up to 3 Pro worker windows inside one macOS ChatGPT app; source-only packs; findings envelopes |

Reverse-engineering captures and private analysis live under `reverse-engineering/` and are **gitignored** (not part of a public release).

## Private (not published)

| Path | Description |
|---|---|
| `reverse-engineering/` | Captures, mitm dumps, RE scripts, profiles — local only |

## Install skill (local)

```bash
# Symlink or copy into your agent skills directory, e.g.:
ln -sfn "$PWD/skills/chatgpt-pro-orchestrator" ~/.agents/skills/chatgpt-pro-orchestrator
```

Requires: macOS, authenticated ChatGPT desktop app (Pro for long-running workers), Node 22+, Python 3.10+.

See [`skills/chatgpt-pro-orchestrator/SKILL.md`](skills/chatgpt-pro-orchestrator/SKILL.md) for usage.
