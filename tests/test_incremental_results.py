import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verify import ValidatorRunner


def test_incremental_results_follow_current_input_order(tmp_path, monkeypatch):
    input_path = tmp_path / "requests.jsonl"
    output_path = tmp_path / "results.jsonl"
    requested = []

    async def fake_send_request(request):
        content = request["messages"][0]["content"]
        requested.append(content)
        return "success", {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}]
        }

    async def validate():
        runner = ValidatorRunner(
            model="test-model",
            base_url="https://example.invalid/v1",
            api_key="unused",
            incremental=True,
            output_file=str(output_path),
            summary_file=str(tmp_path / "summary.json"),
        )
        monkeypatch.setattr(runner, "send_request", fake_send_request)
        try:
            await runner.validate_file(str(input_path))
        finally:
            await runner.client.close()

    first, second, new = (
        json.dumps({"messages": [{"role": "user", "content": content}]})
        for content in ("first", "second", "new")
    )
    input_path.write_text(f"{first}\n{second}\n", encoding="utf-8")
    asyncio.run(validate())
    assert sorted(requested) == ["first", "second"]

    requested.clear()
    input_path.write_text(f"{second}\n\n{first}\n{new}\n{first}\n", encoding="utf-8")
    asyncio.run(validate())
    assert requested == ["new"]

    lines = output_path.read_text(encoding="utf-8").splitlines()
    results = [json.loads(line) for line in lines]
    assert [
        (row["data_index"], row["response"]["choices"][0]["message"]["content"])
        for row in results
    ] == [(1, "second"), (3, "first"), (4, "new"), (5, "first")]
