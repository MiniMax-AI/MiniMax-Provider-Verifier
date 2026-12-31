"""Regression tests for mixed-loop Query-Success-Rate, extra-repeat attempt counts, and response_assert contracts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import verify
from scripts import batch_verify, calculate_batch_metrics
from validator.response_assert import ResponseAssertValidator


def _tool_response(calls: list[tuple[str, str]], content: str = "") -> dict:
    return {
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": args_json},
                        }
                        for i, (name, args_json) in enumerate(calls, 1)
                    ],
                },
            }
        ]
    }


def _text_response(content: str) -> dict:
    return {
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ]
    }


class PrReviewRegressionsTest(unittest.TestCase):
    def test_mixed_loop_query_success_rate_uses_query_count_not_retry_attempts(self):
        """When all queries ultimately succeed with transient retries across mixed-size loops, overall QSR must remain 1.0."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for lp, count, all_attempts in ((1, 100, 110), (2, 50, 50)):
                d = tmp_path / f"loop_{lp:02d}" / "prov"
                d.mkdir(parents=True)
                rows = [
                    {
                        "data_index": idx,
                        "case_id": f"badpattern-{idx:04d}",
                        "suite": "badpattern",
                        "status": "success",
                        "finish_reason": "stop",
                        "max_tokens_checked": 1,
                        "max_tokens_truncated": False,
                        "error_only_reasoning_checked": 1,
                        "error_only_reasoning": False,
                        "response": _text_response("ok"),
                    }
                    for idx in range(1, count + 1)
                ]
                (d / "prov_results.jsonl").write_text(
                    "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
                )
                (d / "prov_summary.json").write_text(
                    json.dumps(
                        {
                            "model": "MiniMax-M4",
                            "total_case_count": count,
                            "query_count": count,
                            "success_count": count,
                            "failure_count": 0,
                            "all_count": all_attempts,
                        }
                    ),
                    encoding="utf-8",
                )

            out_report = tmp_path / "metrics_report.json"
            with patch(
                "sys.argv",
                [
                    "calculate_batch_metrics.py",
                    "--root-dir",
                    str(tmp_path),
                    "--provider",
                    "prov",
                    "--no-similarity",
                    "--output",
                    str(out_report),
                ],
            ):
                calculate_batch_metrics.main()

            report = json.loads(out_report.read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["average_metrics"]["1. Query-Success-Rate"], 1.0)

    def test_use_case_repeat_records_retry_attempts_in_all_count_without_polluting_jsonl(self):
        """Single-pool use_case_repeat should propagate real HTTP attempt counts to summary.all_count and strip _attempt_count."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cases_dir = tmp_path / "cases"
            cases_dir.mkdir()
            (cases_dir / "badpattern.jsonl").write_text(
                json.dumps(
                    {
                        "case_id": "badpattern-0001",
                        "suite": "badpattern",
                        "eval": {
                            "subcategory": "special_token_leak",
                            "verifier": "response_assert",
                            "params": {"mode": "literal_preserve", "literal": "<fim_middle>"},
                            "repeat": 2,
                        },
                        "messages": [{"role": "user", "content": "Return <fim_middle>"}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            completion = SimpleNamespace(model_dump=lambda: _text_response("<fim_middle>"))
            create = AsyncMock(side_effect=[RuntimeError("transient timeout"), completion, completion])
            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

            out_dir = tmp_path / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            with patch.object(verify, "AsyncOpenAI", return_value=client), patch.object(
                verify.asyncio, "sleep", new_callable=AsyncMock
            ):
                res = asyncio.run(
                    batch_verify.run_provider_verification(
                        provider_config={
                            "name": "prov",
                            "model": "MiniMax-M4",
                            "base_url": "https://example.invalid/v1",
                            "api_key": "unused",
                        },
                        file_path=str(cases_dir),
                        concurrency=1,
                        timeout=30,
                        max_retries=3,
                        output_dir=str(out_dir),
                        incremental=False,
                        use_case_repeat=True,
                    )
                )
            self.assertEqual(res["status"], "success")
            summary = json.loads((out_dir / "prov_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["query_count"], 2)
            self.assertEqual(summary["success_count"], 2)
            self.assertEqual(summary["all_count"], 3)
            for s in summary["badpattern_subcategories"]:
                self.assertNotIn("label", s)

            saved_rows = [
                json.loads(line)
                for line in (out_dir / "prov_results.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(saved_rows), 2)
            self.assertEqual([r["repeat_index"] for r in saved_rows], [1, 2])
            self.assertNotIn("_attempt_count", saved_rows[0])
            for item in saved_rows[0]["badpattern_checks_results"].values():
                self.assertNotIn("label", item)

    def test_oneof_string_list_enforces_three_branch_contract(self):
        v = ResponseAssertValidator(
            {
                "subcategory": "tool_contract",
                "params": {"mode": "oneof_string_list", "expected_tool": "ExampleFunction"},
            }
        )

        def check(calls: list[tuple[str, str]]) -> bool:
            res = v.validate({}, _tool_response(calls), "success")
            return res["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"]

        self.assertFalse(
            check(
                [
                    ("ExampleFunction", '{"number": 42}'),
                    ("ExampleFunction", '{"stringList": ["12", "34"]}'),
                    ("ExampleFunction", '{"numberList": [12, 34]}'),
                ]
            )
        )

        self.assertTrue(check([("ExampleFunction", "{}")]))
        self.assertTrue(check([("ExampleFunction", '{"foo": "bar"}')]))
        self.assertTrue(check([("ExampleFunction", '{"stringList": []}')]))
        self.assertTrue(check([("ExampleFunction", '{"stringList": "nope"}')]))
        self.assertTrue(
            check(
                [
                    ("ExampleFunction", '{"number": "42"}'),
                    ("ExampleFunction", '{"stringList": ["12", "34"]}'),
                    ("ExampleFunction", '{"numberList": [12, 34]}'),
                ]
            )
        )
        self.assertTrue(
            check(
                [
                    ("ExampleFunction", '{"number": 42}'),
                    ("ExampleFunction", '{"stringList": ["12", "34"]}'),
                    ("ExampleFunction", '{"numberList": ["12", "34"]}'),
                ]
            )
        )

    def test_nested_levels_rejects_undeclared_keys_while_allowing_optional_omission(self):
        v = ResponseAssertValidator(
            {
                "subcategory": "tool_contract",
                "params": {
                    "mode": "nested_levels",
                    "expected_tool": "nested_tool",
                    "levels": ["level1", "level2", "level3", "level4"],
                },
            }
        )

        def check(args_obj: dict) -> bool:
            res = v.validate({}, _tool_response([("nested_tool", json.dumps(args_obj))]), "success")
            return res["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"]

        self.assertFalse(check({}))
        self.assertFalse(check({"level1": {}}))
        self.assertFalse(check({"level1": {"level2": {"level3": {"level4": "ok"}}}}))

        self.assertTrue(check({"wrong_root": {}}))
        self.assertTrue(check({"level1": {"wrong_child": {}}}))
        self.assertTrue(check({"level1": {"level2": {"level3": {"level4": "ok", "extra": 1}}}}))
        self.assertTrue(check({"level1": {"level2": {"level3": {"level4": 123}}}}))

    def test_math_apple_6_requires_standalone_number_6(self):
        v = ResponseAssertValidator({"subcategory": "instruction_following", "params": {"mode": "math_apple_6"}})

        def check(text: str) -> bool:
            res = v.validate({}, _text_response(text), "success")
            return res["badpattern_checks_results"]["Instruction-Following-Error-Rate"]["hit"]

        self.assertFalse(check("6"))
        self.assertFalse(check("答案是 6 个"))
        self.assertFalse(check("六个"))

        self.assertTrue(check("60"))
        self.assertTrue(check("答案是 256"))
        self.assertTrue(check("16"))
        self.assertTrue(check("6.5"))
        self.assertTrue(check("-6"))
        self.assertTrue(check("六十"))
        self.assertTrue(check("十六"))
        self.assertTrue(check("答案是 7"))

    def test_badpattern_0038_does_not_assert_thinking_on_tool_contract(self):
        cases_path = Path(__file__).resolve().parent.parent / "cases" / "badpattern.jsonl"
        row_38 = next(
            json.loads(line)
            for line in cases_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("case_id") == "badpattern-0038"
        )
        self.assertNotIn("require_thinking", row_38["eval"].get("params") or {})
        v = ResponseAssertValidator(row_38["eval"])
        res = v.validate(row_38, _tool_response([("get_weather", '{"location": "Shanghai"}')]), "success")
        self.assertFalse(res["badpattern_checks_results"]["Tool-Contract-Error-Rate"]["hit"])

    def test_single_dir_result_against_legacy_multiloop_baseline_pairs_all_loops(self):
        """Comparing single-directory results against legacy multi-loop baselines must pair all loops, not only loop_01."""
        from scripts.calculate_batch_metrics import load_minimax_reference_by_version
        from scripts.calculate_toolcall_similarity import calculate_tool_call_f1
        from scripts.compare_with_baseline import (
            calculate_average_metrics,
            compare_single_loop,
            match_loops,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            res_dir = tmp_path / "vendor_single_dir"
            base_dir = tmp_path / "legacy_multiloop_baseline"
            res_dir.mkdir()
            base_dir.mkdir()

            prompts = [{"messages": [{"role": "user", "content": f"tc-prompt-{i}"}]} for i in range(3)]
            vendor_rows = []
            for cid_idx, req in enumerate(prompts, 1):
                for rep in range(1, 5):
                    is_tc = (rep % 2 == 1)
                    vendor_rows.append(
                        {
                            "case_id": f"toolcall-{cid_idx:04d}",
                            "suite": "toolcall",
                            "repeat_index": rep,
                            "status": "success",
                            "expected_tool_call": True,
                            "request": {"model": "vendor-m3", **req},
                            "response": (
                                _tool_response([("fn", "{}")])
                                if is_tc
                                else _text_response("no tool")
                            ),
                        }
                    )
            (res_dir / "vendor_results.jsonl").write_text(
                "\n".join(json.dumps(r) for r in vendor_rows) + "\n", encoding="utf-8"
            )
            (res_dir / "vendor_summary.json").write_text(
                json.dumps({"model": "MiniMax-M3.1-Flash", "query_count": 12, "all_count": 12, "success_count": 12}),
                encoding="utf-8",
            )

            # Legacy baseline: 4 separate loop_01..loop_04 subdirectories without case_id or repeat_index
            for rep in range(1, 5):
                ldir = base_dir / f"loop_{rep:02d}" / "minimax-m3-1-flash-official"
                ldir.mkdir(parents=True)
                b_rows = []
                for req in prompts:
                    is_tc = (rep % 2 == 1)
                    b_rows.append(
                        {
                            "status": "success",
                            "expected_tool_call": True,
                            "request": {"model": "MiniMax-M3.1-Flash", **req},
                            "response": (
                                _tool_response([("fn", "{}")])
                                if is_tc
                                else _text_response("no tool")
                            ),
                        }
                    )
                (ldir / "minimax-m3-1-flash-official_results.jsonl").write_text(
                    "\n".join(json.dumps(r) for r in b_rows) + "\n", encoding="utf-8"
                )
                (ldir / "minimax-m3-1-flash-official_summary.json").write_text(
                    json.dumps({"model": "MiniMax-M3.1-Flash", "all_count": 3, "success_count": 3}),
                    encoding="utf-8",
                )

            matches = match_loops(str(res_dir), str(base_dir), "vendor")
            self.assertEqual(len(matches), 1)
            comp = compare_single_loop(*matches[0])
            self.assertEqual(comp["status"], "success")
            self.assertEqual(comp["baseline_files_merged"], 4)
            # All 3 cases * 4 loops = 12 paired samples (6 TP + 6 TN -> F1 = 1.0)
            self.assertEqual(comp["toolcalls_trigger_similarity"]["samples_used"], 12)
            self.assertEqual(comp["toolcalls_trigger_similarity"]["tp"], 6)
            self.assertEqual(comp["toolcalls_trigger_similarity"]["tn"], 6)
            self.assertEqual(comp["metrics"]["ToolCalls-Trigger-Similarity"], 1.0)
            avg = calculate_average_metrics([comp])
            self.assertEqual(avg["ToolCalls-Trigger-Similarity"], 1.0)

        # Also verify real repository baselines: MiniMax-M4 single-dir vs MiniMax-M3.1-Flash 10-loop reference
        repo_root = Path(__file__).resolve().parent.parent
        m4_jsonl = repo_root / "output-dir" / "MiniMax-M4" / "minimax-m4-official_results.jsonl"
        m31f_ref = load_minimax_reference_by_version("M3.1-Flash")
        self.assertIsNotNone(m31f_ref)
        m4_rows = [json.loads(line) for line in m4_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
        f1_real = calculate_tool_call_f1(m31f_ref, m4_rows)
        self.assertEqual(f1_real["evaluated_samples"], 990)

    def test_multiloop_result_against_single_dir_baseline_pairs_per_loop(self):
        """Comparing multi-loop results (loop_01..loop_03) against a single-dir baseline slices by repeat_index."""
        from scripts.compare_with_baseline import compare_single_loop, match_loops

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            res_dir = tmp_path / "vendor_multiloop"
            base_dir = tmp_path / "m4_single_dir"
            res_dir.mkdir()
            base_dir.mkdir()

            req = {"messages": [{"role": "user", "content": "call weather"}]}
            b_rows = [
                {
                    "case_id": "toolcall-0001",
                    "suite": "toolcall",
                    "repeat_index": rep,
                    "status": "success",
                    "expected_tool_call": True,
                    "request": req,
                    "response": _tool_response([("fn", "{}")]),
                }
                for rep in (1, 2)
            ]
            (base_dir / "minimax-m4-official_results.jsonl").write_text(
                "\n".join(json.dumps(r) for r in b_rows) + "\n", encoding="utf-8"
            )
            (base_dir / "minimax-m4-official_summary.json").write_text(
                json.dumps({"model": "MiniMax-M4", "query_count": 2, "all_count": 2, "success_count": 2}),
                encoding="utf-8",
            )

            for rep in (1, 2, 3):
                ldir = res_dir / f"loop_{rep:02d}"
                ldir.mkdir()
                v_rows = [
                    (
                        {
                            "case_id": "toolcall-0001",
                            "suite": "toolcall",
                            "status": "success",
                            "expected_tool_call": True,
                            "request": req,
                            "response": _tool_response([("fn", "{}")]),
                        }
                        if rep <= 2
                        else {
                            "case_id": "badpattern-0001",
                            "suite": "badpattern",
                            "status": "success",
                            "request": {"messages": [{"role": "user", "content": "bp"}]},
                            "response": _text_response("ok"),
                        }
                    )
                ]
                (ldir / "vendor_results.jsonl").write_text(
                    "\n".join(json.dumps(r) for r in v_rows) + "\n", encoding="utf-8"
                )
                (ldir / "vendor_summary.json").write_text(
                    json.dumps({"model": "MiniMax-M4", "query_count": 1, "all_count": 1, "success_count": 1}),
                    encoding="utf-8",
                )

            matches = match_loops(str(res_dir), str(base_dir), "vendor")
            self.assertEqual(len(matches), 3)
            comps = [compare_single_loop(*m) for m in matches]
            self.assertEqual(comps[0]["toolcalls_trigger_similarity"]["samples_used"], 1)
            self.assertEqual(comps[1]["toolcalls_trigger_similarity"]["samples_used"], 1)
            self.assertIsNone(comps[2]["metrics"]["ToolCalls-Trigger-Similarity"])


if __name__ == "__main__":
    unittest.main()
