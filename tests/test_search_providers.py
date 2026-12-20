"""Web search providers with mocked HTTP: Jina, Tavily, Serper, LangSearch, SearXNG, DuckDuckGo."""
from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from agent.errors import AppError
from agent.tools import web
from tests.conftest import new_conv, send, wait_gen

DDG_HTML = """<html><body>
<div class="result results_links results_links_deep result--ad">
  <div class="links_main"><a rel="nofollow" class="result__a" href="https://duckduckgo.com/y.js?ad_domain=x&amp;u3=1">Buy stuff</a>
  <a class="result__snippet" href="#">An advert</a></div>
</div>
<div class="result results_links results_links_deep web-result">
  <div class="links_main links_deep result__body">
    <h2 class="result__title"><a rel="nofollow" class="result__a"
      href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.postgresql.org%2Fdocs%2Fcurrent%2Fpgtrgm.html&amp;rut=abc">PostgreSQL: <b>pg_trgm</b></a></h2>
    <a class="result__snippet" href="//duckduckgo.com/l/?uddg=x">The <b>pg_trgm</b> module provides   trigram matching.</a>
  </div>
</div>
<div class="result results_links web-result"><div class="links_main">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://example.com/direct">Direct link</a></h2>
  <a class="result__snippet">Second &amp; snippet</a></div></div>
</body></html>"""


def mock_http(routes: dict):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        key = f"{request.method} {request.url.host}{request.url.path}"
        fn = routes.get(key)
        if fn is None:
            return httpx.Response(404, text="no route " + key)
        return fn(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


def test_search_ready():
    assert web.search_ready("duckduckgo")
    assert web.search_ready("searxng", base_url="http://searx:8080") and not web.search_ready("searxng")
    for p in ("jina", "tavily", "serper", "langsearch"):
        assert web.search_ready(p, api_key="k") and not web.search_ready(p)
    assert not web.search_ready("") and not web.search_ready("brave", api_key="k")


async def test_not_configured_raises():
    async with httpx.AsyncClient() as http:
        with pytest.raises(AppError) as e:
            await web.web_search(http, "serper", "", "q")
        assert e.value.code == "tools.web_search_not_configured"


async def test_tavily_and_jina():
    http, calls = mock_http({
        "POST api.tavily.com/search": lambda r: httpx.Response(200, json={"results": [{"title": "T", "url": "https://t.example", "content": "tc"}]}),
        "GET s.jina.ai/": lambda r: httpx.Response(200, json={"data": [{"title": "J", "url": "https://j.example", "description": "jd"}]}),
    })
    async with http:
        out = json.loads(await web.web_search(http, "tavily", "tvly-x", "hello", 3))
        assert out["results"] == [{"title": "T", "url": "https://t.example", "content": "tc"}]
        assert calls[-1].headers["authorization"] == "Bearer tvly-x" and json.loads(calls[-1].content)["max_results"] == 3
        out = json.loads(await web.web_search(http, "jina", "jina-x", "a b", 2))
        assert out["results"][0]["content"] == "jd" and calls[-1].url.params["q"] == "a b"


async def test_serper():
    def serper(r: httpx.Request) -> httpx.Response:
        assert r.headers["x-api-key"] == "serper-key"
        body = json.loads(r.content)
        assert body == {"q": "otters", "num": 3}
        return httpx.Response(200, json={
            "answerBox": {"title": "Otter", "link": "https://a.example", "answer": "A semiaquatic mammal"},
            "organic": [{"title": f"O{i}", "link": f"https://o{i}.example", "snippet": f"s{i}"} for i in range(5)],
        })

    http, _ = mock_http({"POST google.serper.dev/search": serper})
    async with http:
        out = json.loads(await web.web_search(http, "serper", "serper-key", "otters", 3))
    assert [r["url"] for r in out["results"]] == ["https://a.example", "https://o0.example", "https://o1.example"]
    assert out["results"][0]["content"] == "A semiaquatic mammal" and out["provider"] == "serper"


async def test_langsearch():
    def ok(r: httpx.Request) -> httpx.Response:
        assert r.headers["authorization"] == "Bearer ls-key" and json.loads(r.content) == {"query": "q", "count": 2}
        return httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": [
            {"name": "L1", "url": "https://l1.example", "snippet": "snip", "summary": "longer summary"},
            {"name": "L2", "url": "https://l2.example", "snippet": "snip2"},
        ]}}})

    http, _ = mock_http({"POST api.langsearch.com/v1/web-search": ok})
    async with http:
        out = json.loads(await web.web_search(http, "langsearch", "ls-key", "q", 2))
    assert out["results"] == [{"title": "L1", "url": "https://l1.example", "content": "longer summary"},
                              {"title": "L2", "url": "https://l2.example", "content": "snip2"}]
    http, _ = mock_http({"POST api.langsearch.com/v1/web-search": lambda r: httpx.Response(200, json={"code": 401, "msg": "bad key"})})
    async with http:
        out = json.loads(await web.web_search(http, "langsearch", "ls-key", "q", 2))
    assert "bad key" in out["error"]


async def test_searxng():
    def ok(r: httpx.Request) -> httpx.Response:
        assert r.url.params["format"] == "json" and r.url.params["q"] == "self hosted"
        return httpx.Response(200, json={"results": [{"title": "S", "url": "https://s.example", "content": "sc"}] * 7})

    http, calls = mock_http({"GET searx.internal/sx/search": ok})
    async with http:
        out = json.loads(await web.web_search(http, "searxng", "", "self hosted", 4, "http://searx.internal/sx/"))
        assert len(out["results"]) == 4 and str(calls[-1].url).startswith("http://searx.internal/sx/search?")
    http, _ = mock_http({"GET searx.internal/search": lambda r: httpx.Response(403, text="forbidden")})
    async with http:
        out = json.loads(await web.web_search(http, "searxng", "", "q", 4, "http://searx.internal"))
    assert "json" in out["error"].lower()


def test_parse_ddg_html():
    res = web.parse_ddg_html(DDG_HTML, 5)
    assert res == [
        {"title": "PostgreSQL: pg_trgm", "url": "https://www.postgresql.org/docs/current/pgtrgm.html",
         "content": "The pg_trgm module provides trigram matching."},
        {"title": "Direct link", "url": "https://example.com/direct", "content": "Second & snippet"},
    ]
    assert len(web.parse_ddg_html(DDG_HTML, 1)) == 1
    assert web.parse_ddg_html("<html>garbage", 5) == []


async def test_duckduckgo():
    def ok(r: httpx.Request) -> httpx.Response:
        form = parse_qs(r.content.decode())
        assert form["q"] == ["pg trgm"] and "Mozilla" in r.headers["user-agent"]
        return httpx.Response(200, text=DDG_HTML, headers={"content-type": "text/html"})

    http, _ = mock_http({"POST html.duckduckgo.com/html/": ok})
    async with http:
        out = json.loads(await web.web_search(http, "duckduckgo", "", "pg trgm", 5))
    assert len(out["results"]) == 2 and out["results"][0]["url"].endswith("pgtrgm.html")
    http, _ = mock_http({"POST html.duckduckgo.com/html/": lambda r: httpx.Response(202, text="<html>anomaly</html>")})
    async with http:
        out = json.loads(await web.web_search(http, "duckduckgo", "", "q", 5))
    assert "rate-limited" in out["error"]
    http, _ = mock_http({"POST html.duckduckgo.com/html/": lambda r: httpx.Response(500)})
    async with http:
        out = json.loads(await web.web_search(http, "duckduckgo", "", "q", 5))
    assert out["error"] == "search failed: HTTP 500"


async def test_http_errors_are_tool_results():
    def boom(r):
        raise httpx.ConnectError("down")

    http, _ = mock_http({"POST google.serper.dev/search": boom, "GET s.jina.ai/": lambda r: httpx.Response(200, text="not json")})
    async with http:
        assert json.loads(await web.web_search(http, "serper", "k", "q"))["error"] == "search failed: ConnectError"
        assert json.loads(await web.web_search(http, "jina", "k", "q"))["error"] == "search failed: unexpected response"


# ------------------------------------------------------------------ settings + agent loop
async def test_search_settings_and_tool_availability(client, llm, app_server):
    r = await client.patch("/api/settings", json={"web_search_provider": "brave"})
    assert r.status_code == 400
    r = await client.patch("/api/settings", json={"searxng_url": "ftp://nope"})
    assert r.status_code == 400 and r.json()["error"]["params"]["key"] == "searxng_url"
    r = await client.patch("/api/settings", json={"serper_api_key": "serper-secret-123456", "langsearch_api_key": "ls-secret-123456"})
    s = r.json()
    assert s["serper_api_key"]["set"] and "serper-secret" not in json.dumps(s) and s["langsearch_api_key"]["set"]
    try:
        # SearXNG through the real HTTP stack (mock server on 127.0.0.1 - allowed: admin-configured URL)
        searx = llm["base"].rsplit("/v1", 1)[0]
        await client.patch("/api/settings", json={"web_search_provider": "searxng", "searxng_url": searx + "/"})
        assert (await client.get("/api/settings")).json()["searxng_url"] == searx
        r = await client.post("/api/search/test", json={"query": "panel hosting"})
        assert r.status_code == 200 and len(r.json()["results"]) == 5 and r.json()["results"][0]["title"] == "Result 1 for panel hosting"
        llm["ctl"].push({"tool_calls": [{"id": "ws1", "name": "web_search", "arguments": {"query": "kyoto", "limit": 2}}]}, {"text": "done"})
        cid = await new_conv(client)
        gid = await send(client, cid, "search the web")
        await wait_gen(app_server["svc"], gid)
        first = llm["ctl"].requests[-2]
        assert any(t["function"]["name"] == "web_search" for t in first["tools"])
        tool = json.loads(next(m for m in (await client.get(f"/api/conversations/{cid}")).json()["messages"] if m["role"] == "tool")["content"])
        assert tool["provider"] == "searxng" and len(tool["results"]) == 2
        # DuckDuckGo needs no key: the tool is offered
        await client.patch("/api/settings", json={"web_search_provider": "duckduckgo"})
        gid = await send(client, cid, "hi")
        await wait_gen(app_server["svc"], gid)
        assert any(t["function"]["name"] == "web_search" for t in llm["ctl"].requests[-1]["tools"])
        # a key provider without a key: no tool, and the test endpoint explains why
        await client.patch("/api/settings", json={"web_search_provider": "tavily"})
        gid = await send(client, cid, "hi")
        await wait_gen(app_server["svc"], gid)
        assert all(t["function"]["name"] != "web_search" for t in llm["ctl"].requests[-1]["tools"])
        r = await client.post("/api/search/test", json={"query": "x"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "tools.web_search_not_configured"
        assert (await client.post("/api/search/test", json={"query": " "})).status_code == 400
    finally:
        await client.patch("/api/settings", json={"web_search_provider": "", "searxng_url": "", "serper_api_key": "",
                                                  "langsearch_api_key": ""})


