"""Dev-only: run Lanternkeep with local mocks (moto S3, mock LLM, mock MCP) for demos and screenshots.

Usage: python devtools/demo_stack.py --pg postgresql://postgres@127.0.0.1:54329/postgres --port 8090
Creates a fresh database `lanternkeep_demo` (--keep-db reuses it, e.g. to test a restart; --s3-endpoint
uses an S3 server that outlives this process). The mock LLM accepts scripted replies on
POST http://127.0.0.1:<port+1>/control/push  (JSON list of steps, see tests/mocks.py).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# Local dev: drop any proxy variables so calls to 127.0.0.1 mocks go direct.
for _k in [k for k in os.environ if k.lower().endswith("_proxy")]:
    del os.environ[_k]

import psycopg  # noqa: E402
import uvicorn  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402

from tests.mocks import LLMControl, MCPControl, llm_app, mcp_app  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg", default="postgresql://postgres@127.0.0.1:54329/postgres")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--db", default="lanternkeep_demo")
    ap.add_argument("--keep-db", action="store_true")
    ap.add_argument("--s3-endpoint", default="")
    a = ap.parse_args()
    if not a.keep_db:
        with psycopg.connect(a.pg, autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{a.db}" WITH (FORCE)')
            c.execute(f'CREATE DATABASE "{a.db}"')
    db_url = a.pg.rsplit("/", 1)[0] + "/" + a.db

    from moto.server import ThreadedMotoServer
    import boto3

    s3_port = a.port + 3
    moto = None
    s3_endpoint = a.s3_endpoint or f"http://127.0.0.1:{s3_port}"
    if not a.s3_endpoint:
        moto = ThreadedMotoServer(ip_address="127.0.0.1", port=s3_port, verbose=False)
        moto.start()
    s3c = boto3.client("s3", endpoint_url=s3_endpoint, region_name="us-east-1",
                       aws_access_key_id="demo", aws_secret_access_key="demo")
    if "lanternkeep-demo" not in [b["Name"] for b in s3c.list_buckets().get("Buckets", [])]:
        s3c.create_bucket(Bucket="lanternkeep-demo")

    ctl = LLMControl()
    llm = llm_app(ctl)

    async def push(request: Request):
        ctl.push(*(await request.json()))
        return JSONResponse({"queued": len(ctl.script)})

    llm.router.routes.append(Route("/control/push", push, methods=["POST"]))
    mcp = mcp_app(MCPControl())

    os.environ.update({
        "DATABASE_URL": db_url, "APP_PASSWORD": "demo-password",
        "ENCRYPTION_KEY": base64.b64encode(b"d" * 32).decode(),
        "S3_ENDPOINT": s3_endpoint, "S3_REGION": "us-east-1", "S3_BUCKET": "lanternkeep-demo",
        "S3_ACCESS_KEY_ID": "demo", "S3_SECRET_ACCESS_KEY": "demo", "S3_FORCE_PATH_STYLE": "true",
        "PROVIDER_1_NAME": "Local vLLM (env)", "PROVIDER_1_BASE_URL": f"http://127.0.0.1:{a.port + 1}/v1",
        "PROVIDER_1_API_KEY": "sk-env-demo-0123456789", "PROVIDER_1_MODELS": "mock-chat,mock-embed",
    })
    from agent.config import load_config
    from agent.web.app import create_app

    app = create_app(load_config(env_file=None))
    servers = [
        uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=a.port, log_level="warning")),
        uvicorn.Server(uvicorn.Config(llm, host="127.0.0.1", port=a.port + 1, log_level="warning")),
        uvicorn.Server(uvicorn.Config(mcp, host="127.0.0.1", port=a.port + 2, log_level="warning")),
    ]
    print(f"demo stack on http://127.0.0.1:{a.port}", flush=True)
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        if moto:
            moto.stop()


if __name__ == "__main__":
    asyncio.run(main())
