# MiniMax-Provider-Verifier

[English](README.md) | [中文](README_CN.md)

**MiniMax-Provider-Verifier** offers a rigorous, vendor-agnostic way to verify whether third-party deployments of the Minimax M2 model are correct and reliable. Since the open-source release of M2, it has been widely adopted and integrated into production services by numerous users. To ensure this vast user base continues to benefit from an efficient, high-quality M2 experience—and to align with our vision of "Intelligence with Everyone"—this toolkit offers an objective, reproducible standard for validating model behavior.

## Evaluation Metrics

We evaluate multiple dimensions of vendor deployments, including tool-calling behavior, schema correctness, and system stability (e.g., detecting potential misconfigurations like incorrect top-k settings).

The primary metrics are (**`Query-Success-Rate` is computed standalone**; all other metrics are computed strictly over successful responses `status == "success"`):

* **Query-Success-Rate:** Measures the probability that a provider can eventually return a valid response successfully when allowed up to `max_retry=10` attempts.
  - `query_success_rate = successful_query_count / total_query_count`

* **ToolCalls-Match-Rate:** Over successful `toolcall` cases, measures how well the model's "whether to trigger tool-calls" behavior matches expected labels.
  - `tool_calls_match_rate = (tool_calls_finish_tool_calls + stop_finish_stop) / expected_tool_call_success_count`
  - Confusion Matrix Statistics:
    - `tool_calls_finish_tool_calls`: expected tool_call, actual tool_call (TP)
    - `tool_calls_finish_stop`: expected tool_call, actual stop (FN)
    - `stop_finish_tool_calls`: expected stop, actual tool_call (FP)
    - `stop_finish_stop`: expected stop, actual stop (TN)

* **ToolCalls-Schema-Accuracy:** Over successful responses that triggered tool calls, measures the proportion whose function name and arguments satisfy the JSON Schema.
  - `schema_accuracy = tool_calls_successful_count / tool_calls_finish_tool_calls`

* **ToolCalls-Trigger Similarity:** Over paired `toolcall` cases where both official baseline and evaluated deployment succeeded, measures F1 similarity of tool-call triggering.
  - `precision = TP / (TP + FP)`
  - `recall = TP / (TP + FN)`
  - `trigger_similarity = 2 * precision * recall / (precision + recall)`

* **Badpattern-Rate:** Over successful `badpattern` cases, measures the proportion of responses that hit abnormal behavior patterns (`lower is better`).
  - `badpattern_rate = badpattern_hit_count / badpattern_expected_count`

* **Language-Following-Success-Rate:** Over successful `language` cases, checks whether the model follows target language constraints.
  - `language_following_success_rate = language_following_valid_count / language_following_checked_count`

## Evaluation Results

The evaluation results below are computed using our initial release of test prompts, each executed 10 times per provider, with all metrics reported as the mean over the 10-run distribution. As a baseline, `minimax` represents the performance of our [official MiniMax Open Platform](https://platform.minimax.io/ ) deployment, providing a reference point for interpreting other providers' results.

### MiniMax-M4 Model

| Metric | Query-Success-Rate | ToolCalls-Match-Rate | ToolCalls-Schema-Accuracy | Badpattern-Rate | Language-Following-Success-Rate |
|--------|--------------------|-----------------------------|--------------------|-----------------|----------------------------------|
| MiniMax-M4 | 100.00% | 100.00% | 99.53% | 7.72% | 92.33% |

> Baseline results: official MiniMax-M4 deployment. Result folder: `output-dir/MiniMax-M4/`.


### MiniMax-M3.1-Flash Model

| Metric | Query-Success-Rate | ToolCalls-Match-Rate | ToolCalls-Schema-Accuracy | Error-Only-Reasoning-Rate | Language-Following-Success-Rate | Scenario-Check-Pass-Rate |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|--------------------------|
| MiniMax-M3.1-Flash | 100.00% | 98.70% | 99.64% | 0.00% | 85.00% | 90.00% |

> Baseline results: official MiniMax-M3.1-Flash deployment, `pass@10` mean. Result folder: `output-dir/MiniMax-M3.1-Flash/`.


### MiniMax-M3 Model – June 2026 Data

| Metric | Query-Success-Rate | ToolCalls-Match-Rate | ToolCalls-Schema-Accuracy | Error-Only-Reasoning-Rate | Language-Following-Success-Rate | Scenario-Check-Pass-Rate |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|--------------------------|
| MiniMax-M3 | 100.00% | 98.80% | 98.93% | 0.00% | 100.00% | 100.00% |


### MiniMax-M2.5/M2.7 Model – May 2026 Data

| Metric | Query-Success-Rate | ToolCalls-Match-Rate | ToolCalls-Schema-Accuracy | Error-Only-Reasoning-Rate | Language-Following-Success-Rate | Scenario-Check-Pass-Rate |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|--------------------------|
| MiniMax-M2.5 | 100% | 98.30% | 98.57% | 0% | 85% | 100% |
| MiniMax-M2.7 | 100% | 98.80% | 99.76% | 0% | 75% | 100% |

### MiniMax-M2.5/M2.7 Model – April 2026 Data (After Metrics Revision)

| Metric | Query-Success-Rate | ToolCalls-Match-Rate | ToolCalls-Schema-Accuracy | Error-Only-Reasoning-Rate | Language-Following-Success-Rate | Scenario-Check-Pass-Rate |
|--------|--------------------|-----------------------------|--------------------|--------------------------------------------|----------------------------------|--------------------------|
| MiniMax-M2.5 | 100% | 99.29% | 95.59% | 0% | 80% | - |
| MiniMax-M2.7 | 100% | 98.50% | 99.64% | 0% | 90% | 90% |

### MiniMax-M2.5 Model – Feb 2026 Data

| Metric | Query-Success-Rate | Finish-ToolCalls-Rate | ToolCalls-Trigger Similarity | ToolCalls-Accuracy | Response Success Rate - Not Only Reasoning | Language-Following-Success-Rate |
|--------|--------------------|-----------------------|------------------------------|--------------------|--------------------------------------------|----------------------------------|
| minimax-m2.5 | 100% | 84.75% | - | 97.26% | 100% | 90% |
| openRouter-minimax-fp8 | 100% | 84.55% | 98.98% | 97.25% | 100% | 80% |
| openRouter-minimax-highspeed | 100% | 84.14% | 99.22% | 97.24% | 100% | 80% |
| openRouter-novita-bf16 | 100% | 84.65% | 99.05% | 97.5% | 100% | 70% |
| openRouter-siliconflow/fp8 | 100% | 84.24% | 99.28% | 98.68% | 100% | 80% |
| openRouter-atlas-cloud/fp8 | 100% | 84.75% | 99.10% | 96.18% | 100% | 70% |
| openRouter-fireworks | 96.32% | 81.63% | 98.87% | 96.19% | 100% | 80% |

### MiniMax-M2.1 Model – Jan 2026 Data

| Metric | Query-Success-Rate | Finish-ToolCalls-Rate | ToolCalls-Trigger Similarity | ToolCalls-Accuracy | Response Success Rate - Not Only Reasoning | Language-Following-Success-Rate |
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

### MiniMax-M2 Model – Dec 2025 Data

| Metric | Query-Success-Rate | Finish-ToolCalls-Rate | ToolCalls-Trigger Similarity | ToolCalls-Accuracy | Response Success Rate - Not Only Reasoning | Language-Following-Success-Rate |
|--------|--------------------|-----------------------|------------------------------|--------------------|--------------------------------------------|----------------------------------|
| minimax | 100% | 83.74% | - | 99.16% | 100% | 90.00% |
| minimax-vllm | 100% | 82.1% | 99.39% | 97.93% | 100% | 50% |
| minimax-sglang | 100% | 82.2% | 99.39% | 98.42% | 100% | - |
| openrouter-atlas-cloud | 90.7% | 76.6% | 98.78% | 98.83% | 99.7% | 50% |
| openrouter-deepinfra | 99.50% | 82.82% | 99.52% | 98.67% | 99.70% | 20.00% |
| openrouter-google-vertex | 100.00% | 82.93% | 99.33% | 98.06% | 99.49% | 40.00% |
| siliconflow | 100.00% | 83.23% | 99.39% | 97.82% | 100.00% | 40.00% |
| fireworks | 100% | 80.2% | 97.72% | 97.86% | 100% | 50% |


## Reference Thresholds

Based on the current evaluation set, we provide the following reference thresholds for interpreting provider performance. These thresholds reflect the expected behavior of a correctly configured and stable deployment:

* **Query-Success-Rate** (with **max_retry=10**):
Should be **100%**, indicating the model can reliably produce a successful response within realistic retry budgets.

* **ToolCalls-Match-Rate**:
Should be **≈98%**, based on repeated internal runs, the match rate consistently hovers around 98% with a fluctuation of approximately ±1%.

* **ToolCalls-Trigger Similarity**:
Should be **≥98%**, we observed a minimum similarity of 98.2% after 10 repeated tests for stable providers. Thus, 98% serves as a reasonable lower bound.

* **ToolCalls-Schema-Accuracy**:
Should be **≥98%**, reflects standard adherence to formatting and schema requirements.

* **Badpattern-Rate**:
Should stay close to the target model's official baseline (`lower is better`, e.g., within **≤ +3.0%** of `MiniMax-M4`'s `7.72%` baseline).

* **Language-Following-Success-Rate**:
Should align closely with the target model's official baseline (e.g., `92.33%` on `MiniMax-M4`; `≥40%` floor on early legacy generations). Significant drops typically indicate decoding misconfigurations or routing degradation on non-English prompts.

## Get Started

`verify.py` evaluates the **268-case** benchmark (`cases/toolcall.jsonl`, `cases/badpattern.jsonl`, `cases/language.jsonl`).

> **Note**: Some `badpattern` and `language` cases use an LLM Judge. Set `JUDGE_API_KEY` (defaults to `MiniMax-M4` on `https://api.minimax.io/v1`, overridable via `JUDGE_BASE_URL` and `JUDGE_MODEL`) to evaluate all 268 cases.

### Example

```bash
export JUDGE_API_KEY="YOUR_JUDGE_API_KEY"

python verify.py cases \
  --model MiniMax-M4 \
  --base-url https://YOUR_BASE_URL/v1 \
  --api-key YOUR_API_KEY \
  --stream \
  --concurrency 5
```

### Argument Reference

- `file_path` (optional, default=`cases`): Path to the `cases/` directory (or a custom single JSONL test set file).
- `--suite` (optional, default=`all`): Filter to a specific suite (`all` / `toolcall` / `badpattern` / `language`).
- `--model` (required): Evaluation model name. Example: `MiniMax-M4`.
- `--base-url` (required): Provider's API endpoint base. Example: `https://YOUR_BASE_URL/v1`.
- `--api-key` (optional): Authentication token; alternatively set `OPENAI_API_KEY` in the environment.
- `--concurrency` (optional, int, default=5): Max concurrent requests.
- `--output` (optional, default=results.jsonl): File to write detailed, per-input results.
- `--summary` (optional, default=summary.json): File to write aggregated metrics computed from results.
- `--timeout` (optional, int, default=600): Per-request timeout in seconds.
- `--retries` (optional, int, default=10): Max automatic retries per request.
- `--extra-body` (optional, JSON string): Extra fields to merge into each request's payload (e.g., decoding parameters).
- `--stream` (flag): Enable streaming mode.
- `--use-case-repeat` (flag): Run each case according to its configured `eval.repeat` count in a single unified pool.
- `--repeat` (optional, int): Override repeat count uniformly for every case.
- `--judge-api-key` / `--judge-base-url` / `--judge-model`: Judge LLM settings (required when evaluating `badpattern` or `language` suites; also configurable via `JUDGE_API_KEY` / `JUDGE_BASE_URL` / `JUDGE_MODEL`).
- `--incremental` (flag): Only rerun previously failed or new requests, merging with existing output; recomputes the summary.

### Batch Testing

For multi-loop evaluation with statistical significance, use the batch verification script (which runs each case according to its configured `eval.repeat` count and compares against the official baseline):

```bash
export JUDGE_API_KEY='your-judge-api-key'

bash run_batch_sequential.sh \
  --module 'provider-name' \
  --url 'https://api.example.com/v1/' \
  --model 'MiniMax-M4' \
  --api-key 'your-api-key' \
  --max-workers 10 \
  --stream \
  --mm-model 'MiniMax-M4'
```

**Parameters:**

- `--module`: Provider/module name (required)
- `--url`: API endpoint URL (required)
- `--model`: Model name (required)
- `--api-key`: API key (required)
- `--max-workers`: Concurrent request count (default: 10)
- `--repeat`: Optional uniform repeat override per case (default: runs each case according to its configured `eval.repeat`)
- `--stream`: Enable streaming mode
- `--debug`: Debug mode, runs 10 sampled cases across suites
- `--extra-body`: Extra request body parameters (JSON format)
- `--mm-model`: MiniMax baseline model name for comparison (default: `MiniMax-M4`)
- `--judge-api-key` / `--judge-url` / `--judge-model`: Judge LLM settings (or via `JUDGE_API_KEY` / `JUDGE_BASE_URL` / `JUDGE_MODEL`)

The script will:
1. Execute all 268 cases in a single unified pool according to each case's configured `eval.repeat` count
2. Calculate aggregated metrics across all repeats
3. Compare results with the baseline model
4. Save flat single-directory results in `output-dir/batch_<timestamp>/`

**Output:**
- `<module>_results.jsonl`: Per-request evaluation records (with `repeat_index`)
- `<module>_summary.json`: Aggregated summary statistics
- `metrics_report.json`: Aggregated metrics report
- `comparison_report.json`: Comparison with baseline model

## Roadmap

- [ ] Expand and refine the evaluation set.
- [ ] Track and test additional providers.

## Acknowledgements

The formulation of the ToolCalls-Trigger Similarity metric is directly derived from and consistent with the definition used in the K2-Vendor-Verifier framework. See: [MoonshotAI/K2-Vendor-Verifier](https://github.com/MoonshotAI/K2-Vendor-Verifier).

