"""Exercise native spend callbacks, queue, Prisma writer and SQL read-back on private PG."""
import asyncio
import json
import os
import subprocess
from collections import Counter

import litellm
from litellm.proxy import proxy_server as proxy
from litellm.proxy._types import hash_token
from litellm.proxy.hooks.proxy_track_cost_callback import _ProxyDBLogger
from litellm.proxy.utils import PrismaClient, ProxyUpdateSpend
from openai import AsyncOpenAI

from client import check as client_check, consume, disconnect


async def check(app, keys, model, bodies, attempts, secrets):
    assert os.environ["DATABASE_URL"] == "postgresql://postgres@127.0.0.1:5432/postgres"
    schema = subprocess.run(["/opt/prisma/binaries/node_modules/.bin/prisma", "db", "push",
                             "--schema=/app/schema.prisma", "--skip-generate"], capture_output=True)
    if schema.returncode:
        print("RECEIPT " + json.dumps({"schema_error":schema.stderr.decode()[-750:]}), flush=True)
        raise RuntimeError("isolated schema creation failed: " + schema.stderr.decode()[-200:])
    db = PrismaClient(os.environ["DATABASE_URL"], proxy.proxy_logging_obj)
    await db.connect()
    proxy.prisma_client = db
    proxy.general_settings["store_prompts_in_spend_logs"] = True
    logger = _ProxyDBLogger()
    litellm._async_success_callback.append(logger)
    litellm.callbacks.append(logger)
    approved = {hash_token(keys[label]): label for label in ("lbw-key", "djq-key", "wyl-key")}

    async def flush():
        # Capture native pre-insert rows and run the actual database writer.
        await asyncio.sleep(0.5)
        queue = list(db.spend_log_transactions)
        await ProxyUpdateSpend.update_spend_logs(0, db, None, proxy.proxy_logging_obj)
        rows = await db.db.query_raw('SELECT * FROM "LiteLLM_SpendLogs" ORDER BY "startTime"')
        assert not any(m in str((queue, rows)) for m in [*secrets, *keys.values(), "private-fixture-diagnostic"])
        return queue, rows

    try:
        await client_check(app, keys, model, bodies, attempts, ["tools"])
        queue, rows = await flush()
        print("RECEIPT " + json.dumps({"pending_success": len(queue), "pg_success": len(rows),
              "distinct": len({r["request_id"] for r in queue}), "tokens": [r["total_tokens"] for r in rows]}), flush=True)
        assert len(queue) == len(rows) == len({r["request_id"] for r in queue}) == 6
        assert {r["request_id"] for r in queue} == {r["request_id"] for r in rows}
        assert [approved[r["api_key"]] for r in rows] == ["lbw-key", "lbw-key", "djq-key", "djq-key", "wyl-key", "wyl-key"]
        assert all((r["prompt_tokens"], r["completion_tokens"], r["total_tokens"]) == (11, 7, 18) for r in rows)
        assert all(r["team_id"] == "fixture-team" and r["user"] == "fixture-user" for r in rows)
        await client_check(app, keys, model, bodies, attempts, ["acl"])
        sdk = AsyncOpenAI(base_url="http://fixture/v1", http_client=app, api_key=keys["lbw-key"], max_retries=0)
        failed = (await consume(sdk, model=model, input="failed"))[-1]
        assert failed.response.usage.total_tokens == 18
        queue, after_failure = await flush()
        print("RECEIPT " + json.dumps({"failure_queue": len(queue), "rows_after_failure": len(after_failure)}), flush=True)
        assert len(queue) == 1 and len(after_failure) == 7
        failure = after_failure[-1]
        assert failure["status"] == "failure" and failure["total_tokens"] == 18 and approved[failure["api_key"]] == "lbw-key"
        await disconnect(app, keys["djq-key"], model, bodies, "cancel")
        queue, after_cancel = await flush()
        print("RECEIPT " + json.dumps({"cancel_queue":len(queue), "rows_after_cancel": len(after_cancel)}), flush=True)
        assert all(r["total_tokens"] == 0 and r["spend"] == 0 and r["status"] == "failure" for r in queue)
        assert len(after_cancel) == 7 + len(queue) and len(queue) <= 1
    finally:
        await db.disconnect()
