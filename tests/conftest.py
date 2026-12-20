"""Test infrastructure: real Postgres, moto S3 server, mock LLM + MCP servers, the app on a real port.

Set TEST_PG_URL to a Postgres server URL (a superuser able to CREATE DATABASE); each session
creates and drops its own database.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import sys
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import psycopg
import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
# Local mock servers must never go through a sandbox/CI HTTP proxy.
for _k in ("NO_PROXY", "no_proxy"):
    os.environ[_k] = ",".join(filter(None, [os.environ.get(_k, ""), "127.0.0.1", "localhost"]))
sys.path.insert(0, str(ROOT))

from tests.mocks import LLMControl, MCPControl, llm_app, mcp_app  # noqa: E402

PG_BASE = os.environ.get("TEST_PG_URL", "postgresql://postgres@127.0.0.1:54329/postgres")
PASSWORD = "correct horse battery staple"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_db(name: str) -> str:
    with psycopg.connect(PG_BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}"')
        c.execute(f'CREATE DATABASE "{name}"')
    return PG_BASE.rsplit("/", 1)[0] + "/" + name


def drop_db(name: str) -> None:
    with psycopg.connect(PG_BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


async def serve(app: Any, port: int) -> tuple[uvicorn.Server, asyncio.Task[Any]]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    return server, task


@pytest.fixture(scope="session")
def db_url() -> Any:
    name = f"lanternkeep_test_{uuid.uuid4().hex[:8]}"
    url = make_db(name)
    yield url
    drop_db(name)


@pytest.fixture(scope="session")
def s3() -> Any:
    from moto.server import ThreadedMotoServer
    import boto3

    port = free_port()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    endpoint = f"http://127.0.0.1:{port}"
    client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                          aws_access_key_id="test", aws_secret_access_key="test")
    client.create_bucket(Bucket="lanternkeep-test")
    yield {"endpoint": endpoint, "client": client, "bucket": "lanternkeep-test"}
    server.stop()


@pytest.fixture(scope="session")
async def llm() -> AsyncIterator[dict[str, Any]]:
    ctl = LLMControl()
    port = free_port()
    server, task = await serve(llm_app(ctl), port)
    yield {"ctl": ctl, "base": f"http://127.0.0.1:{port}/v1"}
    server.should_exit = True
    await task


@pytest.fixture(scope="session")
async def mcp() -> AsyncIterator[dict[str, Any]]:
    ctl = MCPControl()
    port = free_port()
    server, task = await serve(mcp_app(ctl), port)
    yield {"ctl": ctl, "base": f"http://127.0.0.1:{port}"}
    server.should_exit = True
    server.force_exit = True
    task.cancel()


@pytest.fixture(scope="session")
async def app_server(db_url: str, s3: dict[str, Any], llm: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    env = {
        "DATABASE_URL": db_url,
        "APP_PASSWORD": PASSWORD,
        "ENCRYPTION_KEY": base64.b64encode(os.urandom(32)).decode(),
        "S3_ENDPOINT": s3["endpoint"], "S3_REGION": "us-east-1", "S3_BUCKET": s3["bucket"],
        "S3_ACCESS_KEY_ID": "test", "S3_SECRET_ACCESS_KEY": "test", "S3_FORCE_PATH_STYLE": "true",
        "PROVIDER_1_NAME": "EnvMock", "PROVIDER_1_BASE_URL": llm["base"], "PROVIDER_1_API_KEY": "env-key-abcdef123",
        "PROVIDER_1_MODELS": "mock-chat,mock-embed,mock-rerank",
        "MAX_UPLOAD_MB": "2",
    }
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    from agent.config import load_config
    from agent.web.app import create_app

    cfg = load_config(env_file=None)
    app = create_app(cfg)
    port = free_port()
    server, task = await serve(app, port)
    svc = app.state.svc
    await svc.wait_ready()
    yield {"base": f"http://127.0.0.1:{port}", "svc": svc, "cfg": cfg, "app": app, "env": env, "port": port}
    server.should_exit = True
    await task
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture
async def anon(app_server: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=app_server["base"], headers={"Origin": app_server["base"]}, timeout=30) as c:
        yield c


@pytest.fixture
async def client(app_server: dict[str, Any], llm: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    llm["ctl"].reset()
    llm["ctl"].rerank_mode = "results"
    llm["ctl"].rerank_favorite = ""
    llm["ctl"].rerank_calls.clear()
    async with httpx.AsyncClient(base_url=app_server["base"], headers={"Origin": app_server["base"]}, timeout=30) as c:
        r = await c.post("/api/login", json={"password": PASSWORD})
        assert r.status_code == 200, r.text
        # default model = env provider mock-chat
        r = await c.patch("/api/settings", json={"default_chat_model": "env1::mock-chat", "default_embedding_model": "",
                                                 "default_rerank_model": ""})
        assert r.status_code == 200, r.text
        yield c


async def read_sse(client: httpx.AsyncClient, gid: str, stop_after: int | None = None, timeout: float = 20) -> list[dict[str, Any]]:
    """Read a generation's SSE stream until done (or until `stop_after` events, then disconnect)."""
    events: list[dict[str, Any]] = []

    async def run() -> None:
        async with client.stream("GET", f"/api/generations/{gid}/events") as resp:
            assert resp.status_code == 200
            etype = None
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    etype = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    events.append(data)
                    if etype == "done":
                        return
                    if stop_after is not None and len(events) >= stop_after:
                        return

    await asyncio.wait_for(run(), timeout=timeout)
    return events


async def wait_gen(svc: Any, gid: str, timeout: float = 20) -> str:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        row = await svc.db.fetchrow("SELECT status FROM generations WHERE id=%s", (gid,))
        if row and row["status"] not in ("running",) and gid not in svc.engine.live:
            return row["status"]
        await asyncio.sleep(0.05)
    raise TimeoutError(gid)


async def new_conv(client: httpx.AsyncClient, **kw: Any) -> str:
    r = await client.post("/api/conversations", json=kw)
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def send(client: httpx.AsyncClient, cid: str, text: str) -> str:
    r = await client.post(f"/api/conversations/{cid}/messages", json={"content": text})
    assert r.status_code == 200, r.text
    return r.json()["generation_id"]
