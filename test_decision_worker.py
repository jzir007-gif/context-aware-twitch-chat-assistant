import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from decision_worker import (
    AuditDB,
    CodexRunner,
    DecisionWorker,
    build_prompt,
    codex_child_environment,
    sanitize_untrusted,
    validate_decision,
)


VALID = {
    "decision": "RESPOND",
    "proposed_text": "the tutorial boss is taking notes",
    "rationale": "Specific playful reaction to a gameplay failure.",
    "confidence": 0.91,
    "relevant_event_ids": ["evt_fixture"],
    "safety_flags": [],
}


class ValidationTests(unittest.TestCase):
    def test_valid_decision(self):
        self.assertEqual(validate_decision(VALID, {"evt_fixture"})["decision"], "RESPOND")

    def test_malformed_decision_rejected(self):
        malformed = dict(VALID)
        malformed.pop("confidence")
        with self.assertRaises(ValueError):
            validate_decision(malformed, {"evt_fixture"})

    def test_unknown_event_id_rejected(self):
        malformed = dict(VALID, relevant_event_ids=["evt_invented"])
        with self.assertRaises(ValueError):
            validate_decision(malformed, {"evt_fixture"})

    def test_api_key_variables_removed(self):
        env, removed = codex_child_environment({
            "PATH": "/usr/bin",
            "OPENAI_API_KEY": "api-secret",
            "CODEX_API_KEY": "codex-secret",
            "PROJECT_OPENAI_ACCESS_TOKEN": "project-secret",
            "CODEX_HOME": "/safe/login/config",
        })
        self.assertEqual(env["CODEX_HOME"], "/safe/login/config")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_API_KEY", env)
        self.assertNotIn("PROJECT_OPENAI_ACCESS_TOKEN", env)
        self.assertCountEqual(
            removed,
            ["OPENAI_API_KEY", "CODEX_API_KEY", "PROJECT_OPENAI_ACCESS_TOKEN"],
        )

    def test_twitch_secrets_are_redacted(self):
        clean = sanitize_untrusted({
            "transcript": "normal gameplay context",
            "oauth_token": "not-a-real-token",
            "cookie": "not-a-real-cookie",
            "ip_address": "192.0.2.10",
        })
        encoded = json.dumps(clean)
        self.assertNotIn("not-a-real-token", encoded)
        self.assertNotIn("not-a-real-cookie", encoded)
        self.assertNotIn("192.0.2.10", encoded)


class PersistenceTests(unittest.TestCase):
    def test_worker_can_be_constructed_before_event_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = DecisionWorker(
                db_path=Path(tmp) / "audit.sqlite3",
                schema_path=Path(tmp) / "schema.json",
                runtime_dir=Path(tmp) / "runtime",
            )
            self.assertIsNone(worker.queue)

            async def lifecycle():
                await worker.start()
                self.assertIsInstance(worker.queue, asyncio.PriorityQueue)
                await worker.stop()

            asyncio.run(lifecycle())

    def test_duplicate_and_restart_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.sqlite3"
            db = AuditDB(path)
            payload = {"transcript": "the boss fight failed and chat noticed the replay instantly"}
            first, first_reason = db.add_event("stream_transcript", payload, 5)
            _, duplicate_reason = db.add_event("stream_transcript", payload, 5)
            self.assertIsNone(first_reason)
            self.assertEqual(duplicate_reason, "duplicate_event")
            db.mark_events([first], "processing")
            recovered = AuditDB(path)
            self.assertEqual(recovered.event(first)["status"], "pending")

    def test_secrets_never_reach_db_or_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AuditDB(Path(tmp) / "audit.sqlite3")
            event_id, _ = db.add_event("stream_transcript", {
                "transcript": "the controller excuse arrived after another gameplay failure",
                "oauth": "not-a-real-twitch-secret",
                "cookie": "not-a-real-cookie",
            }, 5)
            event = db.event(event_id)
            prompt = build_prompt([event])
            raw_db = Path(tmp, "audit.sqlite3").read_bytes()
            self.assertNotIn(b"not-a-real-twitch-secret", raw_db)
            self.assertNotIn(b"not-a-real-cookie", raw_db)
            self.assertNotIn("not-a-real-twitch-secret", prompt)
            self.assertNotIn("not-a-real-cookie", prompt)


class RunnerFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_codex"
            script.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
            script.chmod(0o755)
            schema = Path(tmp) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            runner = CodexRunner(schema, Path(tmp) / "runtime", max_retries=0, codex_bin=str(script))
            result = await runner.invoke("fixture prompt")
            self.assertIsNone(result.data)
            self.assertEqual(result.exit_status, 7)

    async def test_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_codex"
            script.write_text("#!/bin/sh\nsleep 2\n", encoding="utf-8")
            script.chmod(0o755)
            schema = Path(tmp) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            runner = CodexRunner(
                schema, Path(tmp) / "runtime", timeout_seconds=1, max_retries=0, codex_bin=str(script)
            )
            result = await runner.invoke("fixture prompt")
            self.assertIsNone(result.data)
            self.assertIn("TimeoutError", result.error)


if __name__ == "__main__":
    unittest.main()
