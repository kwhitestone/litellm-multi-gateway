"""Run the pinned native client against the same ASGI app on container loopback."""
import asyncio
import json
import os
import socket
import tempfile

import uvicorn


async def check(app, model, key, bodies):
    async def observed(scope, receive, send):
        async def status(message):
            if message["type"] == "http.response.start":
                print("RECEIPT " + json.dumps({"path": scope["path"], "status": message["status"]}), flush=True)
            await send(message)
        await app(scope, receive, status)

    with tempfile.TemporaryDirectory() as home, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        server = uvicorn.Server(uvicorn.Config(observed, lifespan="off", log_config=None))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        proc = None
        try:
            while not server.started:
                await asyncio.sleep(0.01)
            env = dict(os.environ, HOME=home, CODEX_HOME=home, FIXTURE_KEY=key)
            binary = "/fixture/codex"
            version = await asyncio.create_subprocess_exec(binary, "--version", env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            assert (await version.communicate())[0].strip() == b"codex-cli 0.167.2"
            proc = await asyncio.create_subprocess_exec(
                binary, "exec", "--skip-git-repo-check", "--sandbox", "read-only", "-m", model,
                "-c", 'model_provider="fixture"', "-c", 'model_providers.fixture.name="Fixture"',
                "-c", f'model_providers.fixture.base_url="{url}"', "-c", 'model_providers.fixture.env_key="FIXTURE_KEY"',
                "-c", 'model_providers.fixture.wire_api="responses"', "-c", 'web_search="disabled"',
                "Check the current goal.", env=env, cwd=home, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 40)
            print("RECEIPT " + json.dumps(dict(cli_exit=proc.returncode, transports=len(bodies),
                  http_400=b"400 Bad Request" in stderr)), flush=True)
            assert proc.returncode == 0 and len(bodies) == 2 and b"goal-received" in stdout
            tools = bodies[0].request["tools"]
            assert any(t["type"] == "namespace" and t["tools"] for t in tools)
            assert any(t["name"] == "get_goal" for t in tools)
            history = bodies[1].request["input"]
            assert any(t.get("name") == "get_goal" for t in history)
            assert any(t.get("type") == "function_call_output" and "goal" in str(t["output"]).lower() and "unsupported" not in str(t["output"]).lower() for t in history)
            print("CHECK codex_native_goal_tool_roundtrip", flush=True)
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            server.should_exit = True
            await task
