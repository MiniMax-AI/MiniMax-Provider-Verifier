import argparse
import asyncio
import contextvars
import copy
import hashlib
import json
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Optional

import megfile
from loguru import logger
from openai import AsyncOpenAI
from tqdm.asyncio import tqdm_asyncio

from validator import (
    AsyncLLMJudge,
    BaseValidator,
    JudgeRuntimeConfig,
    LanguageCheckValidator,
    PatternCheckValidator,
    ResponseAssertValidator,
    ToolCallsValidator,
    RussianCharactersValidator,
    RepeatNGramValidator,
    ScenarioCheckValidator,
    BadpatternValidator,
    compute_badpattern_summary,
    compute_case_weighted_badpattern_metrics,
    is_error_only_reasoning_response,
    is_max_tokens_truncated_response,
)

SUITE_ORDER = ("toolcall", "badpattern", "language")
_LAST_SEND_ATTEMPTS: contextvars.ContextVar[int] = contextvars.ContextVar("_LAST_SEND_ATTEMPTS", default=0)
CUSTOM_REQUEST_FIELDS = (
    "case_id",
    "suite",
    "eval",
    "repeat",
    "repeat_index",
    "subcategory",
    "judge_config",
    "badpattern_checks",
    "check_type",
    "expected_tool_call",
    "scenario_check",
)


def _json_default(value):
    if hasattr(value, "model_dump"):
        return value.model_dump()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def safe_jsonl_dumps(payload: dict) -> str:
    """Serialize one JSONL record while escaping U+2028/U+2029 so splitlines() never corrupts lines."""
    raw = json.dumps(payload, ensure_ascii=False, default=_json_default)
    return raw.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def normalize_eval_spec(raw_req: dict, suite_name: Optional[str] = None) -> dict:
    """Normalize unified `eval` block while preserving 100% backward compatibility with legacy top-level fields."""
    raw_eval = raw_req.get("eval")
    spec: dict = copy.deepcopy(raw_eval) if isinstance(raw_eval, dict) else {}

    if "repeat" not in spec and raw_req.get("repeat") is not None:
        spec["repeat"] = raw_req.get("repeat")
    if spec.get("repeat") is not None:
        try:
            rep = int(spec["repeat"])
            if rep >= 1:
                spec["repeat"] = rep
            else:
                spec.pop("repeat", None)
        except (TypeError, ValueError):
            spec.pop("repeat", None)

    if "expected_tool_call" not in spec and "expected_tool_call" in raw_req:
        spec["expected_tool_call"] = raw_req.get("expected_tool_call")

    if "subcategory" not in spec and raw_req.get("subcategory"):
        spec["subcategory"] = raw_req["subcategory"]

    verifiers: list[str] = []
    if isinstance(spec.get("verifier"), str) and spec["verifier"]:
        verifiers.append(spec["verifier"])
    for v in spec.get("verifiers") or []:
        if isinstance(v, str) and v and v not in verifiers:
            verifiers.append(v)
    for legacy_field in ("check_type", "badpattern_checks"):
        for v in raw_req.get(legacy_field) or []:
            if isinstance(v, str) and v and v not in verifiers:
                verifiers.append(v)
    spec["verifiers"] = verifiers

    if "params" not in spec and isinstance(raw_req.get("scenario_check"), dict):
        spec["params"] = copy.deepcopy(raw_req["scenario_check"])

    if "judge" not in spec and isinstance(raw_req.get("judge_config"), dict):
        jcfg = copy.deepcopy(raw_req["judge_config"])
        if "subcategory" not in spec and jcfg.get("subcategory_key"):
            spec["subcategory"] = jcfg.pop("subcategory_key")
        jcfg.pop("subcategory_label", None)
        spec["judge"] = jcfg

    if not spec.get("subcategory") and verifiers:
        primary = verifiers[0]
        if primary in {"scenario_check", "repeat_n_gram"}:
            spec["subcategory"] = primary
    return spec


def compute_hash(obj: dict) -> str:
    """Compute a stable hash of the request dict."""
    s = json.dumps(obj, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(s.encode("utf-8")).hexdigest()


# Global validator registry
VALIDATOR_REGISTRY = {
    "tool_calls": ToolCallsValidator,
    "contains_russian_characters_unicode": RussianCharactersValidator,
    "language_check": LanguageCheckValidator,
    "repeat_n_gram": RepeatNGramValidator,
    "scenario_check": ScenarioCheckValidator,
    "pattern_check": PatternCheckValidator,
    "response_assert": ResponseAssertValidator,
    "badpattern": BadpatternValidator,
}


class ValidatorRunner:
    """Runner that manages multiple validators and handles request processing."""
    
    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: Optional[str] = None,
        concurrency: int = 5,
        output_file: str = "results.jsonl",
        summary_file: str = "summary.json",
        timeout: int = 600,
        max_retries: int = 3,
        extra_body: Optional[dict] = None,
        incremental: bool = False,
        validators: Optional[list[BaseValidator]] = None,
        stream: bool = False,
        debug: bool = False,
        openrouter_provider: Optional[str] = None,
        api_format: str = "openai",
        default_headers: Optional[dict] = None,
        suite: str = "all",
        judge_config: Optional[JudgeRuntimeConfig] = None,
        external_semaphore: Optional[asyncio.Semaphore] = None,
        use_case_repeat: bool = False,
        repeat_override: Optional[int] = None,
        progress_file: Optional[str] = None,
    ):
        self.model = model
        self.base_url = base_url
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.concurrency = concurrency
        self.semaphore = external_semaphore if external_semaphore is not None else asyncio.Semaphore(concurrency)
        self.timeout = timeout
        self.max_retries = max_retries
        self.extra_body = extra_body or {}
        self.output_file = output_file
        self.summary_file = summary_file
        self.incremental = incremental
        self.stream = stream
        self.debug = debug
        self.openrouter_provider = openrouter_provider
        self.api_format = api_format
        self.default_headers = default_headers or {}
        self.suite = suite or "all"
        self.llm_judge = AsyncLLMJudge(judge_config)
        self.use_case_repeat = bool(use_case_repeat)
        self.repeat_override = int(repeat_override) if repeat_override is not None else None
        self.progress_file = progress_file
        
        # Validators management
        # If no validators specified, use default ToolCallsValidator
        self.validators = validators if validators is not None else [ToolCallsValidator()]
        
        self.results: list[dict] = []
        
        # Stability metric: record all request attempts (including retries)
        self.all_request_count = 0
        self._count_lock = asyncio.Lock()

        self.client = AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=self.max_retries,
            default_headers=self.default_headers or None,
        )
        if self.default_headers:
            logger.info(f"Using default_headers: {list(self.default_headers.keys())}")

        logger.info(f"Initialized with {len(self.validators)} validators: {[v.name for v in self.validators]}")
        logger.info(f"Results will be saved to {self.output_file}")
        logger.info(f"Summary will be saved to {self.summary_file}")
    
    @staticmethod
    def _is_error_only_reasoning_response(response: dict) -> bool:
        """
        Default detection: check if response contains only reasoning, with empty content and tool_calls.
        Only evaluated on successful responses.
        """
        return is_error_only_reasoning_response(response)
    
    def add_validator(self, validator: BaseValidator):
        """Add a new validator to the runner."""
        self.validators.append(validator)
        logger.info(f"Added validator: {validator.name}")
    
    def prepare_request(self, request: dict) -> dict:
        """Process request messages and set model."""
        req = copy.deepcopy(request)
        if "messages" in req:
            for message in req["messages"]:
                if message.get("role") == "_input":
                    message["role"] = "system"
                # Convert reasoning/reasoning_detail/reason to reasoning_content
                if "reasoning_detail" in message or "reasoning" in message or "reason" in message:
                    reasoning_detail = message.pop("reasoning_detail", None)
                    reasoning_text = message.pop("reasoning", None)
                    reason_text = message.pop("reason", None)
                    # Build reasoning_content from reasoning_detail if available
                    if reasoning_detail and isinstance(reasoning_detail, list):
                        parts = [item.get("text", "") for item in reasoning_detail if item.get("text")]
                        if parts:
                            message["reasoning_content"] = "\n".join(parts)
                    elif reasoning_text:
                        message["reasoning_content"] = reasoning_text
                    elif reason_text:
                        message["reasoning_content"] = reason_text
            # Uniquify tool_call_id when the same id appears more than once.
            # Some providers (e.g. MagikCloud) dedup tool_calls by id on the
            # server side and then require N tool messages == N unique ids,
            # which breaks when the dataset reuses `<tool_name>:0` across turns.
            #
            # Dataset convention: ids look like `<tool_name>:<n>` (e.g. Bash:0).
            # Strategy: per `<tool_name>` prefix, track the next free `n`. When
            # an id is already seen, reassign it to `<tool_name>:<next>` and
            # propagate the rewrite to the matching tool message (matched by
            # FIFO of seen-but-unconsumed assistant call ids per `<tool_name>`).
            def split_id(tid: str) -> tuple[str, int]:
                # Returns (name, n). Falls back to ("", 0) for unparseable ids.
                if not isinstance(tid, str):
                    return ("", 0)
                if ":" in tid:
                    name, _, suffix = tid.rpartition(":")
                    try:
                        return (name, int(suffix))
                    except ValueError:
                        return (tid, 0)
                return (tid, 0)

            # Per-name next available counter (max-seen + 1).
            next_n: dict[str, int] = {}
            # Per-name list of (orig_id -> new_id) rewrites for assistant side.
            # tool messages consume from this in FIFO order keyed by orig_id.
            pending: dict[str, dict[str, deque]] = defaultdict(lambda: defaultdict(deque))

            for message in req["messages"]:
                role = message.get("role")
                if role == "assistant" and isinstance(message.get("tool_calls"), list):
                    for tc in message["tool_calls"]:
                        orig = tc.get("id")
                        if orig is None:
                            continue
                        name, n = split_id(orig)
                        free = next_n.get(name, 0)
                        if n >= free:
                            # First time we see this exact id; keep it as-is.
                            next_n[name] = n + 1
                            new_id = orig
                        else:
                            # Conflict: reassign to the next free slot.
                            new_id = f"{name}:{free}"
                            next_n[name] = free + 1
                            tc["id"] = new_id
                        pending[name][orig].append(new_id)
                elif role == "tool":
                    orig = message.get("tool_call_id")
                    if orig is None:
                        continue
                    name, _ = split_id(orig)
                    queue = pending[name].get(orig)
                    if queue:
                        new_id = queue.popleft()
                        if new_id != orig:
                            message["tool_call_id"] = new_id
        if self.model:
            req["model"] = self.model
        if self.stream:
            req["stream"] = True
        # Remove custom fields, do not pass to API
        for field in CUSTOM_REQUEST_FIELDS:
            req.pop(field, None)
        return req

    @staticmethod
    def _infer_suite(raw_req: dict, default_suite: Optional[str] = None) -> str:
        explicit = raw_req.get("suite")
        if explicit in SUITE_ORDER:
            return explicit
        if default_suite in SUITE_ORDER:
            return default_suite
        eval_spec = normalize_eval_spec(raw_req)
        check_types = set(eval_spec.get("verifiers") or [])
        if check_types & {"contains_russian_characters_unicode", "language_check"}:
            return "language"
        if check_types & {"scenario_check", "repeat_n_gram", "pattern_check", "response_assert", "llm_judge", "badpattern"}:
            return "badpattern"
        if eval_spec.get("subcategory") and eval_spec.get("expected_tool_call") is None:
            return "badpattern"
        return "toolcall"

    def _load_single_jsonl(
        self,
        file_path: str,
        *,
        default_suite: Optional[str] = None,
        start_index: int = 1,
    ) -> list[dict]:
        items: list[dict] = []
        with megfile.smart_open(file_path, "r", encoding="utf-8") as f:
            for line_num, line in enumerate(f, 1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    raw_req = json.loads(stripped)
                    inferred_suite = self._infer_suite(raw_req, default_suite=default_suite)
                    if self.suite != "all" and inferred_suite != self.suite:
                        continue
                    raw_req.setdefault("suite", inferred_suite)
                    raw_req.setdefault("case_id", f"{inferred_suite}-{line_num:04d}")
                    eval_spec = normalize_eval_spec(raw_req, inferred_suite)
                    prepared_req = self.prepare_request(raw_req)
                    data_idx = (start_index + len(items)) if default_suite is not None else (start_index + line_num - 1)
                    items.append(
                        {
                            "data_index": data_idx,
                            "case_id": raw_req["case_id"],
                            "suite": inferred_suite,
                            "eval": eval_spec,
                            "raw": raw_req,
                            "prepared": prepared_req,
                            "hash": compute_hash(prepared_req),
                        }
                    )
                except json.JSONDecodeError as e:
                    logger.error(f"Error parsing {file_path} line {line_num}: {e}")
        return items

    def read_jsonl(self, file_path: str) -> list[dict]:
        """Load and prepare JSONL requests from a single file or a 3-suite cases/ directory."""
        p = Path(file_path)
        requests: list[dict] = []
        if p.is_dir():
            suites = [self.suite] if self.suite in SUITE_ORDER else list(SUITE_ORDER)
            next_idx = 1
            for s in suites:
                suite_file = p / f"{s}.jsonl"
                if not suite_file.is_file():
                    continue
                loaded = self._load_single_jsonl(
                    str(suite_file),
                    default_suite=s,
                    start_index=next_idx,
                )
                requests.extend(loaded)
                next_idx += len(loaded)
        else:
            requests = self._load_single_jsonl(file_path)

        if self.debug and len(requests) > 10:
            # Preserve coverage across all active suites in debug mode (up to 10 total)
            by_suite: dict[str, list[dict]] = defaultdict(list)
            for item in requests:
                by_suite[item["suite"]].append(item)
            selected: list[dict] = []
            for s in ("badpattern", "language"):
                if by_suite.get(s):
                    selected.append(by_suite[s][0])
            remaining = 10 - len(selected)
            selected = by_suite.get("toolcall", [])[:remaining] + selected
            if len(selected) < 10:
                seen_ids = {id(x) for x in selected}
                for item in requests:
                    if id(item) not in seen_ids:
                        selected.append(item)
                        if len(selected) >= 10:
                            break
            for new_i, item in enumerate(selected, 1):
                item["data_index"] = new_i
            requests = selected

        if self.use_case_repeat or self.repeat_override is not None:
            expanded: list[dict] = []
            for item in requests:
                if self.repeat_override is not None:
                    rep_count = max(1, self.repeat_override)
                elif self.debug:
                    rep_count = 1
                else:
                    rep_count = max(1, int((item.get("eval") or {}).get("repeat") or 1))
                for r_idx in range(1, rep_count + 1):
                    cloned = dict(item)
                    cloned["repeat_index"] = r_idx
                    expanded.append(cloned)
            requests = expanded

        return requests

    def read_result_jsonl(self, file_path: str) -> list[dict]:
        """Read existing results from a JSONL file."""
        results = []
        with megfile.smart_open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                results.append(json.loads(line))
        return results

    async def send_request(self, request: dict) -> tuple[str, dict]:
        """Send a single request to the API with retry logic."""
        last_error = None
        _LAST_SEND_ATTEMPTS.set(0)
        
        for retry_attempt in range(self.max_retries):
            # Record each request attempt (including retries)
            _LAST_SEND_ATTEMPTS.set(_LAST_SEND_ATTEMPTS.get() + 1)
            async with self._count_lock:
                self.all_request_count += 1
            
            try:
                if request.get("stream", False):
                    return await self._handle_stream_request(request)
                else:
                    effective_extra = {k: v for k, v in (self.extra_body or {}).items() if k not in request}
                    response = await self.client.chat.completions.create(
                        **request, extra_body=effective_extra or None
                    )
                    return "success", response.model_dump()
            except Exception as e:
                last_error = e
                if retry_attempt < self.max_retries - 1:
                    # Calculate exponential backoff delay: 2^retry_attempt seconds, max 32 seconds
                    delay = min(2 ** retry_attempt, 32)
                    logger.warning(
                        f"Request failed (attempt {retry_attempt + 1}/{self.max_retries}): {e}. "
                        f"Retrying in {delay} seconds..."
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(f"Request failed after {self.max_retries} attempts: {e}")
        
        return "failed", {"error": str(last_error)}

    async def _handle_stream_request(self, request: dict) -> tuple[str, dict]:
        """Handle streaming request."""
        try:
            effective_extra = {k: v for k, v in (self.extra_body or {}).items() if k not in request}
            stream = await self.client.chat.completions.create(
                **request, extra_body=effective_extra or None
            )

            request_id = None
            created = None
            full_content = []
            reasoning_parts = []
            tool_calls: dict[int, dict] = {}
            finish_reason = None
            usage = None
            provider = None

            async for event in stream:
                if hasattr(event, 'id') and event.id:
                    request_id = event.id
                if hasattr(event, 'created') and event.created:
                    created = event.created

                if hasattr(event, 'provider') and event.provider:
                    provider = event.provider

                if hasattr(event, 'usage') and event.usage:
                    usage = event.usage.model_dump()

                if not hasattr(event, 'choices') or not event.choices:
                    # Spec-legitimate: providers send a terminal chunk with
                    # choices=[] to carry usage when stream_options.include_usage
                    # is set. Nothing to warn about, usage was already read above.
                    continue

                choice = event.choices[0]

                if hasattr(choice, 'delta') and choice.delta:
                    if hasattr(choice.delta, 'content') and choice.delta.content:
                        full_content.append(choice.delta.content)

                    # Same field order as _is_error_only_reasoning_response
                    reasoning = (
                        getattr(choice.delta, 'reasoning_content', None)
                        or getattr(choice.delta, 'reasoning', None)
                    )
                    if reasoning:
                        reasoning_parts.append(reasoning)

                    if hasattr(choice.delta, 'tool_calls') and choice.delta.tool_calls:
                        for tc in choice.delta.tool_calls:
                            idx = tc.index if tc.index is not None else 0

                            if idx not in tool_calls:
                                tool_calls[idx] = {
                                    "id": tc.id,
                                    "type": tc.type,
                                    "function": {"name": "", "arguments": ""},
                                }

                            if hasattr(tc, 'function') and tc.function:
                                if hasattr(tc.function, 'name') and tc.function.name:
                                    tool_calls[idx]["function"]["name"] = tc.function.name
                                if hasattr(tc.function, 'arguments') and tc.function.arguments:
                                    tool_calls[idx]["function"]["arguments"] += tc.function.arguments

                if hasattr(choice, 'finish_reason') and choice.finish_reason:
                    finish_reason = choice.finish_reason

            if finish_reason is None:
                logger.warning(
                    f"Stream {request_id!r} ended without a finish_reason; "
                    "recording finish_reason=None"
                )

            response = {
                "id": request_id,
                "object": "chat.completion",
                "created": created,
                "model": request.get("model", ""),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "".join(full_content),
                            "reasoning_content": "".join(reasoning_parts) or None,
                            "tool_calls": (
                                list(tool_calls.values()) if tool_calls else None
                            ),
                        },
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": usage,
                "provider": provider
            }
            return "success", response
        except Exception as e:
            logger.error(f"Stream request failed: {e}")
            # Re-raise so send_request's retry loop can see the failure. Returning
            # here would exit the loop after a single attempt.
            raise

    async def process_request(self, prepared_req: dict, data_index: int) -> dict:
        """Process a single request and run all validators."""
        async with self.semaphore:
            start_time = time.time()
            _LAST_SEND_ATTEMPTS.set(0)
            status, response = await self.send_request(prepared_req["prepared"])
            attempts = _LAST_SEND_ATTEMPTS.get() or 1
            duration_ms = int((time.time() - start_time) * 1000)

            result = {
                "data_index": data_index,
                "request": prepared_req["prepared"],
                "response": response,
                "status": status,
                "last_run_at": datetime.now().isoformat(),
                "duration_ms": duration_ms,
                "hash": prepared_req["hash"],
                "provider": response.get("provider", ''),
                "_attempt_count": attempts,
            }
            return self._validate_result(prepared_req, result)

    def _validate_result(self, prepared_req: dict, result: dict) -> dict:
        """Evaluate a response using the current row's validation settings."""
        response = result["response"]
        status = result["status"]
        data_index = result["data_index"]
        raw_meta = prepared_req.get("raw", {})
        suite_name = prepared_req.get("suite") or self._infer_suite(raw_meta)
        eval_spec = prepared_req.get("eval") or normalize_eval_spec(raw_meta, suite_name)
        case_id = prepared_req.get("case_id") or raw_meta.get("case_id") or f"{suite_name}-{data_index:04d}"

        result["case_id"] = case_id
        result["suite"] = suite_name
        if prepared_req.get("repeat_index") is not None:
            result["repeat_index"] = int(prepared_req["repeat_index"])
        result["expected_tool_call"] = eval_spec.get("expected_tool_call")
        result["finish_reason"] = None
        if eval_spec.get("subcategory"):
            result["subcategory"] = eval_spec["subcategory"]
        else:
            result.pop("subcategory", None)

        # Extract finish_reason and content for backward compatibility
        resp_content = None
        if response and "choices" in response:
            choice = (response["choices"][0] if response["choices"] else None) or {}
            result["finish_reason"] = choice.get("finish_reason")
            message = choice.get("message") or {}
            resp_content = message.get("content")

        # Perform global passive 'Max-Tokens' & 'Error Only Reasoning' detection on successful responses
        if status == "success":
            is_trunc = is_max_tokens_truncated_response(response, fallback_finish_reason=result["finish_reason"])
            result["max_tokens_checked"] = 1
            result["max_tokens_truncated"] = is_trunc
            result["error_only_reasoning_checked"] = 1
            result["error_only_reasoning"] = False if is_trunc else self._is_error_only_reasoning_response(response)
        else:
            result["max_tokens_checked"] = 0
            result["max_tokens_truncated"] = False
            result["error_only_reasoning_checked"] = 0
            result["error_only_reasoning"] = False

        # Single-case mutual exclusion: if a unlabelled badpattern case already hit Error-Only-Reasoning
        # or Max-Tokens truncation, skip content-based badpattern validators to prevent double-penalizing.
        if (
            suite_name == "badpattern"
            and result["expected_tool_call"] is None
            and (result["error_only_reasoning"] or result["max_tokens_truncated"])
        ):
            return result

        # Determine which synchronous validators to run in Phase 1 (llm_judge runs asynchronously in Phase 2)
        check_types = [v for v in (eval_spec.get("verifiers") or []) if v != "llm_judge"]
        has_llm_judge = "llm_judge" in (eval_spec.get("verifiers") or [])
        validators_to_run = []

        if check_types:
            for check_type in check_types:
                if check_type == "pattern_check":
                    validators_to_run.append(PatternCheckValidator(eval_spec))
                elif check_type == "response_assert":
                    validators_to_run.append(ResponseAssertValidator(eval_spec))
                elif check_type == "language_check":
                    validators_to_run.append(LanguageCheckValidator(eval_spec))
                elif check_type in VALIDATOR_REGISTRY:
                    validator_class = VALIDATOR_REGISTRY[check_type]
                    if isinstance(validator_class, type):
                        validators_to_run.append(validator_class())
                    else:
                        validators_to_run.append(validator_class)
                else:
                    logger.warning(f"Unknown verifier: {check_type}")
            # A labelled sample counts toward ToolCalls-Match-Rate's denominator,
            # so it must also be classified by ToolCallsValidator.
            if result["expected_tool_call"] is not None and not any(
                isinstance(v, ToolCallsValidator) for v in validators_to_run
            ):
                validators_to_run.append(ToolCallsValidator())
        elif has_llm_judge:
            validators_to_run = []
        elif suite_name == "language":
            validators_to_run = [RussianCharactersValidator()]
        elif suite_name == "badpattern":
            validators_to_run = [ToolCallsValidator()] if result["expected_tool_call"] is not None else []
        else:
            # toolcall suite uses default validator list
            validators_to_run = self.validators

        # Run selected validators and merge their results
        for validator in validators_to_run:
            try:
                validation_result = validator.validate(
                    prepared_req["prepared"],
                    response,
                    status,
                    resp_content
                )
                result.update(validation_result)
            except Exception as e:
                logger.error(f"Validator {validator.name} failed: {e}")

        return result

    def _write_progress(
        self,
        status: str,
        completed_requests: int,
        total_requests: int,
        judged_requests: int = 0,
        total_judge_requests: int = 0,
    ) -> None:
        if not self.progress_file:
            return
        try:
            tmp = f"{self.progress_file}.tmp.{os.getpid()}"
            Path(self.progress_file).parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "status": status,
                "model": self.model,
                "completed_requests": completed_requests,
                "total_requests": total_requests,
                "judged_requests": judged_requests,
                "total_judge_requests": total_judge_requests,
                "updated_at": datetime.now().isoformat(),
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.progress_file)
        except Exception as e:
            logger.debug(f"Failed writing progress file {self.progress_file}: {e}")

    async def validate_file(self, file_path: str):
        """Validate all requests from a file, supports incremental mode and single-pool multi-repeat."""
        all_requests = self.read_jsonl(file_path)
        multi_repeat = bool(self.use_case_repeat or self.repeat_override is not None)
        existing_results = []
        existing_hash_map = {}

        if self.incremental and megfile.smart_exists(self.output_file):
            existing_results = self.read_result_jsonl(self.output_file)
            for r in existing_results:
                key = (r["hash"], int(r.get("repeat_index") or 1)) if multi_repeat else r["hash"]
                existing_hash_map[key] = r
            logger.info(f"Loaded {len(existing_results)} existing results")

        pending_reqs: list[dict] = []
        self.results = []

        for req in all_requests:
            h = req["hash"]
            data_index = req["data_index"]
            cache_key = (h, int(req.get("repeat_index") or 1)) if multi_repeat else h
            if self.incremental and cache_key in existing_hash_map:
                r = existing_hash_map[cache_key]
                if r.get("status") == "success" and isinstance(r.get("response"), dict):
                    result = {
                        key: r[key]
                        for key in ("response", "status", "last_run_at", "duration_ms", "provider", "hash")
                        if key in r
                    }
                    result.update(data_index=data_index, request=req["prepared"])
                    validated = self._validate_result(req, result)
                    espec = req.get("eval") or {}
                    if "llm_judge" in (espec.get("verifiers") or []):
                        cached_bcr = r.get("badpattern_checks_results")
                        if isinstance(cached_bcr, dict):
                            dest_bcr = validated.setdefault("badpattern_checks_results", {})
                            for bk, bv in cached_bcr.items():
                                if bk not in dest_bcr and isinstance(bv, dict) and bv.get("checked"):
                                    dest_bcr[bk] = copy.deepcopy(bv)
                        for jk in (
                            "language_following_checked",
                            "language_following_valid",
                            "language_following_detail",
                            "language_following_source",
                        ):
                            if jk in r:
                                validated[jk] = copy.deepcopy(r[jk])
                    self.results.append(validated)
                    continue  # skip successful
            pending_reqs.append(req)

        total_requests = len(all_requests)
        cached_count = len(self.results)
        self._write_progress("running", cached_count, total_requests)

        if multi_repeat and len(pending_reqs) > self.concurrency:
            # Schedule larger/longer-context prompts first (LPT) so long trajectories never stall the tail
            weight_by_idx: dict[int, int] = {}
            for req in pending_reqs:
                d_idx = req["data_index"]
                if d_idx not in weight_by_idx:
                    weight_by_idx[d_idx] = len(json.dumps(req["prepared"], ensure_ascii=False))
            pending_reqs.sort(
                key=lambda req: (
                    -weight_by_idx[req["data_index"]],
                    int(req.get("repeat_index") or 1),
                    req["data_index"],
                )
            )

        tasks = [self.process_request(req, req["data_index"]) for req in pending_reqs]
        done_new = 0
        with tqdm_asyncio(total=len(tasks), desc="Processing", unit="req") as pbar:
            for task in asyncio.as_completed(tasks):
                try:
                    res = await task
                    self.results.append(res)
                except Exception as e:
                    logger.error(f"Task failed: {e}")
                finally:
                    done_new += 1
                    pbar.update(1)
                    if self.progress_file and (done_new % 10 == 0 or done_new == len(tasks)):
                        self._write_progress("running", cached_count + done_new, total_requests)

        if multi_repeat:
            self.results.sort(key=lambda r: (r["data_index"], int(r.get("repeat_index") or 1)))
        else:
            self.results.sort(key=lambda r: r["data_index"])

        # Phase 2: Asynchronous LLM Judge pass over pending llm_judge cases (decoupled from target latency & semaphore)
        eval_by_idx = {req["data_index"]: req.get("eval") or {} for req in all_requests}
        judge_items: list[tuple[dict, dict]] = []
        for row in self.results:
            espec = eval_by_idx.get(row.get("data_index")) or {}
            if "llm_judge" not in (espec.get("verifiers") or []):
                continue
            # Skip already-judged cached rows in incremental mode
            if self.incremental and (
                isinstance(row.get("badpattern_checks_results"), dict)
                and any(v.get("checked") for v in row["badpattern_checks_results"].values() if isinstance(v, dict))
                or row.get("language_following_checked") is True
            ):
                continue
            judge_items.append((row, espec))

        if judge_items:
            self._write_progress("judging", len(self.results), total_requests, 0, len(judge_items))
            logger.info(f"Running Phase-2 LLM Judge on {len(judge_items)} cases (concurrency={self.llm_judge.config.concurrency})...")
            await self.llm_judge.evaluate_batch(judge_items)
            self._write_progress("judging", len(self.results), total_requests, len(judge_items), len(judge_items))

        # Save results
        for r in self.results:
            r.pop("_attempt_count", None)
        with megfile.smart_open(self.output_file, "w", encoding="utf-8") as f:
            for r in self.results:
                f.write(safe_jsonl_dumps(r) + "\n")

        # Compute summary
        self.compute_summary(len(all_requests))
        with megfile.smart_open(self.summary_file, "w", encoding="utf-8") as f:
            json.dump(self.summary, f, ensure_ascii=False, indent=4, default=_json_default)

        self._write_progress(
            "completed",
            len(self.results),
            total_requests,
            len(judge_items),
            len(judge_items),
        )
        logger.info(f"Results saved to {self.output_file}")
        logger.info(f"Summary saved to {self.summary_file}")

    def compute_summary(self, query_count: Optional[int] = None):
        """Compute summary from all results using all validators.

        Query-Success-Rate is computed independently across all loaded queries;
        every other metric excludes failed cases (status != 'success') from both
        numerator and denominator.
        """
        total_cases = len(self.results)
        effective_query_count = total_cases if query_count is None else query_count
        summary = {
            "model": self.model,
            "total_case_count": total_cases,
            "success_count": 0,
            "failure_count": 0,
            "all_count": self.all_request_count,
            "query_count": effective_query_count,
            "suite_counts": {},
        }
        
        # Basic statistics (overall + per suite)
        suite_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "success": 0, "failed": 0})
        for r in self.results:
            status = r.get("status")
            s_name = r.get("suite") or self._infer_suite(r)
            suite_stats[s_name]["total"] += 1
            if status == "success":
                summary["success_count"] += 1
                suite_stats[s_name]["success"] += 1
            else:
                summary["failure_count"] += 1
                suite_stats[s_name]["failed"] += 1
        summary["suite_counts"] = dict(suite_stats)
        
        # Collect all validator types that were used
        used_validators = set()
        for r in self.results:
            if "tool_calls_finish_reason" in r:
                used_validators.add("tool_calls")
            if "language_following_checked" in r:
                used_validators.add("contains_russian_characters_unicode")
            if "error_repeating_checked" in r:
                used_validators.add("repeat_n_gram")
            if "scenario_check_checked" in r:
                used_validators.add("scenario_check")
        
        # Compute summary for each used validator (strictly over status == 'success')
        for validator_type in used_validators:
            if validator_type in VALIDATOR_REGISTRY:
                validator_class = VALIDATOR_REGISTRY[validator_type]
                validator = validator_class() if isinstance(validator_class, type) else validator_class
                try:
                    validator_summary = validator.compute_summary(self.results)
                    summary.update(validator_summary)
                except Exception as e:
                    logger.error(f"Failed to compute summary for validator {validator_type}: {e}")
        
        # Summarize unified Badpattern_Rate (Error-Only-Reasoning + Scenario-Check + extensible checks)
        try:
            summary.update(compute_badpattern_summary(self.results))
            if any(int(r.get("repeat_index") or 1) > 1 for r in self.results):
                cw = compute_case_weighted_badpattern_metrics([self.results])
                if cw:
                    summary["badpattern_rate"] = cw["Badpattern-Rate"]
                    summary["badpattern_details"] = cw["Badpattern-Details"]
                    summary["badpattern_subcategories"] = cw["Badpattern-Subcategories"]
                    summary["badpattern_stability"] = cw["Badpattern-Stability"]
        except Exception as e:
            logger.error(f"Failed to compute summary for badpattern: {e}")
        
        # Query success rate counts each loaded query once, even after retries.
        if effective_query_count > 0:
            summary["success_rate"] = round(summary["success_count"] / effective_query_count, 2)
        else:
            summary["success_rate"] = 0.0
        
        # Compute tool calls match rate strictly over successful toolcall cases
        if "tool_calls_finish_tool_calls" in summary:
            matched = summary.get("tool_calls_finish_tool_calls", 0) + summary.get("stop_finish_stop", 0)
            denominator = summary.get("expected_tool_call_total_count", 0)
            summary["tool_calls_match_rate"] = round(matched / denominator, 4) if denominator > 0 else 0.0
        
        self.summary = summary


def dataset_requires_llm_judge(file_path: str, suite: str = "all") -> bool:
    """Return True if any active case in `file_path` (filtered by `suite`) uses the `llm_judge` verifier."""
    p = Path(file_path)
    target_files: list[tuple[Path, Optional[str]]] = []
    if p.is_dir():
        suites = [suite] if suite in SUITE_ORDER else list(SUITE_ORDER)
        for s in suites:
            sf = p / f"{s}.jsonl"
            if sf.is_file():
                target_files.append((sf, s))
    elif p.is_file():
        target_files.append((p, None))

    for tf, default_suite in target_files:
        try:
            with open(tf, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped or "llm_judge" not in stripped:
                        continue
                    raw_req = json.loads(stripped)
                    inferred = ValidatorRunner._infer_suite(raw_req, default_suite=default_suite)
                    if suite != "all" and inferred != suite:
                        continue
                    espec = normalize_eval_spec(raw_req, inferred)
                    if "llm_judge" in (espec.get("verifiers") or []):
                        return True
        except (OSError, json.JSONDecodeError):
            continue
    return False


async def main():
    parser = argparse.ArgumentParser(
        description="Validate LLM tool calls, badpattern resistance, and language following via HTTP API.\n\n"
        "Evaluates the 3-suite `cases/` directory (`toolcall.jsonl`, `badpattern.jsonl`, `language.jsonl`) "
        "or a custom JSONL test set file."
    )

    parser.add_argument(
        "file_path",
        nargs="?",
        default="cases",
        help=(
            "Path to the cases directory (containing toolcall.jsonl, badpattern.jsonl, language.jsonl) "
            "or a single JSONL test set file (default: cases)."
        ),
    )
    parser.add_argument(
        "--suite",
        choices=["all", "toolcall", "badpattern", "language"],
        default="all",
        help="Case suite to execute (default: all).",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="Evaluation model name, e.g., kimi-k2-0905-preview",
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="API endpoint, e.g., https://api.moonshot.cn/v1",
    )
    parser.add_argument(
        "--api-key", help="API key for authentication (or set OPENAI_API_KEY in env)"
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=5,
        help="Maximum number of concurrent requests (default: 5)",
    )
    parser.add_argument(
        "--output",
        default="results.jsonl",
        help="Path to save detailed results (default: results.jsonl)",
    )
    parser.add_argument(
        "--summary",
        default="summary.json",
        help="Path to save aggregated summary (default: summary.json)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Per-request timeout in seconds (default: 600)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=10,
        help="Number of retries on failure (default: 10)",
    )
    parser.add_argument(
        "--extra-body",
        type=str,
        help=(
            "Extra JSON body as string.\n"
        ),
    )
    parser.add_argument(
        "--extra-headers",
        type=str,
        help=(
            "Extra HTTP headers as JSON string, e.g. "
            '\'{"X-MM-Text-Provider-Model": "gwy-vessl:MiniMaxAI/MiniMax-M2.7"}\''
        ),
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help=(
            "Incremental mode: only rerun previously failed or new requests, merge results into existing output file.\n"
            "Existing successful results are preserved, summary will be recalculated."
        ),
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Use streaming mode for API requests (default: False)",
    )
    parser.add_argument(
        "--use-case-repeat",
        action="store_true",
        help="Expand each case by its configured eval.repeat count in a single unified run",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=None,
        help="Override repeat count for every case in a single unified run",
    )
    parser.add_argument(
        "--progress-file",
        type=str,
        default=None,
        help="Optional JSON progress file path updated atomically during execution",
    )
    parser.add_argument("--judge-base-url", type=str, default=None, help="Judge LLM API base URL (or env JUDGE_BASE_URL)")
    parser.add_argument("--judge-api-key", type=str, default=None, help="Judge LLM API key (or env JUDGE_API_KEY)")
    parser.add_argument("--judge-model", type=str, default=None, help="Primary Judge model (or env JUDGE_MODEL)")
    parser.add_argument("--judge-fallback-model", type=str, default=None, help="Fallback Judge model (or env JUDGE_FALLBACK_MODEL)")
    parser.add_argument("--judge-max-tokens", type=int, default=None, help="Max tokens for Judge model (default: 32768)")
    parser.add_argument("--judge-concurrency", type=int, default=None, help="Concurrency for Phase-2 Judge calls (default: 10)")

    args = parser.parse_args()

    extra_body = {}
    if args.extra_body:
        try:
            extra_body = json.loads(args.extra_body)
        except json.JSONDecodeError as e:
            parser.error(f"Invalid JSON for --extra-body: {e.msg}")
        if not isinstance(extra_body, dict):
            parser.error("--extra-body must be a JSON object")

    # M3 / M4 models need a generous max_tokens — defaults around 2048 cause
    # `finish_reason=length` truncation that silently tanks ToolCalls-Match-Rate and Badpattern-Rate.
    # See scripts/batch_verify.py for the full rationale and regex justification.
    M3_MODEL_REGEX = re.compile(r"(?<![A-Za-z0-9])m(?:3|4)(?![A-Za-z0-9])", re.IGNORECASE)
    M3_DEFAULT_MAX_TOKENS = 65536
    if M3_MODEL_REGEX.search(args.model or ""):
        prev_max = extra_body.get("max_tokens")
        if not isinstance(prev_max, int) or prev_max < M3_DEFAULT_MAX_TOKENS:
            extra_body["max_tokens"] = M3_DEFAULT_MAX_TOKENS
            logger.info(
                f"🔒 [M3/M4 detected: {args.model}] Forced max_tokens={M3_DEFAULT_MAX_TOKENS} "
                f"(previous={prev_max!r}) to avoid length truncation"
            )

    default_headers = {}
    if args.extra_headers:
        try:
            default_headers = json.loads(args.extra_headers)
        except json.JSONDecodeError as e:
            parser.error(f"Invalid JSON for --extra-headers: {e.msg}")
        if not isinstance(default_headers, dict):
            parser.error("--extra-headers must be a JSON object")

    # Use ToolCallsValidator by default, can add more validators here
    validators = [ToolCallsValidator()]

    judge_cfg = JudgeRuntimeConfig.from_env(
        base_url=args.judge_base_url,
        api_key=args.judge_api_key,
        model=args.judge_model,
        fallback_model=args.judge_fallback_model,
        max_tokens=args.judge_max_tokens,
        concurrency=args.judge_concurrency,
    )
    if not judge_cfg.api_key and dataset_requires_llm_judge(args.file_path, args.suite):
        parser.error(
            "JUDGE_API_KEY is required because the selected test set contains `llm_judge` cases. "
            "Set `export JUDGE_API_KEY=...` (and optional `JUDGE_BASE_URL` / `JUDGE_MODEL`) or pass `--judge-api-key`."
        )

    runner = ValidatorRunner(
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        concurrency=args.concurrency,
        output_file=args.output,
        summary_file=args.summary,
        timeout=args.timeout,
        max_retries=args.retries,
        extra_body=extra_body,
        incremental=args.incremental,
        stream=args.stream,
        validators=validators,
        default_headers=default_headers,
        suite=args.suite,
        judge_config=judge_cfg,
        use_case_repeat=args.use_case_repeat,
        repeat_override=args.repeat,
        progress_file=args.progress_file,
    )
    await runner.validate_file(args.file_path)


if __name__ == "__main__":
    asyncio.run(main())