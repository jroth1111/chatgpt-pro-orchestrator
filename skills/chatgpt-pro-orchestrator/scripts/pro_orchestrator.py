#!/usr/bin/env python3
"""
ChatGPT Pro orchestrator — drive one desktop ChatGPT app as parallel Pro workers.

Invariants:
  - One ChatGPT main process (reuse if running, else launch with CDP).
  - Parallelism = windows/threads inside that app (max 3 workers), not multi-app.
  - Generation signal = visible Stop control (see completion-signals.md).
  - Prune orphan windows; close workers after collect; never pile floating chats.
  - CDP blips are transient; permanent stale only when target missing while CDP is up.
  - Drive UI only — no ChatGPT HTTP/WS reimplementation.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA = 2
DEFAULT_PORTS = (9237, 9229)
CHATGPT_BIN = "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"
# Composer paste budgets (assignment text only). Codebases ride as zip --attach.
PASTE_SOFT_BYTES = 80_000
PASTE_HARD_BYTES = 450_000


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def parse_time(value):
    return dt.datetime.fromisoformat(value)


def parse_bool(value):
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise argparse.ArgumentTypeError("expected boolean-like value (true/false, 1/0, yes/no, on/off)")


def require_lease(item, owner):
    lease = item.get("lease")
    if not lease or lease.get("owner") != owner:
        raise SystemExit("active lease is missing or owned by another orchestrator")
    if parse_time(lease["expires_at"]) <= dt.datetime.now(dt.timezone.utc):
        raise SystemExit("lease expired; renew or reacquire before mutation")


def run_dir(root, run_id):
    return Path(root).resolve() / ".codex" / "pro-chat-runs" / run_id


def load(root, run_id):
    path = run_dir(root, run_id) / "run.json"
    if not path.exists():
        raise SystemExit(f"run not found: {path}")
    return path, json.loads(path.read_text(encoding="utf-8"))


def save(path, state):
    state["updated_at"] = now()
    state["schema"] = state.get("schema") or SCHEMA
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def shard(state, shard_id):
    try:
        return state["shards"][shard_id]
    except KeyError:
        raise SystemExit(f"unknown shard: {shard_id}")


def default_cdp_script():
    return Path(__file__).resolve().parent / "pro_chat_cdp.mjs"


def append_poll_log(directory, event):
    path = directory / "poll-log.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def envelope_bounds(shard_id: str):
    start = f"<<<CODEX_SHARD_RESULT:{shard_id}>>>"
    end = f"<<<END_CODEX_SHARD_RESULT:{shard_id}>>>"
    return start, end


def extract_envelope(text: str, shard_id: str):
    start, end = envelope_bounds(shard_id)
    if start not in text or end not in text:
        return None
    # Prefer the last matching pair (assistant reply after prompt template).
    last = None
    from_idx = 0
    while True:
        a = text.find(start, from_idx)
        if a < 0:
            break
        b = text.find(end, a + len(start))
        if b < 0:
            break
        last = text[a : b + len(end)]
        from_idx = b + len(end)
    return last


ENVELOPE_BODIES = {
    "default": """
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
""".strip(),
    "findings": """
status: complete|partial|blocked
summary: ...
findings:
- id: F1
  severity: critical|high|medium|low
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
""".strip(),
}


def envelope_body(envelope: str = "default") -> str:
    key = (envelope or "default").strip().lower()
    if key not in ENVELOPE_BODIES:
        raise SystemExit(f"unknown envelope mode: {envelope} (want default|findings)")
    return ENVELOPE_BODIES[key]


def is_placeholder_envelope(text, shard_id, min_summary_chars=24, envelope: str = "default"):
    """Reject the prompt template pasted into the chat UI, not a filled worker result."""
    env = extract_envelope(text, shard_id)
    if not env:
        return True, "result envelope missing or mismatched"
    start, end = envelope_bounds(shard_id)
    if not env.startswith(start) or not env.endswith(end):
        return True, "result envelope missing or mismatched"
    inner = env[len(start) : -len(end)]
    mode = (envelope or "default").strip().lower()

    if "status: complete|partial|blocked" in inner:
        return True, "result still contains prompt template status line"
    if re.search(r"summary:\s*\.\.\.", inner):
        return True, "result still contains placeholder ellipsis summary"
    if re.search(r"(?m)^\s*-\s*\.\.\.\s*$", inner):
        return True, "result still contains placeholder ellipsis list items"
    if not re.search(r"(?m)^\s*status:\s*(complete|partial|blocked)\s*$", inner):
        return True, "result missing concrete status value"
    summary_match = re.search(r"(?m)^\s*summary:\s*(.+)$", inner)
    summary = summary_match.group(1).strip() if summary_match else ""
    if len(summary) < min_summary_chars:
        return True, f"summary too short ({len(summary)} < {min_summary_chars}); likely incomplete"

    if mode == "findings":
        # Template still uses the union severity line; filled results must pick one value.
        if re.search(r"(?m)^\s*severity:\s*critical\|high\|medium\|low\s*$", inner):
            return True, "findings envelope still contains template severity union"
        if re.search(r"(?m)^\s*title:\s*\.\.\.\s*$", inner):
            return True, "findings envelope still contains placeholder title"
        if re.search(r"(?m)^\s*location:\s*path:line-or-symbol\s*$", inner):
            return True, "findings envelope still contains template location"
        severities = re.findall(
            r"(?m)^\s*severity:\s*(critical|high|medium|low)\s*$",
            inner,
        )
        if not severities:
            return True, "findings envelope missing concrete severity lines"
        if not re.search(r"(?m)^\s*findings:\s*$", inner):
            return True, "findings envelope missing findings: section"
    return False, None


def template_inner_hash(shard_id: str, envelope: str = "default") -> str:
    """Hash of the canned template inner body used by add-shard."""
    del shard_id  # hash is envelope-mode content only; shard id is in sentinels
    return sha256_text(envelope_body(envelope))


def cdp_json(port: int, path: str = "/json/version", timeout: float = 2.0):
    url = f"http://127.0.0.1:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
        return None


def discover_cdp_ports(candidates=DEFAULT_PORTS):
    found = []
    for port in candidates:
        version = cdp_json(port, "/json/version")
        if not version:
            continue
        pages = cdp_json(port, "/json/list") or []
        page_count = sum(1 for t in pages if t.get("type") == "page")
        found.append(
            {
                "port": port,
                "browser": version.get("Browser"),
                "page_count": page_count,
                "webSocketDebuggerUrl": version.get("webSocketDebuggerUrl"),
            }
        )
    return found


def list_chatgpt_mains():
    """Return ChatGPT.app main processes (not Helpers/Renderer). Uses ps, not pgrep -f."""
    try:
        out = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        return []
    mains = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_s, _, cmd = line.partition(" ")
        cmd = cmd.strip()
        if not cmd.startswith(CHATGPT_BIN):
            continue
        port = None
        m = re.search(r"--remote-debugging-port=(\d+)", cmd)
        if m:
            port = int(m.group(1))
        udd = None
        m = re.search(r"--user-data-dir=(\S+)", cmd)
        if m:
            udd = m.group(1)
        mains.append(
            {
                "pid": int(pid_s),
                "command": cmd,
                "has_cdp_flag": port is not None or "--remote-debugging-port" in cmd,
                "debug_port": port,
                "user_data_dir": udd,
            }
        )
    return mains


def count_chatgpt_main_processes():
    mains = list_chatgpt_mains()
    return len(mains), [str(m["pid"]) for m in mains]


def list_page_ids(port: int):
    pages = cdp_json(port, "/json/list") or []
    return [t["id"] for t in pages if t.get("type") == "page" and t.get("id")]


def bound_worker_ids(state, statuses=None):
    """Active worker target ids for a run. Default: only open work (not collected)."""
    statuses = statuses or {"dispatched", "waiting"}
    return {
        item["target_id"]
        for item in state.get("shards", {}).values()
        if item.get("target_id") and item.get("status") in statuses and not item.get("stale_target")
    }


def live_page_ids(port: int):
    return set(list_page_ids(port))


def close_target_quiet(cdp: Path, port: int, target_id: str):
    if not target_id:
        return {"target_id": target_id, "closed": False, "reason": "missing"}
    proc = run_cdp(cdp, port, "close-target", "--target-id", target_id, timeout=30)
    return {
        "target_id": target_id,
        "closed": proc.returncode == 0,
        "exit": proc.returncode,
        "out": ((proc.stdout or proc.stderr or "").strip())[:120],
    }


def prune_orphan_pages(*, root, run_id, port: int, cdp_script: Path | None = None, close_collected: bool = True):
    """
    Close CDP pages that are not active workers for this run.
    Keeps: this run's dispatched/waiting targets that still exist + one host page.
    Also clears ledger target_ids that no longer exist (fossils).
    Never kills the ChatGPT app process.
    """
    cdp = Path(cdp_script or default_cdp_script()).resolve()
    path, state = load(root, run_id)
    port = int(port)
    live = live_page_ids(port)
    workers = bound_worker_ids(state)
    # Drop fossils: targets recorded but not live
    fossils = []
    for item in state["shards"].values():
        tid = item.get("target_id")
        if tid and tid not in live and item.get("status") in {"dispatched", "waiting", "collected", "failed"}:
            fossils.append(item["id"])
            if item.get("status") in {"dispatched", "waiting"}:
                item["stale_target"] = True
                item["failure"] = item.get("failure") or "target missing from CDP (orphan prune)"
            item["target_id"] = None
    if fossils:
        save(path, state)
        path, state = load(root, run_id)
        workers = bound_worker_ids(state)

    # Optionally close windows for already-collected shards still bound
    closed = []
    if close_collected:
        path, state = load(root, run_id)
        for item in state["shards"].values():
            if item.get("status") == "collected" and item.get("target_id"):
                tid = item["target_id"]
                if tid in live:
                    closed.append(close_target_quiet(cdp, port, tid))
                item["target_id"] = None  # release binding after collect
        save(path, state)
        live = live_page_ids(port)
        path, state = load(root, run_id)
        workers = bound_worker_ids(state)

    keep = set(workers) & live
    non_workers = [pid for pid in live if pid not in keep]
    host = non_workers[-1] if non_workers else None
    if host:
        keep.add(host)
    for pid in list(live):
        if pid in keep:
            continue
        closed.append(close_target_quiet(cdp, port, pid))
    remaining = list_page_ids(port)
    return {
        "port": port,
        "workers_kept": sorted(workers & set(remaining)),
        "host_kept": host if host in remaining else (remaining[0] if remaining else None),
        "fossils_cleared": fossils,
        "closed": closed,
        "pages_remaining": remaining,
        "pages_remaining_count": len(remaining),
        "chatgpt_main_processes": count_chatgpt_main_processes()[0],
        "policy": "one app; prune extra windows; max workers+host",
    }


def resolve_port(state, port_arg=None):
    if port_arg is not None:
        return int(port_arg)
    binding = state.get("binding") or {}
    if binding.get("port"):
        return int(binding["port"])
    return 9237


def default_user_data_dir(root) -> Path:
    return Path(root).resolve() / "runtime-profile"


def wait_for_cdp(port: int, timeout_s: float = 40.0):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        version = cdp_json(port, "/json/version", timeout=1.5)
        if version:
            return version
        time.sleep(0.4)
        last = "no version yet"
    raise SystemExit(f"CDP did not become ready on port {port} within {timeout_s}s ({last})")


def terminate_pids(pids, grace_s: float = 8.0):
    import signal

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + grace_s
    remaining = set(pids)
    while remaining and time.time() < deadline:
        still = set()
        for pid in remaining:
            try:
                os.kill(pid, 0)
                still.add(pid)
            except ProcessLookupError:
                pass
        remaining = still
        if remaining:
            time.sleep(0.25)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def launch_chatgpt(*, port: int, user_data_dir: Path, log_dir: Path):
    user_data_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    stdout = open(log_dir / "chatgpt-ensure.stdout.log", "ab")
    stderr = open(log_dir / "chatgpt-ensure.stderr.log", "ab")
    proc = subprocess.Popen(
        [
            CHATGPT_BIN,
            f"--user-data-dir={user_data_dir}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
        ],
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )
    return proc.pid


def ensure_chatgpt_app(
    *,
    root,
    port: int | None = None,
    user_data_dir: str | Path | None = None,
    wait_seconds: float = 40.0,
    allow_relaunch_without_cdp: bool = True,
):
    """
    Ensure exactly one driveable ChatGPT instance:

    1. If CDP is already up on a known port → reuse it (do not launch another app).
    2. Else if ChatGPT is running without usable CDP → stop that single instance and
       relaunch it with CDP (still one app; required to drive UI).
    3. Else if no ChatGPT is running → launch one with CDP.
    4. Never leave multiple main processes running.
    """
    preferred = int(port or 9237)
    root_path = Path(root).resolve()
    udd = Path(user_data_dir) if user_data_dir else default_user_data_dir(root_path)
    log_dir = root_path / ".codex" / "pro-chat-runs"
    report = {
        "ts": now(),
        "policy": "reuse_running_else_launch; one_app_only",
        "preferred_port": preferred,
        "user_data_dir": str(udd),
    }

    # 1) Reuse existing CDP endpoint if any.
    candidates = tuple(dict.fromkeys([preferred, *DEFAULT_PORTS]))
    discovered = discover_cdp_ports(candidates)
    if discovered:
        discovered.sort(key=lambda d: (0 if d["port"] == preferred else 1, -d["page_count"], d["port"]))
        chosen = discovered[0]
        mains = list_chatgpt_mains()
        # If multiple mains somehow exist, refuse rather than drive the wrong one.
        if len(mains) > 1:
            raise SystemExit(
                f"multiple ChatGPT main processes { [m['pid'] for m in mains] }; "
                "quit extras so only one remains, then retry ensure/bind-app"
            )
        report.update(
            {
                "action": "reused_existing_cdp",
                "port": chosen["port"],
                "browser": chosen.get("browser"),
                "page_count": chosen.get("page_count"),
                "discovered": discovered,
                "mains": mains,
                "launched": False,
            }
        )
        return report

    mains = list_chatgpt_mains()
    report["mains_before"] = mains

    # Too many apps: keep none for relaunch path — terminate all then launch one.
    if len(mains) > 1:
        terminate_pids([m["pid"] for m in mains])
        mains = list_chatgpt_mains()
        report["terminated_extras"] = True

    if mains and not allow_relaunch_without_cdp:
        raise SystemExit(
            f"ChatGPT running (pids {[m['pid'] for m in mains]}) but no CDP on {list(candidates)}; "
            "relaunch with --remote-debugging-port or pass allow relaunch"
        )

    if mains:
        # Prefer preserving an existing user-data-dir if present on the sole process.
        if mains[0].get("user_data_dir"):
            udd = Path(mains[0]["user_data_dir"])
            report["user_data_dir"] = str(udd)
        terminate_pids([m["pid"] for m in mains])
        report["action"] = "relaunched_running_app_with_cdp"
        report["terminated_pids"] = [m["pid"] for m in mains]
    else:
        report["action"] = "launched_new_app"

    if not Path(CHATGPT_BIN).exists():
        raise SystemExit(f"ChatGPT binary missing: {CHATGPT_BIN}")

    pid = launch_chatgpt(port=preferred, user_data_dir=udd, log_dir=log_dir)
    report["pid"] = pid
    report["launched"] = True
    version = wait_for_cdp(preferred, timeout_s=wait_seconds)
    pages = cdp_json(preferred, "/json/list") or []
    report.update(
        {
            "port": preferred,
            "browser": version.get("Browser"),
            "page_count": sum(1 for t in pages if t.get("type") == "page"),
            "mains_after": list_chatgpt_mains(),
        }
    )
    # Final single-app guard.
    n, pids = count_chatgpt_main_processes()
    if n > 1:
        raise SystemExit(f"ensure_chatgpt_app left multiple mains: {pids}")
    return report


def run_cdp(cdp_script: Path, port: int, *args: str, timeout: float | None = 120):
    cmd = ["node", str(cdp_script), *args, "--port", str(port)]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def cmd_init(args):
    directory = run_dir(args.root, args.run_id)
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "prompts").mkdir()
    (directory / "results").mkdir()
    objective = Path(args.objective_file).read_text(encoding="utf-8")
    (directory / "objective.md").write_text(objective, encoding="utf-8")
    state = {
        "schema": SCHEMA,
        "run_id": args.run_id,
        "created_at": now(),
        "updated_at": now(),
        "objective_file": "objective.md",
        "binding": None,
        "shards": {},
    }
    save(directory / "run.json", state)
    print(directory)


def normalize_attach_paths(raw) -> list[str]:
    """Accept comma-separated string, list, or None → absolute existing paths."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        parts = []
        for item in raw:
            parts.extend(str(item).split(","))
    else:
        parts = str(raw).split(",")
    out = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        path = Path(p).expanduser().resolve()
        if not path.is_file():
            raise SystemExit(f"attachment not found or not a file: {path}")
        out.append(str(path))
    return out


def cmd_add(args):
    path, state = load(args.root, args.run_id)
    if args.shard_id in state["shards"]:
        raise SystemExit(f"duplicate shard: {args.shard_id}")
    body = Path(args.prompt_file).read_text(encoding="utf-8").rstrip()
    envelope = (getattr(args, "envelope", None) or "default").strip().lower()
    template = envelope_body(envelope)
    attachments = normalize_attach_paths(getattr(args, "attach", None))
    extra = ""
    if envelope == "findings":
        extra = (
            "This shard uses the findings envelope. Every real defect needs severity, "
            "confidence, location, evidence, impact, and fix_intent. Do not invent line numbers.\n"
        )
    if attachments:
        names = ", ".join(Path(a).name for a in attachments)
        extra += (
            f"Codebase context is attached as file(s): {names}. "
            "Open/read the attachment(s); do not claim host filesystem access beyond them.\n"
        )
    prompt = f"""You are inference shard {args.shard_id}. Work only on the bounded assignment below. Do not claim filesystem access, code execution, or external actions. Distinguish evidence from inference.

Return exactly one filled result envelope and no text outside it.
Do not echo the template literally. Replace every placeholder with concrete content.
status must be exactly one of: complete, partial, blocked.
{extra}
# Assignment: {args.title}

{body}

<<<CODEX_SHARD_RESULT:{args.shard_id}>>>
{template}
<<<END_CODEX_SHARD_RESULT:{args.shard_id}>>>
"""
    # Scale guard: huge paste prompts without attachments will not scale across codebases.
    if len(prompt) > PASTE_HARD_BYTES and not attachments and not getattr(args, "allow_large_paste", False):
        raise SystemExit(
            f"prompt is {len(prompt)} bytes without --attach (limit {PASTE_HARD_BYTES}). "
            "Use pack-codebase --format zip and add-shard --attach <zip>, "
            "or pass --allow-large-paste for an explicit override."
        )
    if len(prompt) > PASTE_SOFT_BYTES and not attachments:
        print(
            json.dumps(
                {
                    "warning": "large_paste_without_attach",
                    "prompt_bytes": len(prompt),
                    "soft_limit": PASTE_SOFT_BYTES,
                    "advice": "Prefer zip attach for codebase packs so size scales",
                }
            ),
            flush=True,
        )
    relative = f"prompts/{args.shard_id}.md"
    (path.parent / relative).write_text(prompt, encoding="utf-8")
    state["shards"][args.shard_id] = {
        "id": args.shard_id,
        "title": args.title,
        "status": "queued",
        "prompt": relative,
        "envelope": envelope,
        "attachments": attachments,
        "target_id": None,
        "temporary_chat": None,
        "lease": None,
        "result": None,
        "result_sha256": None,
        "dispatched_at": None,
        "collected_at": None,
        "failure": None,
        "format_followups": 0,
        "stale_target": False,
        "last_health": None,
    }
    save(path, state)
    print(path.parent / relative)


def cmd_bind_app(args):
    """
    Ensure one driveable ChatGPT, then record CDP binding on the run.

    - If ChatGPT already has CDP → reuse it (never start a second copy).
    - If ChatGPT is running without CDP → relaunch that single instance with CDP.
    - If none is running → launch one with CDP.
    """
    path, state = load(args.root, args.run_id)
    preferred = args.port if args.port is not None else 9237
    udd = getattr(args, "user_data_dir", None)
    ensured = ensure_chatgpt_app(
        root=args.root,
        port=preferred,
        user_data_dir=udd,
        wait_seconds=float(getattr(args, "wait_seconds", 40) or 40),
    )
    port = int(ensured["port"])
    discovered = discover_cdp_ports(tuple(dict.fromkeys([port, *DEFAULT_PORTS])))
    match = next((d for d in discovered if d["port"] == port), None)
    if not match:
        raise SystemExit(f"ensure reported port {port} but CDP is not reachable")

    state["binding"] = {
        "port": port,
        "bound_at": now(),
        "ensure_action": ensured.get("action"),
        "launched": bool(ensured.get("launched")),
        "pid": ensured.get("pid"),
        "browser": match.get("browser") or ensured.get("browser"),
        "page_count": match.get("page_count"),
        "user_data_dir": ensured.get("user_data_dir"),
        "discovered": discovered,
        "policy": "reuse_running_else_launch; one_app_only",
    }
    save(path, state)
    print(json.dumps({"binding": state["binding"], "ensure": ensured}, indent=2))


def cmd_doctor(args):
    """Fail-closed preflight for drive-only orchestration."""
    path = None
    state = None
    if args.run_id:
        path, state = load(args.root, args.run_id)
    report = {"ok": True, "checks": [], "binding": (state or {}).get("binding"), "ts": now()}

    def check(name, ok, detail):
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["ok"] = False

    cdp = Path(args.cdp_script).resolve()
    check("cdp_script", cdp.exists(), str(cdp))

    # One app process only. Multiple *windows/threads* inside it are fine; multiple apps are not.
    # doctor does not auto-launch unless --ensure is set (inspection vs mutation).
    if getattr(args, "ensure", False):
        try:
            ensured = ensure_chatgpt_app(
                root=args.root,
                port=getattr(args, "port", None) or 9237,
                user_data_dir=getattr(args, "user_data_dir", None),
            )
            check("ensure_chatgpt_app", True, ensured)
        except SystemExit as exc:
            check("ensure_chatgpt_app", False, str(exc))

    n_main, main_pids = count_chatgpt_main_processes()
    check(
        "single_chatgpt_app",
        n_main <= 1,
        {"main_processes": n_main, "pids": main_pids, "policy": "one app; many chat windows/threads"},
    )
    if n_main == 0:
        check(
            "chatgpt_running",
            False,
            "no ChatGPT main process; run bind-app / doctor --ensure (will launch one)",
        )

    ports = discover_cdp_ports()
    check("cdp_listener", bool(ports), ports or "none on 9237/9229 — use bind-app to ensure app+CDP")
    if len(ports) > 1:
        check(
            "single_cdp_endpoint",
            False,
            {"ports": ports, "detail": "multiple CDP ports usually means multiple app copies; use one"},
        )
    port = None
    if state and state.get("binding", {}).get("port"):
        port = int(state["binding"]["port"])
        live = cdp_json(port, "/json/version")
        check("bound_port_live", bool(live), {"port": port, "live": bool(live)})
    elif ports:
        port = ports[0]["port"]

    if port and cdp.exists():
        proc = run_cdp(cdp, port, "targets", timeout=60)
        check("targets_command", proc.returncode == 0, (proc.stdout or proc.stderr)[:500])
        if proc.returncode == 0:
            try:
                targets = json.loads(proc.stdout)
                pages = [t for t in targets if not t.get("state", {}).get("error")]
                # Zero pages is OK (app up, all windows closed). open-worker can create one.
                check(
                    "page_targets",
                    True,
                    {
                        "healthy_pages": len(pages),
                        "note": "0 pages is fine; open-worker creates a window",
                    },
                )
                if pages:
                    any_bridge = any((t.get("state") or {}).get("bridge") for t in pages)
                    check("electron_bridge", any_bridge, "bridge present on at least one page")
                else:
                    check(
                        "electron_bridge",
                        True,
                        "no pages yet — bridge will be checked after open-worker",
                    )
                # Soft warning: too many pages relative to active shards (orphans).
                if state:
                    workers = bound_worker_ids(state)
                    orphans = [t["id"] for t in pages if t.get("id") not in workers]
                    # host + workers is expected; orphans beyond one host are waste.
                    check(
                        "page_budget",
                        len(pages) <= max(4, len(workers) + 1),
                        {
                            "pages": len(pages),
                            "workers": len(workers),
                            "orphan_or_host": len(orphans),
                            "hint": "use prune-orphans; do not open extra app copies",
                        },
                    )
            except json.JSONDecodeError as exc:
                check("targets_parse", False, str(exc))

    if path and state:
        open_shards = [s for s in state["shards"].values() if s["status"] in {"dispatched", "waiting"}]
        stale = [s["id"] for s in open_shards if s.get("stale_target")]
        check("no_stale_targets_required", True, {"open": len(open_shards), "stale": stale})

    print(json.dumps(report, indent=2))
    if not report["ok"]:
        raise SystemExit(1)


def cmd_prune_orphans(args):
    """Close extra windows/pages; keep this run's live workers + one host. Never kills the app."""
    path, state = load(args.root, args.run_id)
    port = resolve_port(state, args.port)
    report = prune_orphan_pages(
        root=args.root,
        run_id=args.run_id,
        port=port,
        cdp_script=Path(args.cdp_script),
        close_collected=not getattr(args, "keep_collected_windows", False),
    )
    print(json.dumps(report, indent=2))
    if report.get("chatgpt_main_processes", 0) > 1:
        raise SystemExit("multiple ChatGPT app processes detected; quit extras manually")


def cmd_dispatched(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    if item["status"] not in {"queued", "waiting", "failed"}:
        raise SystemExit(f"cannot dispatch from {item['status']}")
    item.update(
        status="dispatched",
        target_id=args.target_id,
        dispatched_at=now(),
        failure=None,
        stale_target=False,
        format_followups=item.get("format_followups") or 0,
    )
    if args.temporary_chat is not None:
        item["temporary_chat"] = args.temporary_chat
    save(path, state)


def cmd_result(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    source = Path(args.result_file)
    text = source.read_text(encoding="utf-8")
    envelope = item.get("envelope") or "default"
    placeholder, reason = is_placeholder_envelope(text, args.shard_id, envelope=envelope)
    if placeholder:
        raise SystemExit(reason)
    # Reject exact template body if somehow collected.
    env = extract_envelope(text, args.shard_id)
    start, end = envelope_bounds(args.shard_id)
    inner = env[len(start) : -len(end)].strip() if env else ""
    if sha256_text(inner) == template_inner_hash(args.shard_id, envelope=envelope):
        raise SystemExit("result inner body matches add-shard template hash")
    relative = f"results/{args.shard_id}.md"
    destination = path.parent / relative
    destination.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    item.update(
        status="collected",
        result=relative,
        result_sha256=sha256_text(destination.read_text(encoding="utf-8")),
        collected_at=now(),
        stale_target=False,
    )
    save(path, state)
    print(destination)


def cmd_waiting(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    if item["status"] not in {"dispatched", "waiting"}:
        raise SystemExit(f"cannot mark waiting from {item['status']}")
    item["status"] = "waiting"
    save(path, state)


def cmd_fail(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    item.update(status="failed", failure=args.reason)
    save(path, state)


def cmd_status(args):
    _, state = load(args.root, args.run_id)
    port = resolve_port(state, getattr(args, "port", None))
    live = set()
    try:
        live = live_page_ids(port) if cdp_json(port, "/json/version") else set()
    except Exception:
        live = set()
    summary = {
        "run_id": state["run_id"],
        "updated_at": state["updated_at"],
        "binding": state.get("binding"),
        "app": {
            "main_processes": count_chatgpt_main_processes()[0],
            "cdp_port": port,
            "cdp_live": bool(live) or bool(cdp_json(port, "/json/version")),
            "page_count": len(live) if live else len(list_page_ids(port)) if cdp_json(port, "/json/version") else 0,
        },
        "counts": {},
        "shards": [],
    }
    for item in state["shards"].values():
        summary["counts"][item["status"]] = summary["counts"].get(item["status"], 0) + 1
        tid = item.get("target_id")
        row = {
            key: item.get(key)
            for key in (
                "id",
                "title",
                "status",
                "envelope",
                "target_id",
                "temporary_chat",
                "lease",
                "prompt",
                "result",
                "failure",
                "stale_target",
                "format_followups",
                "last_health",
            )
        }
        atts = item.get("attachments") or []
        row["attachment_count"] = len(atts)
        row["attachments"] = [Path(a).name for a in atts]
        row["target_live"] = bool(tid and tid in live) if live or cdp_json(port, "/json/version") else None
        summary["shards"].append(row)
    print(json.dumps(summary, indent=2))


def cmd_watch(args):
    """
    Non-interruptive multi-shard status: ledger + health per open target.
    Does not click, type, collect, or follow-up.
    """
    path, state = load(args.root, args.run_id)
    port = resolve_port(state, getattr(args, "port", None))
    cdp = Path(args.cdp_script).resolve()
    if not getattr(args, "no_ensure", False):
        # ensure keeps CDP reachable without opening workers
        try:
            ensure_chatgpt_app(root=args.root, port=port, user_data_dir=getattr(args, "user_data_dir", None))
            path, state = load(args.root, args.run_id)
            if state.get("binding", {}).get("port"):
                port = int(state["binding"]["port"])
        except SystemExit as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            raise

    live = live_page_ids(port) if cdp_json(port, "/json/version") else set()
    rows = []
    for item in state["shards"].values():
        tid = item.get("target_id")
        row = {
            "id": item["id"],
            "title": item.get("title"),
            "status": item.get("status"),
            "target_id": tid,
            "target_live": bool(tid and tid in live),
            "stale_target": item.get("stale_target"),
            "result": item.get("result"),
            "failure": item.get("failure"),
            "health": None,
            "advice": None,
        }
        if tid and tid in live and item.get("status") in {"dispatched", "waiting"}:
            try:
                proc = run_cdp(cdp, port, "health", "--target-id", tid, timeout=45)
                if proc.returncode == 0:
                    health = json.loads(proc.stdout)
                    row["health"] = health
                    if health.get("generating"):
                        row["advice"] = "leave_alone_generating"
                    else:
                        row["advice"] = "safe_to_collect"
                else:
                    kind = classify_cdp_error((proc.stderr or proc.stdout or "").strip())
                    row["health"] = {"error": (proc.stderr or proc.stdout or "")[:300], "kind": kind}
                    row["advice"] = "retry_later" if kind == "cdp_unavailable" else "rebind_or_inspect"
            except subprocess.TimeoutExpired:
                row["health"] = {"error": "health timeout", "kind": "cdp_unavailable"}
                row["advice"] = "retry_later"
        elif item.get("status") == "collected":
            row["advice"] = "done"
        elif item.get("status") == "queued":
            row["advice"] = "dispatch"
        elif tid and tid not in live:
            row["advice"] = "target_gone_rebind"
        else:
            row["advice"] = "inspect"
        rows.append(row)

    report = {
        "ok": True,
        "run_id": args.run_id,
        "ts": now(),
        "mode": "non_interruptive",
        "app": {
            "main_processes": count_chatgpt_main_processes()[0],
            "port": port,
            "page_count": len(live),
        },
        "shards": rows,
        "all_collected": bool(state["shards"])
        and all(s.get("status") == "collected" for s in state["shards"].values()),
    }
    print(json.dumps(report, indent=2))


def cmd_ready(args):
    _, state = load(args.root, args.run_id)
    ready = [item["id"] for item in state["shards"].values() if item["status"] == "queued"]
    waiting = [item["id"] for item in state["shards"].values() if item["status"] in {"dispatched", "waiting"}]
    collected = [item["id"] for item in state["shards"].values() if item["status"] == "collected"]
    print(
        json.dumps(
            {
                "ready_to_dispatch": ready,
                "waiting": waiting,
                "collected": collected,
                "all_collected": bool(state["shards"]) and len(collected) == len(state["shards"]),
            },
            indent=2,
        )
    )


def cmd_lease(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    current = item.get("lease")
    instant = dt.datetime.now(dt.timezone.utc)
    if current and parse_time(current["expires_at"]) > instant and current["owner"] != args.owner:
        raise SystemExit(f"lease owned by {current['owner']} until {current['expires_at']}")
    item["lease"] = {
        "owner": args.owner,
        "acquired_at": current["acquired_at"] if current and current["owner"] == args.owner else instant.isoformat(),
        "expires_at": (instant + dt.timedelta(minutes=args.ttl_minutes)).isoformat(),
    }
    save(path, state)
    print(json.dumps(item["lease"]))


def cmd_release(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.owner)
    item["lease"] = None
    save(path, state)


def renew_lease_for_owner(path, state, shard_id, owner, ttl_minutes):
    item = shard(state, shard_id)
    require_lease(item, owner)
    instant = dt.datetime.now(dt.timezone.utc)
    lease = item["lease"]
    item["lease"] = {
        "owner": owner,
        "acquired_at": lease.get("acquired_at") or instant.isoformat(),
        "expires_at": (instant + dt.timedelta(minutes=ttl_minutes)).isoformat(),
    }
    save(path, state)
    return item["lease"]


def classify_cdp_error(err: str) -> str:
    """
    Classify driver/CDP failures for poll recovery.

    Returns one of:
      - cdp_unavailable: endpoint/transport blip — retry next cycle, never permanent stale
      - target_missing: CDP up but this target id is gone — may mark stale
      - other: unknown — retry, do not permanent-stale
    """
    err_l = (err or "").lower()
    if any(
        token in err_l
        for token in (
            "fetch failed",
            "cdp target discovery failed",
            "econnrefused",
            "connection refused",
            "connect timeout",
            "network",
            "socket hang up",
            "cdp websocket",
            "not open",
        )
    ):
        return "cdp_unavailable"
    if "target not found" in err_l:
        return "target_missing"
    return "other"


def apply_health_failure(item, entry, err: str):
    """Mutate shard+entry for a failed health probe. Never permanent-stale on CDP blips."""
    kind = classify_cdp_error(err)
    item["status"] = "waiting"
    item["last_health"] = {"error": (err or "")[:400], "ts": now(), "kind": kind}
    if kind == "cdp_unavailable":
        item["stale_target"] = False
        entry["outcome"] = "cdp_unavailable"
    elif kind == "target_missing":
        item["stale_target"] = True
        item["failure"] = f"target missing: {(err or '')[:200]}"
        entry["outcome"] = "stale_target"
    else:
        item["stale_target"] = False
        entry["outcome"] = "health_error"
    entry["detail"] = (err or "")[:400]
    entry["error_kind"] = kind
    return kind


def cmd_mark_stale(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    item["stale_target"] = True
    item["status"] = "waiting"
    item["failure"] = args.reason or "target missing or stale; rebind required"
    save(path, state)
    print(json.dumps({"shard_id": args.shard_id, "stale_target": True}))


def cmd_clear_stale(args):
    path, state = load(args.root, args.run_id)
    cleared = []
    for sid, item in state["shards"].items():
        if args.shard_id and sid != args.shard_id:
            continue
        try:
            require_lease(item, args.lease_owner)
        except SystemExit:
            continue
        if item.get("stale_target") or (
            item.get("failure")
            and str(item["failure"]).startswith(("health failed", "target missing", "stale target"))
        ):
            item["stale_target"] = False
            if item.get("failure") and str(item["failure"]).startswith(
                ("health failed", "target missing", "stale target")
            ):
                item["failure"] = None
            cleared.append(sid)
    save(path, state)
    print(json.dumps({"cleared": cleared}))


def review_waiting_shards(args, path, state):
    """One slow review pass: health + UI collect for each open Pro shard."""
    cdp = Path(args.cdp_script).resolve()
    if not cdp.exists():
        raise SystemExit(f"cdp script missing: {cdp}")
    directory = path.parent
    results_dir = directory / "results"
    results_dir.mkdir(exist_ok=True)
    port = resolve_port(state, getattr(args, "port", None))

    open_ids = [item["id"] for item in state["shards"].values() if item["status"] in {"dispatched", "waiting"}]
    cycle = {
        "ts": now(),
        "run_id": args.run_id,
        "port": port,
        "interval_minutes": args.interval_minutes,
        "reviewed": [],
        "collected": [],
        "still_waiting": [],
        "errors": [],
        "followups": [],
    }

    for sid in open_ids:
        path, state = load(args.root, args.run_id)
        item = shard(state, sid)
        if item["status"] not in {"dispatched", "waiting"}:
            continue
        entry = {
            "shard_id": sid,
            "status_before": item["status"],
            "target_id": item.get("target_id"),
            "stale_target": item.get("stale_target"),
        }
        try:
            require_lease(item, args.lease_owner)
        except SystemExit as exc:
            entry["outcome"] = "lease_blocked"
            entry["detail"] = str(exc)
            cycle["errors"].append(entry)
            continue

        if not item.get("target_id"):
            entry["outcome"] = "missing_target"
            cycle["errors"].append(entry)
            continue

        renew_lease_for_owner(path, state, sid, args.lease_owner, args.lease_ttl_minutes)
        path, state = load(args.root, args.run_id)
        item = shard(state, sid)

        # Health snapshot (drive-only). Always re-probe — never skip solely because of prior stale.
        # CDP blips must NOT permanent-stale (bug that stalled live-3workers after 02:05Z).
        try:
            health_proc = run_cdp(cdp, port, "health", "--target-id", item["target_id"], timeout=45)
        except subprocess.TimeoutExpired:
            apply_health_failure(item, entry, "health command timeout")
            save(path, state)
            cycle["errors"].append(entry)
            cycle["still_waiting"].append(sid)
            cycle["reviewed"].append(entry)
            continue
        health = None
        if health_proc.returncode == 0:
            try:
                health = json.loads(health_proc.stdout)
            except json.JSONDecodeError:
                health = {"raw": health_proc.stdout}
        else:
            err = (health_proc.stderr or health_proc.stdout or "").strip()
            apply_health_failure(item, entry, err)
            save(path, state)
            cycle["errors"].append(entry)
            cycle["still_waiting"].append(sid)
            cycle["reviewed"].append(entry)
            continue

        # Successful health clears prior stale flag.
        item["stale_target"] = False
        if item.get("failure") and str(item["failure"]).startswith(("health failed", "target missing", "stale target")):
            item["failure"] = None
        item["last_health"] = {**(health if isinstance(health, dict) else {"value": health}), "ts": now()}
        save(path, state)
        entry["health"] = item["last_health"]
        entry["stale_target"] = False

        if isinstance(health, dict) and health.get("generating"):
            item["status"] = "waiting"
            save(path, state)
            entry["outcome"] = "generating"
            cycle["still_waiting"].append(sid)
            cycle["reviewed"].append(entry)
            continue

        out_file = results_dir / f"{sid}.md"
        collect_args = [
            "collect",
            "--target-id",
            item["target_id"],
            "--shard-id",
            sid,
            "--output",
            str(out_file),
            "--settle-ms",
            str(getattr(args, "settle_ms", 3000)),
        ]
        proc = run_cdp(cdp, port, *collect_args, timeout=60)
        entry["collect_exit"] = proc.returncode
        entry["collect_stdout"] = (proc.stdout or "").strip()
        entry["collect_stderr"] = (proc.stderr or "").strip()

        if proc.returncode == 0:
            try:
                text = out_file.read_text(encoding="utf-8")
                envelope = item.get("envelope") or "default"
                placeholder, reason = is_placeholder_envelope(text, sid, envelope=envelope)
                if placeholder:
                    raise SystemExit(reason)
                env = extract_envelope(text, sid)
                start, end = envelope_bounds(sid)
                inner = env[len(start) : -len(end)].strip() if env else ""
                if sha256_text(inner) == template_inner_hash(sid, envelope=envelope):
                    raise SystemExit("result inner body matches add-shard template hash")
                relative = f"results/{sid}.md"
                item.update(
                    status="collected",
                    result=relative,
                    result_sha256=sha256_text(text),
                    collected_at=now(),
                    failure=None,
                    stale_target=False,
                )
                # Close worker window after durable collect to stop window pile-up (one app, few windows).
                closed_target = item.get("target_id")
                if closed_target and not getattr(args, "keep_windows", False):
                    close_info = close_target_quiet(cdp, port, closed_target)
                    entry["window_closed"] = close_info
                    item["target_id"] = None
                save(path, state)
                entry["outcome"] = "collected"
                entry["result"] = relative
                cycle["collected"].append(sid)
            except SystemExit as exc:
                # One automatic format follow-up when not generating and only template/prose issues.
                followups = int(item.get("format_followups") or 0)
                if followups < 1 and not (isinstance(health, dict) and health.get("generating")):
                    envelope = item.get("envelope") or "default"
                    follow_bits = [
                        f"Return only the filled result envelope for shard {sid}.",
                        "Use status complete, partial, or blocked.",
                        "Do not echo placeholders.",
                        f"Start with <<<CODEX_SHARD_RESULT:{sid}>>> and end with <<<END_CODEX_SHARD_RESULT:{sid}>>>.",
                    ]
                    if envelope == "findings":
                        follow_bits.append(
                            "Include a findings: list with concrete severity "
                            "(critical|high|medium|low), confidence, location, evidence, impact, and fix_intent."
                        )
                    follow_text = " ".join(follow_bits)
                    follow = run_cdp(
                        cdp,
                        port,
                        "follow-up",
                        "--target-id",
                        item["target_id"],
                        "--prompt",
                        follow_text,
                        timeout=60,
                    )
                    item["format_followups"] = followups + 1
                    item["status"] = "waiting"
                    save(path, state)
                    entry["outcome"] = "format_followup_sent"
                    entry["detail"] = str(exc)
                    entry["followup_exit"] = follow.returncode
                    entry["followup_stderr"] = (follow.stderr or "").strip()[:300]
                    cycle["followups"].append(sid)
                    cycle["still_waiting"].append(sid)
                else:
                    item["status"] = "waiting"
                    save(path, state)
                    entry["outcome"] = "placeholder_rejected"
                    entry["detail"] = str(exc)
                    cycle["still_waiting"].append(sid)
            except Exception as exc:
                entry["outcome"] = "record_error"
                entry["detail"] = str(exc)
                cycle["errors"].append(entry)
                cycle["reviewed"].append(entry)
                continue
        elif proc.returncode == 10:
            item["status"] = "waiting"
            save(path, state)
            entry["outcome"] = "not_ready"
            cycle["still_waiting"].append(sid)
        else:
            err = (proc.stderr or proc.stdout or "").strip()
            kind = classify_cdp_error(err)
            item["status"] = "waiting"
            if kind == "target_missing":
                item["stale_target"] = True
                item["failure"] = f"stale target: {err[:200]}"
                entry["outcome"] = "stale_target"
            elif kind == "cdp_unavailable":
                item["stale_target"] = False
                entry["outcome"] = "cdp_unavailable"
            else:
                item["stale_target"] = False
                entry["outcome"] = "collect_error"
            entry["detail"] = err[:400]
            entry["error_kind"] = kind
            save(path, state)
            cycle["errors"].append(entry)
            cycle["still_waiting"].append(sid)
            cycle["reviewed"].append(entry)
            continue

        cycle["reviewed"].append(entry)

    path, state = load(args.root, args.run_id)
    waiting = [i["id"] for i in state["shards"].values() if i["status"] in {"dispatched", "waiting"}]
    collected = [i["id"] for i in state["shards"].values() if i["status"] == "collected"]
    cycle["waiting_after"] = waiting
    cycle["collected_after"] = collected
    cycle["all_collected"] = bool(state["shards"]) and len(collected) == len(state["shards"])
    cycle["next_poll_at"] = (
        None
        if cycle["all_collected"]
        else (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=args.interval_minutes)).isoformat()
    )
    append_poll_log(directory, cycle)
    return cycle, state


def cmd_poll(args):
    if args.interval_minutes < 1:
        raise SystemExit("interval-minutes must be >= 1")
    if args.max_hours <= 0:
        raise SystemExit("max-hours must be > 0")

    path, state = load(args.root, args.run_id)
    if getattr(args, "port", None) is None and state.get("binding", {}).get("port"):
        args.port = int(state["binding"]["port"])
    elif getattr(args, "port", None) is None:
        args.port = 9237

    # Keep one driveable app for the whole poll lifetime.
    if not getattr(args, "no_ensure", False):
        assert_single_app_or_ensure(args)
        path, state = load(args.root, args.run_id)
        args.port = resolve_port(state, args.port)

    deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=args.max_hours)
    cycle_index = 0
    sleep_before = bool(args.sleep_first)

    while True:
        if sleep_before:
            sleep_seconds = int(args.interval_minutes * 60)
            print(
                json.dumps(
                    {
                        "event": "sleep",
                        "seconds": sleep_seconds,
                        "until": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=sleep_seconds)).isoformat(),
                        "note": "Pro is slow; idle until next review",
                    }
                ),
                flush=True,
            )
            time.sleep(sleep_seconds)
        sleep_before = True

        cycle_index += 1
        path, state = load(args.root, args.run_id)
        open_count = sum(1 for i in state["shards"].values() if i["status"] in {"dispatched", "waiting"})
        if open_count == 0:
            report = {"event": "done", "reason": "no_open_shards", "run_id": args.run_id, "cycles": cycle_index - 1}
            print(json.dumps(report, indent=2), flush=True)
            append_poll_log(path.parent, report)
            return

        if dt.datetime.now(dt.timezone.utc) > deadline:
            report = {
                "event": "stopped",
                "reason": "max_hours_reached",
                "run_id": args.run_id,
                "deadline": deadline.isoformat(),
                "cycles": cycle_index - 1,
            }
            print(json.dumps(report, indent=2), flush=True)
            append_poll_log(path.parent, report)
            raise SystemExit(2)

        cycle, state = review_waiting_shards(args, path, state)
        cycle["event"] = "review"
        cycle["cycle"] = cycle_index
        print(json.dumps(cycle, indent=2), flush=True)

        if cycle["all_collected"]:
            report = {
                "event": "done",
                "reason": "all_collected",
                "run_id": args.run_id,
                "cycles": cycle_index,
                "collected": cycle["collected_after"],
            }
            print(json.dumps(report, indent=2), flush=True)
            append_poll_log(path.parent, report)
            return

        if args.once:
            report = {"event": "stopped", "reason": "once", "run_id": args.run_id, "cycle": cycle}
            print(json.dumps(report, indent=2), flush=True)
            return


def assert_single_app_or_ensure(args):
    """Reuse running ChatGPT if present; launch if not; never allow multiple mains."""
    port = getattr(args, "port", None)
    # Prefer bind/ensure so CDP is always available before UI drive.
    if getattr(args, "root", None) and getattr(args, "run_id", None):
        path, state = load(args.root, args.run_id)
        if port is None:
            port = resolve_port(state, None)
        if not state.get("binding") or not cdp_json(int(port), "/json/version") or count_chatgpt_main_processes()[0] == 0:
            cmd_bind_app(
                argparse.Namespace(
                    root=args.root,
                    run_id=args.run_id,
                    port=port,
                    user_data_dir=getattr(args, "user_data_dir", None),
                    wait_seconds=getattr(args, "wait_seconds", 40),
                )
            )
    n, pids = count_chatgpt_main_processes()
    if n > 1:
        raise SystemExit(
            f"refusing to open more workers: {n} ChatGPT main processes ({pids}). "
            "Quit extras so only one remains; parallel work uses windows/threads inside that one app."
        )
    if n == 0:
        raise SystemExit("no ChatGPT main process after ensure; cannot drive UI")
    if not cdp_json(int(port or 9237), "/json/version"):
        raise SystemExit(f"ChatGPT is running but CDP is not reachable on port {port or 9237}")


def dispatch_one_shard(args, shard_id: str):
    """lease → open-worker → dispatch → mark-dispatched. Ensures one app (reuse or launch)."""
    assert_single_app_or_ensure(args)
    cdp = Path(args.cdp_script).resolve()
    path, state = load(args.root, args.run_id)
    port = resolve_port(state, getattr(args, "port", None))
    item = shard(state, shard_id)
    if item["status"] not in {"queued", "failed", "waiting"}:
        raise SystemExit(f"cannot run-shard from status {item['status']}")
    if item.get("status") == "waiting" and item.get("target_id") and not item.get("stale_target"):
        # Only reuse if target still exists live
        if item.get("target_id") in live_page_ids(port):
            raise SystemExit("shard already has a live target; use poll or rebind")
        item["stale_target"] = True
        item["target_id"] = None
        save(path, state)
        path, state = load(args.root, args.run_id)
        item = shard(state, shard_id)

    # Prune leftover windows from prior runs before opening another (prevents 10+ window pile-up).
    if not getattr(args, "no_prune", False):
        prune_orphan_pages(
            root=args.root,
            run_id=args.run_id,
            port=port,
            cdp_script=cdp,
            close_collected=True,
        )
        path, state = load(args.root, args.run_id)
        item = shard(state, shard_id)

    # Cap concurrent worker windows inside the single app (not app copies).
    max_windows = max(1, min(int(getattr(args, "max_windows", 3) or 3), 3))
    live = live_page_ids(port)
    active = [
        s
        for s in state["shards"].values()
        if s.get("status") in {"dispatched", "waiting"}
        and s.get("target_id")
        and not s.get("stale_target")
        and s.get("target_id") in live
    ]
    if len(active) >= max_windows:
        raise SystemExit(
            f"refusing open-worker: already {len(active)} active worker windows (max_windows={max_windows}). "
            "Reuse one app with fewer concurrent threads."
        )
    # Hard page budget: host + max_windows (refuse if still over after prune)
    if len(live) >= max_windows + 2:
        raise SystemExit(
            f"refusing open-worker: {len(live)} CDP pages open after prune (budget host+{max_windows}). "
            "Run prune-orphans or close extra ChatGPT windows."
        )

    cmd_lease(
        argparse.Namespace(
            root=args.root,
            run_id=args.run_id,
            shard_id=shard_id,
            owner=args.lease_owner,
            ttl_minutes=getattr(args, "lease_ttl_minutes", 180),
        )
    )

    path, state = load(args.root, args.run_id)
    if not state.get("binding") or not cdp_json(port, "/json/version"):
        cmd_bind_app(
            argparse.Namespace(
                root=args.root,
                run_id=args.run_id,
                port=port,
                user_data_dir=getattr(args, "user_data_dir", None),
                wait_seconds=getattr(args, "wait_seconds", 40),
            )
        )
        path, state = load(args.root, args.run_id)
        port = resolve_port(state, None)

    open_proc = run_cdp(cdp, port, "open-worker", timeout=90)
    if open_proc.returncode != 0:
        raise SystemExit(f"open-worker failed: {(open_proc.stderr or open_proc.stdout)[:800]}")
    opened = json.loads(open_proc.stdout)
    target_id = opened["target_id"]
    temporary = bool(opened.get("temporary_chat"))

    prompt_path = path.parent / item["prompt"]
    model = getattr(args, "model", None) or "Pro"
    attachments = list(item.get("attachments") or [])
    # Allow CLI override / extra attaches on run-shard
    extra_attach = normalize_attach_paths(getattr(args, "attach", None))
    for a in extra_attach:
        if a not in attachments:
            attachments.append(a)
    disp_args = [
        "dispatch",
        "--target-id",
        target_id,
        "--prompt-file",
        str(prompt_path),
        "--model",
        model,
    ]
    if attachments:
        disp_args.extend(["--attach", ",".join(attachments)])
        # Default: fail dispatch if chip/upload not confirmed (escape: --no-require-attach-confirm).
        if not getattr(args, "no_require_attach_confirm", False):
            disp_args.extend(["--require-attach-confirm", "true"])
    if getattr(args, "allow_large_paste", False):
        disp_args.extend(["--allow-large-paste", "true"])
    if getattr(args, "require_attach_confirm", False) and "--require-attach-confirm" not in disp_args:
        disp_args.extend(["--require-attach-confirm", "true"])
    disp = run_cdp(
        cdp,
        port,
        *disp_args,
        timeout=180,
    )
    if disp.returncode != 0:
        # Best-effort close the unused worker.
        run_cdp(cdp, port, "close-target", "--target-id", target_id, timeout=30)
        raise SystemExit(f"dispatch failed: {(disp.stderr or disp.stdout)[:800]}")

    path, state = load(args.root, args.run_id)
    item = shard(state, shard_id)
    require_lease(item, args.lease_owner)
    item.update(
        status="dispatched",
        target_id=target_id,
        temporary_chat=temporary,
        dispatched_at=now(),
        failure=None,
        stale_target=False,
        format_followups=0,
    )
    save(path, state)
    return {
        "shard_id": shard_id,
        "target_id": target_id,
        "temporary_chat": temporary,
        "port": port,
        "opened": opened,
        "dispatched": json.loads(disp.stdout) if disp.stdout.strip() else {},
    }


def cmd_run_shard(args):
    result = dispatch_one_shard(args, args.shard_id)
    print(json.dumps({"event": "dispatched", **result}, indent=2), flush=True)
    if args.no_poll:
        return
    # Enter slow poll loop for this run (all open shards).
    args.once = bool(args.poll_once)
    args.sleep_first = False
    args.interval_minutes = getattr(args, "interval_minutes", 10)
    args.max_hours = getattr(args, "max_hours", 3.0)
    args.settle_ms = getattr(args, "settle_ms", 3000)
    cmd_poll(args)


def cmd_run_all(args):
    assert_single_app_or_ensure(args)
    path, state = load(args.root, args.run_id)
    queued = [s["id"] for s in state["shards"].values() if s["status"] == "queued"]
    if not queued:
        print(json.dumps({"event": "nothing_to_dispatch", "queued": []}, indent=2))
    # Hard cap: default 3 worker windows inside one app (not 3 app copies).
    concurrency = max(1, min(int(args.concurrency), int(getattr(args, "max_windows", 3) or 3), 3))
    args.max_windows = int(getattr(args, "max_windows", 3) or 3)
    dispatched = []
    errors = []
    for sid in queued[:concurrency]:
        try:
            dispatched.append(dispatch_one_shard(args, sid))
        except SystemExit as exc:
            errors.append({"shard_id": sid, "error": str(exc)})
        except Exception as exc:
            errors.append({"shard_id": sid, "error": str(exc)})
    print(
        json.dumps(
            {
                "event": "batch_dispatched",
                "dispatched": dispatched,
                "errors": errors,
                "chatgpt_main_processes": count_chatgpt_main_processes()[0],
                "concurrency_used": concurrency,
                "policy": "one app; multiple chat windows/threads only",
            },
            indent=2,
        ),
        flush=True,
    )
    if errors and not dispatched:
        raise SystemExit(1)
    if args.no_poll:
        return
    args.once = bool(args.poll_once)
    args.sleep_first = False
    args.interval_minutes = getattr(args, "interval_minutes", 10)
    args.max_hours = getattr(args, "max_hours", 3.0)
    args.settle_ms = getattr(args, "settle_ms", 3000)
    cmd_poll(args)


def cmd_stop(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    if not item.get("target_id"):
        raise SystemExit("no target_id")
    port = resolve_port(state, args.port)
    cdp = Path(args.cdp_script).resolve()
    proc = run_cdp(cdp, port, "stop", "--target-id", item["target_id"], timeout=30)
    print(proc.stdout or proc.stderr)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def cmd_cancel_shard(args):
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    port = resolve_port(state, args.port)
    cdp = Path(args.cdp_script).resolve()
    if item.get("target_id") and not item.get("stale_target"):
        run_cdp(cdp, port, "stop", "--target-id", item["target_id"], timeout=30)
        if args.close:
            run_cdp(cdp, port, "close-target", "--target-id", item["target_id"], timeout=30)
    item.update(status="failed", failure=args.reason or "cancelled by orchestrator")
    save(path, state)
    if args.release:
        item["lease"] = None
        save(path, state)
    print(json.dumps({"shard_id": args.shard_id, "status": item["status"], "failure": item["failure"]}))


def cmd_rebind(args):
    """Open a new worker and redispatch the same prompt (stale recovery)."""
    path, state = load(args.root, args.run_id)
    item = shard(state, args.shard_id)
    require_lease(item, args.lease_owner)
    if item["status"] not in {"dispatched", "waiting", "failed"}:
        raise SystemExit(f"cannot rebind from {item['status']}")
    old = item.get("target_id")
    port = resolve_port(state, args.port)
    cdp = Path(args.cdp_script).resolve()
    if old and args.close_old:
        run_cdp(cdp, port, "close-target", "--target-id", old, timeout=30)
    item["target_id"] = None
    item["stale_target"] = False
    item["status"] = "queued"
    save(path, state)
    # reuse run-shard dispatch path
    args.no_poll = True
    result = dispatch_one_shard(args, args.shard_id)
    print(json.dumps({"event": "rebound", "old_target_id": old, **result}, indent=2))


def cmd_pack_codebase(args):
    """Delegate to pack_codebase.py — source-only zip/markdown, no build artifacts."""
    script = Path(__file__).resolve().parent / "pack_codebase.py"
    if not script.exists():
        raise SystemExit(f"missing {script}")
    cmd = [
        sys.executable,
        str(script),
        "--repo-root",
        args.repo_root,
        "--out",
        args.out,
        "--format",
        args.format,
        "--source",
        args.source,
        "--ref",
        args.ref,
        "--max-bytes",
        str(args.max_bytes),
    ]
    if args.paths:
        cmd.extend(["--paths", args.paths])
    if args.json:
        cmd.append("--json")
    # stream through
    proc = subprocess.run(cmd)
    raise SystemExit(proc.returncode)


def parser():
    p = argparse.ArgumentParser(description="ChatGPT Pro orchestrator (drive desktop app only)")
    sub = p.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", required=True)
    common.add_argument("--run-id", required=True)

    x = sub.add_parser(
        "pack-codebase",
        help="Source-only zip/markdown pack (git archive, filesystem walk, or gh zipball; strips build artifacts)",
    )
    x.add_argument("--repo-root", default=".", help="Repo/tree root (default .)")
    x.add_argument("--out", required=True, help="Output .zip or .md path")
    x.add_argument("--format", choices=["zip", "markdown"], default="zip")
    x.add_argument(
        "--source",
        choices=["auto", "git-archive", "filesystem", "gh-zipball"],
        default="auto",
        help="auto = git if available else filesystem walk",
    )
    x.add_argument("--ref", default="HEAD")
    x.add_argument("--paths", default="", help="Comma-separated path prefixes (git-archive / filesystem)")
    x.add_argument("--max-bytes", type=int, default=5_000_000)
    x.add_argument("--json", action="store_true")
    x.set_defaults(func=cmd_pack_codebase)

    x = sub.add_parser("init", parents=[common])
    x.add_argument("--objective-file", required=True)
    x.set_defaults(func=cmd_init)

    x = sub.add_parser("add-shard", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--title", required=True)
    x.add_argument("--prompt-file", required=True)
    x.add_argument(
        "--envelope",
        choices=["default", "findings"],
        default="default",
        help="Result envelope shape (findings = ranked bug-audit schema)",
    )
    x.add_argument(
        "--attach",
        default=None,
        help="Comma-separated local files (usually source zip packs) to attach in Chat on dispatch",
    )
    x.add_argument(
        "--allow-large-paste",
        action="store_true",
        help="Allow prompt bodies over the hard paste budget without attachments",
    )
    x.set_defaults(func=cmd_add)

    x = sub.add_parser(
        "bind-app",
        parents=[common],
        help="Ensure one ChatGPT (reuse if running, else launch) and bind its CDP port",
    )
    x.add_argument("--port", type=int, default=9237, help="CDP port to use/launch with (default 9237)")
    x.add_argument(
        "--user-data-dir",
        default=None,
        help="Profile dir when launching (default <root>/runtime-profile)",
    )
    x.add_argument("--wait-seconds", type=float, default=40, help="Wait for CDP after launch")
    x.set_defaults(func=cmd_bind_app)

    x = sub.add_parser("ensure-app", parents=[common], help="Alias of bind-app: reuse running ChatGPT or launch one")
    x.add_argument("--port", type=int, default=9237)
    x.add_argument("--user-data-dir", default=None)
    x.add_argument("--wait-seconds", type=float, default=40)
    x.set_defaults(func=cmd_bind_app)

    x = sub.add_parser("doctor", help="Preflight CDP/drive readiness")
    x.add_argument("--root", required=True)
    x.add_argument("--run-id", default=None)
    x.add_argument("--cdp-script", default=str(default_cdp_script()))
    x.add_argument("--ensure", action="store_true", help="If set, reuse/launch ChatGPT like bind-app")
    x.add_argument("--port", type=int, default=9237)
    x.add_argument("--user-data-dir", default=None)
    x.set_defaults(func=cmd_doctor)

    x = sub.add_parser(
        "prune-orphans",
        parents=[common],
        help="Close extra windows/pages; keep this run's live workers + one host. Never kills the app.",
    )
    x.add_argument("--port", type=int, default=None)
    x.add_argument("--cdp-script", default=str(default_cdp_script()))
    x.add_argument(
        "--keep-collected-windows",
        action="store_true",
        help="Do not close windows for already-collected shards",
    )
    x.set_defaults(func=cmd_prune_orphans)

    x = sub.add_parser("mark-dispatched", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--target-id", required=True)
    x.add_argument("--lease-owner", required=True)
    x.add_argument("--temporary-chat", type=parse_bool, default=None)
    x.set_defaults(func=cmd_dispatched)

    x = sub.add_parser("record-result", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--result-file", required=True)
    x.add_argument("--lease-owner", required=True)
    x.set_defaults(func=cmd_result)

    x = sub.add_parser("mark-waiting", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--lease-owner", required=True)
    x.set_defaults(func=cmd_waiting)

    x = sub.add_parser("mark-stale-target", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--lease-owner", required=True)
    x.add_argument("--reason", default="target missing or stale")
    x.set_defaults(func=cmd_mark_stale)

    x = sub.add_parser("clear-stale", parents=[common], help="Clear stale_target flags so poll retries health")
    x.add_argument("--lease-owner", required=True)
    x.add_argument("--shard-id", default=None, help="One shard; default all leased by owner")
    x.set_defaults(func=cmd_clear_stale)

    x = sub.add_parser("fail", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--reason", required=True)
    x.add_argument("--lease-owner", required=True)
    x.set_defaults(func=cmd_fail)

    x = sub.add_parser("status", parents=[common])
    x.add_argument("--port", type=int, default=None)
    x.set_defaults(func=cmd_status)
    x = sub.add_parser(
        "watch",
        parents=[common],
        help="Non-interruptive status+health for all shards (no collect/click)",
    )
    x.add_argument("--port", type=int, default=None)
    x.add_argument("--cdp-script", default=str(default_cdp_script()))
    x.add_argument("--no-ensure", action="store_true")
    x.add_argument("--user-data-dir", default=None)
    x.set_defaults(func=cmd_watch)
    x = sub.add_parser("ready", parents=[common])
    x.set_defaults(func=cmd_ready)

    x = sub.add_parser("lease", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--owner", required=True)
    x.add_argument("--ttl-minutes", type=int, default=120)
    x.set_defaults(func=cmd_lease)

    x = sub.add_parser("release-lease", parents=[common])
    x.add_argument("--shard-id", required=True)
    x.add_argument("--owner", required=True)
    x.set_defaults(func=cmd_release)

    def add_poll_flags(parser_):
        parser_.add_argument("--lease-owner", required=True)
        parser_.add_argument("--port", type=int, default=None, help="CDP port; default from bind-app or 9237")
        parser_.add_argument("--interval-minutes", type=int, default=10)
        parser_.add_argument("--max-hours", type=float, default=3.0)
        parser_.add_argument("--lease-ttl-minutes", type=int, default=180)
        parser_.add_argument("--cdp-script", default=str(default_cdp_script()))
        parser_.add_argument("--settle-ms", type=int, default=3000, help="Post-generation settle before scrape")
        parser_.add_argument("--once", action="store_true")
        parser_.add_argument("--sleep-first", action="store_true")
        parser_.add_argument(
            "--no-ensure",
            action="store_true",
            help="Do not auto reuse/launch ChatGPT before polling",
        )
        parser_.add_argument(
            "--keep-windows",
            action="store_true",
            help="Do not close worker windows after successful collect",
        )
        parser_.add_argument("--user-data-dir", default=None)
        parser_.add_argument("--wait-seconds", type=float, default=40)

    x = sub.add_parser("poll", parents=[common], help="Slow Pro review loop (default every 10 minutes)")
    add_poll_flags(x)
    x.set_defaults(func=cmd_poll)

    def add_run_flags(parser_):
        parser_.add_argument("--lease-owner", required=True)
        parser_.add_argument("--port", type=int, default=None)
        parser_.add_argument("--model", default="Pro")
        parser_.add_argument("--cdp-script", default=str(default_cdp_script()))
        parser_.add_argument("--lease-ttl-minutes", type=int, default=180)
        parser_.add_argument("--interval-minutes", type=int, default=10)
        parser_.add_argument("--max-hours", type=float, default=3.0)
        parser_.add_argument("--settle-ms", type=int, default=3000)
        parser_.add_argument(
            "--max-windows",
            type=int,
            default=3,
            help="Max concurrent chat windows/threads inside the single app (default 3, hard max 3)",
        )
        parser_.add_argument("--user-data-dir", default=None)
        parser_.add_argument("--wait-seconds", type=float, default=40)
        parser_.add_argument(
            "--no-prune",
            action="store_true",
            help="Do not prune orphan windows before open-worker",
        )
        parser_.add_argument("--no-poll", action="store_true", help="Dispatch only; do not enter poll loop")
        parser_.add_argument("--poll-once", action="store_true", help="After dispatch, one review pass then exit")
        parser_.add_argument(
            "--attach",
            default=None,
            help="Extra comma-separated files to attach on dispatch (merged with shard attachments)",
        )
        parser_.add_argument(
            "--allow-large-paste",
            action="store_true",
            help="Allow oversized paste prompts without zip attachments",
        )
        parser_.add_argument(
            "--require-attach-confirm",
            action="store_true",
            help="Fail dispatch if attachment chips/files are not confirmed (default ON when shard has --attach)",
        )
        parser_.add_argument(
            "--no-require-attach-confirm",
            action="store_true",
            help="Allow dispatch even if attach chip/upload confirmation is weak (not recommended)",
        )

    x = sub.add_parser("run-shard", parents=[common], help="lease+open-worker+dispatch+poll one shard")
    x.add_argument("--shard-id", required=True)
    add_run_flags(x)
    x.set_defaults(func=cmd_run_shard)

    x = sub.add_parser("run-all", parents=[common], help="Dispatch queued shards then poll")
    x.add_argument("--concurrency", type=int, default=3, help="Worker windows inside one app (max 3)")
    add_run_flags(x)
    x.set_defaults(func=cmd_run_all)

    x = sub.add_parser("stop", parents=[common], help="Click Stop on a generating worker")
    x.add_argument("--shard-id", required=True)
    x.add_argument("--lease-owner", required=True)
    x.add_argument("--port", type=int, default=None)
    x.add_argument("--cdp-script", default=str(default_cdp_script()))
    x.set_defaults(func=cmd_stop)

    x = sub.add_parser("cancel-shard", parents=[common], help="Stop (optional close) and mark failed")
    x.add_argument("--shard-id", required=True)
    x.add_argument("--lease-owner", required=True)
    x.add_argument("--reason", default="cancelled by orchestrator")
    x.add_argument("--port", type=int, default=None)
    x.add_argument("--cdp-script", default=str(default_cdp_script()))
    x.add_argument("--close", action="store_true")
    x.add_argument("--release", action="store_true")
    x.set_defaults(func=cmd_cancel_shard)

    x = sub.add_parser("rebind", parents=[common], help="New worker + redispatch same prompt")
    x.add_argument("--shard-id", required=True)
    x.add_argument("--lease-owner", required=True)
    x.add_argument("--port", type=int, default=None)
    x.add_argument("--model", default="Pro")
    x.add_argument("--cdp-script", default=str(default_cdp_script()))
    x.add_argument("--lease-ttl-minutes", type=int, default=180)
    x.add_argument("--close-old", action="store_true")
    x.set_defaults(func=cmd_rebind)

    return p


if __name__ == "__main__":
    args = parser().parse_args()
    args.func(args)
