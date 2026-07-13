#!/usr/bin/env python3
"""
Build a source-only codebase pack for Pro workers.

Preferred sources:
  - auto: git-archive if .git exists, else filesystem walk
  - git archive (local tree; honors export-ignore)
  - filesystem walk (non-git / WIP trees; still denylists artifacts)
  - gh api zipball (pushed ref; same idea as GitHub Download ZIP)

Always strips / rejects known build-artifact and secret paths.
"""
from __future__ import annotations

import argparse
import fnmatch
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

# Paths that must never ship to Pro as "the codebase".
BANNED_DIR_PARTS = {
    "node_modules",
    "bower_components",
    "dist",
    "build",
    "out",
    "target",
    ".next",
    "coverage",
    "extracted",
    "runtime-profile",
    ".git",
    "__pycache__",
    ".turbo",
    ".cache",
    "Pods",
    "DerivedData",
}

BANNED_GLOBS = [
    "*.mitm",
    "*.pem",
    "*.key",
    "id_rsa*",
    ".env",
    ".env.*",
    "*.pyc",
    "*.o",
    "*.a",
    "*.so",
    "*.dylib",
    "*.dll",
    "*.exe",
    "*.wasm",
    "*.map",
    "*-lock.json",  # optional bulk; still allow package-lock via allow if needed
]

# High-signal source extensions for markdown packs
TEXT_EXTS = {
    ".md",
    ".txt",
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".rs",
    ".go",
    ".java",
    ".kt",
    ".swift",
    ".rb",
    ".php",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".sh",
    ".bash",
    ".zsh",
    ".css",
    ".scss",
    ".html",
    ".vue",
    ".svelte",
    ".sql",
    ".graphql",
    ".proto",
    ".lock",
}


def is_banned_path(path: str) -> bool:
    norm = path.replace("\\", "/").strip("/")
    parts = norm.split("/")
    for p in parts:
        if p in BANNED_DIR_PARTS:
            return True
        if p.startswith(".env"):
            return True
    base = parts[-1] if parts else norm
    for g in BANNED_GLOBS:
        if fnmatch.fnmatch(base, g):
            # keep package-lock.json / Cargo.lock if explicit source locks wanted
            if base in {"package-lock.json", "Cargo.lock", "pnpm-lock.yaml", "yarn.lock", "poetry.lock"}:
                return False
            return True
    return False


def run(cmd, cwd=None, check=True):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def git_root(repo_root: Path) -> Path:
    r = run(["git", "-C", str(repo_root), "rev-parse", "--show-toplevel"])
    return Path(r.stdout.strip())


def git_archive_zip(repo: Path, ref: str, paths: list[str], dest: Path):
    cmd = ["git", "-C", str(repo), "archive", "--format=zip", f"--output={dest}", ref]
    cmd.extend(paths)
    run(cmd)


def filesystem_zip(repo: Path, paths: list[str], dest: Path) -> dict:
    """
    Walk the working tree (no git required). Still applies denylist.
    Prefer git-archive when available; use this for non-git WIP trees.
    """
    prefixes = [p.strip().strip("/") for p in paths if p.strip()] or [""]
    kept = []
    dropped = []
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for prefix in prefixes:
            base = repo if not prefix else (repo / prefix)
            if not base.exists():
                continue
            if base.is_file():
                rel = str(base.relative_to(repo)).replace("\\", "/")
                if is_banned_path(rel):
                    dropped.append(rel)
                    continue
                data = base.read_bytes()
                ext = base.suffix.lower()
                if len(data) > 1_500_000 and ext not in TEXT_EXTS:
                    dropped.append(f"{rel} (too large {len(data)})")
                    continue
                zout.writestr(rel, data)
                kept.append(rel)
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                # prune banned dirs in-place
                dirnames[:] = [d for d in dirnames if d not in BANNED_DIR_PARTS and not d.startswith(".env")]
                for name in filenames:
                    full = Path(dirpath) / name
                    try:
                        rel = str(full.relative_to(repo)).replace("\\", "/")
                    except ValueError:
                        continue
                    if is_banned_path(rel):
                        dropped.append(rel)
                        continue
                    try:
                        data = full.read_bytes()
                    except OSError:
                        dropped.append(f"{rel} (unreadable)")
                        continue
                    ext = full.suffix.lower()
                    if len(data) > 1_500_000 and ext not in TEXT_EXTS:
                        dropped.append(f"{rel} (too large {len(data)})")
                        continue
                    zout.writestr(rel, data)
                    kept.append(rel)
    if not kept:
        raise SystemExit("filesystem pack empty after filters; widen --paths or check denylist")
    return {"kept": len(kept), "dropped": len(dropped), "dropped_sample": dropped[:40], "files": kept}


def gh_zipball(repo: Path, ref: str, dest: Path):
    # Resolve owner/repo from gh
    r = run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd=repo)
    name = r.stdout.strip()
    if not name or "/" not in name:
        raise SystemExit("gh repo view failed; is this a GitHub repo with gh auth?")
    # Stream zipball to file
    with open(dest, "wb") as f:
        p = subprocess.run(
            ["gh", "api", f"repos/{name}/zipball/{ref}"],
            cwd=repo,
            check=True,
            stdout=f,
        )
    return name


def filter_zip(src_zip: Path, dest_zip: Path) -> dict:
    kept = []
    dropped = []
    with zipfile.ZipFile(src_zip, "r") as zin, zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            name = info.filename
            # strip single top-level dir from gh zipball if present
            rel = name
            if is_banned_path(rel):
                dropped.append(rel)
                continue
            if info.is_dir():
                # skip empty banned dirs; keep structure for non-banned
                if not is_banned_path(rel.rstrip("/")):
                    zout.writestr(info, b"")
                continue
            data = zin.read(info.filename)
            # skip huge individual binaries (> 1.5MB non-text)
            ext = Path(rel).suffix.lower()
            if len(data) > 1_500_000 and ext not in TEXT_EXTS:
                dropped.append(f"{rel} (too large {len(data)})")
                continue
            zout.writestr(info, data)
            kept.append(rel)
    return {"kept": len(kept), "dropped": len(dropped), "dropped_sample": dropped[:40], "files": kept}


def zip_to_markdown(zip_path: Path, max_bytes: int) -> tuple[str, dict]:
    parts = []
    total = 0
    included = []
    skipped = []
    with zipfile.ZipFile(zip_path, "r") as z:
        names = sorted(n for n in z.namelist() if not n.endswith("/"))
        # Prefer stripping a single top prefix (gh zipball)
        prefix = ""
        if names:
            first = names[0].split("/", 1)[0] + "/"
            if all(n.startswith(first) for n in names):
                prefix = first
        for name in names:
            rel = name[len(prefix) :] if prefix and name.startswith(prefix) else name
            if is_banned_path(rel):
                skipped.append(rel)
                continue
            ext = Path(rel).suffix.lower()
            if ext and ext not in TEXT_EXTS and rel not in {"Makefile", "Dockerfile", "LICENSE", "LICENSE.txt"}:
                # allow extensionless small text
                data = z.read(name)
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    skipped.append(f"{rel} (binary)")
                    continue
            else:
                data = z.read(name)
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    skipped.append(f"{rel} (binary)")
                    continue
            chunk = f"\n## FILE: {rel}\n\n```\n{text.rstrip()}\n```\n"
            if total + len(chunk.encode("utf-8")) > max_bytes:
                skipped.append(f"{rel} (over max-bytes budget)")
                continue
            parts.append(chunk)
            total += len(chunk.encode("utf-8"))
            included.append(rel)
    header = (
        "# Codebase pack (source only)\n\n"
        "Generated for Pro workers. Build artifacts and secrets excluded.\n"
        f"Files included: {len(included)}. Approx bytes: {total}.\n"
    )
    body = header + "".join(parts)
    meta = {"included": included, "skipped_sample": skipped[:50], "bytes": len(body.encode("utf-8"))}
    return body, meta


def artifact_score(file_list: list[str]) -> list[str]:
    hits = []
    for f in file_list:
        if is_banned_path(f):
            hits.append(f)
    return hits


def main():
    p = argparse.ArgumentParser(description="Pack source-only codebase for Pro (no build artifacts)")
    p.add_argument("--repo-root", required=True, help="Git repository root")
    p.add_argument("--out", required=True, help="Output path (.zip or .md)")
    p.add_argument("--format", choices=["zip", "markdown"], default="zip")
    p.add_argument(
        "--source",
        choices=["git-archive", "gh-zipball", "filesystem", "auto"],
        default="auto",
        help="auto = git-archive if git repo else filesystem; filesystem = walk tree (WIP/non-git)",
    )
    p.add_argument("--ref", default="HEAD", help="Git ref or GitHub ref (default HEAD / branch name for gh)")
    p.add_argument(
        "--paths",
        default="",
        help="Comma-separated path prefixes to include (git-archive / filesystem). Empty = whole tree",
    )
    p.add_argument("--max-bytes", type=int, default=5_000_000, help="Max output size (zip or markdown)")
    p.add_argument("--json", action="store_true", help="Print metadata JSON to stdout")
    args = p.parse_args()

    repo = Path(args.repo_root).resolve()
    if not repo.exists():
        raise SystemExit(f"repo-root missing: {repo}")

    source = args.source
    is_git = False
    try:
        repo = git_root(repo)
        is_git = True
    except (subprocess.CalledProcessError, FileNotFoundError):
        is_git = False
        if source in {"git-archive", "gh-zipball"}:
            raise SystemExit(f"not a git repository: {repo}")
        if source == "auto":
            source = "filesystem"

    if source == "auto":
        source = "git-archive" if is_git else "filesystem"

    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    paths = [x.strip() for x in args.paths.split(",") if x.strip()]

    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.zip"
        filtered = Path(tmp) / "filtered.zip"
        if source == "filesystem":
            # Already denylisted while walking; still run filter_zip for consistency.
            pre = Path(tmp) / "fs.zip"
            fs_stats = filesystem_zip(repo, paths, pre)
            stats = filter_zip(pre, filtered)
            # Prefer filtered file list; keep drop samples from walk.
            stats = {
                **stats,
                "dropped_sample": (fs_stats.get("dropped_sample") or [])[:20]
                + (stats.get("dropped_sample") or [])[:20],
            }
            source_meta = {"source": "filesystem", "paths": paths or ["."], "note": "working tree walk; not a git snapshot"}
        elif source == "git-archive":
            ref = args.ref
            try:
                git_archive_zip(repo, ref, paths, raw)
            except subprocess.CalledProcessError as e:
                raise SystemExit(f"git archive failed: {e.stderr or e.stdout or e}")
            source_meta = {"source": "git-archive", "ref": ref, "paths": paths or ["."]}
            stats = filter_zip(raw, filtered)
        else:
            if paths:
                raise SystemExit("--paths is only supported with --source git-archive|filesystem|auto")
            ref = args.ref if args.ref != "HEAD" else "HEAD"
            if ref == "HEAD":
                ref = run(["git", "-C", str(repo), "rev-parse", "HEAD"]).stdout.strip()
            try:
                name = gh_zipball(repo, ref, raw)
            except FileNotFoundError:
                raise SystemExit("gh not found; install GitHub CLI or use --source git-archive|filesystem")
            except subprocess.CalledProcessError as e:
                raise SystemExit(f"gh zipball failed: {e.stderr or e.stdout or e}")
            source_meta = {"source": "gh-zipball", "ref": ref, "repo": name}
            stats = filter_zip(raw, filtered)

        hits = artifact_score(stats["files"])
        if hits:
            raise SystemExit(f"pack still contains banned artifact paths: {hits[:20]}")

        size = filtered.stat().st_size
        if size > args.max_bytes and args.format == "zip":
            raise SystemExit(f"filtered zip is {size} bytes > --max-bytes {args.max_bytes}")

        if args.format == "zip":
            out.write_bytes(filtered.read_bytes())
            meta = {
                **source_meta,
                "out": str(out),
                "format": "zip",
                "bytes": out.stat().st_size,
                "filter": stats,
                "policy": "source_only_no_build_artifacts",
            }
        else:
            body, mdmeta = zip_to_markdown(filtered, args.max_bytes)
            if mdmeta["bytes"] > args.max_bytes:
                raise SystemExit(f"markdown pack {mdmeta['bytes']} > --max-bytes {args.max_bytes}")
            if not mdmeta["included"]:
                raise SystemExit("markdown pack empty after filters; widen --paths or check denylist")
            out.write_text(body, encoding="utf-8")
            meta = {
                **source_meta,
                "out": str(out),
                "format": "markdown",
                "bytes": mdmeta["bytes"],
                "filter": stats,
                "markdown": mdmeta,
                "policy": "source_only_no_build_artifacts",
            }

    if args.json:
        print(json.dumps(meta, indent=2))
    else:
        print(
            f"wrote {out} ({meta['bytes']} bytes, format={meta['format']}, "
            f"kept={stats['kept']} files, dropped={stats['dropped']})"
        )
        if stats["dropped_sample"]:
            print("dropped sample:", *stats["dropped_sample"][:10], sep="\n  ")


if __name__ == "__main__":
    main()
