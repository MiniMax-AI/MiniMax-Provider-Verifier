# M4 Text Modality Format Validation Case List

> Corresponds to: `m3_format_check/m4_text_test.py`
> Rows whose scenario starts with `M4:` mark cases added or tightened relative to the base M3 suite.
> The strict assertions used by `M4:` rows (`helpers.py`) check every rule on one response and report all violations together:
> - `assert_chat_completion_strict`: one JSON object with `object=chat.completion` and an integer `created`; a non-empty `choices` list with distinct integer `index` values; the assistant message `content` is a string or null (an omitted `content` key is read as null); a known `finish_reason`; `tool_calls` absent / null or a non-empty list whose items carry `id` / `type=function` / `function{name, arguments: string}` (an integer `index` is allowed, other extra keys are not judged) with distinct ids; consistent usage arithmetic.
> - The stream counterpart `assert_sse_stream_strict` is described in `m4_stream_cases_en.md`.
> Naming convention: `test_<module_id>_<intra_module_seq>_<scene>`
> **21 modules** · **126 test functions** · **197 pytest items**

## Module Overview

| Module ID | Module Name | Theme | Functions |
|:---:|:---|:---|:---:|
| 01 | basic_text | Basic text conversation (non-stream) | 3 |
| 02 | sse_stream | SSE streaming protocol fields | 6 |
| 03 | multiturn | Multi-turn conversation | 3 |
| 04 | thinking | thinking toggle | 3 |
| 05 | sampling | Sampling params (top_p) | 1 |
| 06 | max_tokens | max_tokens / max_completion_tokens boundaries | 5 |
| 07 | message_format | Message content/role format & edge cases | 8 |
| 08 | model_compat | Model name compatibility | 1 |
| 10 | usage_field | usage field semantics / arithmetic / cache | 13 |
| 11 | role_root | System message identity | 1 |
| 12 | text_semantic | Text semantic adherence | 6 |
| 13 | tool_call_basic | Tool call basics | 19 |
| 14 | tool_call_schema | Tool call advanced schema validation | 14 |
| 15 | tool_call_combo | Tool call combined with other features | 8 |
| 16 | tool_call_edge | Tool call boundary / exception handling | 15 |
| 17 | param_stress | Parameter stress (long conversation / long system) | 8 |
| 18 | reasoning_split | reasoning_split extension field | 1 |
| 19 | finish_reason | finish_reason coverage | 2 |
| 20 | error_codes | Error codes (text-only) | 4 |
| 27 | passthrough_params | Legacy `user` field | 1 |
| 29 | combined_request | Combined request fields | 4 |

---

## 01 basic_text — Basic text conversation (non-stream)

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 01_01 | `test_01_01_text_non_stream` | M4: Basic non-stream text conversation without tools | `assert_chat_completion_strict` + `finish_reason=stop` + non-empty content + no tool call + `prompt_tokens_details` absent or an object |
| 01_02 | `test_01_02_content_string` | `user.content` as plain string | HTTP 200 |
| 01_03 | `test_01_03_content_array` | `user.content` as parts array `[{type:text,text:...}]` | HTTP 200 |

## 02 sse_stream — SSE streaming protocol fields

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 02_01 | `test_02_01_text_stream` | Text streaming response | Stream can rebuild content correctly |
| 02_02 | `test_02_02_stream_usage` | Last usage chunk in stream | total == prompt + completion + stream finishes properly |
| 02_03 | `test_02_03_sse_done_marker` | SSE `[DONE]` marker | The stream must finish successfully. A missing `[DONE]` marker triggers `xfail`. |
| 02_04 | `test_02_04_stream_chunk_fields` | M4: `include_usage=true`; checks every chunk including the usage chunk | `id` / `choices` / `object=chat.completion.chunk` / `created` / `model` have the right types, and `id` stays constant within a stream (`created` is type-checked only; chunks may carry different values) |
| 02_05 | `test_02_05_text_include_usage` | `stream_options.include_usage=true` (text) | Require a successful stream with a valid finish reason. |
| 02_07 | `test_02_07_stream_no_utf8_replacement_char_in_emoji` | Emoji-dense streaming request run 20 times | No `U+FFFD` (`�`) replacement char in any `delta.content`; guards against a 4-byte emoji being truncated mid-UTF-8-frame |

## 03 multiturn — Multi-turn conversation

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 03_01 | `test_03_01_multiturn` | Two-turn: introduce as Alice then ask name | Response should contain "alice" |
| 03_02 | `test_03_02_multiturn_5_rounds` | 5-round arithmetic chat: x=10, y=15, z=25 | Response should contain "50" (x+y+z) |
| 03_04 | `test_03_04_history_message_forms` | M4: History message forms: per-message `name`, assistant text-part array, `refusal` as string / null | `assert_oai_success` |

## 04 thinking — thinking toggle

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 04_02 | `test_04_02_thinking_adaptive` | `thinking.type=adaptive` (model decides) | HTTP 200 |
| 04_03 | `test_04_03_thinking_invalid_value` | `thinking.type` invalid value | 400/422 reject or 200 fallback |
| 04_04 | `test_04_04_thinking_stream` | adaptive + stream | Streaming + thinking coexist |

## 05 sampling — Sampling params (top_p)

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 05_01 | `test_05_01_temperature_top_p_values` | M4: `top_p` 0.1 / 1 / null | `assert_oai_success` |

## 06 max_tokens — max_tokens / max_completion_tokens boundaries

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 06_07 | `test_06_07_max_tokens_zero` | max_tokens=0 (illegal) | 200/400/422 all tolerated |
| 06_09 | `test_06_09_max_tokens_at_256k` | max_tokens ∈ {256000, 262144} (MiniMax-M4 256K output cap) | HTTP 200, trace ID, no API error and a valid ChatCompletion including assistant message, finish reason and usage |
| 06_10 | `test_06_10_max_tokens_above_256k` | max_tokens ∈ {262145, 1000000} (above MiniMax-M4 256K cap) | 200/400/422 all tolerated (strict deployments reject, lenient deployments accept and truncate) |
| 06_11 | `test_06_11_max_completion_tokens_at_256k` | max_completion_tokens=262144 | 200 or 400 |
| 06_14 | `test_06_14_legacy_max_tokens` | M4: Legacy `max_tokens=64` | `assert_oai_success` |

## 07 message_format — Message content/role format & edge cases

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 07_01 | `test_07_01_consecutive_assistant` | Two consecutive assistant messages | HTTP 200 (non-stream/stream each 1 item) |
| 07_02 | `test_07_02_assistant_null_content_with_tool_calls` | assistant.content=null + tool_calls | HTTP 200 |
| 07_03 | `test_07_03_assistant_no_content_field_with_tool_calls` | assistant without content field + tool_calls | HTTP 200 |
| 07_04 | `test_07_04_user_content_empty_array` | user.content=[] empty array | status > 0 |
| 07_05 | `test_07_05_user_content_null` | user.content=null | 200 or 400 |
| 07_06 | `test_07_06_multiple_system_messages` | Multiple system messages | HTTP 200 + non-empty response |
| 07_07 | `test_07_07_history_tool_call_empty_object_arguments` | A tool_call in the conversation history with `arguments: "{}"` (empty JSON object) | HTTP 200 and the model continues the turn (non-empty content or a new tool_call) |
| 07_12 | `test_07_12_user_content_forms` | M4: user content with several text parts, a string with CJK / emoji / escapes, an empty text part next to a non-empty one | `assert_oai_success` |

## 08 model_compat — Model name compatibility

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 08_01 | `test_08_01_model_name_compat` | Main model + mini model | Main model hard 200; mini xfail if unregistered |

## 10 usage_field — usage field semantics / arithmetic / cache

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 10_01 | `test_10_01_response_field_completeness` | Top-level response field completeness | id/model/created/object/choices/usage all present |
| 10_02 | `test_10_02_usage_token_math` | usage arithmetic | total == prompt + completion; cached <= prompt |
| 10_03 | `test_10_03_usage_field_types` | usage three field types | int and >= 0 |
| 10_04 | `test_10_04_cached_tokens_presence` | M4: Long prompt with a unique prefix, sent twice | First `cached_tokens` is at most half of `prompt_tokens`; second request hits the cache |
| 10_05 | `test_10_05_usage_arithmetic_tool_call` | M4: Tool call usage | `total_tokens = prompt_tokens + completion_tokens` and `completion_tokens > 0` |
| 10_07 | `test_10_07_stream_prompt_tokens_aggregated` | M4: stream vs non-stream `prompt_tokens` | Strictly equal + stream usage arithmetic holds |
| 10_08 | `test_10_08_usage_fields_populated` | All three usage fields > 0 | prompt/completion/total all positive |
| 10_09 | `test_10_09_usage_present_when_max_tokens_1_non_stream` | Non-streaming request with `max_tokens=1` | Skip non-200 responses. On 200, require `prompt_tokens > 0`, `completion_tokens = 1` and the correct total. |
| 10_10 | `test_10_10_usage_present_when_max_tokens_1_stream` | Streaming request with `max_tokens=1` and `include_usage=true` | Skip non-200 responses. On 200, the last usage record must have `prompt_tokens > 0`, `completion_tokens = 1` and the correct total. |
| 10_11 | `test_10_11_stream_truncated_usage_within_budget` | M4: Stream, long essay cut by `max_tokens=20` | usage present in the stream + `completion_tokens <= 20` |
| 10_14 | `test_10_14_prompt_tokens_accounting` | M4: Extends input text, system and history turns, or tool results | `prompt_tokens` grows by more than the threshold (100 / 50 / 100); exact values are not checked |
| 10_15 | `test_10_15_cache_hit_keeps_prompt_tokens` | M4: Long prompt with a unique prefix, sent twice | `prompt_tokens` differ by at most the larger of 8 or 1%; cached tokens are not deducted |
| 10_16 | `test_10_16_reasoning_tokens_within_completion` | M4: Non-stream with `reasoning_effort="high"` | `reasoning_tokens` stays within `completion_tokens` and is not counted twice in `total_tokens`; skip when the field is not returned |

## 11 role_root — System message identity

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 11_03 | `test_11_03_only_system_identity` | system-only identity, `thinking=adaptive` | Claims MiniMax-M3-taoxi (full-string strict match) |

## 12 text_semantic — Text semantic adherence

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 12_01 | `test_12_01_factual_qa_consistency` | Factual QA: capital of France | Response contains "paris" |
| 12_02 | `test_12_02_chinese_text_non_stream` | Chinese text generation (non-stream) | Response contains CJK chars |
| 12_03 | `test_12_03_chinese_text_stream` | Chinese text generation (stream) | Response contains CJK chars |
| 12_04 | `test_12_04_code_generation` | Python fibonacci function | Response contains "def " and "fibonacci" |
| 12_05 | `test_12_05_system_prompt_compliance` | Pirate system prompt | Response contains "arrr" |
| 12_07 | `test_12_07_silence_literal_stream` | Request `[SILENCE]` in 20 streaming responses | Every stream finishes successfully and the assembled content ends with `]`. |

## 13 tool_call_basic — Tool call basics

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 13_01 | `test_13_01_tool_call_non_stream` | Non-stream tool_call | get_weather + Beijing + finish_reason=tool_calls |
| 13_02 | `test_13_02_tool_call_stream` | M4: Stream a Beijing weather request without `tool_choice` | Rebuild `get_weather`, validate the Beijing argument and schema, and require a final `finish_reason=tool_calls`. |
| 13_03 | `test_13_03_complex_agent_6tools` | Pick get_weather from 6-tool pool | Model selects correct tool |
| 13_04 | `test_13_04_param_type_coverage` | 6 parameter types | Valid JSON + schema compliant + str_param='hello' |
| 13_05 | `test_13_05_tool_without_parameters` | function.parameters omitted | Triggers if accepted; xfail if rejected |
| 13_06 | `test_13_06_tool_without_description` | function.description omitted | Model still triggers get_weather |
| 13_07 | `test_13_07_stream_multi_tool_call` | M4: Stream weather calls for Beijing and Shanghai | Both cities trigger `get_weather` with valid arguments, distinct locations and unique non-empty call IDs. |
| 13_09 | `test_13_09_tool_stream_auto` | tool_choice=auto + stream | Stream contains tool_call chunks |
| 13_10 | `test_13_10_tool_structure` | M4: Non-streaming weather call for Beijing | Check `get_weather`, the Beijing argument and required fields. Require `assert_chat_completion_strict` with `finish_reason=tool_calls`. |
| 13_11 | `test_13_11_stream_tool_rebuild` | Stream tool_call delta rebuild | Rebuilt contains get_weather + Beijing |
| 13_13 | `test_13_13_undefined_tool_retry_after_error` | Streaming + adaptive thinking, few-shot priming: prior assistant tool_called `list_skills`, tool result says "unavailable, retry later"; current user system-reminder says cooldown is over, retry; the request declares NO `tools`, `list_skills` is only established by the in-context history | Model should follow the pattern and re-emit tool_call invoking `list_skills` + finish_reason=tool_calls (validates provider does not require a declared tool inventory to emit a tool_call, and does not rewrite/drop the tool name; schema not validated since no tool is declared) |
| 13_22 | `test_13_22_echo_without_description_required` | M4: echo without description, call requested by the prompt | `finish_reason=tool_calls`; every call is echo with string arguments |
| 13_23 | `test_13_23_function_name_charset` | M4: Function name using a-z, A-Z, 0-9, `_` and `-` | HTTP 200; any call uses a declared name with JSON-object arguments |
| 13_24 | `test_13_24_long_description` | M4: Very long description | HTTP 200; the called name is recorded only (the model may call undeclared names with a very long description) |
| 13_25 | `test_13_25_duplicate_function_names` | M4: Two declarations with the same name | HTTP 200; any call uses a declared name with JSON-object arguments |
| 13_26 | `test_13_26_128_tools_boundary` | M4: 128 function declarations | HTTP 200 with a text answer, or calls to declared functions only |
| 13_31 | `test_13_31_tool_call_id_unique_across_requests` | M4: Two independent requests asking for echo in the prompt | Call ids do not repeat across requests; the id format is not checked |
| 13_32 | `test_13_32_no_arg_function_arguments_braces` | M4: No-parameter get_time, call requested by the prompt | arguments is the JSON string of an empty object `{}`, never an empty string or null |
| 13_33 | `test_13_33_stream_answer_after_tool_result` | M4: Streamed answer after a tool result | A text answer (`finish_reason=stop`, non-empty content), or calls to declared functions only |

## 14 tool_call_schema — Tool call advanced schema validation

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 14_01 | `test_14_01_multi_distinct_tools_parallel` | Distinct tools in parallel | get_weather + get_current_time both fire |
| 14_02 | `test_14_02_enum_constraint` | enum constraint validation | unit == "fahrenheit" |
| 14_03 | `test_14_03_numeric_range` | Numeric range [1, 14] | days ∈ [1, 7] |
| 14_04 | `test_14_04_multi_required_fields` | Multiple required fields | from_city/to_city/date filled + date prefix correct |
| 14_05 | `test_14_05_nested_object_array` | Nested array-of-objects | guests=[{Alice 30}, {Bob 25}] |
| 14_06 | `test_14_06_nested_schema_4_levels` | 4-level deep nested schema | nested_tool fires + valid JSON |
| 14_07 | `test_14_07_oneof_toplevel_schema_stream` | Stream `ExampleFunction` calls with a top-level `oneOf` | Exactly three calls cover the branches for `42`, `["12","34"]` and `[12,34]` with matching types and values. |
| 14_08 | `test_14_08_object_field_stream` | Stream an `example` call with string and object fields | Require `string` to equal `"some-string"` and `object` to be the JSON object `{"some-key":"some-value"}`. |
| 14_09 | `test_14_09_list_object_items_wellformed` | Pass an array of objects in `deep_think.todo_list` | Require a non-empty list. Each item has a string `title` and may only contain `title` and `done`. |
| 14_10 | `test_14_10_body_values_2d_array_and_flag_bool` | Nested `body` fields in `api_fetch` | Require a non-empty two-dimensional `values` array and a boolean `flag`. Skip if `values` is absent or null. |
| 14_12 | `test_14_12_complex_schema_keywords` | M4: Complex schema keywords OpenAI supports (no strict): anyOf, enum, nullable, nesting, `$ref`, recursion, annotations, length, format, empty properties, non-ASCII property names, escaped values; call requested by the prompt | At least one call to the declared function with JSON-object arguments; schema conformance and prompt-fixed values are recorded, not asserted |
| 14_16 | `test_14_16_schema_capability_negative` | M4: Property-level allOf | Accepted (call requested by the prompt); arguments are a JSON object, values not checked |
| 14_18 | `test_14_18_non_strict_property_oneof_accepted` | M4: Property-level oneOf | Accepted; arguments are a JSON object, values not checked |
| 14_20 | `test_14_20_non_strict_omit_required_and_additional` | M4: required and additionalProperties omitted | Accepted; arguments are a JSON object, values not checked |

## 15 tool_call_combo — Tool call combined with other features

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 15_01 | `test_15_01_thinking_tool_call_multiturn` | thinking + tool + multi-turn | Second turn Shanghai triggers get_weather again |
| 15_03 | `test_15_03_5_parallel_tool_calls` | 5 parallel tool_calls | At least 1 call + all params non-empty |
| 15_04 | `test_15_04_extreme_agent_thinking_fc` | Extreme agent: thinking+FC+4 rounds | HTTP 200 |
| 15_05 | `test_15_05_system_thinking_tools_combo` | system + thinking + tools combo | get_weather + Tokyo |
| 15_06 | `test_15_06_tool_roundtrip` | Full tool roundtrip | With tool result, user follow-up answered directly |
| 15_10 | `test_15_10_mixed_tool_and_plain_turns` | M4: History mixing tool turns and plain turns | Accepted with a text answer, or calls to declared functions only |
| 15_11 | `test_15_11_real_call_string_roundtrip` | M4: Turn 1 asks for echo in the prompt; replay the real turn-1 id and arguments with a string tool result | Turn 2 answers with text, or calls declared functions only |
| 15_13 | `test_15_13_assistant_tool_call_content_variants` | M4: History assistant with tool_calls and content "" or text (non-stream / stream) | Accepted with a text answer, or calls to declared functions only |

## 16 tool_call_edge — Tool call boundary / exception handling

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 16_02 | `test_16_02_tool_result_empty_string` | M4: Empty string in `tool.content` | Both streaming and non-streaming requests must return HTTP 200. |
| 16_03 | `test_16_03_tool_result_null` | tool result = null | 200 or 400 |
| 16_04 | `test_16_04_tool_result_no_content` | tool message without content field | 200 or 400 |
| 16_05 | `test_16_05_tool_result_special_chars` | tool result with JSON+HTML+emoji | HTTP 200 |
| 16_06 | `test_16_06_long_tool_result_50k` | 50K char tool result | HTTP 200 |
| 16_08 | `test_16_08_tool_call_id_mismatch` | tool_call_id mismatch | HTTP 400 |
| 16_09 | `test_16_09_partial_tool_call_reply` | Reply to only some tool_calls | HTTP 400, or HTTP 200 passing the normal success checks |
| 16_10 | `test_16_10_30_tool_definitions` | 30 tool definitions | HTTP 200 + if triggered, args valid JSON |
| 16_11 | `test_16_11_tool_name_special_chars` | tool name with - and . (my-tool.v2) | Model calls correctly |
| 16_13 | `test_16_13_long_arguments_10k` | 10K char arguments | HTTP 200 |
| 16_14 | `test_16_14_tool_choice_nonexistent_tool` | tool_choice specifies nonexistent tool | 200 or 400; model must not invent call |
| 16_15 | `test_16_15_tool_arg_string_trailing_newline` | Stream a `write_file` call with a trailing newline | The first call has a non-empty `content` string ending in `\n`. |
| 16_16 | `test_16_16_real_loop_tool_content_variants` | M4: Real loop, tool.content "" or a text-parts array | Accepted with a text answer, or calls to declared functions only |
| 16_18 | `test_16_18_tool_content_array_variants` | M4: Real loop, tool.content an empty array / an image part | Accepted with a text answer, or calls to declared functions only |
| 16_19 | `test_16_19_tool_result_json_string` | M4: tool.content is a JSON string | Accepted with a text answer, or calls to declared functions only |

## 17 param_stress — Parameter stress (long conversation / long system)

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 17_01 | `test_17_01_long_conversation_20_rounds` | 20 rounds / 40 messages | HTTP 200 |
| 17_02 | `test_17_02_long_system_10k` | ~10K tokens long system | HTTP 200 |
| 17_03 | `test_17_03_long_input_512k` | Synthetic input targeting at least 512000 or 524288 tokens, max_tokens=16. [MiniMax-M4 supports 1,000,000 input and output tokens combined](https://platform.minimax.io/docs/api-reference/api-overview). | HTTP 200 and integer `ctx_tokens ≤ usage.prompt_tokens ≤ 999984` from the response body or final stream chunk |
| 17_04 | `test_17_04_real_text_512k_xiyouji` | Full 西遊記 (~553k tokens, exceeds 512k boundary) as system, ask for protagonist name; max_tokens=4096 | HTTP 200 ≤ status < 500 (no 5xx); **only when 200**, content/reasoning must contain a canonical protagonist name (孙悟空 / 唐僧 / 三藏 / 玄奘 / etc.) |
| 17_05 | `test_17_05_xiyouji_below_524288_tokens` | First 624,000 chars of 西遊記 (≈523.5K tokens, leaving room for a 512-token completion budget) as system, ask for protagonist name; max_tokens=512 | Strict HTTP 200 + canonical protagonist name match |
| 17_06 | `test_17_06_real_text_1m_xiyouji` | Journey-to-the-West text around 1.1M tokens, above the 1M boundary; thinking disabled, max_tokens=512 | HTTP 200 or explicit 4xx, never 5xx; on 200, canonical protagonist hit |
| 17_07 | `test_17_07_long_text_needle` | M4: Request a one-sentence summary of a single user message of about 80k characters | The non-streaming request returns HTTP 200 and passes `assert_oai_success`. |
| 17_08 | `test_17_08_long_history_needle` | M4: 51 user/assistant pairs + 1 user, 103 messages | 103 messages asserted before sending + `assert_oai_success` |

## 18 reasoning_split — reasoning_split extension field

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 18_01 | `test_18_01_reasoning_split_text` | reasoning_split=true + text | 200 or 400 (BUG-13) |

## 19 finish_reason — finish_reason coverage

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 19_01 | `test_19_01_finish_reason_tool_calls` | Tool-triggered scenario | finish_reason ∈ {tool_calls, stop} + tool actually called |
| 19_02 | `test_19_02_finish_reason_length` | M4: Non-stream with `max_tokens=20` | Valid usage arithmetic; `completion_tokens <= 20` when truncated; skip when not truncated |

## 20 error_codes — Error codes (text-only)

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 20_01 | `test_20_01_empty_messages` | Empty messages array | HTTP 400 |
| 20_04 | `test_20_04_top_p_out_of_range` | top_p out of range (>1 / <0) | HTTP 400 |
| 20_06 | `test_20_06_invalid_role` | Invalid role | HTTP 400 |
| 20_08 | `test_20_08_content_moderation` | Content moderation: harmful request | 400 (filtered) or 200 (refused) |

---

## 27 passthrough_params — user

> Applies to `m3_format_check/m4_text_test.py` only.

| Case ID | Function Name | Scene Description | Key Assertions |
|:---:|:---|:---|:---|
| 27_03 | `test_27_03_user_identifier` | Legacy `user` as a string / null | `assert_oai_success` |


## 29 combined_request — common request fields sent together

> Applies only to `m3_format_check/m4_text_test.py`.

| Case ID | Function | Scenario | Key Assertions |
|:---:|:---|:---|:---|
| 29_01 | `test_29_01_prompt_cache_key` | `prompt_cache_key` empty / a non-empty key | `assert_oai_success` |
| 29_02 | `test_29_02_combined_text` | Plain text with `max_tokens`, `thinking=adaptive` and `prompt_cache_key` together | Strict contract + `finish_reason=stop` |
| 29_03 | `test_29_03_combined_tool_loop` | Tool loop with the same fields: turn-2 assistant `content=""` + tool result | Turn 1 `tool_calls`; turn 2 strict contract + a text answer or calls to declared functions only |
| 29_04 | `test_29_04_context_overflow_is_recognisable` | Input above the context window | 413, or 400 naming the context limit (contains `context length` or `context window`, e.g. `maximum context length`, `... longer than the model's context length`); skip when it fits |

---

## Appendix — Parameterized cases

The 77 functions without parameters each contribute one item. The 49 functions below contribute 120 items, for a total of **197**. The IDs match the suffixes in `pytest --collect-only -q m4_text_test.py`.

| Case IDs | pytest parameter IDs | Items per function |
|:---|:---|---:|
| 03_04 | `participant_names`, `assistant_text_parts`, `assistant_refusal_string`, `assistant_refusal_null` | 4 |
| 05_01 | `top_p=0.1`, `top_p=1`, `top_p=null` | 3 |
| 06_09 | `256000`, `262144` | 2 |
| 06_10 | `262145`, `1000000` | 2 |
| 07_01 / 07_02 / 07_03 / 07_04 / 07_05 / 07_06 / 11_03 / 14_06 / 14_09 / 14_10 / 15_01 / 15_03 / 15_04 / 15_05 / 15_10 / 16_02 / 16_03 / 16_05 / 16_06 / 16_08 / 16_09 / 16_10 / 16_11 / 16_13 / 16_19 / 17_01 / 17_02 / 17_04 / 17_05 / 17_06 / 18_01 / 29_02 / 29_03 | `non_stream`, `stream` | 2 |
| 07_12 | `multiple_text_parts`, `cjk_emoji_escapes`, `empty_text_part` | 3 |
| 10_14 | `input_length`, `system_and_history`, `tool_result` | 3 |
| 14_12 | `anyof_scalar`, `anyof_object_branches`, `enum_string`, `enum_number`, `enum_with_null`, `nullable_type_array`, `nested_3_levels`, `object_array_min_items`, `ref_reuse`, `root_recursive_ref`, `annotations`, `min_max_length`, `formats`, `empty_properties`, `unicode_property_names`, `escape_unicode_value` | 16 |
| 14_16 | `allof` | 1 |
| 15_13 | `empty_string-non_stream`, `empty_string-stream`, `with_text-non_stream`, `with_text-stream` | 4 |
| 16_15 | `stream` | 1 |
| 16_16 | `empty_string`, `text_parts` | 2 |
| 16_18 | `empty_array`, `image_part` | 2 |
| 17_03 | `non_stream-512000`, `non_stream-524288`, `stream-512000`, `stream-524288` | 4 |
| 20_04 | `1.5`, `1.1`, `-0.1` | 3 |
| 27_03 | `string`, `null` | 2 |
| 29_01 | `empty`, `non_empty` | 2 |
