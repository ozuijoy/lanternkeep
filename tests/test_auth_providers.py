from __future__ import annotations

import base64
import os

import psycopg
import pytest

from agent.auth import SESSION_COOKIE, cookie_secure
from agent.config import Config, load_config
from tests.conftest import PASSWORD


async def test_healthz(anon):
    r = await anon.get("/healthz")
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["db"] == "ok"


async def test_login_page_and_redirect(anon):
    r = await anon.get("/login")
    assert r.status_code == 200 and "login.js" in r.text
    assert "Content-Security-Policy" in r.headers
    r = await anon.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


async def test_api_requires_auth(anon):
    r = await anon.get("/api/conversations")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "auth.required"


async def test_login_cookie_flags_and_logout(anon):
    r = await anon.post("/api/login", json={"password": PASSWORD})
    assert r.status_code == 200
    sc = r.headers["set-cookie"]
    assert SESSION_COOKIE in sc and "HttpOnly" in sc and "SameSite=lax" in sc.replace("Lax", "lax")
    assert (await anon.get("/api/conversations")).status_code == 200
    await anon.post("/api/logout")
    anon.cookies.clear()
    assert (await anon.get("/api/conversations")).status_code == 401


async def test_wrong_password_and_rate_limit(anon, app_server):
    svc = app_server["svc"]
    try:
        for _ in range(5):
            r = await anon.post("/api/login", json={"password": "nope"})
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "auth.invalid_password"
        r = await anon.post("/api/login", json={"password": PASSWORD})
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "auth.rate_limited"
        assert int(r.json()["error"]["params"]["seconds"]) > 0
    finally:
        svc.limiter.fails.clear()
        svc.limiter.global_fails.clear()


async def test_csrf_origin_check(app_server):
    import httpx

    async with httpx.AsyncClient(base_url=app_server["base"]) as c:
        r = await c.post("/api/login", json={"password": PASSWORD})
        assert r.status_code == 403 and r.json()["error"]["code"] == "auth.bad_origin"
        r = await c.post("/api/login", json={"password": PASSWORD}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        r = await c.post("/api/login", json={"password": PASSWORD}, headers={"Referer": app_server["base"] + "/login"})
        assert r.status_code == 200


def test_cookie_secure_modes():
    class Req:
        def __init__(self, scheme, headers=None):
            self.url = type("U", (), {"scheme": scheme})()
            self.headers = headers or {}

    cfg = Config()
    assert cookie_secure(Req("https"), cfg) is True
    assert cookie_secure(Req("http"), cfg) is False
    cfg.trust_proxy = True
    assert cookie_secure(Req("http", {"x-forwarded-proto": "https"}), cfg) is True
    cfg.cookie_secure = "true"
    assert cookie_secure(Req("http"), cfg) is True


def test_config_env_and_dotenv(tmp_path, monkeypatch):
    for k in ("SERVER_PORT", "PORT", "APP_PASSWORD", "ENCRYPTION_KEY", "DATABASE_URL"):
        monkeypatch.delenv(k, raising=False)
    key = base64.b64encode(os.urandom(32)).decode()
    env = tmp_path / ".env"
    env.write_text(f'PORT=9999\nAPP_PASSWORD="pw # not comment"\nENCRYPTION_KEY={key}\nDATABASE_URL=postgresql://x/y\n')
    cfg = load_config(str(env))
    assert cfg.port == 9999 and cfg.app_password == "pw # not comment" and cfg.encryption_key and not cfg.config_errors
    monkeypatch.setenv("SERVER_PORT", "7777")
    assert load_config(None).port == 7777
    monkeypatch.setenv("ENCRYPTION_KEY", "short")
    assert any("ENCRYPTION_KEY" in e for e in load_config(None).config_errors)


async def test_provider_crud_encrypted(client, app_server, llm):
    secret = "sk-test-SECRET-value-998877"
    r = await client.post("/api/providers", json={"name": "Mock", "base_url": llm["base"] + "/", "api_key": secret, "models": "a, b"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert secret not in r.text
    assert p["api_key"]["set"] and p["api_key"]["masked"].endswith(secret[-4:]) and p["models"] == ["a", "b"]
    pid = p["id"]
    lst = await client.get("/api/providers")
    assert secret not in lst.text
    assert any(x["source"] == "env" and x["readonly"] for x in lst.json())
    assert "env-key-abcdef123" not in lst.text
    # stored encrypted
    async with await psycopg.AsyncConnection.connect(app_server["cfg"].database_url) as conn:
        cur = await conn.execute("SELECT api_key_enc FROM providers WHERE id=%s", (pid,))
        enc = (await cur.fetchone())[0]
    assert enc.startswith("v1:") and secret not in enc
    assert app_server["svc"].crypto.decrypt(enc) == secret
    # fetch models from the mock /models
    r = await client.post(f"/api/providers/{pid}/models/fetch")
    assert r.status_code == 200 and "mock-chat" in r.json()["models"]
    # update without key keeps it; with name change
    r = await client.patch(f"/api/providers/{pid}", json={"name": "Mock2"})
    assert r.json()["name"] == "Mock2" and r.json()["api_key"]["set"]
    models = (await client.get("/api/models")).json()
    assert any(m["ref"] == f"{pid}::mock-chat" for m in models)
    # env provider is read-only
    r = await client.delete("/api/providers/env1")
    assert r.status_code == 400 and r.json()["error"]["code"] == "provider.readonly"
    r = await client.post("/api/providers", json={"name": "Bad", "base_url": "ftp://x"})
    assert r.json()["error"]["code"] == "provider.invalid_url"
    assert (await client.delete(f"/api/providers/{pid}")).status_code == 200
    assert all(x["id"] != pid for x in (await client.get("/api/providers")).json())


async def test_settings_secret_masked(client):
    r = await client.patch("/api/settings", json={"tavily_api_key": "tvly-very-secret-1234", "web_search_provider": "tavily"})
    assert r.status_code == 200
    assert "tvly-very-secret-1234" not in r.text and r.json()["tavily_api_key"]["set"]
    r = await client.patch("/api/settings", json={"temperature": 5})
    assert r.status_code == 400 and r.json()["error"]["code"] == "settings.invalid_value"
    r = await client.patch("/api/settings", json={"tavily_api_key": "", "web_search_provider": ""})
    assert not r.json()["tavily_api_key"]["set"]


async def test_migrations_idempotent(app_server, db_url):
    from agent.db import MIGRATIONS_DIR, Database

    svc = app_server["svc"]
    assert await svc.db.migrate() == []
    n_files = len(list(MIGRATIONS_DIR.glob("*.sql")))
    assert await svc.db.fetchval("SELECT count(*) FROM schema_migrations") == n_files
    # Fresh DB: apply twice concurrently, then again.
    from tests.conftest import drop_db, make_db

    url = make_db("lanternkeep_mig_test")
    try:
        import asyncio

        a, b = Database(url), Database(url)
        await a.open(); await b.open()
        r1, r2 = await asyncio.gather(a.migrate(), b.migrate())
        assert sorted(r1 + r2) == list(range(1, n_files + 1))
        assert await a.migrate() == []
        assert await a.fetchval("SELECT lanternkeep_cosine(ARRAY[1,0]::real[], ARRAY[1,0]::real[])") == pytest.approx(1.0)
        await a.close(); await b.close()
    finally:
        drop_db("lanternkeep_mig_test")
