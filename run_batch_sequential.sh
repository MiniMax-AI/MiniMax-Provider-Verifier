#!/bin/bash

#=============================================================================
# MiniMax Provider Verifier - Batch Verification Script
#
# Runs all 268 cases in a single unified async pool according to each case's
# configured `eval.repeat` count (or `--repeat N` if explicitly overridden),
# writes flat single-directory output, computes aggregated metrics, and
# compares against the official baseline.
#
# Usage:
#   bash run_batch_sequential.sh \
#     --module 'test' \
#     --url 'https://api.example.com/v1/chat/completions' \
#     --model 'MiniMax-M4' \
#     --api-key 'sk-xxx' \
#     --max-workers 10 \
#     --stream
#
# Parameters:
#   --module              Provider/module name (required)
#   --url                 API URL (required)
#   --model               Model name (required)
#   --api-key             API Key (required)
#   --max-workers         Concurrent requests (default: 10)
#   --repeat              Optional uniform repeat override per case (default: use each case's eval.repeat)
#   --stream              Use streaming mode (default: false)
#   --debug               Debug mode, only run 10 sampled cases (1 pass each)
#   --extra-body          Extra request body parameters (JSON format)
#   --extra-headers       Extra HTTP headers (JSON format)
#   --mm-model            MiniMax baseline model name (default: MiniMax-M4)
#   --judge-api-key       Judge API Key for llm_judge cases (or env JUDGE_API_KEY)
#   --judge-url           Judge API base URL (or env JUDGE_BASE_URL, default: https://api.minimax.io/v1)
#   --judge-model         Judge model name (or env JUDGE_MODEL, default: MiniMax-M4)
#=============================================================================

echo "========================================="
echo "MiniMax Provider Verifier - Batch Verification"
echo "========================================="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$SCRIPT_DIR"
cd "$PROJECT_ROOT"

echo "📂 Project root: $PROJECT_ROOT"

MODULE=""
MAX_WORKERS="10"
STREAM_MODE=""
DEBUG_MODE=""
EXTRA_BODY=""
EXTRA_HEADERS=""
DIRECT_URL=""
DIRECT_MODEL=""
DIRECT_API_KEY=""
MM_MODEL="MiniMax-M4"
REPEAT_OVERRIDE=""
CLI_JUDGE_URL=""
CLI_JUDGE_KEY=""
CLI_JUDGE_MODEL=""

echo "📋 Parsing command line arguments..."
while [[ $# -gt 0 ]]; do
    case $1 in
        --module)
            MODULE="$2"
            shift 2
            ;;
        --max-workers)
            MAX_WORKERS="$2"
            shift 2
            ;;
        --stream)
            STREAM_MODE="true"
            shift
            ;;
        --debug)
            DEBUG_MODE="true"
            shift
            ;;
        --extra-body)
            EXTRA_BODY="$2"
            shift 2
            ;;
        --extra-headers)
            EXTRA_HEADERS="$2"
            shift 2
            ;;
        --repeat|--loop)
            REPEAT_OVERRIDE="$2"
            shift 2
            ;;
        --url)
            DIRECT_URL="$2"
            shift 2
            ;;
        --model)
            DIRECT_MODEL="$2"
            shift 2
            ;;
        --api-key)
            DIRECT_API_KEY="$2"
            shift 2
            ;;
        --mm-model)
            MM_MODEL="$2"
            shift 2
            ;;
        --judge-url|--judge-base-url)
            CLI_JUDGE_URL="$2"
            shift 2
            ;;
        --judge-api-key)
            CLI_JUDGE_KEY="$2"
            shift 2
            ;;
        --judge-model)
            CLI_JUDGE_MODEL="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: bash run_batch_sequential.sh --module <name> --url <base_url> --model <model> --api-key <key> [options]"
            echo "Options: --max-workers N --repeat N --stream --debug --extra-body JSON --extra-headers JSON --mm-model MODEL --judge-api-key KEY --judge-url URL --judge-model MODEL"
            exit 0
            ;;
        *)
            echo "❌ Error: Unknown parameter: $1"
            exit 1
            ;;
    esac
done

MISSING_PARAMS=""
if [ -z "$MODULE" ]; then
    MISSING_PARAMS="$MISSING_PARAMS --module"
fi
if [ -z "$DIRECT_URL" ]; then
    MISSING_PARAMS="$MISSING_PARAMS --url"
fi
if [ -z "$DIRECT_MODEL" ]; then
    MISSING_PARAMS="$MISSING_PARAMS --model"
fi
if [ -z "$DIRECT_API_KEY" ]; then
    MISSING_PARAMS="$MISSING_PARAMS --api-key"
fi

if [ -n "$MISSING_PARAMS" ]; then
    echo "❌ Error: Missing required parameters:$MISSING_PARAMS"
    echo ""
    echo "Usage:"
    echo "  bash run_batch_sequential.sh \\"
    echo "    --module 'test' \\"
    echo "    --url 'https://api.example.com/v1/chat/completions' \\"
    echo "    --model 'MiniMax-M4' \\"
    echo "    --api-key 'sk-xxx' \\"
    echo "    --max-workers 10"
    exit 1
fi

echo ""
echo "✅ Parameters parsed:"
echo "  --module: $MODULE"
echo "  --url: $DIRECT_URL"
echo "  --model: $DIRECT_MODEL"
echo "  --api-key: ******"
echo "  --max-workers: $MAX_WORKERS"
if [ -n "$REPEAT_OVERRIDE" ]; then
    echo "  --repeat: $REPEAT_OVERRIDE (uniform override)"
else
    echo "  --repeat: per-case eval.repeat"
fi
echo "  --stream: ${STREAM_MODE:-false}"
echo "  --debug: ${DEBUG_MODE:-false}"
echo "  --mm-model: $MM_MODEL"

if [ -n "$CLI_JUDGE_URL" ]; then
    export JUDGE_BASE_URL="$CLI_JUDGE_URL"
fi
if [ -n "$CLI_JUDGE_KEY" ]; then
    export JUDGE_API_KEY="$CLI_JUDGE_KEY"
fi
if [ -n "$CLI_JUDGE_MODEL" ]; then
    export JUDGE_MODEL="$CLI_JUDGE_MODEL"
fi
if [ -n "$JUDGE_API_KEY" ]; then
    echo "  --judge: enabled (model=${JUDGE_MODEL:-MiniMax-M4}, url=${JUDGE_BASE_URL:-https://api.minimax.io/v1})"
else
    echo ""
    echo "❌ Error: JUDGE_API_KEY is not configured."
    echo "   The 268-case benchmark includes llm_judge evaluations (badpattern & language suites)."
    echo "   Please export JUDGE_API_KEY='your-judge-api-key' (and optional JUDGE_BASE_URL / JUDGE_MODEL)"
    echo "   or pass --judge-api-key 'your-judge-api-key' before running."
    exit 1
fi

TIMESTAMP=$(date +%Y%m%d_%H%M%S)
OUTPUT_BASE_DIR="$PROJECT_ROOT/output-dir/batch_${TIMESTAMP}"
echo ""
echo "📁 Output directory: $OUTPUT_BASE_DIR"
mkdir -p "$OUTPUT_BASE_DIR"

echo ""
echo "========================================="
echo "🐍 Python Environment Check"
echo "========================================="

if command -v python3 &> /dev/null; then
    PYTHON_CMD="python3"
else
    echo "❌ Error: Python3 not found"
    exit 1
fi

echo "Using Python: $PYTHON_CMD"
echo "Python version: $($PYTHON_CMD --version)"

if command -v uv &> /dev/null; then
    echo "✅ Detected uv, will use uv run"
    USE_UV=1
    BASE_CMD_ARR=(uv run "$PYTHON_CMD")
else
    echo "ℹ️  uv not detected, will use python directly"
    USE_UV=0
    BASE_CMD_ARR=("$PYTHON_CMD")
fi

export PYTHONPATH="$PROJECT_ROOT:${PYTHONPATH}"
mkdir -p "$PROJECT_ROOT/logs"

PROCESSED_URL="$DIRECT_URL"
if [[ "$DIRECT_URL" == */chat/completions ]]; then
    PROCESSED_URL="${DIRECT_URL%/chat/completions}"
    echo "⚠️  Detected URL contains /chat/completions, auto-removed"
fi

export MODEL_NAME="$DIRECT_MODEL"

CASES_SRC_DIR="$PROJECT_ROOT/cases"
if [ ! -d "$CASES_SRC_DIR" ]; then
    echo "❌ Error: cases/ directory not found at $CASES_SRC_DIR"
    exit 1
fi

TEMP_PROVIDER="$OUTPUT_BASE_DIR/provider.json"
cleanup_temp_provider() {
    rm -f "$TEMP_PROVIDER"
}
trap cleanup_temp_provider EXIT

if ! _PV_MODULE="$MODULE" \
    _PV_MODEL="$DIRECT_MODEL" \
    _PV_URL="$PROCESSED_URL" \
    _PV_KEY="$DIRECT_API_KEY" \
    _PV_HEADERS="$EXTRA_HEADERS" \
    _PV_OUT="$TEMP_PROVIDER" \
    "$PYTHON_CMD" -c '
import json, os, sys
entry = {
    "name": os.environ["_PV_MODULE"],
    "model": os.environ["_PV_MODEL"],
    "base_url": os.environ["_PV_URL"],
    "api_key": os.environ["_PV_KEY"],
}
raw_headers = os.environ.get("_PV_HEADERS", "").strip()
if raw_headers:
    try:
        parsed = json.loads(raw_headers)
    except json.JSONDecodeError as e:
        sys.stderr.write(f"❌ Error: Invalid JSON for --extra-headers: {e.msg}\n")
        sys.exit(2)
    if not isinstance(parsed, dict):
        sys.stderr.write("❌ Error: --extra-headers must be a JSON object\n")
        sys.exit(2)
    entry["default_headers"] = parsed
out_path = os.environ["_PV_OUT"]
fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump([entry], f, ensure_ascii=False, indent=2)
'; then
    exit 1
fi

LOG_FILE="$OUTPUT_BASE_DIR/verifier.log"
PROGRESS_FILE="$OUTPUT_BASE_DIR/.verify_progress.json"

VERIFY_ARGS=(
    "$CASES_SRC_DIR"
    --provider-file "$TEMP_PROVIDER"
    --output-dir "$OUTPUT_BASE_DIR"
    --parallel-providers 1
    --max-workers "$MAX_WORKERS"
    --progress-file "$PROGRESS_FILE"
)
if [ -n "$REPEAT_OVERRIDE" ]; then
    VERIFY_ARGS+=(--repeat "$REPEAT_OVERRIDE")
else
    VERIFY_ARGS+=(--use-case-repeat)
fi
if [ "$STREAM_MODE" = "true" ]; then
    VERIFY_ARGS+=(--stream)
fi
if [ "$DEBUG_MODE" = "true" ]; then
    VERIFY_ARGS+=(--debug)
fi
if [ -n "$EXTRA_BODY" ]; then
    VERIFY_ARGS+=(--extra-body "$EXTRA_BODY")
fi

echo ""
echo "========================================="
echo "🚀 Starting Unified Batch Verification"
echo "========================================="
echo "[$(date '+%Y-%m-%d %H:%M:%S')] 🔍 Running verification (log: $LOG_FILE)..."

"${BASE_CMD_ARR[@]}" "$SCRIPT_DIR/scripts/batch_verify.py" "${VERIFY_ARGS[@]}" >> "$LOG_FILE" 2>&1

EXIT_CODE=$?
rm -f "$TEMP_PROVIDER"
if [ $EXIT_CODE -ne 0 ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] ❌ Verification failed (exit code: ${EXIT_CODE}, see $LOG_FILE)"
    exit $EXIT_CODE
fi
echo "[$(date '+%Y-%m-%d %H:%M:%S')] ✅ Verification completed successfully"

# ========================================
# Collect Metrics
# ========================================

echo ""
echo "=========================================="
echo "📈 Collecting Metrics"
echo "=========================================="

METRICS_REPORT="$OUTPUT_BASE_DIR/metrics_report.json"
REPORT_PROVIDER_NAME="$MODULE"

"${BASE_CMD_ARR[@]}" "$SCRIPT_DIR/scripts/calculate_batch_metrics.py" \
    --root-dir "$OUTPUT_BASE_DIR" \
    --provider "$REPORT_PROVIDER_NAME" \
    --detailed \
    --output "$METRICS_REPORT"

if [ $? -eq 0 ]; then
    echo "✅ Metrics collection completed: $METRICS_REPORT"
else
    echo "⚠️  Metrics collection failed"
fi

# ========================================
# Compare with Baseline
# ========================================

BASELINE_DIR="$PROJECT_ROOT/output-dir/$MM_MODEL"
COMPARISON_REPORT="$OUTPUT_BASE_DIR/comparison_report.json"

if [ -d "$BASELINE_DIR" ]; then
    echo ""
    echo "=========================================="
    echo "📊 Comparing with Baseline"
    echo "=========================================="
    echo "📂 Baseline directory: $BASELINE_DIR"

    "${BASE_CMD_ARR[@]}" "$SCRIPT_DIR/scripts/compare_with_baseline.py" \
        --result-dir "$OUTPUT_BASE_DIR" \
        --baseline-dir "$BASELINE_DIR" \
        --provider "$REPORT_PROVIDER_NAME" \
        --output "$COMPARISON_REPORT"

    if [ $? -eq 0 ]; then
        echo "✅ Baseline comparison completed: $COMPARISON_REPORT"
    fi
else
    echo ""
    echo "ℹ️  Baseline directory $BASELINE_DIR not found, skipping baseline comparison"
fi

echo ""
echo "=========================================="
echo "🎉 All Tasks Completed!"
echo "=========================================="
echo "📂 Results saved at: $OUTPUT_BASE_DIR"
echo "  - Results JSONL: $OUTPUT_BASE_DIR/${MODULE}_results.jsonl"
echo "  - Summary JSON:  $OUTPUT_BASE_DIR/${MODULE}_summary.json"
echo "  - Metrics report: $METRICS_REPORT"
if [ -f "$COMPARISON_REPORT" ]; then
    echo "  - Comparison report: $COMPARISON_REPORT"
fi
echo ""
