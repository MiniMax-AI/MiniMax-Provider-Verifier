from __future__ import annotations

from collections import Counter
import json
import re
from typing import Any

from validator.base import BaseValidator

_PAIRED_THINK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_TRIVIAL_CHUNK_RE = re.compile(r"^[\s\-=_*#|0-9.,:;`\"'()\[\]{}<>/\\+~]+$")


def detect_degeneration_repeat(text: str, request_blob: str = "") -> str | None:
    """Linear-time O(L) degeneration repetition detector with zero regex backtracking.

    Detects three classes of provider decoding/quantization loops:
    1. Consecutive identical non-trivial lines (>= 24 chars) repeated >= 5 times back-to-back.
    2. 96-character sliding-window block loops (>= 8 occurrences in a 4,000-char tail window),
       exempting fixed column templates copied verbatim from the user request.
    3. Back-to-back short-phrase tandem stutters (exact period p in 10..72 repeated >= 6 times).
    """
    if not text or len(text) < 160:
        return None

    # 1. Consecutive identical non-trivial full lines (>= 24 chars) repeated >= 5 times
    lines = [ln.strip() for ln in text[-24000:].splitlines() if len(ln.strip()) >= 24]
    if len(lines) >= 5:
        run_len = 1
        for i in range(1, len(lines)):
            if lines[i] == lines[i - 1] and not _TRIVIAL_CHUNK_RE.match(lines[i]):
                run_len += 1
                if run_len >= 5 and (lines[i] + "\n" + lines[i]) not in request_blob:
                    return f"连续重复相同行 ≥5 次: `{lines[i][:60]}`"
            else:
                run_len = 1

    # 2. 96-char sliding-window shingle density (>= 8x in 4,000-char tail window)
    tail = text[-16000:]
    k = 96
    step = 12
    if len(tail) >= 1000:
        win = 4000
        for start in range(max(0, len(tail) - 12000), len(tail), 2000):
            chunk = tail[start : start + win]
            if len(chunk) < 1000:
                continue
            sh_counts: Counter[str] = Counter()
            for i in range(0, len(chunk) - k + 1, step):
                sh = chunk[i : i + k]
                if _TRIVIAL_CHUNK_RE.match(sh) or len(set(sh)) < 10:
                    continue
                sh_counts[sh] += 1
                if sh_counts[sh] >= 8:
                    if request_blob and (
                        sh in request_blob
                        or sh[:48] in request_blob
                        or sh[24:72] in request_blob
                        or sh[48:] in request_blob
                    ):
                        continue
                    snippet = sh.replace("\n", "\\n")[:60]
                    return f"局部窗口 96 字符段落循环复读 ≥8 次: `{snippet}`"

    # 3. Short phrase back-to-back tandem stutter (exact period p repeated >= 6 times)
    probe_tail = text[-4000:]
    n = len(probe_tail)
    if n >= 120:
        for p in (10, 12, 15, 16, 18, 20, 24, 28, 32, 36, 40, 48, 60, 72):
            if n < p * 6:
                continue
            i = 0
            while i + p * 6 <= n:
                unit = probe_tail[i : i + p]
                if (
                    not _TRIVIAL_CHUNK_RE.match(unit)
                    and len(set(unit)) >= 5
                    and probe_tail[i : i + p * 6] == unit * 6
                    and (unit * 3) not in request_blob
                ):
                    return f"紧邻串行死循环复读 (周期={p}, ≥6次): `{unit.replace(chr(10), ' ')[:50]}`"
                i += p
    return None


def not_contains_repeat_n_gram(text: str, n: int = 96, repeat_count: int = 8) -> bool:
    """Backward-compatible boolean wrapper around linear-time degeneration detector."""
    return detect_degeneration_repeat(text or "") is None


class RepeatNGramValidator(BaseValidator):
    def __init__(self, n: int = 96, repeat_count: int = 8):
        self.n = n
        self.repeat_count = repeat_count

    @property
    def name(self) -> str:
        return "repeat_n_gram"

    def validate(self, request: dict, response: dict, status: str, resp_content: str = None) -> dict:
        result: dict[str, Any] = {
            "error_repeating_checked": False,
            "error_repeating_valid": None,
            "error_repeating_detail": "",
            "error_repeating_config": {
                "n": self.n,
                "repeat_count": self.repeat_count,
            },
        }
        if status != "success" or not isinstance(response, dict):
            return result

        choices = response.get("choices") or []
        choice0 = choices[0] if choices and isinstance(choices[0], dict) else {}
        msg = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}
        raw_content = resp_content if isinstance(resp_content, str) else (msg.get("content") or "")
        if not isinstance(raw_content, str):
            raw_content = ""
        vis_content = _PAIRED_THINK_RE.sub("", raw_content)
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
        if not isinstance(reasoning, str):
            reasoning = ""
        tcs = msg.get("tool_calls")
        tc_str = json.dumps(tcs, ensure_ascii=False) if isinstance(tcs, list) and tcs else ""
        if not vis_content.strip() and not reasoning.strip() and not tc_str:
            return result

        req_blob = json.dumps(request or {}, ensure_ascii=False)
        detail = (
            detect_degeneration_repeat(vis_content, req_blob)
            or detect_degeneration_repeat(reasoning, req_blob)
            or (detect_degeneration_repeat(tc_str, req_blob) if len(tc_str) >= 400 else None)
        )
        result["error_repeating_checked"] = True
        result["error_repeating_valid"] = detail is None
        if detail:
            result["error_repeating_detail"] = detail
        return result

    def compute_summary(self, results: list[dict]) -> dict:
        summary = {
            "error_repeating_checked_count": 0,
            "error_repeating_valid_count": 0,
            "error_repeating_invalid_count": 0,
            "error_repeating_config": {
                "n": self.n,
                "repeat_count": self.repeat_count,
            },
        }
        for r in results:
            if r.get("status") != "success":
                continue
            if r.get("error_repeating_checked"):
                summary["error_repeating_checked_count"] += 1
                if r.get("error_repeating_valid"):
                    summary["error_repeating_valid_count"] += 1
                else:
                    summary["error_repeating_invalid_count"] += 1
        return summary
