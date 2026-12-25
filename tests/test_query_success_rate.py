"""Offline regression tests for the verifier and both summary readers."""

import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import verify
from scripts.calculate_batch_metrics import calculate_metrics, print_file_metrics
from scripts.compare_with_baseline import calculate_metrics_from_summary


class QuerySuccessRateTest(unittest.TestCase):
    def check_readers(self, summary, expected):
        for reader in (calculate_metrics, calculate_metrics_from_summary):
            self.assertAlmostEqual(reader(summary)["Query-Success-Rate"], expected)

    def test_runner_and_reports(self):
        cases = [
            ("all cached", 2, 2, 0, 0, 2, 1.0),
            ("two cached and one fresh", 3, 2, 0, 1, 3, 1.0),
            ("one query succeeds after a retry", 1, 0, 0, 2, 1, 1.0),
            ("one missing result", 2, 0, 1, 1, 1, 0.5),
            ("one success in three queries", 3, 0, 2, 1, 1, 1 / 3),
            ("empty input", 0, 0, 0, 0, 0, 0.0),
            ("failed request", 1, 0, 0, 2, 0, 0.0),
        ]
        completion = SimpleNamespace(model_dump=lambda: {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        })
        for name, count, cached, missing, attempts, successes, rate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                inputs = root / "requests.jsonl"
                output = root / "results.jsonl"
                summary_file = root / "summary.json"
                inputs.write_text(
                    "".join(json.dumps({"messages": [{"role": "user", "content": str(i)}]})
                            + "\n" for i in range(count)),
                    encoding="utf-8",
                )
                replies = [completion] * attempts
                if name == "one query succeeds after a retry":
                    replies[0] = RuntimeError("fake transient SDK failure")
                if name == "failed request":
                    replies = [RuntimeError("fake SDK failure")] * attempts
                create = AsyncMock(side_effect=replies)
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                with patch.object(verify, "AsyncOpenAI", return_value=client):
                    runner = verify.ValidatorRunner(
                        model="test-model", base_url="https://example.invalid/v1",
                        api_key="unused", output_file=str(output),
                        summary_file=str(summary_file), max_retries=2,
                        incremental=bool(cached), validators=[],
                    )
                if cached:
                    requests = runner.read_jsonl(str(inputs))
                    output.write_text("".join(json.dumps({
                        "hash": row["hash"], "data_index": row["data_index"],
                        "status": "success", "response": completion.model_dump(),
                    }) + "\n" for row in requests[:cached]), encoding="utf-8")

                process = runner.process_request

                async def process_or_raise(row, index):
                    if missing and index > count - missing:
                        raise RuntimeError("fake worker failure before sending")
                    return await process(row, index)

                with patch.object(runner, "process_request", side_effect=process_or_raise), \
                        patch.object(verify.asyncio, "sleep", new_callable=AsyncMock):
                    asyncio.run(runner.validate_file(str(inputs)))

                summary = json.loads(summary_file.read_text(encoding="utf-8"))
                self.assertEqual(summary["all_count"], attempts)
                self.assertEqual(create.await_count, attempts)
                self.assertEqual(summary["success_count"], successes)
                self.assertEqual(summary["success_rate"], round(rate, 2))
                self.check_readers(summary, rate)
                self.assertEqual(summary["query_count"], count)
                with redirect_stdout(io.StringIO()) as buf:
                    print_file_metrics(str(summary_file), summary, calculate_metrics(summary))
                self.assertIn(f"Total queries (query_count): {count}", buf.getvalue())
                self.assertIn(f"Verifier attempts (all_count): {attempts}", buf.getvalue())

    def test_legacy_reports(self):
        self.check_readers({"all_count": 102, "success_count": 102}, 1.0)
        self.check_readers({"all_count": 2, "success_count": 1}, 0.5)

    def test_explicit_zero_does_not_fall_back_to_attempts(self):
        self.check_readers({"query_count": 0, "all_count": 1, "success_count": 1}, 0.0)


if __name__ == "__main__":
    unittest.main()
