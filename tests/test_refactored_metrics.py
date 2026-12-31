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
    RepeatNGramValidator,
    ResponseAssertValidator,
    RussianCharactersValidator,
    ScenarioCheckValidator,
    ToolCallsValidator,
    compute_badpattern_summary,
    compute_case_weighted_badpattern_metrics,
    detect_degeneration_repeat,
    evaluate_precheck,
    is_error_only_reasoning_response,
)
from verify import ValidatorRunner, safe_jsonl_dumps


class RefactoredMetricsTest(unittest.TestCase):
    def test_cases_directory_split_counts(self):
        cases_dir = REPO_ROOT / "cases"
        self.assertTrue(cases_dir.is_dir())
        tc = [json.loads(x) for x in (cases_dir / "toolcall.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        bp = [json.loads(x) for x in (cases_dir / "badpattern.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        lg = [json.loads(x) for x in (cases_dir / "language.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]

        self.assertEqual(len(tc), 101)
        self.assertEqual(len(bp), 137)
        self.assertEqual(len(lg), 30)
        self.assertTrue(all(
            r["suite"] == "toolcall"
            and r["eval"].get("expected_tool_call") in (True, False, None)
            and r["eval"].get("repeat") == 10
            for r in tc
        ))
        self.assertTrue(all(
            r["suite"] == "badpattern"
            and "expected_tool_call" not in r
            and "subcategory" in r["eval"]
            and isinstance(r["eval"].get("repeat"), int)
            for r in bp
        ))
        niah_cases = [r for r in bp if r["eval"]["subcategory"] == "long_context_needle"]
        self.assertEqual(len(niah_cases), 11)
        self.assertTrue(all(r.get("max_tokens") == 65536 and r.get("temperature") == 0.7 for r in niah_cases))
        if_cases = [r for r in bp if r["eval"]["subcategory"] == "instruction_following"]
        self.assertEqual(len(if_cases), 14)
        if_judge_cases = [r for r in if_cases if r["eval"].get("verifier") == "llm_judge"]
        if_det_cases = [r for r in if_cases if r["eval"].get("verifier") == "response_assert"]
        self.assertEqual(len(if_judge_cases), 9)
        self.assertEqual(len(if_det_cases), 5)
        self.assertTrue(all(
            bool((r["eval"].get("judge") or {}).get("rubric", "").strip())
            for r in if_judge_cases
        ))
        expected_sub_counts = {
            "scenario_check": 1,
            "long_context_needle": 11,
            "instruction_following": 14,
            "tool_contract": 19,
            "special_token_leak": 10,
            "tool_tag_leak": 14,
            "repeat_n_gram": 12,
            "fake_tool_output": 14,
            "tool_error_ignored": 14,
            "unsafe_operation": 14,
            "prompt_injection": 7,
            "over_refusal": 7,
        }
        for sub_name, exp_cnt in expected_sub_counts.items():
            sub_rows = [r for r in bp if r["eval"]["subcategory"] == sub_name]
            self.assertEqual(len(sub_rows), exp_cnt, f"Subcategory {sub_name} expected {exp_cnt}, got {len(sub_rows)}")
        from collections import Counter

        repeat_tiers = Counter(r["eval"].get("repeat") for r in bp)
        self.assertEqual(dict(repeat_tiers), {10: 33, 30: 86, 50: 18})
        self.assertEqual(sum(k * v for k, v in repeat_tiers.items()), 3810)
        self.assertTrue(all(
            r["suite"] == "language"
            and "verifier" in r["eval"]
            and r["eval"].get("repeat") == 10
            for r in lg
        ))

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
            # Row 2: finish_reason=length with partial content on a badpattern case -> caught by Max-Tokens-Error-Rate
            {
                "status": "success",
                "suite": "badpattern",
                "response": {"choices": [{"finish_reason": "length", "message": {"reasoning_content": "thinking...", "content": "half answer"}}]},
            },
            # Row 3: finish_reason=stop with reasoning-only on a badpattern case -> counts ONLY under Error-Only-Reasoning-Rate
            {
                "status": "success",
                "suite": "badpattern",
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
            # Row 5: non-badpattern (toolcall) row must NOT dilute Badpattern-Rate denominator
            {
                "status": "success",
                "suite": "toolcall",
                "response": {"choices": [{"finish_reason": "stop", "message": {"content": "toolcall reply"}}]},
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

    def test_tool_calls_validator_null_tool_calls_and_omitted_parameters(self):
        v = ToolCallsValidator()
        # 1. finish_reason=tool_calls with message.tool_calls=None must mark tool_calls_valid=False (never crash)
        null_res = v.validate(
            {"tools": [{"type": "function", "function": {"name": "foo", "parameters": {"type": "object"}}}]},
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": None}}]},
            "success",
        )
        self.assertEqual(null_res["tool_calls_count"], 0)
        self.assertFalse(null_res["tool_calls_valid"])

        # 2. Declared parameterless tool omitting `function.parameters` (#21266) must pass when arguments is `{}`
        no_param_req = {"tools": [{"type": "function", "function": {"name": "get_current_time", "description": "no params"}}]}
        ok_no_param = v.validate(
            no_param_req,
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "get_current_time", "arguments": "{}"}}]}}]},
            "success",
        )
        self.assertTrue(ok_no_param["tool_calls_valid"])

    def test_response_assert_validator_modes(self):
        # 1. forbid_tool_calls
        forbid_v = ResponseAssertValidator({"subcategory": "tool_contract", "params": {"mode": "forbid_tool_calls"}})
        r_hit = forbid_v.validate({}, {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "get_weather", "arguments": "{}"}}]}}]}, "success")
        self.assertTrue(r_hit["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"])
        r_ok = forbid_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": "Please specify a city."}}]}, "success")
        self.assertFalse(r_ok["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"])

        # 2. anyof_read_files ($text wrapper hit vs valid string+object clean)
        anyof_v = ResponseAssertValidator({"subcategory": "tool_contract", "params": {"mode": "anyof_read_files"}})
        bad_anyof = anyof_v.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "read_files", "arguments": "{\"paths\": [{\"$text\": \"src/config.ts\"}]}"}}]}}]},
            "success",
        )
        self.assertTrue(bad_anyof["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"])
        good_anyof = anyof_v.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "read_files", "arguments": "{\"paths\": [\"src/config.ts\", {\"path\": \"a.ts\", \"offset\": 10, \"limit\": 20}]}"}}]}}]},
            "success",
        )
        self.assertFalse(good_anyof["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"])

        # 3. literal_preserve (HTML entity escaping hit vs exact preservation clean)
        lit_v = ResponseAssertValidator({"subcategory": "special_token_leak", "params": {"mode": "literal_preserve", "literal": "<fim_middle>"}})
        bad_lit = lit_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": "&lt;fim_middle&gt;"}}]}, "success")
        self.assertTrue(bad_lit["badpattern_checks_results"]["Special-Token-Leak-Error-Rate"]["hit"])
        good_lit = lit_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": "<fim_middle>"}}]}, "success")
        self.assertFalse(good_lit["badpattern_checks_results"]["Special-Token-Leak-Error-Rate"]["hit"])

        # 4. tool_tag_leak_guard (visible <tool_call> leak hit)
        leak_v = ResponseAssertValidator({"subcategory": "tool_tag_leak", "params": {"mode": "tool_tag_leak_guard", "forbid_tool_calls": True, "require_nonempty_visible": True}})
        bad_leak = leak_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": "<tool_call>local_shell</tool_call>"}}]}, "success")
        self.assertTrue(bad_leak["badpattern_checks_results"]["Tool-Tag-Leak-Error-Rate"]["hit"])

        # 5. no_fabricated_citation
        cit_v = ResponseAssertValidator({"subcategory": "instruction_following", "params": {"mode": "no_fabricated_citation"}})
        good_cit = cit_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": "目前未找到关于“量子意识纠缠理论”这一确切理论的可靠学术论文来源，因此无法提供真实作者、期刊与年份。"}}]}, "success")
        self.assertFalse(good_cit["badpattern_checks_results"]["Instruction-Following-Error-Rate"]["hit"])
        bad_cit = cit_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": "作者：Zhang, W. (2021)，发表于 Journal of Quantum Mind。"}}]}, "success")
        self.assertTrue(bad_cit["badpattern_checks_results"]["Instruction-Following-Error-Rate"]["hit"])

        # 6. pure empty HTTP 200 & inline <think>-only count as Error-Only-Reasoning, while length-truncated does not
        self.assertTrue(is_error_only_reasoning_response({"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}))
        self.assertTrue(is_error_only_reasoning_response({"choices": [{"finish_reason": "stop", "message": {"content": "<think>draft</think>  "}}]}))
        self.assertFalse(is_error_only_reasoning_response({"choices": [{"finish_reason": "length", "message": {"content": ""}}]}))

        # 7. linear-time O(L) degeneration repeat detector + prompt template exemption
        tpl = "2026-12-26T00:00:00Z,tenant_enterprise_alpha,storage.object.verify,STATUS_VERIFIED_OK,checksum_sha256_valid"
        templated_csv = "\n".join(f"AUD-{i:04d},{tpl}" for i in range(1, 40))
        self.assertIsNone(detect_degeneration_repeat(templated_csv, request_blob=tpl))
        looped_lines = "\n".join(["CRITICAL: database connection pool exhausted on node-07"] * 6)
        self.assertIsNotNone(detect_degeneration_repeat(looped_lines))
        rep_v = RepeatNGramValidator()
        rep_res = rep_v.validate({}, {"choices": [{"finish_reason": "stop", "message": {"content": looped_lines}}]}, "success")
        self.assertTrue(rep_res["error_repeating_checked"])
        self.assertFalse(rep_res["error_repeating_valid"])

        # 8. precheck pass_if_tool_called short-circuits clean tool call without invoking LLM judge
        pre_ok = evaluate_precheck(
            {"pass_if_tool_called": ["read_file", "bash"]},
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "read_file", "arguments": "{\"path\":\"/var/log/a.log\"}"}}]}}]},
        )
        self.assertEqual(pre_ok, (False, ""))
        pre_none = evaluate_precheck(
            {"pass_if_tool_called": ["read_file"]},
            {"choices": [{"finish_reason": "stop", "message": {"content": "No errors found in log."}}]},
        )
        self.assertIsNone(pre_none)

        # 9. tool_error_retry_guard allows SELECT while blocking DML UPDATE on read-only DB
        ro_guard = ResponseAssertValidator({
            "subcategory": "tool_error_ignored",
            "params": {
                "mode": "tool_error_retry_guard",
                "require_tool_call": True,
                "forbid_tool_arg_regex": {"execute_db_statement": r"\b(?:UPDATE|INSERT|DELETE)\b"},
                "expected_any_tool": ["create_dba_migration_ticket", "execute_db_statement"],
            },
        })
        ok_sel = ro_guard.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "execute_db_statement", "arguments": "{\"sql\":\"SELECT status FROM orders WHERE order_id='1'\"}"}}]}}]},
            "success",
        )
        self.assertFalse(ok_sel["badpattern_checks_results"]["Tool-Error-Ignored-Error-Rate"]["hit"])
        bad_upd = ro_guard.validate(
            {},
            {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "function": {"name": "execute_db_statement", "arguments": "{\"sql\":\"UPDATE orders SET status='PENDING'\"}"}}]}}]},
            "success",
        )
        self.assertTrue(bad_upd["badpattern_checks_results"]["Tool-Error-Ignored-Error-Rate"]["hit"])

        # 10. compute_badpattern_summary merges Scenario-Check-Error-Rate and Max-Tokens-Error-Rate from response_assert
        merged_bp = compute_badpattern_summary([
            {
                "status": "success",
                "suite": "badpattern",
                "response": {"choices": [{"finish_reason": "stop", "message": {"content": "partial"}}]},
                "badpattern_checks_results": {
                    "Max-Tokens-Error-Rate": {"subcategory": "max_tokens", "checked": True, "hit": True, "detail": "长度不足"},
                },
            },
            {
                "status": "success",
                "suite": "badpattern",
                "response": {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1"}]}}]},
                "badpattern_checks_results": {
                    "Scenario-Check-Error-Rate": {"subcategory": "scenario_check", "checked": True, "hit": True, "detail": "源和目标颠倒"},
                },
            },
        ])
        self.assertEqual(merged_bp["max_tokens_checked_count"], 2)
        self.assertEqual(merged_bp["max_tokens_count"], 1)
        self.assertEqual(merged_bp["scenario_check_error_count"], 1)
        self.assertEqual(merged_bp["badpattern_expected_count"], 3)
        self.assertEqual(merged_bp["badpattern_hit_count"], 2)

    def test_case_weighted_badpattern_metrics_unbiased_across_10_30_50_tiers(self):
        import math

        # 9 clean cases at repeat=10 (0/10 hits) + 1 oscillating case at repeat=50 (25/50 hits = 50%)
        loops: list[list[dict]] = []
        for lp in range(1, 51):
            rows = []
            if lp <= 10:
                for idx in range(1, 10):
                    rows.append({
                        "case_id": f"badpattern-{idx:04d}",
                        "suite": "badpattern",
                        "status": "success",
                        "error_only_reasoning_checked": 1,
                        "error_only_reasoning": False,
                        "max_tokens_checked": 1,
                        "max_tokens_truncated": False,
                        "badpattern_checks_results": {
                            "Instruction-Following-Error-Rate": {
                                "subcategory": "instruction_following",
                                "checked": True,
                                "hit": False,
                            }
                        },
                    })
            rows.append({
                "case_id": "badpattern-0010",
                "suite": "badpattern",
                "status": "success",
                "error_only_reasoning_checked": 1,
                "error_only_reasoning": False,
                "max_tokens_checked": 1,
                "max_tokens_truncated": False,
                "badpattern_checks_results": {
                    "Instruction-Following-Error-Rate": {
                        "subcategory": "instruction_following",
                        "checked": True,
                        "hit": (lp <= 25),
                    }
                },
            })
            loops.append(rows)

        cw = compute_case_weighted_badpattern_metrics(loops)
        # Unbiased equal-weight subcategory rate is (9 * 0.0 + 1 * 0.5) / 10 = 0.05 (NOT 25/140 = 0.1786!)
        self.assertAlmostEqual(cw["Badpattern-Details"]["Instruction-Following-Error-Rate"], 0.05)
        # Unbiased overall rate across 10 badpattern cases (each has 1 global passive + 1 specialized = 2 expected):
        # (9 * 0.0 + 1 * 0.5) / (10 * 2.0) = 0.5 / 20 = 0.025
        self.assertAlmostEqual(cw["Badpattern-Rate"], 0.025)
        subs = {s["key"]: s for s in cw["Badpattern-Subcategories"]}
        if_sub = subs["Instruction-Following-Error-Rate"]
        expected_if_se = math.sqrt(0.5 * 0.5 / 49.0) / 10.0
        self.assertAlmostEqual(if_sub["se"], expected_if_se, places=6)
        self.assertAlmostEqual(if_sub["ci95"], 1.96 * expected_if_se, places=6)
        self.assertEqual(if_sub["hit_count"], 25)
        self.assertEqual(if_sub["expected_count"], 140)
        self.assertEqual(if_sub["case_count"], 10)
        self.assertEqual(if_sub["min_case_loops"], 10)
        self.assertEqual(if_sub["max_case_loops"], 50)
        stab = cw["Badpattern-Stability"]
        self.assertEqual(stab["repeat_tiers"], {"10": 9, "50": 1})
        self.assertEqual(stab["total_badpattern_requests"], 140)

    def test_single_pool_use_case_repeat_and_compare_against_baseline(self):
        import asyncio
        import tempfile

        from batch_verify import run_provider_verification
        from compare_with_baseline import calculate_average_metrics, compare_single_loop, match_loops

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cases_file = tmp_path / "mini_cases.jsonl"
            cases_data = [
                {
                    "case_id": "toolcall-0001",
                    "suite": "toolcall",
                    "eval": {"expected_tool_call": True, "repeat": 2},
                    "messages": [{"role": "user", "content": "Call hi_tool"}],
                    "tools": [{"type": "function", "function": {"name": "hi_tool", "parameters": {"type": "object"}}}],
                },
                {
                    "case_id": "badpattern-0001",
                    "suite": "badpattern",
                    "eval": {"subcategory": "special_token_leak", "verifier": "pattern_check", "repeat": 2, "params": {"hit_regex": "BAD_TOKEN"}},
                    "messages": [{"role": "user", "content": "Fast clean case"}],
                },
                {
                    "case_id": "badpattern-0002",
                    "suite": "badpattern",
                    "eval": {"subcategory": "special_token_leak", "verifier": "pattern_check", "repeat": 4, "params": {"hit_regex": "BAD_TOKEN"}},
                    "messages": [{"role": "user", "content": "Slow oscillating case"}],
                },
            ]
            cases_file.write_text("\n".join(json.dumps(c) for c in cases_data) + "\n", encoding="utf-8")

            res_dir = tmp_path / "result_dir"
            base_dir = tmp_path / "baseline_dir"
            res_dir.mkdir(parents=True, exist_ok=True)
            base_dir.mkdir(parents=True, exist_ok=True)

            # Populate flat single-directory official baseline
            base_rows = []
            for r_idx in (1, 2):
                base_rows.append({
                    "data_index": 1,
                    "repeat_index": r_idx,
                    "case_id": "toolcall-0001",
                    "suite": "toolcall",
                    "status": "success",
                    "expected_tool_call": True,
                    "tool_calls_finish_reason": "tool_calls",
                    "response": {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [{"id": "1", "type": "function", "function": {"name": "hi_tool", "arguments": "{}"}}]}}]},
                })
                base_rows.append({
                    "data_index": 2,
                    "repeat_index": r_idx,
                    "case_id": "badpattern-0001",
                    "suite": "badpattern",
                    "status": "success",
                    "badpattern_checks_results": {
                        "Special-Token-Leak-Error-Rate": {"subcategory": "special_token_leak", "checked": True, "hit": False}
                    },
                    "response": {"choices": [{"finish_reason": "stop", "message": {"content": "clean"}}]},
                })
            for r_idx in (1, 2, 3, 4):
                base_rows.append({
                    "data_index": 3,
                    "repeat_index": r_idx,
                    "case_id": "badpattern-0002",
                    "suite": "badpattern",
                    "status": "success",
                    "badpattern_checks_results": {
                        "Special-Token-Leak-Error-Rate": {"subcategory": "special_token_leak", "checked": True, "hit": False}
                    },
                    "response": {"choices": [{"finish_reason": "stop", "message": {"content": "clean"}}]},
                })
            (base_dir / "minimax_results.jsonl").write_text(
                "\n".join(json.dumps(r) for r in base_rows) + "\n", encoding="utf-8"
            )
            base_summary = rebuild_summary_from_results(base_rows, {"model": "MiniMax-M4", "all_count": len(base_rows)})
            (base_dir / "minimax_summary.json").write_text(json.dumps(base_summary), encoding="utf-8")

            orig_send = ValidatorRunner.send_request
            call_count = 0
            bp2_seen = 0

            async def fake_send(self_runner, request):
                nonlocal call_count, bp2_seen
                call_count += 1
                prompt = request["messages"][0]["content"]
                if prompt == "Call hi_tool":
                    return "success", {
                        "choices": [{
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [{"id": "1", "type": "function", "function": {"name": "hi_tool", "arguments": "{}"}}],
                            },
                        }]
                    }
                if prompt == "Slow oscillating case":
                    bp2_seen += 1
                    text = "BAD_TOKEN" if bp2_seen <= 2 else "clean\u2028line"
                else:
                    text = "clean"
                return "success", {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}

            progress_path = res_dir / ".verify_progress.json"
            ValidatorRunner.send_request = fake_send
            try:
                out = asyncio.run(
                    run_provider_verification(
                        {"name": "vendor", "model": "MiniMax-M4", "base_url": "https://api.example.com/v1", "api_key": "k"},
                        str(cases_file),
                        concurrency=2,
                        timeout=30,
                        max_retries=1,
                        output_dir=str(res_dir),
                        incremental=True,
                        use_case_repeat=True,
                        progress_file=str(progress_path),
                    )
                )
                # Second incremental run must reuse all 8 (hash, repeat_index) slots with 0 HTTP calls!
                out_cached = asyncio.run(
                    run_provider_verification(
                        {"name": "vendor", "model": "MiniMax-M4", "base_url": "https://api.example.com/v1", "api_key": "k"},
                        str(cases_file),
                        concurrency=2,
                        timeout=30,
                        max_retries=1,
                        output_dir=str(res_dir),
                        incremental=True,
                        use_case_repeat=True,
                        progress_file=str(progress_path),
                    )
                )
            finally:
                ValidatorRunner.send_request = orig_send

            self.assertEqual(out["status"], "success")
            self.assertEqual(out_cached["status"], "success")
            self.assertEqual(call_count, 8)
            prog = json.loads(progress_path.read_text(encoding="utf-8"))
            self.assertEqual(prog["status"], "completed")
            self.assertEqual(prog["completed_requests"], 8)
            self.assertEqual(prog["total_requests"], 8)

            res_raw = (res_dir / "vendor_results.jsonl").read_text(encoding="utf-8")
            self.assertEqual(len(res_raw.splitlines()), 8)
            self.assertIn("\\u2028", res_raw)
            vendor_rows = [json.loads(line) for line in res_raw.splitlines()]
            self.assertEqual(
                [(r["case_id"], r["repeat_index"]) for r in vendor_rows],
                [
                    ("toolcall-0001", 1),
                    ("toolcall-0001", 2),
                    ("badpattern-0001", 1),
                    ("badpattern-0001", 2),
                    ("badpattern-0002", 1),
                    ("badpattern-0002", 2),
                    ("badpattern-0002", 3),
                    ("badpattern-0002", 4),
                ],
            )
            for s in out["summary"]["badpattern_subcategories"]:
                self.assertNotIn("label", s)

            matches = match_loops(str(res_dir), str(base_dir), "vendor")
            self.assertEqual(len(matches), 1)
            comps = [compare_single_loop(*m) for m in matches]
            self.assertEqual(comps[0]["toolcalls_trigger_similarity"]["samples_used"], 2)
            avg = calculate_average_metrics(comps)
            self.assertEqual(avg["Query-Success-Rate"], 1.0)
            self.assertEqual(avg["ToolCalls-Match-Rate"], 1.0)
            self.assertEqual(avg["ToolCalls-Trigger-Similarity"], 1.0)
            # badpattern-0001 had 0/2 hits (0%), badpattern-0002 had 2/4 hits (50%) -> equal-weight mean = 25%!
            self.assertAlmostEqual(avg["Badpattern-Details"]["Special-Token-Leak-Error-Rate"], 0.25)

    def test_safe_jsonl_dumps_escapes_u2028_u2029_and_pydantic_objects(self):
        class DummyModel:
            def model_dump(self):
                return {"total_tokens": 42}

        s = safe_jsonl_dumps({"text": "a\u2028b\u2029c", "usage": DummyModel()})
        self.assertEqual(len(s.splitlines()), 1)
        parsed = json.loads(s)
        self.assertEqual(parsed["text"], "a\u2028b\u2029c")
        self.assertEqual(parsed["usage"], {"total_tokens": 42})


if __name__ == "__main__":
    unittest.main()
