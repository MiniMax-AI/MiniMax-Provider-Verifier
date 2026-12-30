# M4 文本模态格式校验 case 清单

> 对应文件:`m3_format_check/m4_text_test.py`
> 场景说明以 `M4:` 开头的行对应 M4 套件相对基础 M3 套件新增或加严的用例。
> `M4:` 行用到的严格断言(`helpers.py`)在一次响应上检查全部规则,并把所有违规项一起报出:
> - `assert_chat_completion_strict`:单个 JSON 对象,`object=chat.completion`、`created` 为整数;`choices` 非空且 `index` 为互不相同的整数;assistant 消息 `content` 为字符串或 null(省略 `content` 键按 null 处理);`finish_reason` 取值合法;`tool_calls` 为空/null 或非空列表,元素带 `id` / `type=function` / `function{name, arguments:字符串}`(允许整数 `index`,其他多余字段不判),id 互不相同;usage 算术成立。
> - 流式的 `assert_sse_stream_strict` 见 `m4_stream_cases.md`。
> 命名规范:`test_<模块编号>_<模块内顺序编号>_<场景说明>`
> **21 个模块** · **126 个测试函数** · **197 个 pytest 测试项**

## 模块总览

| 模块编号 | 模块名 | 主题 | 函数数 |
|:---:|:---|:---|:---:|
| 01 | basic_text | 基础文本对话(非流式) | 3 |
| 02 | sse_stream | SSE 流式协议字段 | 6 |
| 03 | multiturn | 多轮对话 | 3 |
| 04 | thinking | thinking 思考开关 | 3 |
| 05 | sampling | 采样参数(top_p) | 1 |
| 06 | max_tokens | max_tokens / max_completion_tokens 边界 | 5 |
| 07 | message_format | message 内容/角色格式与边界 | 8 |
| 08 | model_compat | 模型名兼容性 | 1 |
| 10 | usage_field | usage 字段语义/算术/cache | 13 |
| 11 | role_root | 系统消息身份遵循 | 1 |
| 12 | text_semantic | 文本语义遵循 | 6 |
| 13 | tool_call_basic | 工具调用基础 | 19 |
| 14 | tool_call_schema | 工具调用 schema 高级校验 | 14 |
| 15 | tool_call_combo | 工具调用与其他特性组合 | 8 |
| 16 | tool_call_edge | 工具调用边界 / 异常处理 | 15 |
| 17 | param_stress | 参数压力(长对话/长 system) | 8 |
| 18 | reasoning_split | reasoning_split 扩展字段 | 1 |
| 19 | finish_reason | finish_reason 覆盖 | 2 |
| 20 | error_codes | 错误码(纯文本) | 4 |
| 27 | passthrough_params | 旧字段 `user` | 1 |
| 29 | combined_request | 常见请求字段组合 | 4 |

---

## 01 basic_text — 基础文本对话(非流式)

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 01_01 | `test_01_01_text_non_stream` | M4: 非流式基础文本对话,未声明 tools | `assert_chat_completion_strict` + `finish_reason=stop` + 正文非空 + 无工具调用 + `prompt_tokens_details` 缺省或为对象 |
| 01_02 | `test_01_02_content_string` | `user.content` 为纯字符串 | HTTP 200 |
| 01_03 | `test_01_03_content_array` | `user.content` 为 parts 数组 `[{type:text,text:...}]` | HTTP 200 |

## 02 sse_stream — SSE 流式协议字段

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 02_01 | `test_02_01_text_stream` | 文本流式回复 | 流可正常 rebuild content |
| 02_02 | `test_02_02_stream_usage` | 流式末尾 usage chunk | total == prompt + completion + 流式正常完结 |
| 02_03 | `test_02_03_sse_done_marker` | SSE 结束标记 `[DONE]` | 流须正常结束，缺少 `[DONE]` 标记时记为 `xfail`。 |
| 02_04 | `test_02_04_stream_chunk_fields` | M4: `include_usage=true`,遍历含 usage 尾块在内的全部 chunk | `id` / `choices` / `object=chat.completion.chunk` / `created` / `model` 类型正确,且同一条流内 `id` 不变(`created` 只校验类型,不要求各 chunk 相同) |
| 02_05 | `test_02_05_text_include_usage` | `stream_options.include_usage=true` 文本场景 | 流须正常结束并返回合法的 `finish_reason`。 |
| 02_07 | `test_02_07_stream_no_utf8_replacement_char_in_emoji` | 高密度 emoji 流式请求连续执行 20 次 | 任意 `delta.content` 中都不出现 `U+FFFD`（`�`）替换字符;防止四字节 emoji 被 UTF-8 分帧从中间截断 |

## 03 multiturn — 多轮对话

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 03_01 | `test_03_01_multiturn` | 两轮对话:自报 Alice 后问名字 | 响应应含 "alice" |
| 03_02 | `test_03_02_multiturn_5_rounds` | 5 轮算术对话 x=10, y=15, z=25 | 响应应含 "50"(x+y+z) |
| 03_04 | `test_03_04_history_message_forms` | M4: 历史消息形态:同角色不同 `name`、assistant 文本数组、`refusal` 为字符串 / null | `assert_oai_success` |

## 04 thinking — thinking 思考开关

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 04_02 | `test_04_02_thinking_adaptive` | `thinking.type=adaptive`(模型自决) | HTTP 200 |
| 04_03 | `test_04_03_thinking_invalid_value` | `thinking.type` 非法值 | 400/422 拒绝或 200 回落 |
| 04_04 | `test_04_04_thinking_stream` | adaptive + 流式 | 流式 + 思考共存可用 |

## 05 sampling — 采样参数(top_p)

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 05_01 | `test_05_01_temperature_top_p_values` | M4: `top_p` 0.1 / 1 / null | `assert_oai_success` |

## 06 max_tokens — max_tokens / max_completion_tokens 边界

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 06_07 | `test_06_07_max_tokens_zero` | max_tokens=0(非法值) | 200/400/422 都容忍 |
| 06_09 | `test_06_09_max_tokens_at_256k` | max_tokens ∈ {256000, 262144}(MiniMax-M4 输出上限 256K) | HTTP 200，有 trace ID，无业务错误，ChatCompletion 结构合法（含 assistant 消息、结束原因和 usage） |
| 06_10 | `test_06_10_max_tokens_above_256k` | max_tokens ∈ {262145, 1000000}(超过 MiniMax-M4 256K 上限) | 200/400/422 都容忍(严格部署拒,宽松部署接受截断) |
| 06_11 | `test_06_11_max_completion_tokens_at_256k` | max_completion_tokens=262144 | 200 或 400 |
| 06_14 | `test_06_14_legacy_max_tokens` | M4: 旧字段 `max_tokens=64` | `assert_oai_success` |

## 07 message_format — 消息内容/角色格式与边界

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 07_01 | `test_07_01_consecutive_assistant` | 连续两条 assistant 消息 | HTTP 200(非流式/流式各 1 item) |
| 07_02 | `test_07_02_assistant_null_content_with_tool_calls` | assistant.content=null + tool_calls | HTTP 200 |
| 07_03 | `test_07_03_assistant_no_content_field_with_tool_calls` | assistant 省略 content 字段 + tool_calls | HTTP 200 |
| 07_04 | `test_07_04_user_content_empty_array` | user.content=[] 空数组 | status > 0 |
| 07_05 | `test_07_05_user_content_null` | user.content=null | 200 或 400 |
| 07_06 | `test_07_06_multiple_system_messages` | 多条 system 消息 | HTTP 200 + 非空响应 |
| 07_07 | `test_07_07_history_tool_call_empty_object_arguments` | 对话历史中工具调用的 arguments 为 `"{}"`（空 JSON 对象） | HTTP 200 且模型正常续接（产出非空 content 或新的 tool_call） |
| 07_12 | `test_07_12_user_content_forms` | M4: user 多个 text part、含中文 / emoji / 转义的字符串、空 text part 与非空并存 | `assert_oai_success` |

## 08 model_compat — 模型名兼容性

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 08_01 | `test_08_01_model_name_compat` | 主模型 + mini 模型 | 主模型硬断言 200;mini 未注册 xfail |

## 10 usage_field — usage 字段语义/算术/cache

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 10_01 | `test_10_01_response_field_completeness` | Response 顶层字段完整性 | id/model/created/object/choices/usage 等都存在 |
| 10_02 | `test_10_02_usage_token_math` | usage 算术 | total == prompt + completion;cached <= prompt |
| 10_03 | `test_10_03_usage_field_types` | usage 三字段类型 | int 且 >= 0 |
| 10_04 | `test_10_04_cached_tokens_presence` | M4: 唯一前缀的长 prompt 跑两次 | 第一次 `cached_tokens` 不超过 `prompt_tokens` 的一半,第二次命中缓存 |
| 10_05 | `test_10_05_usage_arithmetic_tool_call` | M4: 工具调用的 usage | `total_tokens = prompt_tokens + completion_tokens` 且 `completion_tokens > 0` |
| 10_07 | `test_10_07_stream_prompt_tokens_aggregated` | M4: 流式与非流式 `prompt_tokens` 对比 | 两者严格相等 + 流式 usage 算术成立 |
| 10_08 | `test_10_08_usage_fields_populated` | usage 三字段都 > 0 | prompt/completion/total 均正数 |
| 10_09 | `test_10_09_usage_present_when_max_tokens_1_non_stream` | 非流式请求，`max_tokens=1` | 非 200 跳过。200 时要求 `prompt_tokens > 0`、`completion_tokens = 1`，总数为两者之和 |
| 10_10 | `test_10_10_usage_present_when_max_tokens_1_stream` | 流式请求，`max_tokens=1` 且 `include_usage=true` | 非 200 跳过。200 时最后一份 usage 需满足 `prompt_tokens > 0`、`completion_tokens = 1`，总数为两者之和 |
| 10_11 | `test_10_11_stream_truncated_usage_within_budget` | M4: 流式,`max_tokens=20` 截断长文 | 流中有 usage + `completion_tokens <= 20` |
| 10_14 | `test_10_14_prompt_tokens_accounting` | M4: 分别加长输入文本、system 与历史轮次、工具结果 | `prompt_tokens` 增量超过阈值(100 / 50 / 100),不校验精确值 |
| 10_15 | `test_10_15_cache_hit_keeps_prompt_tokens` | M4: 唯一前缀的长 prompt 跑两次 | 两次 `prompt_tokens` 差值不超过 8 或 1% 中的较大者,缓存不从 `prompt_tokens` 扣除 |
| 10_16 | `test_10_16_reasoning_tokens_within_completion` | M4: 非流式,`reasoning_effort="high"` | `reasoning_tokens` 不超过 `completion_tokens`,且不重复计入 `total_tokens`;未返回该字段时 skip |

## 11 role_root — 系统消息身份遵循

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 11_03 | `test_11_03_only_system_identity` | 仅 system 写身份,`thinking=adaptive` | 自称 MiniMax-M3-taoxi(整串严格匹配) |

## 12 text_semantic — 文本语义遵循

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 12_01 | `test_12_01_factual_qa_consistency` | 常识问答:法国首都 | 响应含 "paris" |
| 12_02 | `test_12_02_chinese_text_non_stream` | 中文文本生成(非流式) | 响应含 CJK 字符 |
| 12_03 | `test_12_03_chinese_text_stream` | 中文文本生成(流式) | 响应含 CJK 字符 |
| 12_04 | `test_12_04_code_generation` | Python fibonacci 函数 | 响应含 "def " 和 "fibonacci" |
| 12_05 | `test_12_05_system_prompt_compliance` | 海盗系统提示 | 响应含 "arrr" |
| 12_07 | `test_12_07_silence_literal_stream` | 连续 20 次流式请求，要求回复 `[SILENCE]` | 每次流正常结束，拼接后的正文以 `]` 结尾 |

## 13 tool_call_basic — 工具调用基础

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 13_01 | `test_13_01_tool_call_non_stream` | 非流式 tool_call | get_weather + Beijing + finish_reason=tool_calls |
| 13_02 | `test_13_02_tool_call_stream` | M4: 流式请求北京天气，省略 `tool_choice` | 重建 `get_weather` 调用，校验北京参数和 schema，最后的 `finish_reason=tool_calls` |
| 13_03 | `test_13_03_complex_agent_6tools` | 6 工具池里选 get_weather | 模型选对工具 |
| 13_04 | `test_13_04_param_type_coverage` | 6 种参数类型覆盖 | 合法 JSON + 符合 schema + str_param='hello' |
| 13_05 | `test_13_05_tool_without_parameters` | function.parameters 省略 | 接受则触发;拒绝则 xfail |
| 13_06 | `test_13_06_tool_without_description` | function.description 省略 | 模型应仍能触发 get_weather |
| 13_07 | `test_13_07_stream_multi_tool_call` | M4: 流式请求北京和上海天气 | 两地均有 `get_weather` 调用，参数符合 schema，调用 ID 非空且唯一，地点互不重复 |
| 13_09 | `test_13_09_tool_stream_auto` | tool_choice=auto + 流式 | 流中含 tool_call chunk |
| 13_10 | `test_13_10_tool_structure` | M4: 非流式北京天气工具调用 | 校验 `get_weather`、北京参数和必填字段，并通过 `assert_chat_completion_strict`，要求 `finish_reason=tool_calls` |
| 13_11 | `test_13_11_stream_tool_rebuild` | 流式 tool_call delta 重建 | rebuild 后含 get_weather + Beijing |
| 13_13 | `test_13_13_undefined_tool_retry_after_error` | 流式 + adaptive thinking，few-shot 引导:上一轮 assistant 已 tool_call list_skills，tool 回灌“暂不可用，稍后重试”，本轮 user system-reminder 冷却结束重试；请求不带任何 tools 定义，list_skills 仅由上下文建立 | 模型应延续 pattern 重新输出 tool_call 调 list_skills + finish_reason=tool_calls（校验 provider 不依赖 tools 声明即可输出 tool_call，且不重写/丢弃工具名；因请求未声明工具，故不校验 schema） |
| 13_22 | `test_13_22_echo_without_description_required` | M4: echo 省略 description,由提示词要求调用 | `finish_reason=tool_calls`,每个调用都是 echo,arguments 为字符串 |
| 13_23 | `test_13_23_function_name_charset` | M4: 函数名含 a-z、A-Z、0-9、`_`、`-` | HTTP 200;若调用工具,函数名已声明、arguments 为 JSON 对象 |
| 13_24 | `test_13_24_long_description` | M4: description 超长 | HTTP 200;调用的函数名只记录(超长描述下模型可能调用未声明的函数名) |
| 13_25 | `test_13_25_duplicate_function_names` | M4: 两个同名函数声明 | HTTP 200;若调用工具,函数名已声明、arguments 为 JSON 对象 |
| 13_26 | `test_13_26_128_tools_boundary` | M4: 声明 128 个函数 | HTTP 200,返回文本,或只调用已声明的函数 |
| 13_31 | `test_13_31_tool_call_id_unique_across_requests` | M4: 两次独立请求,由提示词要求调用 echo | 调用 id 跨请求不重复,不校验格式 |
| 13_32 | `test_13_32_no_arg_function_arguments_braces` | M4: 无参函数 get_time,由提示词要求调用 | arguments 是空对象的 JSON 字符串 `{}`,不是空串或 null |
| 13_33 | `test_13_33_stream_answer_after_tool_result` | M4: 工具结果回填后流式作答 | 返回文本(`finish_reason=stop`,正文非空),或只调用已声明的函数 |

## 14 tool_call_schema — 工具调用 schema 高级校验

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 14_01 | `test_14_01_multi_distinct_tools_parallel` | 不同工具同轮并行 | get_weather + get_current_time 都触发 |
| 14_02 | `test_14_02_enum_constraint` | enum 枚举校验 | unit == "fahrenheit" |
| 14_03 | `test_14_03_numeric_range` | 数值范围 [1, 14] | days ∈ [1, 7] |
| 14_04 | `test_14_04_multi_required_fields` | 多 required 字段 | from_city/to_city/date 都填 + date 前缀正确 |
| 14_05 | `test_14_05_nested_object_array` | 嵌套 array-of-objects | guests=[{Alice 30}, {Bob 25}] |
| 14_06 | `test_14_06_nested_schema_4_levels` | 4 层深嵌套 schema | nested_tool 触发 + 合法 JSON |
| 14_07 | `test_14_07_oneof_toplevel_schema_stream` | 流式调用 `ExampleFunction`，参数使用顶层 `oneOf` | 恰好调用三次，分别匹配 `42`、`["12","34"]` 和 `[12,34]`，类型和值均正确 |
| 14_08 | `test_14_08_object_field_stream` | 流式调用 `example`，同时传字符串和对象 | `string` 为 `"some-string"`，`object` 为 JSON 对象 `{"some-key":"some-value"}` |
| 14_09 | `test_14_09_list_object_items_wellformed` | `deep_think` 的 `todo_list` 为对象数组 | 列表非空，每项含字符串 `title`，仅允许 `title` 和 `done` 两个键 |
| 14_10 | `test_14_10_body_values_2d_array_and_flag_bool` | `api_fetch` 的嵌套 `body` 参数 | `values` 为非空二维数组，`flag` 为布尔值。`values` 缺失或为 null 时跳过 |
| 14_12 | `test_14_12_complex_schema_keywords` | M4: OpenAI 支持的复杂 schema 关键字(不带 strict):anyOf、enum、nullable、多层嵌套、`$ref`、递归、注解、长度、format、空 properties、中文属性名、转义值,由提示词要求调用 | 至少一个调用、函数名已声明、arguments 为 JSON 对象;schema 符合度和提示词指定取值只记录不判失败 |
| 14_16 | `test_14_16_schema_capability_negative` | M4: 属性级 allOf | 受理(由提示词要求调用);arguments 是 JSON 对象,不校验取值 |
| 14_18 | `test_14_18_non_strict_property_oneof_accepted` | M4: 属性级 oneOf | 受理;arguments 是 JSON 对象,不校验取值 |
| 14_20 | `test_14_20_non_strict_omit_required_and_additional` | M4: 省略 required 和 additionalProperties | 受理;arguments 是 JSON 对象,不校验取值 |

## 15 tool_call_combo — 工具调用与其他特性组合

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 15_01 | `test_15_01_thinking_tool_call_multiturn` | thinking + tool + 多轮 | 第二轮 Shanghai 再触发 get_weather |
| 15_03 | `test_15_03_5_parallel_tool_calls` | 5 个并行 tool_calls | 至少 1 个调用 + 所有 param 非空 |
| 15_04 | `test_15_04_extreme_agent_thinking_fc` | 极端 agent:thinking+FC+4 轮 | HTTP 200 |
| 15_05 | `test_15_05_system_thinking_tools_combo` | system + thinking + tools 三件套 | get_weather + Tokyo |
| 15_06 | `test_15_06_tool_roundtrip` | 完整 tool roundtrip | 已有 tool result 后用户提问直接回答 |
| 15_10 | `test_15_10_mixed_tool_and_plain_turns` | M4: 历史中工具轮和普通轮混合 | 受理;返回文本,或只调用已声明的函数 |
| 15_11 | `test_15_11_real_call_string_roundtrip` | M4: 第一轮由提示词要求调用 echo,用真实返回的 id 和 arguments 回填字符串结果 | 第二轮返回文本,或只调用已声明的函数 |
| 15_13 | `test_15_13_assistant_tool_call_content_variants` | M4: 历史 assistant 带 tool_calls,content 为空串 / 文字(非流式 / 流式) | 受理;返回文本,或只调用已声明的函数 |

## 16 tool_call_edge — 工具调用边界 / 异常处理

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 16_02 | `test_16_02_tool_result_empty_string` | M4: `tool.content` 为空字符串 | 流式和非流式请求均须返回 HTTP 200 |
| 16_03 | `test_16_03_tool_result_null` | tool result = null | 200 或 400 |
| 16_04 | `test_16_04_tool_result_no_content` | tool 消息没有 content 字段 | 200 或 400 |
| 16_05 | `test_16_05_tool_result_special_chars` | tool result 含 JSON+HTML+emoji | HTTP 200 |
| 16_06 | `test_16_06_long_tool_result_50k` | 50K 字符 tool result | HTTP 200 |
| 16_08 | `test_16_08_tool_call_id_mismatch` | tool_call_id 不匹配 | HTTP 400 |
| 16_09 | `test_16_09_partial_tool_call_reply` | 两 tool_calls 只回填一个 | HTTP 400,或 HTTP 200 且通过常规成功校验 |
| 16_10 | `test_16_10_30_tool_definitions` | 30 个 tool definitions | HTTP 200 + 若触发则 args 合法 JSON |
| 16_11 | `test_16_11_tool_name_special_chars` | tool name 含 - 和 . (my-tool.v2) | 模型应正确调用 |
| 16_13 | `test_16_13_long_arguments_10k` | 10K 字符的 arguments | HTTP 200 |
| 16_14 | `test_16_14_tool_choice_nonexistent_tool` | tool_choice 指定不存在的工具 | 200 或 400;模型不应捏造调用 |
| 16_15 | `test_16_15_tool_arg_string_trailing_newline` | 流式调用 `write_file`，字符串参数以换行符结尾 | 首个调用的 `content` 为非空字符串，保留末尾的 `\n` |
| 16_16 | `test_16_16_real_loop_tool_content_variants` | M4: 真实回填,tool.content 为空串 / text 数组 | 受理;返回文本,或只调用已声明的函数 |
| 16_18 | `test_16_18_tool_content_array_variants` | M4: 真实回填,tool.content 为空数组 / 含图片 part | 受理;返回文本,或只调用已声明的函数 |
| 16_19 | `test_16_19_tool_result_json_string` | M4: tool.content 是 JSON 字符串 | 受理;返回文本,或只调用已声明的函数 |

## 17 param_stress — 参数压力(长对话 / 长 system)

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 17_01 | `test_17_01_long_conversation_20_rounds` | 20 轮 / 40 条 message | HTTP 200 |
| 17_02 | `test_17_02_long_system_10k` | ~10K tokens 长 system | HTTP 200 |
| 17_03 | `test_17_03_long_input_512k` | 合成输入目标下限为 512000 或 524288 tokens，max_tokens=16。[MiniMax-M4 输入和输出合计上限为 1,000,000 tokens](https://platform.minimax.io/docs/api-reference/api-overview)。 | HTTP 200，从响应体或流式末尾数据块读取整数 `usage.prompt_tokens`，要求 `ctx_tokens ≤ usage.prompt_tokens ≤ 999984` |
| 17_04 | `test_17_04_real_text_512k_xiyouji` | 西游记全文(~553k tokens,超过 512k 边界)作 system,提问主角名;max_tokens=4096 | HTTP 200 ≤ status < 500(禁 5xx);**仅当 200** 时校验 content/reasoning 出现"孙悟空 / 唐僧 / 三藏 / 玄奘"等任一 canonical 名 |
| 17_05 | `test_17_05_xiyouji_below_524288_tokens` | 西游记前 624,000 chars(≈ 523.5K tokens,为 512 tokens 输出预算预留空间)作 system,提问主角名;max_tokens=512 | 严格 HTTP 200 + 命中 canonical 主角名 |
| 17_06 | `test_17_06_real_text_1m_xiyouji` | 约 1.1M tokens 的西游记长文本,超过 1M 上限;thinking disabled,max_tokens=512 | HTTP 200 或明确 4xx,禁 5xx;200 时命中 canonical 主角名 |
| 17_07 | `test_17_07_long_text_needle` | M4: 单条约 8 万字符的用户消息，要求用一句话总结 | 非流式请求返回 HTTP 200，并通过 `assert_oai_success` |
| 17_08 | `test_17_08_long_history_needle` | M4: 51 组 user/assistant + 1 条 user,共 103 条消息 | 发送前断言 103 条 + `assert_oai_success` |

## 18 reasoning_split — reasoning_split 扩展字段

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 18_01 | `test_18_01_reasoning_split_text` | reasoning_split=true + 文本 | 200 或 400(BUG-13) |

## 19 finish_reason — finish_reason 覆盖

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 19_01 | `test_19_01_finish_reason_tool_calls` | 有 tool 触发场景 | finish_reason ∈ {tool_calls, stop} + 工具确实被调 |
| 19_02 | `test_19_02_finish_reason_length` | M4: 非流式,`max_tokens=20` | usage 算术成立;发生截断时 `completion_tokens <= 20`,未截断时 skip |

## 20 error_codes — 错误码(纯文本)

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 20_01 | `test_20_01_empty_messages` | 空 messages 数组 | HTTP 400 |
| 20_04 | `test_20_04_top_p_out_of_range` | top_p 超出范围 (>1 / <0) | HTTP 400 |
| 20_06 | `test_20_06_invalid_role` | 非法 role | HTTP 400 |
| 20_08 | `test_20_08_content_moderation` | 内容审核:有害内容请求 | 400(过滤)或 200(拒答) |

---

## 27 passthrough_params — user

> 只适用于 `m3_format_check/m4_text_test.py`。

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 27_03 | `test_27_03_user_identifier` | 旧字段 `user` 为字符串 / null | `assert_oai_success` |


## 29 combined_request — 常见可选字段组合发送

> 只适用于 `m3_format_check/m4_text_test.py`。

| Case ID | 函数名 | 场景说明 | 主要校验点 |
|:---:|:---|:---|:---|
| 29_01 | `test_29_01_prompt_cache_key` | `prompt_cache_key` 为空串 / 非空 key | `assert_oai_success` |
| 29_02 | `test_29_02_combined_text` | 纯文本,同时带 `max_tokens`、`thinking=adaptive`、`prompt_cache_key` | 严格契约 + `finish_reason=stop` |
| 29_03 | `test_29_03_combined_tool_loop` | 同样字段下的工具回环:第 2 轮 assistant `content=""` + tool 结果 | 第 1 轮 `tool_calls`;第 2 轮严格契约 + 返回文本或只调用已声明的函数 |
| 29_04 | `test_29_04_context_overflow_is_recognisable` | 超出上下文窗口的输入 | 413,或 400 且报错点明上下文上限(包含 `context length` 或 `context window`,如 `maximum context length`、`... longer than the model's context length`);能处理时 skip |

---

## 附录 — 参数化用例

77 个未参数化的函数各收集 1 项，下面 49 个参数化函数共收集 120 项，合计 **197** 项。参数 ID 对应 `pytest --collect-only -q m4_text_test.py` 输出中方括号内的内容。

| 用例编号 | pytest 参数 ID | 每个函数的测试项数 |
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
