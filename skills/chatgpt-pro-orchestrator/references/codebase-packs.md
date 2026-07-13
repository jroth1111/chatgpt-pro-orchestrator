# Codebase packs (source only, no build artifacts)

How to give Pro workers a codebase without shipping `node_modules`, build outputs, profiles, or capture dumps.

## Constraint

Workers have **no host filesystem**. They only see what the Chat UI receives:

1. **Short assignment text** in the composer, and  
2. **Attachments** driven by CDP (`dispatch --attach` / `add-shard --attach`) — preferred for codebases.

Paste-only multi-hundred-KB markdown **does not scale** (composer limits, model attention, dispatch time). Zip attach does.

| Mode | When |
|---|---|
| **zip + `--attach`** (default for audits) | Any real source tree; assignment stays small |
| **markdown paste** | Tiny excerpts / single files / < ~80 KB total prompt |
| **multi-shard path zips** | Large monorepos — one zip per subsystem |

Never paste raw `extracted/`, `runtime-profile/`, or `node_modules`.

## Preferred packers (ranked)

| Tool | Use when |
|---|---|
| **`git archive`** (`--source auto|git-archive`) | Local git repo; best — tracked files only + `export-ignore` |
| **`filesystem` walk** (`--source auto|filesystem`) | Non-git or dirty WIP trees; still denylists artifacts |
| **`gh api …/zipball/{ref}`** | Need GitHub’s zip of a **pushed** ref (private-repo OK via `gh` auth) |
| **`gh release download --archive=zip`** | Snapshot of a **release tag** only |
| **`gh repo archive`** | **Not a zip** — marks the repo archived on GitHub; never use for packing |

`--source auto` (default): git-archive when `.git` exists, else filesystem walk.

### git archive (local, best)

```bash
# via skill helper (recommended)
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$PWD" \
  --out /tmp/code.zip \
  --format zip

# raw git (equivalent core)
git archive --format=zip -o /tmp/code.zip HEAD
git archive --format=zip -o /tmp/skill.zip HEAD:skills/chatgpt-pro-orchestrator
```

Honors **`.gitattributes` `export-ignore`**. Add durable excludes there:

```gitattributes
extracted/ export-ignore
runtime-profile/ export-ignore
**/node_modules/ export-ignore
**/dist/ export-ignore
**/build/ export-ignore
**/target/ export-ignore
**/.next/ export-ignore
*.mitm export-ignore
```

### gh zipball (remote ref)

```bash
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$PWD" \
  --out /tmp/code.zip \
  --format zip \
  --source gh-zipball \
  --ref main

# raw gh
gh api "repos/OWNER/REPO/zipball/main" > /tmp/code.zip
```

Same class of tree as GitHub **Code → Download ZIP** (committed tree on that ref; respects `export-ignore`).

### gh release source archive

```bash
gh release download v1.2.3 --archive=zip -O /tmp/source.zip
```

Only when you intentionally pin a release tag.

## Mandatory denylist (beyond gitignore)

Even if tracked, **refuse or strip** these path patterns from packs used for Pro:

| Pattern | Reason |
|---|---|
| `node_modules/`, `bower_components/` | dependency trees |
| `dist/`, `build/`, `out/`, `target/`, `.next/`, `coverage/` | build output |
| `extracted/` | bulk decompile dumps |
| `runtime-profile/` | local app profile / caches |
| `*.mitm`, large capture `*.jsonl` (unless shard is about them) | runtime captures |
| `.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*` | secrets |
| `.git/` | never needed inside the pack |

`pack-codebase` applies this denylist after archive when possible, and **fails** if the result still looks artifact-heavy (size / banned path hits).

## Size and shape for Pro

| Mode | Guidance |
|---|---|
| **Composer prompt** (assignment + envelope) | Prefer **≤ ~80 KB**; hard refuse ~**450 KB** without `--attach` / `--allow-large-paste` |
| **Zip attach** (`--attach`) | Prefer **≤ ~5–10 MB** after denylist; path-scope larger trees |
| **Markdown paste of tree** | Only if total prompt stays under soft limit; otherwise convert to zip attach |
| **Multi-shard** | Map/reduce: each shard gets one path package or concern |

Prefer **allowlist paths** (`--paths src,package.json`) over whole monorepos.

## Attach dispatch (default)

```bash
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$TARGET" --out packs/src.zip --format zip --paths src

python3 <skill>/scripts/pro_orchestrator.py add-shard \
  --root "$ROOT" --run-id "$RUN" --shard-id s1 \
  --title "Review" --prompt-file assignment.md \
  --attach packs/src.zip

# Low-level driver:
node <skill>/scripts/pro_chat_cdp.mjs dispatch \
  --target-id … --prompt-file assignment.md --model Pro \
  --attach /abs/path/packs/src.zip --require-attach-confirm true
```

Attachment uses the composer’s hidden `input[type=file]` / “Add files and more” via CDP (`DOM.setFileInputFiles`), not a chat API. Dispatch waits until the chip is present and not “Uploading”, then types the prompt and sends. Shards with attachments **require attach confirm by default**.

## Workflow with this skill

```bash
# 1) Source-only zip
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$TARGET" \
  --out .codex/pro-chat-runs/<run-id>/packs/s1.zip \
  --format zip \
  --paths src,package.json \
  --max-bytes 8000000

# 2) Short assignment only + attach (do not cat the pack into the prompt)
python3 <skill>/scripts/pro_orchestrator.py add-shard \
  --root "$ROOT" --run-id <run-id> --shard-id s1 \
  --title "..." --prompt-file assignment.md \
  --attach .codex/pro-chat-runs/<run-id>/packs/s1.zip

# Tiny excerpt only (optional markdown paste under soft budget):
python3 <skill>/scripts/pro_orchestrator.py pack-codebase \
  --repo-root "$PWD" --out packs/snippet.md \
  --format markdown --paths src/one-file.ts --max-bytes 80000
```

## Anti-patterns

| Don't | Do |
|---|---|
| Zip the whole dirty tree with `zip -r` | `git archive` / `pack-codebase` |
| Include `node_modules` “just in case” | Allowlist source paths |
| Dump `extracted/` into one Pro chat | Shard + allowlist |
| Use `gh repo archive` expecting a zip | Use `git archive` or `gh api …/zipball` |
| Paste multi-hundred-KB packs into the prompt | Zip + `add-shard --attach` |
| Cat pack into assignment.md | Keep assignment short; attach zip |

## Authority

Codex owns packing and filtering. Pro only reasons over what you ship. Never claim the worker can `git clone` or read the host disk.
