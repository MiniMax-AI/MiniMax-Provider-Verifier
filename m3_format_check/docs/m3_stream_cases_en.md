# M3 Streaming Packet-Quality Tests

> Corresponding file: `m3_format_check/m3_stream_tests.py`
> Cases `02_09`, `02_10`, and `02_11` also apply to `m3_format_check/m3_1_flash_stream_test.py`.
> Cases `02_12`, `02_14`, `02_20`, `02_21`, `02_22`, `02_23`, `02_24` and `02_25` apply to `m3_format_check/m3_1_flash_stream_test.py` only.

## Scope

- `TestSSEStream`: verifies that usage appears only in the final chunk when `stream_options.include_usage=true` (`02_06` for plain text and `02_11` for an image request — same assertion, different usage-assembly paths), and that non-empty `content` and `reasoning_content` never coexist in a `delta` across 20 requests; `02_25` sends a reasoning-then-tool-call request 10 times and no `delta` with `tool_calls` may carry `reasoning_content`. The former `m3_text_tests.py::02_06` was an exact duplicate of `02_06` here and has been deleted; the former `m3_image_tests.py::08_03` moved here and was renumbered to `02_11` to follow this file's `02_xx` sequence.
- `02_09` and `02_10` each send one parallel `bash` + `glob` request: ask `bash` to inspect repository status and recent commits, and `glob` to find `**/AGENTS.md` under `/app`. Use `tool_choice="auto"`, `parallel_tool_calls=true` and `max_tokens=64000`, then inspect the complete response as raw deltas. Fail on a protocol violation with response/trace IDs and fragment positions; skip without retrying if parallel calls are not observed. The tests receive tool calls without executing shell commands or file searches.
- These protocol rules are asserted only by `02_09` and `02_10`, respectively. `oai_chat`, generic success assertions, and tool-argument extraction do not validate call identities, so one protocol defect does not cause unrelated functional cases to fail.
- `TestContentStreamPacketLengthDistribution`: each pure-content scenario runs five times by default. All non-empty `delta.content` fragments from the five runs are merged and evaluated once. Override the run count with `M3_STREAM_CONTENT_RUNS`.
- `TestToolCallStreamPacketLengthDistribution`: each tool-call scenario runs once and uses its own thresholds for non-empty `delta.tool_calls[].function.arguments` fragments. The parallel-tool scenario evaluates both the combined distribution and every observed `tool_call.index` distribution.
- The packet-quality scenarios evaluate packet-size quality only. They do not validate output length, JSON validity, tool names, argument contents, or tool-call counts.
- Packet-quality scenarios report only `PASS` or `FAIL`, with no `WARN` state. Cases `02_09` and `02_10` report `SKIP` when parallel calls are not observed; any observed protocol violation still reports `FAIL`.
- `assert_sse_stream_strict` (`helpers.py`) checks every rule on one response and reports all violations together: every data frame is JSON and at most 1 MiB long, no data frame follows `[DONE]`, no `error` object in the stream, an integer `created` and `object=chat.completion.chunk`; `content` / `reasoning_content` are strings or null, tool-call fragments carry an integer `index` and string `arguments`; a delta with `tool_calls` carries no `reasoning_content`; tool-call fragments pass `stream_protocol.inspect_stream_tool_calls` (indexes contiguous from 0, ids unique and stable), the first fragment of each call carries `id`, `type=function` and `name`, and the joined arguments parse as a JSON object; each choice has exactly one finish chunk with a known `finish_reason` and nothing after it, and a `stop` finish has non-empty content; requests with `include_usage` carry at least one usage object, and the last one has valid token counts.
- `TestGzipRequestBody` (`02_21`–`02_24`): the same request body is sent uncompressed and then gzip-compressed (`Content-Encoding: gzip`, `oai_chat(..., gzip_body=True)`). The gzip request must return 200, complete as a normal stream (`assert_oai_stream_success`), and report the same `prompt_tokens` as the uncompressed request, which shows that the server decoded exactly the original body. An endpoint served by several backends may count the same uncompressed body differently, so on a mismatch both requests are sent once more and the case passes when any gzip count equals any uncompressed count. The full SSE contract is checked by `02_12`, so stream-format defects unrelated to request encoding do not fail these cases. When the gzip request is rejected, the failure message carries the HTTP status and response body. If the uncompressed baseline fails, the case fails without comparing. `02_24` is the negative case: a gzip body truncated to half its length must be rejected with a 4xx error, not a 5xx or a 200. The cases run by default; deselect them temporarily with `-k "not Gzip"`. The `request_encoding` field of the jsonl log records the byte counts before and after compression.

## Buckets and Decision

Zero-length control packets are excluded. Non-empty fragments use three buckets:

| Bucket | Characters | Goal |
|:---|:---:|:---|
| tiny | 1–4 | Avoid excessive tiny fragments such as character-by-character streaming |
| normal | 5–200 | Preferred packet-size range |
| large | >200 | Avoid large buffered fragments |

The suite calculates both packet-count ratios and character-mass ratios. A scenario is `PASS` only when all five checks pass:

- Tiny packet ratio is at or below its maximum.
- Normal packet ratio is at or above its minimum.
- Large packet ratio is at or below its maximum.
- Normal character ratio is at or above its minimum.
- Large character ratio is at or below its maximum.

A target field with no non-empty fragments is an immediate `FAIL`. The decision does not use a minimum non-empty packet count or a largest-single-packet share.

## Threshold Matrix

| Scenario | Tiny packets max | Normal packets min | Large packets max | Normal chars min | Large chars max |
|:---|---:|---:|---:|---:|---:|
| Content: 500-character essay ×5 | 5% | 95% | 2% | 90% | 10% |
| Content: structured JSON ×5 | 5% | 95% | 2% | 90% | 10% |
| Tool: `content`-only string, about 500 characters | 15% | 85% | 0% | 95% | 0% |
| Tool: `filename` + `content` JSON, about 500 characters | 10% | 90% | 0% | 95% | 0% |
| Tool: 10K-character string | 5% | 90% | 10% | 65% | 35% |
| Tool: nested 2K object | 20% | 75% | 10% | 60% | 40% |
| Tool: five parallel calls | 15% | 85% | 0% | 95% | 0% |
| Tool: reasoning then tool | 10% | 85% | 5% | 85% | 15% |

## Cases

| Case ID | Scenario | Description | Packet-Quality Target |
|:---:|:---|:---|:---|
| 02_06 | `test_02_06_stream_usage_only_in_last_chunk` | Text request with `stream_options.include_usage=true` | Independent SSE protocol check; not part of packet-quality rules |
| 02_07 | `test_02_07_content_and_reasoning_content_not_coexist_in_chunk` | Run a long-reasoning, long-answer request 20 times and verify that non-empty `content` and `reasoning_content` never coexist in one `delta` | Independent SSE protocol check; not part of packet-quality rules |
| 02_09 | `test_02_09_tool_call_index_unique_in_chunk` | Send one parallel `bash` + `glob` request and verify unique `index` values within `delta.tool_calls` for every chunk and choice in the response | Independent SSE protocol check; not part of packet-quality rules |
| 02_10 | `test_02_10_tool_call_identity_stable` | Send one parallel `bash` + `glob` request and inspect all raw deltas before merging: new indices in each choice first appear consecutively from zero; every call eventually has a non-empty ID; IDs stay stable and are not reused by another call (later fragments may omit the ID) | Independent SSE protocol check; not part of packet-quality rules |
| 02_11 | `test_02_11_image_stream_usage_only_in_last_chunk` | Multimodal request with `stream_options.include_usage=true` plus a 672×672 base64 image (migrated from the image suite's former `08_03`) | Independent SSE protocol check; not part of packet-quality rules |
| 02_12 | `test_02_12_stream_chunk_contract[text\|reasoning\|length\|tool_single\|image_input]` | One request per scenario (all with `include_usage=true`), each producing a different kind of chunk: plain text, reasoning deltas, `finish_reason=length`, single tool-call fragments and image input; all pass `assert_sse_stream_strict`. `SKIP` when the reasoning scenario returns no `reasoning_content` | Independent SSE protocol check; not part of packet-quality rules |
| 02_14 | `test_02_14_stream_omitted_returns_json` | Request body has no `stream` key, sent as is via `oai_chat_verbatim`; returns one JSON ChatCompletion rather than SSE (`assert_chat_completion_strict`) | Independent protocol check; not part of packet-quality rules |
| 02_20 | `test_02_20_stream_reasoning_tokens_within_completion` | `reasoning_effort="high"` with `include_usage=true`, `0 <= reasoning_tokens <= completion_tokens`; `SKIP` when the field is not returned | Independent SSE protocol check; not part of packet-quality rules |
| 02_21 | `test_02_21_gzip_request_body_stream` | A short streaming request sent with an uncompressed and a gzip request body; the gzip request returns 200, completes as a normal stream, and reports the same `prompt_tokens` | Independent request-encoding check; not part of packet-quality rules |
| 02_22 | `test_02_22_gzip_request_body_long_agent_context` | A ~420 KB agent request (tools plus four `read_file` tool results) sent uncompressed and gzip-compressed, judged like `02_21`. Highly compressible, covering limits on the decompression ratio or decoded size | Independent request-encoding check; not part of packet-quality rules |
| 02_23 | `test_02_23_gzip_request_body_large_image` | A ~9 MB base64 PNG sent uncompressed and gzip-compressed, judged like `02_21`. Still ~9 MB after compression, covering request-size limits; must not return 413 | Independent request-encoding check; not part of packet-quality rules |
| 02_24 | `test_02_24_truncated_gzip_request_body_rejected` | Send a gzip body truncated to half its length (`Content-Encoding: gzip`, via `oai_chat_verbatim(..., body=..., headers=...)`); it must be rejected with a 4xx error, not a 5xx or a 200 | Independent request-encoding check; not part of packet-quality rules |
| 02_25 | `test_02_25_response_header_model_version[non_stream\|stream]` | Send both non-stream and stream requests and assert the response includes `X-Model-Version` (case-insensitive header name) with a value matching `MiniMaxAI/MiniMax-M4-*` (non-empty suffix) | Independent response-header check; not part of packet-quality rules |
| 02_25 | `test_02_25_reasoning_content_and_tool_calls_not_coexist_in_chunk` | `reasoning_effort=high` with the `echo` tool; the prompt asks for reasoning followed directly by the tool call with no text around it. Sent 10 times; any `delta` that carries `tool_calls` together with `reasoning_content` (only absent or null is allowed) fails the case, reporting the run number and trace_id | Independent SSE protocol check; not part of packet-quality rules |
| 01_01 | `01_01_essay_500_chars` | Return an approximately 500-character Chinese essay five times | Merged `content` fragments from all five runs |
| 01_02 | `01_02_structured_json_1k` | Return at least 1KB of structured JSON five times | Merged `content` fragments from all five runs |
| 01_03 | `01_03_tool_content_string_500_chars` | Save an approximately 500-character essay through `save_content(content: string)` | `arguments` fragments |
| 01_04 | `01_04_tool_json_filename_content_500_chars` | Write an approximately 500-character product description through a JSON tool with `filename: string` and `content: string` | `arguments` fragments |
| 01_05 | `01_05_tool_string_10k_chars` | Call `write_file(path: string, content: string)` and copy a 10K-character ASCII payload verbatim into `content`; marked `slow` | `arguments` fragments |
| 01_06 | `01_06_tool_nested_object_2k` | Approximately 2KB of nested object/array arguments | `arguments` fragments |
| 01_07 | `01_07_parallel_5_tool_calls` | Five distinct tool calls in parallel | Combined and per-observed-index `arguments` fragments |
| 01_08 | `01_08_reasoning_then_tool_call` | Adaptive reasoning followed by `write_file(path: string, content: string)` with a plan of at least 500 characters | `arguments` fragments |

Each JSONL record retains per-packet character counts, exact length distributions, the six display buckets, the three decision buckets, packet and character ratios, and every threshold-check result.
