"""Unit tests for the 3-suite case split and failure-isolated metric formulas."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from calculate_batch_metrics import calculate_metrics, rebuild_summary_from_results
from calculate_toolcall_similarity import calculate_tool_call_f1
from validator import (
    LanguageCheckValidator,
    RussianCharactersValidator,
    ScenarioCheckValidator,
    ToolCallsValidator,
    compute_badpattern_summary,
)


class RefactoredMetricsTest(unittest.TestCase):
    def test_cases_directory_split_counts(self):
        cases_dir = REPO_ROOT / "cases"
        self.assertTrue(cases_dir.is_dir())
        tc = [json.loads(x) for x in (cases_dir / "toolcall.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        bp = [json.loads(x) for x in (cases_dir / "badpattern.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        lg = [json.loads(x) for x in (cases_dir / "language.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]

        self.assertEqual(len(tc), 99)
        self.assertEqual(len(bp), 21)
        self.assertEqual(len(lg), 30)
        self.assertTrue(all(r["suite"] == "toolcall" and r["eval"]["expected_tool_call"] in (True, False) for r in tc))
        self.assertTrue(all(r["suite"] == "badpattern" and "expected_tool_call" not in r and "subcategory" in r["eval"] for r in bp))
        niah_cases = [r for r in bp if r["eval"]["subcategory"] == "long_context_needle"]
        self.assertEqual(len(niah_cases), 11)
        self.assertTrue(all(r.get("max_tokens") == 65536 and r.get("temperature") == 0.7 for r in niah_cases))
        if_cases = [r for r in bp if r["eval"]["subcategory"] == "instruction_following"]
        self.assertEqual(len(if_cases), 9)
        self.assertTrue(all(
            r["eval"].get("verifier") == "llm_judge"
            and bool((r["eval"].get("judge") or {}).get("rubric", "").strip())
            and r.get("max_tokens") == 32768
            and r.get("temperature") == 1.0
            for r in if_cases
        ))
        self.assertTrue(all(r["suite"] == "language" and "verifier" in r["eval"] for r in lg))

    def test_failed_requests_only_affect_query_success_rate(self):
        clean_rows = [
            {
                "case_id": "toolcall-0001",
                "suite": "toolcall",
                "status": "success",
                "expected_tool_call": True,
                "tool_calls_finish_reason": "tool_calls",
                "tool_calls_valid": True,
                "tool_calls_count": 1,
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "response": {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1"}]}}]},
            },
            {
                "case_id": "toolcall-0002",
                "suite": "toolcall",
                "status": "success",
                "expected_tool_call": False,
                "tool_calls_finish_reason": "stop",
                "tool_calls_valid": None,
                "tool_calls_count": 0,
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "response": {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]},
            },
            {
                "case_id": "badpattern-0001",
                "suite": "badpattern",
                "status": "success",
                "scenario_check_checked": True,
                "scenario_check_valid": True,
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "response": {"choices": [{"finish_reason": "stop", "message": {"content": "a then b"}}]},
            },
            {
                "case_id": "language-0001",
                "suite": "language",
                "status": "success",
                "language_following_checked": True,
                "language_following_valid": True,
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "response": {"choices": [{"finish_reason": "stop", "message": {"content": "こんにちは"}}]},
            },
        ]

        # Inject 3 failed requests across all 3 suites
        with_failures = list(clean_rows) + [
            {
                "case_id": "toolcall-0003",
                "suite": "toolcall",
                "status": "failed",
                "expected_tool_call": True,
                "tool_calls_finish_reason": None,
                "tool_calls_valid": None,
                "error_only_reasoning_checked": 0,
                "error_only_reasoning": False,
                "response": {"error": "HTTP 502"},
            },
            {
                "case_id": "badpattern-0002",
                "suite": "badpattern",
                "status": "failed",
                "scenario_check_checked": False,
                "scenario_check_valid": None,
                "error_only_reasoning_checked": 0,
                "error_only_reasoning": False,
                "response": {"error": "HTTP 504"},
            },
            {
                "case_id": "language-0002",
                "suite": "language",
                "status": "failed",
                "language_following_checked": False,
                "language_following_valid": None,
                "error_only_reasoning_checked": 0,
                "error_only_reasoning": False,
                "response": {"error": "timeout"},
            },
        ]

        m_clean = calculate_metrics({}, clean_rows)
        m_fail = calculate_metrics({}, with_failures)

        self.assertEqual(m_clean["Query-Success-Rate"], 1.0)
        self.assertAlmostEqual(m_fail["Query-Success-Rate"], 4 / 7)

        for non_success_metric in (
            "ToolCalls-Match-Rate",
            "ToolCalls-Schema-Accuracy",
            "Badpattern-Rate",
            "Language-Following-Success-Rate",
        ):
            self.assertEqual(m_clean[non_success_metric], m_fail[non_success_metric])
        self.assertEqual(m_clean["Badpattern-Details"], m_fail["Badpattern-Details"])

    def test_badpattern_rate_merges_eor_and_scenario_check(self):
        rows = [
            # Case 1: success, triggers error-only-reasoning (1 hit / 1 expected)
            {
                "status": "success",
                "suite": "badpattern",
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": True,
            },
            # Case 2: success, scenario check fails (0 EOR hit + 1 scenario hit / 2 expected scenes)
            {
                "status": "success",
                "suite": "badpattern",
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "scenario_check_checked": True,
                "scenario_check_valid": False,
            },
            # Case 3: failed request — must be completely ignored in numerator & denominator
            {
                "status": "failed",
                "suite": "badpattern",
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": True,
                "scenario_check_checked": True,
                "scenario_check_valid": False,
            },
        ]
        bp = compute_badpattern_summary(rows)
        # Expected scenes on successful rows: 2 EOR checks + 1 scenario check = 3
        # Hits on successful rows: 1 EOR hit + 1 failed scenario check = 2
        self.assertEqual(bp["badpattern_expected_count"], 3)
        self.assertEqual(bp["badpattern_hit_count"], 2)
        self.assertAlmostEqual(bp["badpattern_rate"], 2 / 3)
        self.assertAlmostEqual(bp["badpattern_details"]["Error-Only-Reasoning-Rate"], 0.5)
        self.assertAlmostEqual(bp["badpattern_details"]["Scenario-Check-Error-Rate"], 1.0)
        sub_by_key = {s["key"]: s for s in bp["badpattern_subcategories"]}
        self.assertEqual(sub_by_key["Error-Only-Reasoning-Rate"]["hit_count"], 1)
        self.assertEqual(sub_by_key["Error-Only-Reasoning-Rate"]["expected_count"], 2)
        self.assertEqual(sub_by_key["Max-Tokens-Error-Rate"]["hit_count"], 0)
        self.assertEqual(sub_by_key["Max-Tokens-Error-Rate"]["expected_count"], 2)
        self.assertEqual(sub_by_key["Scenario-Check-Error-Rate"]["hit_count"], 1)
        self.assertEqual(sub_by_key["Scenario-Check-Error-Rate"]["expected_count"], 1)

    def test_max_tokens_truncation_is_split_from_eor_without_diluting_denominator(self):
        rows = [
            # Row 1: finish_reason=length with reasoning-only -> counts ONLY under Max-Tokens-Error-Rate (NOT EOR, NOT needle)
            {
                "status": "success",
                "suite": "badpattern",
                "response": {"choices": [{"finish_reason": "length", "message": {"reasoning_content": "thinking...", "content": ""}}]},
                "badpattern_checks_results": {
                    "Long-Context-Needle-Error-Rate": {"subcategory": "long_context_needle", "checked": True, "hit": True},
                },
            },
            # Row 2: finish_reason=length with partial content on a toolcall case -> also caught by Max-Tokens-Error-Rate
            {
                "status": "success",
                "suite": "toolcall",
                "response": {"choices": [{"finish_reason": "length", "message": {"reasoning_content": "thinking...", "content": "half answer"}}]},
            },
            # Row 3: finish_reason=stop with reasoning-only -> counts ONLY under Error-Only-Reasoning-Rate
            {
                "status": "success",
                "suite": "toolcall",
                "response": {"choices": [{"finish_reason": "stop", "message": {"reasoning_content": "thinking...", "content": ""}}]},
            },
            # Row 4: clean specialized badpattern row (passes needle check)
            {
                "status": "success",
                "suite": "badpattern",
                "response": {"choices": [{"finish_reason": "stop", "message": {"content": "Final Answer: [abc]"}}]},
                "badpattern_checks_results": {
                    "Long-Context-Needle-Error-Rate": {"subcategory": "long_context_needle", "checked": True, "hit": False},
                },
            },
        ]
        bp = compute_badpattern_summary(rows)
        # Global passive denominator is 4 (NOT 4 + 4 = 8), plus 1 non-truncated needle check = 5 total expected!
        # Total hits = 2 max_tokens + 1 EOR + 0 needle = 3
        self.assertEqual(bp["badpattern_expected_count"], 5)
        self.assertEqual(bp["badpattern_hit_count"], 3)
        self.assertAlmostEqual(bp["badpattern_rate"], 3 / 5)
        self.assertAlmostEqual(bp["badpattern_details"]["Error-Only-Reasoning-Rate"], 1 / 4)
        self.assertAlmostEqual(bp["badpattern_details"]["Max-Tokens-Error-Rate"], 2 / 4)
        self.assertAlmostEqual(bp["badpattern_details"]["Long-Context-Needle-Error-Rate"], 0.0)
        sub_by_key = {s["key"]: s for s in bp["badpattern_subcategories"]}
        self.assertEqual(sub_by_key["Error-Only-Reasoning-Rate"]["hit_count"], 1)
        self.assertEqual(sub_by_key["Error-Only-Reasoning-Rate"]["expected_count"], 4)
        self.assertEqual(sub_by_key["Max-Tokens-Error-Rate"]["hit_count"], 2)
        self.assertEqual(sub_by_key["Max-Tokens-Error-Rate"]["expected_count"], 4)
        self.assertEqual(sub_by_key["Long-Context-Needle-Error-Rate"]["hit_count"], 0)
        self.assertEqual(sub_by_key["Long-Context-Needle-Error-Rate"]["expected_count"], 1)

    def test_toolcall_f1_aligns_by_case_id_and_excludes_failed_requests(self):
        baseline = [
            {"case_id": "toolcall-0001", "suite": "toolcall", "status": "success",
             "response": {"choices": [{"finish_reason": "tool_calls"}]}},
            {"case_id": "toolcall-0002", "suite": "toolcall", "status": "success",
             "response": {"choices": [{"finish_reason": "tool_calls"}]}},
            {"case_id": "toolcall-0003", "suite": "toolcall", "status": "success",
             "response": {"choices": [{"finish_reason": "stop"}]}},
            {"case_id": "language-0001", "suite": "language", "status": "success",
             "response": {"choices": [{"finish_reason": "stop"}]}},
        ]
        # Reordered + toolcall-0002 failed HTTP 500 -> should be excluded, NOT counted as FN!
        evaluated = [
            {"case_id": "toolcall-0003", "suite": "toolcall", "status": "success",
             "response": {"choices": [{"finish_reason": "stop"}]}},
            {"case_id": "toolcall-0002", "suite": "toolcall", "status": "failed",
             "response": {"error": "HTTP 500"}},
            {"case_id": "toolcall-0001", "suite": "toolcall", "status": "success",
             "response": {"choices": [{"finish_reason": "tool_calls"}]}},
        ]
        f1 = calculate_tool_call_f1(baseline, evaluated)
        self.assertEqual(f1["tp"], 1)
        self.assertEqual(f1["tn"], 1)
        self.assertEqual(f1["fp"], 0)
        self.assertEqual(f1["fn"], 0)
        self.assertEqual(f1["excluded_failed_count"], 1)
        self.assertEqual(f1["evaluated_samples"], 2)
        self.assertEqual(f1["f1"], 1.0)

    def test_language_check_validator_scripts_ratio_and_mutex(self):
        # 1. Forbid foreign scripts + Japanese middle dot `・` must NOT falsely trigger `kana`
        zh_no_foreign = LanguageCheckValidator({
            "subcategory": "zh_no_foreign_script",
            "verifier": "language_check",
            "params": {
                "target": "content",
                "forbid_scripts": ["hangul", "cyrillic", "kana", "arabic", "replacement"],
                "require_scripts": ["cjk"],
                "min_script_ratio": {"cjk": 0.15},
            },
        })
        ok_zh = zh_no_foreign.validate(
            {},
            {"choices": [{"finish_reason": "stop", "message": {"content": "当前方案在政企・云服务四档选型上已完全收敛。"}}]},
            "success",
        )
        self.assertTrue(ok_zh["language_following_checked"])
        self.assertTrue(ok_zh["language_following_valid"])

        bad_hangul = zh_no_foreign.validate(
            {},
            {"choices": [{"finish_reason": "stop", "message": {"content": "整套方案与现有设计체系完全收敛。"}}]},
            "success",
        )
        self.assertTrue(bad_hangul["language_following_checked"])
        self.assertFalse(bad_hangul["language_following_valid"])

        # 2. English drift quoting 1 Chinese word or inline code must fail `min_script_ratio`
        bad_drift = zh_no_foreign.validate(
            {},
            {"choices": [{"finish_reason": "stop", "message": {"content": "Let me inspect `unpaid.vue` and check 「始终」 in the store module first."}}]},
            "success",
        )
        self.assertTrue(bad_drift["language_following_checked"])
        self.assertFalse(bad_drift["language_following_valid"])

        # 3. Silent read-only tool call (`content == ""`) passes when `allow_empty_with_tool_calls=True`
        silent_tc = zh_no_foreign.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "1", "function": {"name": "read", "arguments": "{}"}}]}}]},
            "success",
        )
        self.assertTrue(silent_tc["language_following_checked"])
        self.assertTrue(silent_tc["language_following_valid"])

        # 4. `content_and_tool_args` catches foreign leak inside tool arguments while `strip_code_for_forbid` ignores inline code
        en_only = LanguageCheckValidator({
            "subcategory": "en_only_no_cjk_drift",
            "verifier": "language_check",
            "params": {
                "target": "content_and_tool_args",
                "tool_names": ["send_to_user"],
                "strip_code_for_forbid": True,
                "forbid_scripts": ["cjk", "cyrillic"],
            },
        })
        bad_tool_zh = en_only.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "1", "function": {"name": "send_to_user", "arguments": "{\"message\": \"PR #9 状态确认：绿灯可合并\"}"}}]}}]},
            "success",
        )
        self.assertFalse(bad_tool_zh["language_following_valid"])
        ok_code_quote = en_only.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "1", "function": {"name": "send_to_user", "arguments": "{\"message\": \"Checked field `收盘价` in parser; PR #9 is green and ready.\"}"}}]}}]},
            "success",
        )
        self.assertTrue(ok_code_quote["language_following_valid"])
        ok_other_silent_tool = en_only.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "1", "function": {"name": "run_code", "arguments": "{\"cmd\": \"gh pr view 9\"}"}}]}}]},
            "success",
        )
        self.assertTrue(ok_other_silent_tool["language_following_checked"])
        self.assertTrue(ok_other_silent_tool["language_following_valid"])

        # 5. Passive mutex: Max-Tokens truncation & Error-Only-Reasoning are excluded from language denominator
        trunc_res = zh_no_foreign.validate(
            {},
            {"choices": [{"finish_reason": "length", "message": {"reasoning_content": "long thought", "content": ""}}]},
            "success",
        )
        self.assertFalse(trunc_res["language_following_checked"])
        self.assertIsNone(trunc_res["language_following_valid"])
        eor_res = zh_no_foreign.validate(
            {},
            {"choices": [{"finish_reason": "stop", "message": {"reasoning_content": "only thought", "content": ""}}]},
            "success",
        )
        self.assertFalse(eor_res["language_following_checked"])
        self.assertIsNone(eor_res["language_following_valid"])


if __name__ == "__main__":
    unittest.main()
