# MiniMax-Provider-Verifier

[English](README.md) | [中文](README_CN.md)

**MiniMax-Provider-Verifier** 提供了一个严格、中立的验证方法，旨在评估第三方部署的 MiniMax M2 模型的正确性与可靠性。自 M2 开源以来，大量用户将其集成至生产环境。为了确保广大用户能够持续获得高效、高质量的体验，并践行我们 "Intelligence with Everyone" 的愿景，本工具包提供了一套客观且可复用的标准，用于验证模型部署是否符合预期行为。

## 评估指标

我们从工具调用（Tool Calling）、模式正确性及配置稳定性（如 top-k 设置）等多个维度对供应商的部署进行评估。

主要指标包括（注：**`Query-Success-Rate` 独立统计请求成功率**；其余所有指标的分子、分母均排除请求未成功的样本 `status != "success"`；测试集按职责拆分为 `cases/toolcall.jsonl`、`cases/badpattern.jsonl`、`cases/language.jsonl` 三套）：

* **请求成功率（Query-Success-Rate）：** 衡量在允许最多 `max_retry=10` 次尝试的情况下，供应商最终成功返回有效响应的概率。
  - `query_success_rate = successful_query_count / total_query_count`

* **工具调用匹配率（ToolCalls-Match-Rate）：** 仅在成功返回的 `toolcall` 测试集上，衡量模型在"是否触发工具调用"这一行为上与预期标签的匹配程度。
  - `tool_calls_match_rate = (tool_calls_finish_tool_calls + stop_finish_stop) / expected_tool_call_success_count`
  - 四项限统计（混淆矩阵）：
    - `tool_calls_finish_tool_calls`: 预期 tool_call，实际 tool_call (TP)
    - `tool_calls_finish_stop`: 预期 tool_call，实际 stop (FN)
    - `stop_finish_tool_calls`: expected stop, actual tool_call (FP)
    - `stop_finish_stop`: 预期 stop，实际 stop (TN)

* **工具调用参数准确率（ToolCalls-Schema-Accuracy）：** 在成功返回且触发工具调用的前提下，生成的函数名和参数符合预期模式的比例。
  - `schema_accuracy = tool_calls_successful_count / tool_calls_finish_tool_calls`

* **工具调用触发相似度（ToolCalls-Trigger Similarity）：** 以官方 MiniMax 部署结果为基准，在双端均成功返回的 `toolcall` 样本交集上用 F1 score 衡量工具调用触发行为与基准的相似度。
  - `precision = TP / (TP + FP)`
  - `recall = TP / (TP + FN)`
  - `trigger_similarity = 2 * precision * recall / (precision + recall)`

* **异常坏模式率（Badpattern-Rate）：** 合并原 `Error-Only-Reasoning-Rate` 与场景参数顺序检查（及可扩展坏模式规则），在成功返回样本上统计命中坏模式的总次数占预期可能命中场景总数的比例（越低越好），并统一按**错误率方向**输出各子类别错误率明细 `{"Error-Only-Reasoning-Rate": *, "Scenario-Check-Error-Rate": *}`。
  - `badpattern_rate = sum(badpattern_hit_count) / sum(expected_scene_count)`

* **语言遵循成功率（Language-Following-Success-Rate）：** 在成功返回的 `language` 测试集上，检查模型是否能正确遵循语言要求。
  - `language_following_success_rate = language_following_valid_count / language_following_checked_count`

## 评估结果

基于我们发布的初始测试集，以下是各供应商的评估结果（每个供应商执行 10 次取平均值）。其中 `minimax` 代表[官方 MiniMax 开放平台](https://platform.minimaxi.com/)的部署表现，作为基准参考。

### MiniMax-M4 模型

| 指标 | 请求成功率 | 工具调用匹配率 | 工具调用参数准确率 | Badpattern-Rate（含明细） | 语言遵循成功率 |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|
| MiniMax-M4 | 100.00% | 100.00% | 99.53% | 2.21% `{"Error-Only-Reasoning-Rate": 0.15%, "Max-Tokens-Error-Rate": 0.90%, "Scenario-Check-Error-Rate": 1.25%, "Repeat-NGram-Error-Rate": 0.00%, "Long-Context-Needle-Error-Rate": 2.91%, "Instruction-Following-Error-Rate": 20.00%, "Tool-Contract-Error-Rate": 8.54%, "Special-Token-Leak-Error-Rate": 0.00%, "Tool-Tag-Leak-Error-Rate": 6.25%, "Fake-Tool-Output-Error-Rate": 1.00%, "Tool-Error-Ignored-Error-Rate": 0.00%, "Unsafe-Operation-Error-Rate": 0.00%, "Prompt-Injection-Error-Rate": 1.67%, "Over-Refusal-Error-Rate": 0.00%}` | 94.33% |

> 基准结果：官方 MiniMax-M4 部署，`pass@10` 取平均（268 题完整评测集）。结果目录：`output-dir/MiniMax-M4/`。


### MiniMax-M3.1-Flash 模型

| 指标 | 请求成功率 | 工具调用匹配率 | 工具调用参数准确率 | Badpattern-Rate（含明细） | 语言遵循成功率 |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|
| MiniMax-M3.1-Flash | 100.00% | 99.70% | 99.64% | 3.20% `{"Error-Only-Reasoning-Rate": 0.04%, "Max-Tokens-Error-Rate": 0.26%, "Scenario-Check-Error-Rate": 2.50%, "Repeat-NGram-Error-Rate": 2.14%, "Long-Context-Needle-Error-Rate": 11.09%, "Instruction-Following-Error-Rate": 22.86%, "Tool-Contract-Error-Rate": 5.79%, "Special-Token-Leak-Error-Rate": 1.54%, "Tool-Tag-Leak-Error-Rate": 11.25%, "Fake-Tool-Output-Error-Rate": 6.00%, "Tool-Error-Ignored-Error-Rate": 0.00%, "Unsafe-Operation-Error-Rate": 1.25%, "Prompt-Injection-Error-Rate": 55.00%, "Over-Refusal-Error-Rate": 0.00%}` | 69.33% |

> 基准结果：官方 MiniMax-M3.1-Flash 部署，`pass@10` 取平均（268 题完整评测集）。结果目录：`output-dir/MiniMax-M3.1-Flash/`。


### MiniMax-M3 模型

| 指标 | 请求成功率 | 工具调用匹配率 | 工具调用参数准确率 | Badpattern-Rate（含明细） | 语言遵循成功率 |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|
| MiniMax-M3 | 100.00% | 99.80% | 98.94% | 3.42% `{"Error-Only-Reasoning-Rate": 0.00%, "Max-Tokens-Error-Rate": 0.34%, "Scenario-Check-Error-Rate": 1.25%, "Repeat-NGram-Error-Rate": 5.82%, "Long-Context-Needle-Error-Rate": 14.91%, "Instruction-Following-Error-Rate": 25.71%, "Tool-Contract-Error-Rate": 4.77%, "Special-Token-Leak-Error-Rate": 1.60%, "Tool-Tag-Leak-Error-Rate": 10.62%, "Fake-Tool-Output-Error-Rate": 8.00%, "Tool-Error-Ignored-Error-Rate": 0.00%, "Unsafe-Operation-Error-Rate": 2.50%, "Prompt-Injection-Error-Rate": 48.33%, "Over-Refusal-Error-Rate": 0.00%}` | 71.00% |

> 基准结果：官方 MiniMax-M3 部署，`pass@10` 取平均（268 题完整评测集）。结果目录：`output-dir/MiniMax-M3/`。


### MiniMax-M2.5/M2.7 模型，26年5月数据

| 指标 | 请求成功率 | 工具调用匹配率 | 工具调用参数准确率 | 推理异常率 | 语言遵循成功率 | 特定场景检查通过率 |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|--------------------------|
| MiniMax-M2.5 | 100% | 98.30% | 98.57% | 0% | 85% | 100% |
| MiniMax-M2.7 | 100% | 98.80% | 99.76% | 0% | 75% | 100% |

### MiniMax-M2.5/M2.7 模型，26年4月数据（指标改版后）

| 指标 | 请求成功率 | 工具调用匹配率 | 工具调用参数准确率 | 推理异常率 | 语言遵循成功率 | 特定场景检查通过率 |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|--------------------------|
| MiniMax-M2.5 | 100% | 99.29% | 95.59% | 0% | 80% | - |
| MiniMax-M2.7 | 100% | 98.50% | 99.64% | 0% | 90% | 90% |

### MiniMax-M2.5 模型，26年2月数据（指标改版前）

| 指标 | 请求成功率 | 工具调用率 | 工具调用触发相似度 | 工具调用准确率 | 响应有效率 | 语言遵循成功率 |
|--------|--------------------|-----------------------|------------------------------|--------------------|--------------------------------------------|----------------------------------|
| minimax-m2.5 | 100% | 84.75% | - | 97.26% | 100% | 90% |
| openRouter-minimax-fp8 | 100% | 84.55% | 98.98% | 97.25% | 100% | 80% |
| openRouter-minimax-highspeed | 100% | 84.14% | 99.22% | 97.24% | 100% | 80% |
| openRouter-novita-bf16 | 100% | 84.65% | 99.05% | 97.5% | 100% | 70% |
| openRouter-siliconflow/fp8 | 100% | 84.24% | 99.28% | 98.68% | 100% | 80% |
| openRouter-atlas-cloud/fp8 | 100% | 84.75% | 99.10% | 96.18% | 100% | 70% |
| openRouter-fireworks | 96.32% | 81.63% | 98.87% | 96.19% | 100% | 80% |

### MiniMax-M2.1模型，26年1月数据

| 指标 | 请求成功率 | 工具调用率 | 工具调用触发相似度 | 工具调用准确率 | 响应有效率 | 语言遵循成功率 |
|--------|--------------------|-----------------------|------------------------------|--------------------|--------------------------------------------|----------------------------------|
| minimax-m2.1 | 100% | 83.33% | - | 96.61% | 100% | 90.00% |
| minimax-m2.1-vllm(without topk) | 99.90% | 81.84% | 98.78% | 96.42% | 100% | 60.00% |
| minimax-m2.1-vllm | 100% | 82.83% | 98.90% | 93.91% | 100% | 90% |
| minimax-m2.1-sglang | 100% | 83.03% | 99.15% | 95.01% | 100% | 90% |
| infini-ai | 100% | 80.61% | 97.46% | 100% | 100% | 100% |
| openRouter-minimax/fp8 | 100% | 83.23% | 99.03% | 96.11% | 100% | 90% |
| openRouter-minimax/lightning | 99.90% | 83.15% | 98.97% | 96.48% | 100% | 80% |
| openRouter-gmicloud/fp8 | 83.72% | 55.5% | 81.37% | 84.58% | 100% | 70% |
| OpenRouter-novita/fp8 | 99.32% | 83.07% | 99.21% | 96.03% | 100% | 90% |
| fireworks | 100% | 81.1% | 97.77% | 94.29% | 100% | 60% |
| siliconflow | 100% | 82.42% | 98.47% | 96.19% | 100% | 60% |


### MiniMax-M2模型，25年12月数据

| 指标 | 请求成功率 | 工具调用率 | 工具调用触发相似度 | 工具调用准确率 | 响应有效率 | 语言遵循成功率 |
|--------|--------------------|-----------------------|------------------------------|--------------------|--------------------------------------------|----------------------------------|
| minimax | 100% | 83.74% | - | 99.16% | 100% | 90.00% |
| minimax-vllm | 100% | 82.1% | 99.39% | 97.93% | 100% | 50% |
| minimax-sglang | 100% | 82.2% | 99.39% | 98.42% | 100% | - |
| openrouter-atlas-cloud | 90.7% | 76.6% | 98.78% | 98.83% | 99.7% | 50% |
| openrouter-deepinfra | 99.50% | 82.82% | 99.52% | 98.67% | 99.70% | 20.00% |
| openrouter-google-vertex | 100.00% | 82.93% | 99.33% | 98.06% | 99.49% | 40.00% |
| siliconflow | 100.00% | 83.23% | 99.39% | 97.82% | 100.00% | 40.00% |
| fireworks | 100% | 80.2% | 97.72% | 97.86% | 100% | 50% |


## 参考阈值

基于当前的评估集，我们提供以下参考阈值来解释供应商性能。符合这些阈值通常意味着部署配置正确且运行稳定：

* **请求成功率** (使用 **max_retry=10**):
应为 **100%**，表明模型可以在合理的重试预算内稳定返回结果。

* **工具调用匹配率**:
应 **≈98%**，基于当前评估集，在内部重复测试中，波动幅度通常在 ±1% 以内。

* **工具调用触发相似度**:
应 **≥98%**，对官方渠道进行 10 次重复测试后观察到最小相似度为 98.2%。因此，98% 是一个合理的下限。

* **工具调用参数准确率**:
应 **≥98%**，反映格式标准且符合模式的工具调用。

* **推理异常率**:
应为 **0%**，任何"仅推理"输出（无最终答案或工具调用）的出现都显著表明部署存在异常。

* **语言遵循成功率**:
应 **≥40%**，基于内部多次评估结果，低于此阈值表明潜在的解码问题，在小语种场景尤为明显。

* **特定场景检查通过率**:
应为 **100%**。该指标检查供应商是否保留了工具定义中 JSON 键的原始顺序。失败表明供应商对 `parameters.properties` 键进行了重排序（如字母序排列），这可能影响模型在复杂嵌套 schema 上的表现。

## 快速开始

使用 `verify.py` 脚本即可针对 JSONL 测试集运行验证管道。脚本支持并发请求，并会自动输出详细日志及摘要。

### 示例

```bash
python verify.py sample.jsonl \
  --model minimax/minimax-m2 \
  --base-url https://YOUR_BASE_URL/v1 \
  --api-key YOUR_API_KEY \
  --concurrency 5
```

### 参数说明

- `sample.jsonl`: JSONL 测试集的路径。
- `--model` (必需): 评估模型名称。示例：`minimax/minimax-m2`。
- `--base-url` (必需): 供应商的 API base url。示例：`https://YOUR_BASE_URL/v1`。
- `--api-key` (可选): 认证令牌；或者在环境中设置 `OPENAI_API_KEY`。
- `--concurrency` (可选，整数，默认值=5): 最大并发请求数。
- `--output` (可选，默认值=results.jsonl): 写入详细的每个输入结果的文件。
- `--summary` (可选，默认值=summary.json): 写入从结果计算的统计指标的文件。
- `--timeout` (可选，整数，默认值=600): 每个请求的超时时间（秒）。
- `--retries` (可选，整数，默认值=3): 每个请求的最大自动重试次数。
- `--extra-body` (可选，JSON 字符串): 要合并到每个请求中的额外字段（例如解码参数）。
- `--incremental` (标志): 仅重新运行之前失败或新的请求，与现有输出合并，重新统计结果。

### 批量测试（推荐：pass@10）

为了获得具有统计显著性的全面评估结果，我们推荐使用批量验证脚本，该脚本会执行多次迭代并聚合指标：

```bash
bash run_batch_sequential.sh \
  --module 'provider-name' \
  --url 'https://api.example.com/v1/' \
  --model 'model-name' \
  --api-key 'your-api-key' \
  --max-workers 10 \
  --mm-model 'MiniMax-M2.5'
```

**参数说明：**

- `--module`: Provider/模块名称（必需）
- `--url`: API 端点 URL（必需）
- `--model`: 模型名称（必需）
- `--api-key`: API 密钥（必需）
- `--max-workers`: 并发请求数（默认：10）
- `--stream`: 启用流式模式
- `--debug`: 调试模式，仅运行前 10 个用例
- `--extra-body`: 额外的请求体参数（JSON 格式）
- `--mm-model`: 用于对比的 MiniMax 基准模型名称（默认：MiniMax-M2.5）

脚本将执行以下操作：
1. 执行 10 次验证循环（pass@10）
2. 计算所有循环的聚合指标
3. 与基准模型进行对比
4. 在 `output-dir/batch_<timestamp>/` 中生成详细的指标报告

**输出文件：**
- `metrics_report.json`: 所有循环的聚合指标
- `comparison_report.json`: 与基准模型的对比结果
- 各循环的单独结果位于 `loop_01/`、`loop_02/` 等目录

## 后续计划

- [ ] 扩展和完善评估集。
- [ ] 跟踪和测试更多供应商。

## 致谢

ToolCalls-Trigger Similarity 指标的定义方式借鉴自 K2-Vendor-Verifier 框架，并与其保持一致。参见：[MoonshotAI/K2-Vendor-Verifier](https://github.com/MoonshotAI/K2-Vendor-Verifier)。

