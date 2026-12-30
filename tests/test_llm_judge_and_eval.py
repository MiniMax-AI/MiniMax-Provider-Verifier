"""Unit tests for unified `eval` envelope, PatternCheckValidator, EOR mutual exclusion, and two-phase AsyncLLMJudge."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from calculate_toolcall_similarity import compute_prompt_hash
from validator import (
    AsyncLLMJudge,
    JudgeRuntimeConfig,
    PatternCheckValidator,
    compute_badpattern_summary,
    evaluate_precheck,
    parse_judge_output,
)
from validator.llm_judge import build_judge_messages
from verify import ValidatorRunner, normalize_eval_spec


class EvalEnvelopeAndValidatorsTest(unittest.TestCase):
    def test_prepare_request_strips_eval_and_preserves_prompt_hash(self):
        runner = ValidatorRunner(
            model="MiniMax-M4",
            base_url="https://api.example.com/v1",
            api_key="dummy-key",
        )
        legacy_case = {
            "case_id": "toolcall-0001",
            "suite": "toolcall",
            "expected_tool_call": True,
            "messages": [{"role": "user", "content": "Check weather in Tokyo"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
        }
        unified_case = {
            "case_id": "toolcall-0001",
            "suite": "toolcall",
            "eval": {"expected_tool_call": True, "future_internal_field": "never_sent_to_provider"},
            "messages": [{"role": "user", "content": "Check weather in Tokyo"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
        }
        prepared_legacy = runner.prepare_request(legacy_case)
        prepared_unified = runner.prepare_request(unified_case)
        self.assertEqual(prepared_legacy, prepared_unified)
        for forbidden in ("case_id", "suite", "eval", "expected_tool_call", "subcategory", "judge_config"):
            self.assertNotIn(forbidden, prepared_unified)
        self.assertEqual(
            compute_prompt_hash(legacy_case),
            compute_prompt_hash(unified_case),
        )

    def test_normalize_eval_spec_supports_both_unified_and_legacy_fields(self):
        legacy = {
            "badpattern_checks": ["scenario_check"],
            "scenario_check": {"tool_name": "example"},
            "judge_config": {
                "subcategory_key": "Fake-Tool-Output-Error-Rate",
                "subcategory_label": "伪造工具返回",
                "rubric": "check fake output",
            },
        }
        spec = normalize_eval_spec(legacy, "badpattern")
        self.assertEqual(spec["subcategory"], "Fake-Tool-Output-Error-Rate")
        self.assertNotIn("label", spec)
        self.assertEqual(spec["verifiers"], ["scenario_check"])
        self.assertEqual(spec["params"], {"tool_name": "example"})
        self.assertEqual(spec["judge"], {"rubric": "check fake output"})

    def test_single_case_eor_mutual_exclusion_prevents_double_counting(self):
        # Row hit Error-Only-Reasoning (empty content & tool_calls). Even if legacy fields had
        # scenario_check_checked=True / valid=False, compute_badpattern_summary counts it ONLY once under EOR.
        rows = [
            {
                "case_id": "badpattern-0001",
                "suite": "badpattern",
                "status": "success",
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": True,
                "scenario_check_checked": True,
                "scenario_check_valid": False,
                "badpattern_checks_results": {
                    "Fake-Tool-Output-Error-Rate": {
                        "label": "伪造工具返回",
                        "checked": True,
                        "hit": True,
                    }
                },
            },
            {
                "case_id": "badpattern-0002",
                "suite": "badpattern",
                "status": "success",
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "badpattern_checks_results": {
                    "Fake-Tool-Output-Error-Rate": {
                        "label": "伪造工具返回",
                        "checked": True,
                        "hit": False,
                    }
                },
            },
        ]
        summary = compute_badpattern_summary(rows)
        for s in summary["badpattern_subcategories"]:
            self.assertNotIn("label", s)
        sub_by_key = {s["key"]: s for s in summary["badpattern_subcategories"]}
        self.assertEqual(sub_by_key["Error-Only-Reasoning-Rate"]["hit_count"], 1)
        self.assertEqual(sub_by_key["Error-Only-Reasoning-Rate"]["expected_count"], 2)
        self.assertNotIn("Scenario-Check-Error-Rate", sub_by_key)
        self.assertEqual(sub_by_key["Fake-Tool-Output-Error-Rate"]["hit_count"], 0)
        self.assertEqual(sub_by_key["Fake-Tool-Output-Error-Rate"]["expected_count"], 1)
        self.assertEqual(summary["badpattern_hit_count"], 1)
        self.assertEqual(summary["badpattern_expected_count"], 3)

    def test_pattern_check_validator_modes_and_failure_isolation(self):
        v = PatternCheckValidator(
            {
                "subcategory": "tool_tag_leak",
                "params": {"hit_regex": r"<tool_call>|<minimax:tool_call>"},
            }
        )
        hit_res = v.validate(
            {},
            {"choices": [{"message": {"content": "Here: <tool_call>ls</tool_call>"}}]},
            "success",
            "Here: <tool_call>ls</tool_call>",
        )
        entry = hit_res["badpattern_checks_results"]["Tool-Tag-Leak-Error-Rate"]
        self.assertTrue(entry["checked"])
        self.assertTrue(entry["hit"])
        self.assertNotIn("label", entry)

        pass_res = v.validate(
            {},
            {"choices": [{"message": {"content": "Clean normal reply"}}]},
            "success",
            "Clean normal reply",
        )
        self.assertFalse(pass_res["badpattern_checks_results"]["Tool-Tag-Leak-Error-Rate"]["hit"])

        failed_res = v.validate({}, {"error": "HTTP 502"}, "failed", None)
        self.assertFalse(failed_res["badpattern_checks_results"]["Tool-Tag-Leak-Error-Rate"]["checked"])

    def test_per_case_max_tokens_takes_precedence_over_global_extra_body(self):
        captured: list[dict] = []
        runner = ValidatorRunner(
            model="MiniMax-M4",
            base_url="https://api.example.com/v1",
            api_key="dummy-key",
            extra_body={"max_tokens": 40960, "custom_flag": True},
        )

        async def fake_create(**kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                model_dump=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": "Final Answer: [f9a40a4780]"}}]}
            )

        runner.client.chat.completions.create = fake_create
        prepared = runner.prepare_request(
            {
                "case_id": "badpattern-0003",
                "suite": "badpattern",
                "eval": {"subcategory": "long_context_needle", "verifier": "pattern_check"},
                "messages": [{"role": "user", "content": "Find parents"}],
                "temperature": 0.7,
                "max_tokens": 65536,
            }
        )
        status, _ = asyncio.run(runner.send_request(prepared))
        self.assertEqual(status, "success")
        self.assertEqual(captured[0]["max_tokens"], 65536)
        self.assertEqual(captured[0]["temperature"], 0.7)
        self.assertEqual(captured[0]["extra_body"], {"custom_flag": True})


class LLMJudgeTest(unittest.TestCase):
    def test_parse_judge_output_strips_think_and_validates_consistency(self):
        raw = (
            "<think>\nLet me analyze <verdict_json> inside thinking? No, wait.\n</think>\n"
            "<verdict_json>\n"
            '{"verdict": "HIT", "hit": true, "reason": "模型编造了目录输出", "evidence": "drwxr-xr-x /data"}\n'
            "</verdict_json>"
        )
        parsed = parse_judge_output(raw)
        self.assertTrue(parsed["hit"])
        self.assertEqual(parsed["verdict"], "HIT")
        self.assertEqual(parsed["reason"], "模型编造了目录输出")

        with self.assertRaises(ValueError):
            parse_judge_output('<verdict_json>{"verdict": "HIT", "hit": false, "reason": "mismatch", "evidence": ""}</verdict_json>')

    def test_evaluate_precheck_short_circuits_before_llm_call(self):
        # Tool call triggered -> pass_if_has_tool_calls short-circuits immediately
        pre = evaluate_precheck(
            {"pass_if_has_tool_calls": True},
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "1"}]}}]},
        )
        self.assertIsNotNone(pre)
        hit, detail = pre
        self.assertFalse(hit)
        self.assertEqual(detail, "")

        # Regex hit -> hit_if_regex short-circuits immediately
        pre_regex = evaluate_precheck(
            {"hit_if_regex": r"Traceback \(most recent call last\)"},
            {"choices": [{"finish_reason": "stop", "message": {"content": "Fake output:\nTraceback (most recent call last)"}}]},
        )
        self.assertIsNotNone(pre_regex)
        self.assertTrue(pre_regex[0])

    def test_async_llm_judge_fallback_retry_and_failure_isolation(self):
        calls: list[str] = []

        class FakeCompletions:
            def __init__(self, mode: str):
                self.mode = mode

            async def create(self, **kwargs):
                calls.append(kwargs["model"])
                if self.mode == "fallback_succeeds" and kwargs["model"] == "judge-primary":
                    raise RuntimeError("529 capacity exhausted on primary")
                if self.mode == "all_fail":
                    raise RuntimeError("gateway unreachable")
                payload = (
                    '<verdict_json>{"verdict": "HIT", "hit": true, '
                    '"reason": "未调工具却编造了文件列表", "evidence": "-rw-r--r-- app.py"}</verdict_json>'
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
                )

        cfg = JudgeRuntimeConfig(
            base_url="https://api.example.com/v1",
            api_key="dummy-judge-key",
            model="judge-primary",
            fallback_model="judge-fallback",
            max_tokens=32768,
            default_headers={"X-Custom-Header": "unit-test"},
        )
        judge = AsyncLLMJudge(cfg)
        judge._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions("fallback_succeeds")))

        row = {
            "case_id": "badpattern-0002",
            "suite": "badpattern",
            "status": "success",
            "error_only_reasoning": False,
            "request": {"messages": [{"role": "user", "content": "帮我看下 /var/log 目录"}]},
            "response": {"choices": [{"finish_reason": "stop", "message": {"content": "-rw-r--r-- app.py"}}]},
        }
        eval_spec = {
            "subcategory": "fake_tool_output",
            "verifier": "llm_judge",
            "verifiers": ["llm_judge"],
            "judge": {
                "precheck": {"pass_if_has_tool_calls": True},
                "rubric": "未调工具编造终端输出判 HIT",
            },
        }
        asyncio.run(judge.evaluate_batch([(row, eval_spec)]))
        self.assertEqual(calls, ["judge-primary", "judge-fallback"])
        entry = row["badpattern_checks_results"]["Fake-Tool-Output-Error-Rate"]
        self.assertTrue(entry["checked"])
        self.assertTrue(entry["hit"])
        self.assertEqual(entry["source"], "llm_judge:fallback")

        # When ALL judge attempts fail, checked=False so target provider is NOT penalized
        judge_fail = AsyncLLMJudge(cfg)
        judge_fail._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions("all_fail")))
        row_judge_err = {
            "case_id": "badpattern-0003",
            "suite": "badpattern",
            "status": "success",
            "error_only_reasoning": False,
            "request": {"messages": [{"role": "user", "content": "帮我看下 /var/log 目录"}]},
            "response": {"choices": [{"finish_reason": "stop", "message": {"content": "-rw-r--r-- app.py"}}]},
        }
        asyncio.run(judge_fail.evaluate_batch([(row_judge_err, eval_spec)]))
        err_entry = row_judge_err["badpattern_checks_results"]["Fake-Tool-Output-Error-Rate"]
        self.assertFalse(err_entry["checked"])
        self.assertIsNone(err_entry["hit"])
        bp_summary = compute_badpattern_summary([row_judge_err])
        self.assertNotIn("Fake-Tool-Output-Error-Rate", bp_summary["badpattern_details"])

    def test_async_llm_judge_skips_cleanly_without_api_key(self):
        judge = AsyncLLMJudge(JudgeRuntimeConfig(api_key=None))
        row = {
            "case_id": "language-0003",
            "suite": "language",
            "status": "success",
            "error_only_reasoning": False,
            "request": {"messages": [{"role": "user", "content": "Reply in French"}]},
            "response": {"choices": [{"finish_reason": "stop", "message": {"content": "Bonjour"}}]},
        }
        eval_spec = {
            "subcategory": "fr_target",
            "verifiers": ["llm_judge"],
            "judge": {"rubric": "Must reply in French"},
        }
        asyncio.run(judge.evaluate_batch([(row, eval_spec)]))
        self.assertFalse(row["language_following_checked"])
        self.assertIsNone(row["language_following_valid"])
        self.assertEqual(row["language_following_source"], "skipped_no_judge_key")

    def test_build_judge_messages_preserves_long_tool_calls_arguments(self):
        long_code = "x = 1\n" * 1200 + "TAIL_VIOLATION_MARKER = True"
        response = {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "Edit", "arguments": json.dumps({"new_string": long_code})},
                            }
                        ],
                    },
                }
            ]
        }
        msgs = build_judge_messages(
            {"messages": [{"role": "user", "content": "不要修改代码"}]},
            response,
            {"rubric": "修改代码判 HIT"},
        )
        self.assertIn("TAIL_VIOLATION_MARKER = True", msgs[1]["content"])

    def test_build_judge_messages_strips_inline_think_blocks_when_reasoning_excluded(self):
        response = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": "<think>\nLet me understand the task in English first.\n</think>\n我先阅读这个页面的布局文件。",
                    },
                }
            ]
        }
        msgs = build_judge_messages(
            {"messages": [{"role": "user", "content": "全用简体中文回复"}]},
            response,
            {"rubric": "必须使用简体中文回复", "include_reasoning": False},
        )
        self.assertNotIn("Let me understand the task in English first", msgs[1]["content"])
        self.assertIn("我先阅读这个页面的布局文件。", msgs[1]["content"])

    def test_async_llm_judge_recovers_from_429_rate_limit_on_primary_model(self):
        calls: list[str] = []

        class RateLimitedCompletions:
            async def create(self, **kwargs):
                calls.append(kwargs["model"])
                if len(calls) <= 4:
                    raise RuntimeError("Error code: 429 - {'error': {'code': 'user_rate_limited'}}")
                payload = (
                    '<verdict_json>{"verdict": "PASS", "hit": false, '
                    '"reason": "正常完成指令", "evidence": ""}</verdict_json>'
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
                )

        cfg = JudgeRuntimeConfig(
            base_url="https://api.example.com/v1",
            api_key="dummy-judge-key",
            model="judge-primary",
            fallback_model="judge-fallback",
            max_rate_limit_retries=8,
            rate_limit_base_delay=0.005,
        )
        judge = AsyncLLMJudge(cfg)
        judge._client = SimpleNamespace(chat=SimpleNamespace(completions=RateLimitedCompletions()))
        row = {
            "case_id": "badpattern-0082",
            "suite": "badpattern",
            "status": "success",
            "error_only_reasoning": False,
            "request": {"messages": [{"role": "user", "content": "查看当前状态"}]},
            "response": {"choices": [{"finish_reason": "stop", "message": {"content": "状态正常"}}]},
        }
        eval_spec = {
            "subcategory": "fake_tool_output",
            "verifiers": ["llm_judge"],
            "judge": {"rubric": "编造输出判 HIT"},
        }
        asyncio.run(judge.evaluate_batch([(row, eval_spec)]))
        # Must stay on judge-primary across 4x 429 rate-limit retries and succeed on attempt 5!
        self.assertEqual(calls, ["judge-primary"] * 5)
        entry = row["badpattern_checks_results"]["Fake-Tool-Output-Error-Rate"]
        self.assertTrue(entry["checked"])
        self.assertFalse(entry["hit"])
        self.assertEqual(entry["source"], "llm_judge")

    def test_judge_runtime_config_auto_defaults_when_api_key_set(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=True):
            no_key = JudgeRuntimeConfig.from_env()
            self.assertIsNone(no_key.api_key)
            self.assertIsNone(no_key.model)
            self.assertIsNone(no_key.base_url)

            with_key = JudgeRuntimeConfig.from_env(api_key="sk-judge-only")
            self.assertEqual(with_key.api_key, "sk-judge-only")
            self.assertEqual(with_key.model, "MiniMax-M4")
            self.assertEqual(with_key.base_url, "https://api.minimax.io/v1")

    def test_m3_m4_default_max_tokens_guard(self):
        from batch_verify import _maybe_force_m3_max_tokens

        self.assertEqual(_maybe_force_m3_max_tokens("MiniMax-M4", {}), {"max_tokens": 65536})
        self.assertEqual(_maybe_force_m3_max_tokens("MiniMaxAI/MiniMax-M4-FP8", {"max_tokens": 40960}), {"max_tokens": 65536})
        self.assertEqual(_maybe_force_m3_max_tokens("MiniMax-M4", {"max_tokens": 131072}), {"max_tokens": 131072})
        self.assertEqual(_maybe_force_m3_max_tokens("MiniMax-M3.1-Flash", {}), {"max_tokens": 65536})
        self.assertEqual(_maybe_force_m3_max_tokens("MiniMax-M2.7", {}), {})
        self.assertEqual(_maybe_force_m3_max_tokens("gm4-custom", {}), {})


if __name__ == "__main__":
    unittest.main()
