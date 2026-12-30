#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Baseline Comparison Script
Compare verification results against an official MiniMax baseline directory:
- Query-Success-Rate is calculated standalone across all attempted queries.
- All other metrics exclude failed queries (status != 'success') from both
  numerator and denominator.
- Badpattern-Rate merges Error-Only-Reasoning-Rate and Scenario-Check-Pass-Rate
  (plus extensible badpattern checks) with Badpattern-Details breakdown.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

SCRIPT_DIR = Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPT_DIR.parent
for p in (str(SCRIPT_DIR), str(PROJECT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from calculate_batch_metrics import (
    aggregate_badpattern_subcategories,
    average_badpattern_details,
    calculate_metrics,
    rebuild_summary_from_results,
)
from calculate_toolcall_similarity import calculate_tool_call_f1
from validator import compute_case_weighted_badpattern_metrics


def find_summary_files(root_dir: str, provider: str = None) -> List[str]:
    if provider:
        pattern = os.path.join(root_dir, "**", f"{provider}_summary.json")
    else:
        pattern = os.path.join(root_dir, "**", "*_summary.json")
    return sorted(glob.glob(pattern, recursive=True))


def find_results_files(root_dir: str, provider: str = None) -> List[str]:
    if provider:
        pattern = os.path.join(root_dir, "**", f"{provider}_results.jsonl")
    else:
        pattern = os.path.join(root_dir, "**", "*_results.jsonl")
    return sorted(glob.glob(pattern, recursive=True))


def load_json(file_path: str) -> Optional[Dict]:
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"❌ Cannot read file {file_path}: {e}")
        return None


def load_jsonl(file_path: str) -> Optional[List[Dict]]:
    try:
        data = []
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    data.append(json.loads(line))
        return data
    except Exception as e:
        print(f"❌ Cannot read file {file_path}: {e}")
        return None


def calculate_metrics_from_summary(data: Dict, results_rows: Optional[List[Dict]] = None) -> Dict[str, Any]:
    return calculate_metrics(data, results_rows)


PathOrPaths = Optional[Union[str, List[str]]]


def _extract_loop_index(path_str: str, fallback: Optional[int] = None) -> Optional[int]:
    for part in Path(path_str).parts:
        m = re.fullmatch(r"loop_(\d+)", part)
        if m:
            return int(m.group(1))
    return fallback


def _load_baseline_bundle(
    baseline_summary_path: PathOrPaths,
    baseline_jsonl_path: PathOrPaths,
) -> Tuple[Optional[str], Optional[Dict], Optional[List[Dict]], int]:
    """Load either a single baseline file pair or merge a multi-loop legacy baseline directory."""
    if not baseline_summary_path:
        return None, None, None, 0

    if isinstance(baseline_summary_path, list):
        loaded_summaries = [s for p in baseline_summary_path if (s := load_json(p))]
        if not loaded_summaries:
            return baseline_summary_path[0], None, None, 0
        merged_summary: Dict[str, Any] = dict(loaded_summaries[0])
        for sum_key in ("query_count", "all_count", "success_count", "failure_count", "total_case_count"):
            if any(sum_key in s for s in loaded_summaries):
                merged_summary[sum_key] = sum(int(s.get(sum_key) or 0) for s in loaded_summaries)

        jsonl_paths = (
            baseline_jsonl_path
            if isinstance(baseline_jsonl_path, list)
            else ([baseline_jsonl_path] if baseline_jsonl_path else [])
        )
        merged_rows: List[Dict] = []
        used_files = 0
        for idx, jp in enumerate(jsonl_paths, 1):
            rows = load_jsonl(jp)
            if rows is None:
                continue
            used_files += 1
            loop_num = _extract_loop_index(jp, idx) or idx
            for r in rows:
                if isinstance(r, dict) and "repeat_index" not in r:
                    r = {**r, "repeat_index": loop_num}
                merged_rows.append(r)
        return (
            baseline_summary_path[0],
            merged_summary,
            (merged_rows if used_files > 0 else None),
            used_files,
        )

    b_summary = load_json(baseline_summary_path)
    b_jsonl = (
        baseline_jsonl_path[0]
        if isinstance(baseline_jsonl_path, list) and baseline_jsonl_path
        else baseline_jsonl_path
    )
    b_rows = load_jsonl(b_jsonl) if isinstance(b_jsonl, str) else None
    return baseline_summary_path, b_summary, b_rows, (1 if b_rows is not None else 0)


def match_loops(
    result_dir: str, baseline_dir: str, provider: str
) -> List[Tuple[str, Optional[str], PathOrPaths, PathOrPaths]]:
    matches: List[Tuple[str, Optional[str], PathOrPaths, PathOrPaths]] = []
    result_loops = sorted(glob.glob(os.path.join(result_dir, "loop_*")))
    baseline_loops = sorted(glob.glob(os.path.join(baseline_dir, "loop_*")))

    if result_loops and baseline_loops:
        print("📁 Multi-loop mode:")
        print(f"   Result directory loops: {len(result_loops)}")
        print(f"   Baseline directory loops: {len(baseline_loops)}")
        for result_loop in result_loops:
            loop_name = os.path.basename(result_loop)
            result_summary = find_summary_files(result_loop, provider)
            if not result_summary:
                continue
            result_jsonl_path = result_summary[0].replace("_summary.json", "_results.jsonl")
            if not os.path.exists(result_jsonl_path):
                result_jsonl_path = None

            baseline_loop = os.path.join(baseline_dir, loop_name)
            if os.path.exists(baseline_loop):
                baseline_summary = find_summary_files(baseline_loop, "minimax") or find_summary_files(baseline_loop, None)
                baseline_jsonl = find_results_files(baseline_loop, "minimax") or find_results_files(baseline_loop, None)
                baseline_summary_path = baseline_summary[0] if baseline_summary else None
                baseline_jsonl_path = baseline_jsonl[0] if baseline_jsonl else None
                print(f"   ✅ {loop_name}: Match successful")
            else:
                baseline_summary_path = None
                baseline_jsonl_path = None
                print(f"   ℹ️  {loop_name}: Extra repeat loop (no paired baseline loop needed)")
            matches.append((result_summary[0], result_jsonl_path, baseline_summary_path, baseline_jsonl_path))
    elif result_loops and not baseline_loops:
        print("📁 Multi-loop result vs single-directory baseline mode:")
        print(f"   Result directory loops: {len(result_loops)}")
        baseline_summary = find_summary_files(baseline_dir, "minimax") or find_summary_files(baseline_dir, None)
        baseline_jsonl = find_results_files(baseline_dir, "minimax") or find_results_files(baseline_dir, None)
        bs_path = baseline_summary[0] if baseline_summary else None
        bj_path = baseline_jsonl[0] if baseline_jsonl else None
        for result_loop in result_loops:
            loop_name = os.path.basename(result_loop)
            result_summary = find_summary_files(result_loop, provider)
            if not result_summary:
                continue
            result_jsonl_path = result_summary[0].replace("_summary.json", "_results.jsonl")
            if not os.path.exists(result_jsonl_path):
                result_jsonl_path = None
            matches.append((result_summary[0], result_jsonl_path, bs_path, bj_path))
            print(f"   ✅ {loop_name}: Paired against single-directory baseline")
    else:
        print("📁 Single run mode")
        result_summary = find_summary_files(result_dir, provider)
        if result_summary and baseline_loops:
            bs_list: List[str] = []
            bj_list: List[str] = []
            for bloop in baseline_loops:
                bs = find_summary_files(bloop, "minimax") or find_summary_files(bloop, None)
                bj = find_results_files(bloop, "minimax") or find_results_files(bloop, None)
                if bs:
                    bs_list.append(bs[0])
                if bj:
                    bj_list.append(bj[0])
            if bs_list:
                result_jsonl_path = result_summary[0].replace("_summary.json", "_results.jsonl")
                if not os.path.exists(result_jsonl_path):
                    result_jsonl_path = None
                matches.append((result_summary[0], result_jsonl_path, bs_list, bj_list or None))
                print(f"   ✅ Match successful (merged {len(bj_list) or len(bs_list)} legacy baseline loops)")
        else:
            baseline_summary = find_summary_files(baseline_dir, "minimax") or find_summary_files(baseline_dir, None)
            if result_summary and baseline_summary:
                result_jsonl_path = result_summary[0].replace("_summary.json", "_results.jsonl")
                if not os.path.exists(result_jsonl_path):
                    result_jsonl_path = None
                baseline_jsonl = find_results_files(baseline_dir, "minimax") or find_results_files(baseline_dir, None)
                baseline_jsonl_path = baseline_jsonl[0] if baseline_jsonl else None
                matches.append((result_summary[0], result_jsonl_path, baseline_summary[0], baseline_jsonl_path))
                print("   ✅ Match successful")

    return matches


def compare_single_loop(
    result_summary_path: str,
    result_jsonl_path: Optional[str],
    baseline_summary_path: PathOrPaths,
    baseline_jsonl_path: PathOrPaths,
) -> Dict[str, Any]:
    primary_baseline_file, baseline_summary, baseline_data, merged_count = _load_baseline_bundle(
        baseline_summary_path, baseline_jsonl_path
    )
    result: Dict[str, Any] = {
        "result_file": result_summary_path,
        "baseline_file": primary_baseline_file,
    }
    if merged_count > 1:
        result["baseline_files_merged"] = merged_count

    result_summary = load_json(result_summary_path)
    if not result_summary or (baseline_summary_path and not baseline_summary):
        result["status"] = "error"
        result["error"] = "Failed to load summary files"
        return result

    result_data = load_jsonl(result_jsonl_path) if result_jsonl_path else None
    result_loop_idx = _extract_loop_index(result_summary_path, None)
    if (
        result_loop_idx is not None
        and not isinstance(baseline_summary_path, list)
        and baseline_data
        and any(int(r.get("repeat_index") or 1) > 1 for r in baseline_data if isinstance(r, dict))
    ):
        # Slice single-directory baseline to the matching loop index when comparing multi-loop results.
        sliced = [
            r for r in baseline_data if isinstance(r, dict) and int(r.get("repeat_index") or 1) == result_loop_idx
        ]
        if sliced:
            baseline_data = sliced
        else:
            baseline_data = None
            baseline_summary = None
            result["baseline_file"] = None

    if result_data is not None:
        result_summary = rebuild_summary_from_results(result_data, result_summary)
    if baseline_data is not None and baseline_summary is not None:
        baseline_summary = rebuild_summary_from_results(baseline_data, baseline_summary)

    result["model"] = result_summary.get("model", "Unknown")
    result["baseline_model"] = baseline_summary.get("model", "Unknown") if baseline_summary else None
    result["metrics"] = calculate_metrics_from_summary(result_summary, result_data)
    result["baseline_metrics"] = (
        calculate_metrics_from_summary(baseline_summary, baseline_data)
        if baseline_summary is not None
        else None
    )
    result["_summary_counts"] = {
        "query_count": int(
            result_summary["query_count"]
            if "query_count" in result_summary
            else (result_summary.get("all_count") or 0)
        ),
        "all_count": int(result_summary.get("all_count") or 0),
        "success_count": int(result_summary.get("success_count") or 0),
        "total_case_count": int(result_summary.get("total_case_count") or 0),
    }
    result["_rows"] = result_data

    if result_data and baseline_data:
        try:
            f1_metrics = calculate_tool_call_f1(baseline_data, result_data)
            if f1_metrics["evaluated_samples"] > 0:
                result["toolcalls_trigger_similarity"] = {
                    "f1": f1_metrics["f1"],
                    "precision": f1_metrics["precision"],
                    "recall": f1_metrics["recall"],
                    "tp": f1_metrics["tp"],
                    "fp": f1_metrics["fp"],
                    "fn": f1_metrics["fn"],
                    "tn": f1_metrics["tn"],
                    "samples_used": f1_metrics["evaluated_samples"],
                    "excluded_failed_count": f1_metrics["excluded_failed_count"],
                }
                result["metrics"]["ToolCalls-Trigger-Similarity"] = f1_metrics["f1"]
            else:
                result["metrics"]["ToolCalls-Trigger-Similarity"] = None
        except Exception as e:
            print(f"   ⚠️  Failed to calculate ToolCalls-Trigger-Similarity: {e}")
            result["metrics"]["ToolCalls-Trigger-Similarity"] = None
    else:
        result["metrics"]["ToolCalls-Trigger-Similarity"] = None

    result["status"] = "success"
    return result


def calculate_average_metrics(all_results: List[Dict]) -> Dict[str, Any]:
    successful_results = [r for r in all_results if r.get("status") == "success"]
    if not successful_results:
        return {}

    metric_keys = [
        "Query-Success-Rate",
        "ToolCalls-Match-Rate",
        "ToolCalls-Trigger-Similarity",
        "ToolCalls-Schema-Accuracy",
        "Badpattern-Rate",
        "Language-Following-Success-Rate",
    ]
    total_queries = sum(
        int((r.get("_summary_counts") or {}).get("query_count") or 0)
        for r in successful_results
    )
    total_succ_attempts = sum(int((r.get("_summary_counts") or {}).get("success_count") or 0) for r in successful_results)
    case_counts = {
        int((r.get("_summary_counts") or {}).get("total_case_count") or 0)
        for r in successful_results
        if r.get("_summary_counts")
    }

    avg_metrics: Dict[str, Any] = {}
    for key in metric_keys:
        if key == "Query-Success-Rate" and len(case_counts) > 1 and total_queries > 0:
            avg_metrics[key] = total_succ_attempts / total_queries
            continue
        values = [r["metrics"].get(key) for r in successful_results if r["metrics"].get(key) is not None]
        if values:
            avg_metrics[key] = sum(values) / len(values)

    loop_row_lists = [r["_rows"] for r in successful_results if isinstance(r.get("_rows"), list) and r["_rows"]]
    if len(loop_row_lists) == len(successful_results) and loop_row_lists:
        cw_bp = compute_case_weighted_badpattern_metrics(loop_row_lists)
        if cw_bp:
            avg_metrics["Badpattern-Rate"] = cw_bp["Badpattern-Rate"]
            avg_metrics["Badpattern-Details"] = cw_bp["Badpattern-Details"]
            avg_metrics["Badpattern-Subcategories"] = cw_bp["Badpattern-Subcategories"]
            avg_metrics["Badpattern-Stability"] = cw_bp["Badpattern-Stability"]
    else:
        details_list = [
            r["metrics"]["Badpattern-Details"]
            for r in successful_results
            if isinstance(r["metrics"].get("Badpattern-Details"), dict)
        ]
        if details_list:
            avg_metrics["Badpattern-Details"] = average_badpattern_details(details_list)

        sub_lists = [
            r["metrics"]["Badpattern-Subcategories"]
            for r in successful_results
            if isinstance(r["metrics"].get("Badpattern-Subcategories"), list)
        ]
        if sub_lists:
            avg_metrics["Badpattern-Subcategories"] = aggregate_badpattern_subcategories(
                sub_lists, avg_metrics.get("Badpattern-Details")
            )

    token_usage_list = [r["metrics"]["token_usage"] for r in successful_results if "token_usage" in r["metrics"]]
    if token_usage_list:
        avg_token_usage = {}
        for token_type in ["prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "cached_tokens"]:
            averages = [
                tu[token_type].get("average", 0)
                for tu in token_usage_list
                if token_type in tu and isinstance(tu[token_type], dict)
            ]
            totals = [
                tu[token_type].get("total", 0)
                for tu in token_usage_list
                if token_type in tu and isinstance(tu[token_type], dict)
            ]
            if averages:
                avg_token_usage[token_type] = {
                    "average": sum(averages) / len(averages),
                    "total": sum(totals),
                }
        if avg_token_usage:
            avg_metrics["Token-Usage"] = avg_token_usage

    return avg_metrics


def _fmt_pct(val: Optional[float], width: int = 18) -> str:
    if val is None:
        return "N/A".rjust(width + 1)
    return f"{val * 100:>{width}.2f}%"


def print_comparison_table(all_results: List[Dict], avg_metrics: Dict):
    print("\n" + "=" * 120)
    print("📊 Comparison Results Summary")
    print("=" * 120)
    successful_results = [r for r in all_results if r.get("status") == "success"]
    if not successful_results:
        print("❌ No successful comparison results")
        return

    row_label = "Run" if len(successful_results) == 1 else "Loop"
    print(
        f"\n{row_label:<12} {'Model':<24} {'Query-Success':<16} {'TC-Match-Rate':<16} "
        f"{'TC-Trigger-Sim':<16} {'TC-Schema-Acc':<16} {'Badpattern-Rate':<18} {'Language-Follow':<16}"
    )
    print("-" * 146)
    for i, result in enumerate(successful_results, 1):
        loop_name = f"{row_label} {i}"
        model = str(result.get("model", "Unknown"))
        if len(model) > 22:
            model = model[:19] + "..."
        m = result["metrics"]
        print(
            f"{loop_name:<12} {model:<24} {_fmt_pct(m.get('Query-Success-Rate'), 14)} "
            f"{_fmt_pct(m.get('ToolCalls-Match-Rate'), 14)} {_fmt_pct(m.get('ToolCalls-Trigger-Similarity'), 14)} "
            f"{_fmt_pct(m.get('ToolCalls-Schema-Accuracy'), 14)} {_fmt_pct(m.get('Badpattern-Rate'), 16)} "
            f"{_fmt_pct(m.get('Language-Following-Success-Rate'), 14)}"
        )
    print("=" * 146)

    if avg_metrics:
        print(f"\n📈 Average Metrics ({len(successful_results)} comparisons):")
        for idx, key in [
            ("1", "Query-Success-Rate"),
            ("2", "ToolCalls-Match-Rate"),
            ("3", "ToolCalls-Trigger-Similarity"),
            ("4", "ToolCalls-Schema-Accuracy"),
            ("5", "Badpattern-Rate"),
            ("6", "Language-Following-Success-Rate"),
        ]:
            val = avg_metrics.get(key)
            if val is None and key == "ToolCalls-Trigger-Similarity":
                continue
            val_str = f"{val:.4f} ({val * 100:.2f}%)" if val is not None else "N/A"
            if key == "Badpattern-Rate":
                details = avg_metrics.get("Badpattern-Details") or {}
                rendered = {k: (round(v, 4) if isinstance(v, (int, float)) else None) for k, v in details.items()}
                print(f"  {idx}. {key}: {val_str}, {json.dumps(rendered, ensure_ascii=False)}")
            else:
                print(f"  {idx}. {key}: {val_str}")


def send_report(summary: Dict, api_url: Optional[str] = None) -> bool:
    import requests

    if not api_url:
        api_url = os.environ.get(
            "METRICS_REPORT_API_URL",
            "https://swing.xaminim.com/minimax/provider/report/send",
        )
    try:
        provider_config_str = os.environ.get("PROVIDER_VERIFIER_CONFIG", "")
        provider_config = json.loads(provider_config_str) if provider_config_str else {}
        payload = {"average_metrics": summary.get("average_metrics", {}), **provider_config}
        response = requests.post(api_url, json=payload, headers={"Content-Type": "application/json"}, timeout=30)
        return response.status_code == 200
    except Exception as e:
        print(f"❌ Failed to send report: {e}")
        return False


def main():
    parser = argparse.ArgumentParser(description="Compare with baseline data and calculate metrics")
    parser.add_argument("--result-dir", type=str, required=True, help="Verification result directory")
    parser.add_argument("--baseline-dir", type=str, default="MiniMax-M4", help="Baseline data directory")
    parser.add_argument("--provider", type=str, default=None, help="Provider name (auto-detected)")
    parser.add_argument("--output", type=str, default=None, help="Output report file path")
    parser.add_argument("--send-report", action="store_true", help="Send report to API")
    parser.add_argument("--api-url", type=str, default=None, help="Report API URL")

    args = parser.parse_args()
    if not os.path.exists(args.result_dir):
        print(f"❌ Result directory does not exist: {args.result_dir}")
        return 1

    baseline_dir = args.baseline_dir
    if not os.path.isabs(baseline_dir):
        for path in (
            baseline_dir,
            os.path.join(str(PROJECT_ROOT), "output-dir", baseline_dir),
            os.path.join(os.path.dirname(args.result_dir), baseline_dir),
            os.path.join(os.getcwd(), baseline_dir),
        ):
            if os.path.exists(path):
                baseline_dir = path
                break

    if not os.path.exists(baseline_dir):
        print(f"❌ Baseline directory does not exist: {baseline_dir}")
        return 1

    provider = args.provider
    if not provider:
        summary_files = find_summary_files(args.result_dir)
        if summary_files:
            provider = os.path.basename(summary_files[0]).replace("_summary.json", "")
    if not provider:
        print("❌ Cannot auto-detect provider, please use --provider argument")
        return 1

    matches = match_loops(args.result_dir, baseline_dir, provider)
    if not matches:
        print("❌ No matching data found")
        return 1

    all_results = [
        compare_single_loop(rs, rj, bs, bj)
        for (rs, rj, bs, bj) in matches
    ]
    avg_metrics = calculate_average_metrics(all_results)
    print_comparison_table(all_results, avg_metrics)

    clean_comparisons = [
        {k: v for k, v in r.items() if not k.startswith("_")}
        for r in all_results
    ]
    report = {
        "provider": provider,
        "baseline_dir": baseline_dir,
        "result_dir": args.result_dir,
        "total_comparisons": len(clean_comparisons),
        "successful_comparisons": len([r for r in clean_comparisons if r.get("status") == "success"]),
        "generated_at": datetime.now().isoformat(),
        "average_metrics": avg_metrics,
        "comparisons": clean_comparisons,
    }
    output_file = args.output or os.path.join(args.result_dir, "comparison_report.json")
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    print(f"\n💾 Report saved to: {output_file}")

    if args.send_report:
        send_report(report, args.api_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
