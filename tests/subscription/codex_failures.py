"""Drive the installed Codex decoder with exact ASGI fixture bytes and single-event controls."""
import asyncio
import json
import os
import tempfile
import socket

import uvicorn
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route


async def check(app, key, model):
    binary = os.environ.get("CODEX_FIXTURE_BIN", "/fixture/codex")
    frames = []
    posts = 0

    async def endpoint(request):
        nonlocal posts
        posts += 1
        return Response(content=b"".join(frames), media_type="text/event-stream")

    with tempfile.TemporaryDirectory() as home, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        local = Starlette(routes=[Route("/v1/responses", endpoint, methods=["POST"])])
        server = uvicorn.Server(uvicorn.Config(local, lifespan="off", log_config=None))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                await asyncio.sleep(0.01)
            for case in ("overload", "error_only", "failed_only", "eof", "malformed", "reset"):
                mode = "overload" if case.endswith("_only") else case
                wire = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                      json=dict(model=model, input=mode, stream=True))
                assert wire.status_code == 200
                frames.clear()
                for block in wire.content.split(b"\n\n"):
                    if case == "error_only" and b'"response.failed"' in block:
                        continue
                    if case == "failed_only" and b'"type":"error"' in block.replace(b" ", b""):
                        continue
                    if block:
                        frames.append(block + b"\n\n")
                posts = 0
                # Isolate auth, session files and retries from all installed route profiles.
                env = dict(HOME=home, CODEX_HOME=home, PATH=os.environ["PATH"], FIXTURE_KEY="fixture",
                           HTTPS_PROXY="http://127.0.0.1:1", HTTP_PROXY="http://127.0.0.1:1",
                           NO_PROXY="127.0.0.1,localhost")
                proc = await asyncio.create_subprocess_exec(
                    binary, "exec", "--skip-git-repo-check", "--sandbox", "read-only", "--json",
                    "-m", model, "-c", 'model_provider="fixture"', "-c", 'model_providers.fixture.name="Fixture"',
                    "-c", f'model_providers.fixture.base_url="{url}"', "-c", 'model_providers.fixture.env_key="FIXTURE_KEY"',
                    "-c", 'model_providers.fixture.wire_api="responses"', "-c", "model_providers.fixture.request_max_retries=0",
                    "-c", "model_providers.fixture.stream_max_retries=0", "Reply only OK.", env=env, cwd=home,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    pending = asyncio.create_task(proc.communicate())
                    try:
                        stdout, stderr = await asyncio.wait_for(asyncio.shield(pending), 45)
                    except TimeoutError:
                        proc.kill()
                        stdout, stderr = await pending
                        raise AssertionError(f"fixture {case} timed out after {posts} POST(s)") from None
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                events = [json.loads(line) for line in stdout.splitlines()]
                errors = [e["error"]["message"] for e in events if e.get("type") == "turn.failed"]
                print("RECEIPT " + json.dumps(dict(case=case, exit=proc.returncode, posts=posts, errors=errors)), flush=True)
                assert proc.returncode and posts == 1 and errors
                if case != "error_only":
                    assert "before response.completed" not in errors[-1]
        finally:
            server.should_exit = True
            await task
