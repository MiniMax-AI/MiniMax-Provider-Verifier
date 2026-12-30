#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Batch Metrics Calculation Script
Reads all [provider]_summary.json (and companion [provider]_results.jsonl) files
in the target folder and calculates refactored provider verification metrics:

- Query-Success-Rate is calculated standalone across all attempted queries.
- All other metrics exclude failed queries (status != 'success') from both
  numerator and denominator.
- Error-Only-Reasoning-Rate and Scenario-Check-Error-Rate (plus extensible checks)
  are merged into Badpattern-Rate with Badpattern-Details & Badpattern-Subcategories breakdown.
"""

from __future__ import annotations

import argparse
import copy
import glob
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPT_DIR.parent
for p in (str(SCRIPT_DIR), str(PROJECT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from calculate_toolcall_similarity import calculate_tool_call_f1
from validator import (
    RepeatNGramValidator,
    RussianCharactersValidator,
    ScenarioCheckValidator,
    ToolCallsValidator,
    compute_badpattern_summary,
    compute_case_weighted_badpattern_metrics,
)

REFERENCE_FOLDER_MAP = {
    "M4": PROJECT_ROOT / "output-dir" / "MiniMax-M4",
    "M3.1-Flash": PROJECT_ROOT / "output-dir" / "MiniMax-M3.1-Flash",
    "M3": PROJECT_ROOT / "output-dir" / "MiniMax-M3",
    "M2.7": PROJECT_ROOT / "output-dir" / "MiniMax-M2.7",
    "M2.5": PROJECT_ROOT / "output-dir" / "MiniMax-M2.5",
}


def detect_model_version(model_name: str) -> Optional[str]:
    if not model_name:
        return None
    name = model_name.lower()
    if "m4" in name:
        return "M4"
    if "m3.1" in name or "m3-1" in name or "m31" in name:
        return "M3.1-Flash"
    if "m3" in name or "3.0" in name:
        return "M3"
    if "m2.7" in name or "2.7" in name:
        return "M2.7"
    if "m2.5" in name or "2.5" in name:
        return "M2.5"
    return None


def load_summary_data(file_path: str) -> Optional[Dict]:
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Error: Cannot read file {file_path}: {e}")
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
        print(f"Error: Cannot read file {file_path}: {e}")
        return None


def find_summary_files(root_dir: str, provider: str = None) -> List[str]:
    if provider:
        pattern = os.path.join(root_dir, "**", f"{provider}_summary.json")
    else:
        pattern = os.path.join(root_dir, "**", "*_summary.json")
    return sorted(glob.glob(pattern, recursive=True))


def _extract_loop_index(path_str: str, fallback: Optional[int] = None) -> Optional[int]:
    for part in Path(path_str).parts:
        m = re.fullmatch(r"loop_(\d+)", part)
        if m:
            return int(m.group(1))
    return fallback


def _load_reference_dir_rows(ref_dir: Path, label: str, prefer_minimax: bool = False) -> Optional[List[Dict]]:
    loop_dirs = sorted(glob.glob(str(ref_dir / "loop_*")))
    if loop_dirs:
        merged_rows: List[Dict] = []
        used_files: List[str] = []
        for idx, ldir in enumerate(loop_dirs, 1):
            lfiles = []
            if prefer_minimax:
                lfiles = sorted(glob.glob(os.path.join(ldir, "**", "*minimax*_results.jsonl"), recursive=True))
            if not lfiles:
                lfiles = sorted(glob.glob(os.path.join(ldir, "**", "*_results.jsonl"), recursive=True))
            if not lfiles:
                continue
            used_files.append(lfiles[0])
            loop_num = _extract_loop_index(ldir, idx) or idx
            for row in load_jsonl(lfiles[0]) or []:
                if isinstance(row, dict) and "repeat_index" not in row:
                    row = {**row, "repeat_index": loop_num}
                merged_rows.append(row)
        if merged_rows:
            print(f"Using {label} reference files: merged {len(used_files)} loops from {ref_dir}")
            return merged_rows

    pattern = "*minimax*_results.jsonl" if prefer_minimax else "*_results.jsonl"
    files = sorted(glob.glob(str(ref_dir / "**" / pattern), recursive=True))
    if files:
        print(f"Using {label} reference file: {files[0]}")
        return load_jsonl(files[0])
    return None


def load_minimax_reference_by_version(version: str) -> Optional[List[Dict]]:
    candidates = []
    mapped = REFERENCE_FOLDER_MAP.get(version)
    if mapped is not None:
        candidates.append(mapped)
        legacy = PROJECT_ROOT / f"MiniMax-{version}"
        if legacy != mapped:
            candidates.append(legacy)
    for ref_dir in candidates:
        if not ref_dir.exists():
            continue
        rows = _load_reference_dir_rows(ref_dir, version, prefer_minimax=False)
        if rows is not None:
            return rows
    print(f"Warning: Reference results not found for version {version}")
    return None


def load_minimax_reference(root_dir: str) -> Optional[List[Dict]]:
    rows = _load_reference_dir_rows(Path(root_dir), "minimax", prefer_minimax=True)
    if rows is None:
        print("Warning: minimax_results.jsonl not found, cannot calculate ToolCalls-Trigger Similarity")
    return rows


def rebuild_summary_from_results(rows: List[Dict], base_summary: Optional[Dict] = None) -> Dict[str, Any]:
    """Recompute refactored summary counts directly from results.jsonl rows."""
    summary: Dict[str, Any] = dict(base_summary or {})
    total_cases = len(rows)
    success_count = sum(1 for r in rows if r.get("status") == "success")
    failure_count = total_cases - success_count
    prev_all = int(summary.get("all_count") or 0)
    all_count = prev_all if prev_all >= total_cases else total_cases
    if "query_count" in summary and summary["query_count"] is not None:
        query_count = max(int(summary["query_count"]), total_cases)
    else:
        query_count = total_cases

    suite_stats: Dict[str, Dict[str, int]] = {}
    for r in rows:
        s_name = str(r.get("suite") or "toolcall")
        bucket = suite_stats.setdefault(s_name, {"total": 0, "success": 0, "failed": 0})
        bucket["total"] += 1
        if r.get("status") == "success":
            bucket["success"] += 1
        else:
            bucket["failed"] += 1

    summary.update({
        "total_case_count": total_cases,
        "query_count": query_count,
        "success_count": success_count,
        "failure_count": failure_count,
        "all_count": all_count,
        "suite_counts": suite_stats,
    })
    summary.update(ToolCallsValidator().compute_summary(rows))
    summary.update(RussianCharactersValidator().compute_summary(rows))
    summary.update(ScenarioCheckValidator().compute_summary(rows))
    if any(r.get("error_repeating_checked") for r in rows):
        summary.update(RepeatNGramValidator().compute_summary(rows))
    summary.update(compute_badpattern_summary(rows))
    if any(int(r.get("repeat_index") or 1) > 1 for r in rows):
        cw = compute_case_weighted_badpattern_metrics([rows])
        if cw:
            summary["badpattern_rate"] = cw["Badpattern-Rate"]
            summary["badpattern_details"] = cw["Badpattern-Details"]
            summary["badpattern_subcategories"] = cw["Badpattern-Subcategories"]
            summary["badpattern_stability"] = cw["Badpattern-Stability"]

    summary["success_rate"] = round(success_count / query_count, 2) if query_count > 0 else 0.0
    tc_denom = summary.get("expected_tool_call_total_count", 0)
    tc_matched = summary.get("tool_calls_finish_tool_calls", 0) + summary.get("stop_finish_stop", 0)
    summary["tool_calls_match_rate"] = round(tc_matched / tc_denom, 4) if tc_denom > 0 else None
    return summary


def calculate_metrics(data: Dict, results_rows: Optional[List[Dict]] = None) -> Dict[str, Any]:
    """Calculate refactored metrics from summary data (re-deriving from results_rows when available)."""
    effective = rebuild_summary_from_results(results_rows, data) if results_rows is not None else data
    metrics: Dict[str, Any] = {}

    # 1. Query-Success-Rate (standalone; uses input query_count when available)
    query_count = effective["query_count"] if "query_count" in effective else effective.get("all_count", 0)
    success_count = effective.get("success_count", 0)
    metrics["Query-Success-Rate"] = (success_count / query_count) if query_count > 0 else 0.0

    # 2. ToolCalls-Match-Rate (strictly over successful toolcall cases)
    tp = effective.get("tool_calls_finish_tool_calls", 0)
    tn = effective.get("stop_finish_stop", 0)
    tc_denom = effective.get("expected_tool_call_total_count", 0)
    metrics["ToolCalls-Match-Rate"] = ((tp + tn) / tc_denom) if tc_denom > 0 else None

    # 3. ToolCalls-Schema-Accuracy (strictly over successful tool_calls triggers)
    tc_valid = effective.get("tool_calls_successful_count", 0)
    metrics["ToolCalls-Schema-Accuracy"] = (tc_valid / tp) if tp > 0 else None

    # 4. Badpattern-Rate, Badpattern-Details & Badpattern-Subcategories (strictly over successful responses)
    if "badpattern_expected_count" in effective:
        bp_expected = effective.get("badpattern_expected_count", 0)
        bp_hits = effective.get("badpattern_hit_count", 0)
        if effective.get("badpattern_stability") and "badpattern_rate" in effective:
            metrics["Badpattern-Rate"] = effective.get("badpattern_rate")
            metrics["Badpattern-Stability"] = copy.deepcopy(effective["badpattern_stability"])
        else:
            metrics["Badpattern-Rate"] = (bp_hits / bp_expected) if bp_expected > 0 else None
        raw_details = effective.get("badpattern_details") or {}
        metrics["Badpattern-Details"] = dict(raw_details)
        raw_subs = effective.get("badpattern_subcategories")
        if isinstance(raw_subs, list) and raw_subs:
            metrics["Badpattern-Subcategories"] = [
                {k: v for k, v in item.items() if k != "label"}
                for item in raw_subs
                if isinstance(item, dict)
            ]
    else:
        # Fallback for legacy summary.json without results.jsonl
        eor_checked = min(
            effective.get("error_only_reasoning_checked_count", 0),
            success_count if success_count > 0 else effective.get("error_only_reasoning_checked_count", 0),
        )
        eor_hits = effective.get("error_only_reasoning_count", 0)
        scen_checked = effective.get("scenario_check_checked_count", 0)
        scen_valid = effective.get("scenario_check_valid_count", 0)
        scen_hits = max(0, scen_checked - scen_valid)

        bp_expected = eor_checked + scen_checked
        bp_hits = eor_hits + scen_hits
        eor_rate = (eor_hits / eor_checked) if eor_checked > 0 else None
        scen_err_rate = (scen_hits / scen_checked) if scen_checked > 0 else None
        metrics["Badpattern-Rate"] = (bp_hits / bp_expected) if bp_expected > 0 else None
        metrics["Badpattern-Details"] = {
            "Error-Only-Reasoning-Rate": eor_rate,
            "Scenario-Check-Error-Rate": scen_err_rate,
        }
        metrics["Badpattern-Subcategories"] = [
            {
                "key": "Error-Only-Reasoning-Rate",
                "hit_count": eor_hits,
                "expected_count": eor_checked,
                "error_rate": eor_rate,
            },
            {
                "key": "Scenario-Check-Error-Rate",
                "hit_count": scen_hits,
                "expected_count": scen_checked,
                "error_rate": scen_err_rate,
            },
        ]

    # 5. Language-Following-Success-Rate (strictly over successful language cases)
    lang_valid = effective.get("language_following_valid_count", 0)
    lang_checked = effective.get("language_following_checked_count", 0)
    metrics["Language-Following-Success-Rate"] = (lang_valid / lang_checked) if lang_checked > 0 else None

    # 6. Token Usage Statistics
    token_usage = effective.get("token_usage", {})
    if token_usage:
        metrics["token_usage"] = {}
        for token_type in ["prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "cached_tokens"]:
            if token_type in token_usage:
                metrics["token_usage"][token_type] = {
                    "average": token_usage[token_type].get("average", 0),
                    "total": token_usage[token_type].get("total", 0),
                    "min": token_usage[token_type].get("min", 0),
                    "max": token_usage[token_type].get("max", 0),
                }
        metrics["token_usage"]["samples_with_usage"] = token_usage.get("samples_with_usage", 0)
        metrics["token_usage"]["total_samples"] = token_usage.get("total_samples", 0)

    return metrics


def calculate_average_token_usage(token_usage_list: List[Dict]) -> Dict:
    if not token_usage_list:
        return {}
    result = {}
    token_types = ["prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "cached_tokens"]
    for token_type in token_types:
        values = [tu[token_type].get("average", 0) for tu in token_usage_list if token_type in tu]
        totals = [tu[token_type].get("total", 0) for tu in token_usage_list if token_type in tu]
        if values:
            result[token_type] = {
                "average": sum(values) / len(values),
                "total": sum(totals),
            }
    result["samples_with_usage"] = sum(tu.get("samples_with_usage", 0) for tu in token_usage_list)
    result["total_samples"] = sum(tu.get("total_samples", 0) for tu in token_usage_list)
    return result


def average_badpattern_details(details_list: List[Dict[str, Optional[float]]]) -> Dict[str, Optional[float]]:
    keys: List[str] = []
    for d in details_list:
        for k in d:
            if k not in keys:
                keys.append(k)
    averaged: Dict[str, Optional[float]] = {}
    for k in keys:
        vals = [d[k] for d in details_list if d.get(k) is not None]
        averaged[k] = (sum(vals) / len(vals)) if vals else None
    return averaged


def aggregate_badpattern_subcategories(
    sub_lists: List[List[Dict[str, Any]]],
    avg_details: Optional[Dict[str, Optional[float]]] = None,
) -> List[Dict[str, Any]]:
    keys: List[str] = []
    hits: Dict[str, int] = {}
    expected: Dict[str, int] = {}
    rates: Dict[str, List[float]] = {}
    for sub_list in sub_lists:
        for item in sub_list:
            key = str(item.get("key") or "")
            if not key:
                continue
            if key not in keys:
                keys.append(key)
            hits[key] = hits.get(key, 0) + int(item.get("hit_count") or 0)
            expected[key] = expected.get(key, 0) + int(item.get("expected_count") or 0)
            if item.get("error_rate") is not None:
                rates.setdefault(key, []).append(float(item["error_rate"]))
    out: List[Dict[str, Any]] = []
    for key in keys:
        if avg_details and key in avg_details:
            err_rate = avg_details[key]
        elif rates.get(key):
            err_rate = sum(rates[key]) / len(rates[key])
        else:
            err_rate = (hits[key] / expected[key]) if expected.get(key, 0) > 0 else None
        out.append({
            "key": key,
            "hit_count": hits.get(key, 0),
            "expected_count": expected.get(key, 0),
            "error_rate": err_rate,
        })
    return out


def _mean_non_null(items: List[Dict], key: str) -> Optional[float]:
    vals = [r["metrics"].get(key) for r in items if r["metrics"].get(key) is not None]
    return (sum(vals) / len(vals)) if vals else None


def _fmt_pct(val: Optional[float], width: int = 18) -> str:
    if val is None:
        return "N/A".rjust(width + 1)
    return f"{val * 100:>{width}.2f}%"


def _fmt_details(details: Optional[Dict[str, Optional[float]]]) -> str:
    if not details:
        return "{}"
    rendered = {
        k: (round(v, 4) if isinstance(v, (int, float)) else None)
        for k, v in details.items()
    }
    return json.dumps(rendered, ensure_ascii=False)


def build_ordered_metrics(raw: Dict[str, Any]) -> Dict[str, Any]:
    ordered: Dict[str, Any] = {
        "1. Query-Success-Rate": raw.get("Query-Success-Rate"),
        "2. ToolCalls-Match-Rate": raw.get("ToolCalls-Match-Rate"),
    }
    if raw.get("ToolCalls-Trigger-Similarity") is not None:
        ordered["3. ToolCalls-Trigger-Similarity"] = raw["ToolCalls-Trigger-Similarity"]
    ordered["4. ToolCalls-Schema-Accuracy"] = raw.get("ToolCalls-Schema-Accuracy")
    ordered["5. Badpattern-Rate"] = raw.get("Badpattern-Rate")
    if raw.get("Badpattern-Details") is not None:
        ordered["5a. Badpattern-Details"] = raw["Badpattern-Details"]
    if raw.get("Badpattern-Subcategories") is not None:
        ordered["5b. Badpattern-Subcategories"] = raw["Badpattern-Subcategories"]
    if raw.get("Badpattern-Stability") is not None:
        ordered["5c. Badpattern-Stability"] = raw["Badpattern-Stability"]
    ordered["6. Language-Following-Success-Rate"] = raw.get("Language-Following-Success-Rate")
    if raw.get("token_usage"):
        ordered["7. Token-Usage"] = raw["token_usage"]
    return ordered


def print_file_metrics(file_path: str, data: Dict, metrics: Dict):
    model = data.get("model", "Unknown")
    print(f"\n{'=' * 80}")
    print(f"File: {file_path}")
    print(f"Model: {model}")
    print(f"{'-' * 80}")
    print("Raw Data:")
    if "query_count" in data:
        print(f"  - Total queries (query_count): {data['query_count']}")
        print(f"  - Verifier attempts (all_count): {data.get('all_count', 0)}")
    else:
        print(f"  - Legacy denominator (all_count): {data.get('all_count', 0)}")
    print(f"  - Success count (success_count): {data.get('success_count', 0)}")
    print(f"  - Failure count (failure_count): {data.get('failure_count', 0)}")
    print("Calculated Metrics:")
    for idx, key in [
        ("1", "Query-Success-Rate"),
        ("2", "ToolCalls-Match-Rate"),
        ("3", "ToolCalls-Trigger-Similarity"),
        ("4", "ToolCalls-Schema-Accuracy"),
        ("5", "Badpattern-Rate"),
        ("6", "Language-Following-Success-Rate"),
    ]:
        val = metrics.get(key)
        if key == "ToolCalls-Trigger-Similarity" and val is None:
            continue
        val_str = f"{val:.4f} ({val * 100:.2f}%)" if val is not None else "N/A"
        if key == "Badpattern-Rate":
            print(f"  {idx}. {key}: {val_str}, {_fmt_details(metrics.get('Badpattern-Details'))}")
        else:
            print(f"  {idx}. {key}: {val_str}")
    print(f"{'=' * 80}")


def print_summary_table(all_results: List[Dict], avg_raw: Dict[str, Any]):
    print(f"\n\n{'=' * 120}")
    print("Summary Table")
    print(f"{'=' * 120}")

    has_similarity = any(r["metrics"].get("ToolCalls-Trigger-Similarity") is not None for r in all_results)
    if has_similarity:
        print(
            f"\n{'File':<36} {'Model':<26} {'Query-Success':<16} {'TC-Match-Rate':<16} "
            f"{'TC-Trigger-Sim':<16} {'TC-Schema-Acc':<16} {'Badpattern-Rate':<18} {'Language-Follow':<16}"
        )
        print("-" * 168)
    else:
        print(
            f"\n{'File':<36} {'Model':<26} {'Query-Success':<16} {'TC-Match-Rate':<16} "
            f"{'TC-Schema-Acc':<16} {'Badpattern-Rate':<18} {'Language-Follow':<16}"
        )
        print("-" * 150)

    for result in all_results:
        file_name = os.path.basename(result["file_path"])[:34]
        model = str(result["data"].get("model", "Unknown"))
        if len(model) > 24:
            model = model[:21] + "..."
        m = result["metrics"]
        if has_similarity:
            print(
                f"{file_name:<36} {model:<26} {_fmt_pct(m.get('Query-Success-Rate'), 14)} "
                f"{_fmt_pct(m.get('ToolCalls-Match-Rate'), 14)} {_fmt_pct(m.get('ToolCalls-Trigger-Similarity'), 14)} "
                f"{_fmt_pct(m.get('ToolCalls-Schema-Accuracy'), 14)} {_fmt_pct(m.get('Badpattern-Rate'), 16)} "
                f"{_fmt_pct(m.get('Language-Following-Success-Rate'), 14)}"
            )
        else:
            print(
                f"{file_name:<36} {model:<26} {_fmt_pct(m.get('Query-Success-Rate'), 14)} "
                f"{_fmt_pct(m.get('ToolCalls-Match-Rate'), 14)} {_fmt_pct(m.get('ToolCalls-Schema-Accuracy'), 14)} "
                f"{_fmt_pct(m.get('Badpattern-Rate'), 16)} {_fmt_pct(m.get('Language-Following-Success-Rate'), 14)}"
            )

    if avg_raw:
        print("\nAverages:")
        for idx, key in [
            ("1", "Query-Success-Rate"),
            ("2", "ToolCalls-Match-Rate"),
            ("3", "ToolCalls-Trigger-Similarity"),
            ("4", "ToolCalls-Schema-Accuracy"),
            ("5", "Badpattern-Rate"),
            ("6", "Language-Following-Success-Rate"),
        ]:
            val = avg_raw.get(key)
            if key == "ToolCalls-Trigger-Similarity" and val is None:
                continue
            val_str = f"{val:.4f} ({val * 100:.2f}%)" if val is not None else "N/A"
            if key == "Badpattern-Rate":
                print(f"  {idx}. {key}: {val_str}, {_fmt_details(avg_raw.get('Badpattern-Details'))}")
            else:
                print(f"  {idx}. {key}: {val_str}")


def main():
    parser = argparse.ArgumentParser(description="Batch calculate refactored provider verification metrics")
    parser.add_argument("--root-dir", type=str, default=".", help="Root directory path")
    parser.add_argument("--provider", type=str, default=None, help="Provider name prefix")
    parser.add_argument("--detailed", action="store_true", help="Print per-file detailed metrics")
    parser.add_argument("--output", type=str, default=None, help="Output JSON report path")
    parser.add_argument("--sample-file", type=str, default=None, help="(Deprecated/ignored: denominator uses successful cases)")
    parser.add_argument("--no-similarity", action="store_true", help="Skip ToolCalls-Trigger-Similarity computation")
    parser.add_argument("--sync-summaries", action="store_true", help="Rewrite companion *_summary.json files with refactored counts")

    args = parser.parse_args()
    summary_files = find_summary_files(args.root_dir, args.provider)
    print(f"Searching directory: {os.path.abspath(args.root_dir)}")
    print(f"Total {len(summary_files)} summary files found")
    if not summary_files:
        return

    all_results: List[Dict] = []
    reference_cache: Dict[str, Optional[List[Dict]]] = {}

    for file_path in summary_files:
        data = load_summary_data(file_path)
        if data is None:
            continue

        results_file = file_path.replace("_summary.json", "_results.jsonl")
        model_results = load_jsonl(results_file) if os.path.exists(results_file) else None
        if model_results is not None:
            data = rebuild_summary_from_results(model_results, data)
            if args.sync_summaries:
                with open(file_path, "w", encoding="utf-8") as sf:
                    json.dump(data, sf, indent=2, ensure_ascii=False)

        metrics = calculate_metrics(data, model_results)
        result: Dict[str, Any] = {
            "file_path": file_path,
            "data": data,
            "metrics": metrics,
            "rows": model_results,
        }

        is_minimax_self = args.provider and args.provider.lower() == "minimax"
        if args.no_similarity or is_minimax_self:
            metrics["ToolCalls-Trigger-Similarity"] = None
        elif model_results is not None:
            model_name = data.get("model", "")
            version = detect_model_version(model_name) or "__legacy__"
            if version not in reference_cache:
                reference_cache[version] = (
                    load_minimax_reference(args.root_dir)
                    if version == "__legacy__"
                    else load_minimax_reference_by_version(version)
                )
            minimax_reference = reference_cache[version]
            if minimax_reference is not None:
                try:
                    file_loop_idx = _extract_loop_index(file_path, None)
                    eval_rows = model_results
                    if file_loop_idx is not None and any("repeat_index" not in r for r in model_results if isinstance(r, dict)):
                        eval_rows = [
                            ({**r, "repeat_index": file_loop_idx} if isinstance(r, dict) and "repeat_index" not in r else r)
                            for r in model_results
                        ]
                    f1_metrics = calculate_tool_call_f1(minimax_reference, eval_rows)
                    result["toolcalls_trigger_similarity"] = {
                        **f1_metrics,
                        "samples_used": f1_metrics["evaluated_samples"],
                        "reference_version": version,
                    }
                    metrics["ToolCalls-Trigger-Similarity"] = f1_metrics["f1"]
                except Exception as e:
                    print(f"Warning: Error calculating ToolCalls-Trigger Similarity for {file_path}: {e}")
                    metrics["ToolCalls-Trigger-Similarity"] = None
            else:
                metrics["ToolCalls-Trigger-Similarity"] = None
        else:
            metrics["ToolCalls-Trigger-Similarity"] = None

        all_results.append(result)
        if args.detailed:
            print_file_metrics(file_path, data, metrics)

    avg_raw: Dict[str, Any] = {}
    if all_results:
        total_queries = sum(
            int(
                r["data"]["query_count"]
                if "query_count" in r["data"] and r["data"]["query_count"] is not None
                else (r["data"].get("all_count") or 0)
            )
            for r in all_results
        )
        total_succ_attempts = sum(int(r["data"].get("success_count") or 0) for r in all_results)
        case_counts = {int(r["data"].get("total_case_count") or 0) for r in all_results}
        for key in (
            "Query-Success-Rate",
            "ToolCalls-Match-Rate",
            "ToolCalls-Trigger-Similarity",
            "ToolCalls-Schema-Accuracy",
            "Badpattern-Rate",
            "Language-Following-Success-Rate",
        ):
            if key == "Query-Success-Rate" and len(case_counts) > 1:
                val = (total_succ_attempts / total_queries) if total_queries > 0 else 0.0
            else:
                val = _mean_non_null(all_results, key)
            if val is not None or key != "ToolCalls-Trigger-Similarity":
                avg_raw[key] = val

        loop_row_lists = [r["rows"] for r in all_results if isinstance(r.get("rows"), list) and r["rows"]]
        if len(loop_row_lists) == len(all_results) and loop_row_lists:
            cw_bp = compute_case_weighted_badpattern_metrics(loop_row_lists)
            if cw_bp:
                avg_raw["Badpattern-Rate"] = cw_bp["Badpattern-Rate"]
                avg_raw["Badpattern-Details"] = cw_bp["Badpattern-Details"]
                avg_raw["Badpattern-Subcategories"] = cw_bp["Badpattern-Subcategories"]
                avg_raw["Badpattern-Stability"] = cw_bp["Badpattern-Stability"]
        else:
            details_list = [
                r["metrics"]["Badpattern-Details"]
                for r in all_results
                if isinstance(r["metrics"].get("Badpattern-Details"), dict)
            ]
            if details_list:
                avg_raw["Badpattern-Details"] = average_badpattern_details(details_list)
            sub_lists = [
                r["metrics"]["Badpattern-Subcategories"]
                for r in all_results
                if isinstance(r["metrics"].get("Badpattern-Subcategories"), list)
            ]
            if sub_lists:
                avg_raw["Badpattern-Subcategories"] = aggregate_badpattern_subcategories(
                    sub_lists, avg_raw.get("Badpattern-Details")
                )
        token_usage_results = [r["metrics"].get("token_usage") for r in all_results if r["metrics"].get("token_usage")]
        if token_usage_results:
            avg_raw["token_usage"] = calculate_average_token_usage(token_usage_results)

    print_summary_table(all_results, avg_raw)

    if args.output:
        output_data = {
            "summary": {
                "total_files": len(all_results),
                "average_metrics": build_ordered_metrics(avg_raw) if avg_raw else {},
            },
            "results": [],
        }
        for result in all_results:
            row_out: Dict[str, Any] = {
                "file": result["file_path"],
                "model": result["data"].get("model", "Unknown"),
                "metrics": build_ordered_metrics(result["metrics"]),
            }
            if "toolcalls_trigger_similarity" in result:
                row_out["toolcalls_trigger_similarity"] = result["toolcalls_trigger_similarity"]
            output_data["results"].append(row_out)

        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(output_data, f, indent=4, ensure_ascii=False)
        print(f"\nResults saved to: {args.output}")


if __name__ == "__main__":
    main()
