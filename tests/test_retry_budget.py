"""Count actual SDK attempts at a local HTTP endpoint."""

import asyncio
import sys

import pytest

import verify
from scripts import batch_verify
from verify import ValidatorRunner


@pytest.mark.parametrize("stream", [False, True])
def test_one_attempt_does_not_retry_in_the_sdk(stream, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    requests = []

    async def unavailable(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            for line in headers.splitlines():
                if line.lower().startswith(b"content-length:"):
                    await reader.readexactly(int(line.split(b":", 1)[1]))
            requests.append(headers.splitlines()[0])
            writer.write(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Length: 0\r\nConnection: close\r\nRetry-After-Ms: 1\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def check():
        async with await asyncio.start_server(unavailable, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            runner = ValidatorRunner(
                model="test",
                api_key="unused",
                max_retries=1,
                timeout=5,
                base_url=f"http://127.0.0.1:{port}/v1",
            )
            try:
                status, _ = await runner.send_request(
                    {"model": "test", "messages": [], "stream": stream}
                )
                assert status == "failed"
                assert len(requests) == runner.all_request_count == 1
            finally:
                await runner.client.close()

    asyncio.run(check())


@pytest.mark.parametrize("budget", [0, -1])
def test_nonpositive_attempt_budget_is_rejected(budget):
    with pytest.raises(ValueError, match="max_retries"):
        ValidatorRunner(
            model="test",
            api_key="unused",
            max_retries=budget,
            base_url="http://127.0.0.1:1/v1",
        )


@pytest.mark.parametrize("budget", ["0", "-1"])
@pytest.mark.parametrize("batch", [False, True])
def test_invalid_attempt_budget_is_a_usage_error(batch, budget, monkeypatch, capsys):
    """Reject the budget before opening the input or provider files."""
    if batch:
        main = batch_verify.main
        args = ["batch_verify.py", "unused.jsonl", "--provider-file", "unused.json"]
    else:
        main = verify.main
        args = ["verify.py", "unused.jsonl", "--model", "test"]
        args.extend(["--base-url", "http://127.0.0.1:1/v1", "--api-key", "unused"])

    monkeypatch.setattr(sys, "argv", [*args, "--retries", budget])
    with pytest.raises(SystemExit) as exc:
        asyncio.run(main())
    assert exc.value.code == 2
    assert "--retries: must be at least 1" in capsys.readouterr().err
