import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import verify


class IncrementalValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.inputs = self.root / "requests.jsonl"
        self.output = self.root / "results.jsonl"

    def run_rows(self, rows, incremental):
        self.inputs.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        response = {"choices": [{"finish_reason": "stop",
                                 "message": {"content": "Hello Ж"}}]}
        create = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: response))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with patch.object(verify, "AsyncOpenAI", return_value=client):
            runner = verify.ValidatorRunner(
                model="test-model", base_url="https://example.invalid/v1",
                api_key="unused", incremental=incremental,
                output_file=str(self.output), summary_file=str(self.root / "summary.json")
            )
        asyncio.run(runner.validate_file(str(self.inputs)))
        result = [json.loads(line) for line in self.output.read_text().splitlines()]
        return result, runner.summary, create.await_count

    def test_cache_uses_current_labels(self):
        base = {"messages": [{"role": "user", "content": "Answer in English"}],
                "check_type": ["tool_calls"]}
        rows = [{**base, "expected_tool_call": False}, {**base, "expected_tool_call": True}]
        seed, _, seed_sends = self.run_rows(rows[:1], False)
        cached, summary, sends = self.run_rows(rows, True)
        fresh, fresh_summary, fresh_sends = self.run_rows(rows, False)
        self.assertEqual((seed_sends, sends, fresh_sends), (1, 0, 2))
        self.assertEqual([r["data_index"] for r in cached], [1, 2])
        self.assertEqual([r["response"] for r in cached], [r["response"] for r in fresh])
        for key in ("last_run_at", "duration_ms", "provider", "hash"):
            self.assertEqual([r[key] for r in cached], [seed[0][key]] * 2)
        self.assertEqual(summary["tool_calls_match_rate"], fresh_summary["tool_calls_match_rate"])
        self.assertEqual([r["expected_tool_call"] for r in cached], [False, True])
        self.assertEqual(summary["tool_calls_match_rate"], 0.5)
        self.assertEqual((summary["stop_finish_stop"], summary["tool_calls_finish_stop"]), (1, 1))

    def test_cache_uses_current_checks(self):
        base = {"messages": [{"role": "user", "content": "Answer in English"}]}
        rows = [{**base, "check_type": ["tool_calls"]},
                {**base, "check_type": ["contains_russian_characters_unicode"]}]
        self.run_rows(rows[:1], False)
        cached, summary, sends = self.run_rows(rows, True)
        fresh, fresh_summary, fresh_sends = self.run_rows(rows, False)
        self.assertEqual((sends, fresh_sends), (0, 2))
        self.assertEqual([r["response"] for r in cached], [r["response"] for r in fresh])
        self.assertEqual(summary.get("language_following_checked_count"), 1)
        self.assertEqual(summary.get("language_following_invalid_count"), 1)
        self.assertEqual(summary["language_following_checked_count"], fresh_summary["language_following_checked_count"])
        self.assertNotIn("tool_calls_finish_reason", cached[1])

    def test_cache_drops_removed_checks(self):
        base = {"messages": [{"role": "user", "content": "Answer in English"}]}
        self.run_rows([{**base, "check_type": ["contains_russian_characters_unicode"]}], False)
        cached, summary, sends = self.run_rows([{**base, "check_type": ["tool_calls"]}], True)
        self.assertEqual(sends, 0)
        self.assertNotIn("language_following_checked", cached[0])
        self.assertNotIn("language_following_checked_count", summary)
        self.assertEqual(cached[0]["tool_calls_finish_reason"], "stop")


    def test_missing_cached_response_is_requested_again(self):
        row = {"messages": [{"role": "user", "content": "Answer in English"}],
               "expected_tool_call": False}
        seed, _, _ = self.run_rows([row], False)
        del seed[0]["response"]
        self.output.write_text(json.dumps(seed[0]) + "\n", encoding="utf-8")
        cached, summary, sends = self.run_rows([row], True)
        self.assertEqual(sends, 1)
        self.assertEqual(cached[0]["response"]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(summary["tool_calls_match_rate"], 1.0)
