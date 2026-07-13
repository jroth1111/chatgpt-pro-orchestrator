#!/usr/bin/env python3
"""Unit tests for envelope validation and port discovery (no Pro quota)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import pro_orchestrator as po


class EnvelopeTests(unittest.TestCase):
    def test_placeholder_template_rejected(self):
        text = """<<<CODEX_SHARD_RESULT:demo>>>
status: complete|partial|blocked
summary: ...
evidence:
- ...
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        bad, reason = po.is_placeholder_envelope(text, "demo")
        self.assertTrue(bad)
        self.assertIn("template", reason.lower())

    def test_filled_accepted(self):
        text = """<<<CODEX_SHARD_RESULT:demo>>>
status: partial
summary: Concrete summary with enough characters about UI driving only.
evidence:
- Observed Stop control while generating
recommendations:
- Poll every 10 minutes
proposed_changes:
- path: none
  intent: none
risks:
- UI drift
unresolved:
- none
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        bad, reason = po.is_placeholder_envelope(text, "demo")
        self.assertFalse(bad, reason)

    def test_short_summary_rejected(self):
        text = """<<<CODEX_SHARD_RESULT:demo>>>
status: complete
summary: too short
evidence:
- x
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        bad, reason = po.is_placeholder_envelope(text, "demo")
        self.assertTrue(bad)
        self.assertIn("short", reason.lower())

    def test_last_envelope_preferred(self):
        text = """<<<CODEX_SHARD_RESULT:demo>>>
status: complete|partial|blocked
summary: ...
<<<END_CODEX_SHARD_RESULT:demo>>>
<<<CODEX_SHARD_RESULT:demo>>>
status: complete
summary: Later filled assistant envelope with sufficient length for acceptance.
evidence:
- second
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        env = po.extract_envelope(text, "demo")
        self.assertIn("Later filled", env)
        bad, reason = po.is_placeholder_envelope(text, "demo")
        self.assertFalse(bad, reason)

    def test_template_hash_stable(self):
        self.assertEqual(len(po.template_inner_hash("x")), 64)
        self.assertNotEqual(
            po.template_inner_hash("x", envelope="default"),
            po.template_inner_hash("x", envelope="findings"),
        )

    def test_findings_template_rejected(self):
        text = f"""<<<CODEX_SHARD_RESULT:demo>>>
{po.envelope_body("findings")}
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        bad, reason = po.is_placeholder_envelope(text, "demo", envelope="findings")
        self.assertTrue(bad)
        self.assertTrue(reason)

    def test_findings_filled_accepted(self):
        text = """<<<CODEX_SHARD_RESULT:demo>>>
status: complete
summary: Found a real path-traversal gap in the scoped file reader with enough detail.
findings:
- id: F1
  severity: high
  confidence: high
  title: Scope check skipped for absolute paths
  location: src/files/readWrite.ts:readScoped
  evidence: Absolute paths bypass the workspace root join before open.
  impact: Reads outside the workspace when absolute path is accepted.
  fix_intent: Reject absolute paths or resolve then enforce root prefix.
proposed_changes:
- path: src/files/readWrite.ts
  intent: Enforce root after resolve for absolute inputs
  related_finding: F1
risks:
- False positives on intentional absolute allowlist
unresolved:
- Tests not in pack
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        bad, reason = po.is_placeholder_envelope(text, "demo", envelope="findings")
        self.assertFalse(bad, reason)

    def test_findings_without_severity_rejected(self):
        text = """<<<CODEX_SHARD_RESULT:demo>>>
status: complete
summary: Narrative audit without structured findings severity fields present here.
findings:
- id: F1
  title: Something vague
  location: src/x.ts
  evidence: looks wrong
proposed_changes:
- path: src/x.ts
  intent: fix it
risks:
- none
unresolved:
- none
<<<END_CODEX_SHARD_RESULT:demo>>>
"""
        bad, reason = po.is_placeholder_envelope(text, "demo", envelope="findings")
        self.assertTrue(bad)
        self.assertIn("severity", reason.lower())


class CdpErrorClassificationTests(unittest.TestCase):
    def test_fetch_failed_is_transient(self):
        self.assertEqual(po.classify_cdp_error("CDP target discovery failed after retries: fetch failed"), "cdp_unavailable")

    def test_target_missing_is_stale(self):
        self.assertEqual(po.classify_cdp_error("Error: target not found after retries: ABC"), "target_missing")

    def test_other_is_retryable(self):
        self.assertEqual(po.classify_cdp_error("renderer evaluation failed"), "other")

    def test_apply_health_failure_never_stales_on_cdp_blip(self):
        item = {"status": "waiting", "stale_target": True, "failure": "old"}
        entry = {}
        kind = po.apply_health_failure(item, entry, "fetch failed")
        self.assertEqual(kind, "cdp_unavailable")
        self.assertFalse(item["stale_target"])
        self.assertEqual(entry["outcome"], "cdp_unavailable")


class AttachScaleTests(unittest.TestCase):
    def test_paste_budget_constants(self):
        self.assertEqual(po.PASTE_SOFT_BYTES, 80_000)
        self.assertEqual(po.PASTE_HARD_BYTES, 450_000)
        self.assertLess(po.PASTE_SOFT_BYTES, po.PASTE_HARD_BYTES)

    def test_normalize_attach_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "src.zip"
            p.write_bytes(b"PK\x03\x04")
            got = po.normalize_attach_paths(str(p))
            self.assertEqual(got, [str(p.resolve())])

    def test_add_shard_rejects_huge_paste_without_attach(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            obj = root / "obj.md"
            obj.write_text("objective\n", encoding="utf-8")
            po.cmd_init(type("A", (), {"root": str(root), "run_id": "r2", "objective_file": str(obj)})())
            body = root / "body.md"
            body.write_text("x" * 500_000, encoding="utf-8")
            with self.assertRaises(SystemExit) as cm:
                po.cmd_add(
                    type(
                        "A",
                        (),
                        {
                            "root": str(root),
                            "run_id": "r2",
                            "shard_id": "huge",
                            "title": "t",
                            "prompt_file": str(body),
                            "envelope": "default",
                            "attach": None,
                            "allow_large_paste": False,
                        },
                    )()
                )
            self.assertIn("without --attach", str(cm.exception))

    def test_add_shard_attach_records_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            obj = root / "obj.md"
            obj.write_text("objective\n", encoding="utf-8")
            po.cmd_init(type("A", (), {"root": str(root), "run_id": "r3", "objective_file": str(obj)})())
            z = root / "pack.zip"
            z.write_bytes(b"PK\x03\x04tiny")
            body = root / "body.md"
            body.write_text("short assignment only\n", encoding="utf-8")
            po.cmd_add(
                type(
                    "A",
                    (),
                    {
                        "root": str(root),
                        "run_id": "r3",
                        "shard_id": "a1",
                        "title": "audit",
                        "prompt_file": str(body),
                        "envelope": "findings",
                        "attach": str(z),
                        "allow_large_paste": False,
                    },
                )()
            )
            state = json.loads((root / ".codex" / "pro-chat-runs" / "r3" / "run.json").read_text())
            self.assertEqual(state["shards"]["a1"]["attachments"], [str(z.resolve())])
            prompt = (root / ".codex" / "pro-chat-runs" / "r3" / "prompts" / "a1.md").read_text()
            self.assertIn("pack.zip", prompt)
            self.assertIn("findings:", prompt)


class LedgerTests(unittest.TestCase):
    def test_init_bind_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            obj = root / "obj.md"
            obj.write_text("objective\n", encoding="utf-8")
            args = type("A", (), {"root": str(root), "run_id": "r1", "objective_file": str(obj)})()
            po.cmd_init(args)
            run_json = root / ".codex" / "pro-chat-runs" / "r1" / "run.json"
            self.assertTrue(run_json.exists())
            state = json.loads(run_json.read_text())
            self.assertEqual(state["schema"], po.SCHEMA)
            self.assertIsNone(state.get("binding"))

            body = root / "body.md"
            body.write_text("do work\n", encoding="utf-8")
            po.cmd_add(
                type(
                    "A",
                    (),
                    {
                        "root": str(root),
                        "run_id": "r1",
                        "shard_id": "s1",
                        "title": "t",
                        "prompt_file": str(body),
                        "envelope": "default",
                    },
                )()
            )
            state = json.loads(run_json.read_text())
            self.assertEqual(state["shards"]["s1"]["status"], "queued")
            self.assertEqual(state["shards"]["s1"].get("format_followups"), 0)
            self.assertEqual(state["shards"]["s1"].get("envelope"), "default")

            # status exposes envelope + attachment metadata
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                po.cmd_status(
                    type("A", (), {"root": str(root), "run_id": "r1", "port": None})()
                )
            st = json.loads(buf.getvalue())
            self.assertEqual(st["shards"][0]["envelope"], "default")
            self.assertEqual(st["shards"][0]["attachment_count"], 0)

            po.cmd_add(
                type(
                    "A",
                    (),
                    {
                        "root": str(root),
                        "run_id": "r1",
                        "shard_id": "audit",
                        "title": "bug audit",
                        "prompt_file": str(body),
                        "envelope": "findings",
                    },
                )()
            )
            state = json.loads(run_json.read_text())
            self.assertEqual(state["shards"]["audit"]["envelope"], "findings")
            prompt_text = (root / ".codex" / "pro-chat-runs" / "r1" / "prompts" / "audit.md").read_text()
            self.assertIn("severity: critical|high|medium|low", prompt_text)
            self.assertIn("findings:", prompt_text)

    def test_bound_worker_ids_skips_collected_and_stale(self):
        state = {
            "shards": {
                "a": {"target_id": "T1", "status": "waiting", "stale_target": False},
                "b": {"target_id": "T2", "status": "collected", "stale_target": False},
                "c": {"target_id": "T3", "status": "waiting", "stale_target": True},
                "d": {"target_id": None, "status": "queued", "stale_target": False},
            }
        }
        self.assertEqual(po.bound_worker_ids(state), {"T1"})


if __name__ == "__main__":
    unittest.main()
