"""Count actual SDK attempts at a local HTTP endpoint."""

import asyncio

import pytest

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
