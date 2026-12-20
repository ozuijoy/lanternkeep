"""Model tags (chat / embedding / rerank), the /rerank client and reranked knowledge search."""
from __future__ import annotations

import json

import httpx
import pytest

from agent import llm as llm_mod
from agent.errors import AppError
from agent.providers import Provider, infer_tags
from tests.test_files_backup import upload, wait_file


def test_infer_tags():
    assert infer_tags("gpt-4o-mini") == ["chat"]
    assert infer_tags("text-embedding-3-small") == ["embedding"]
    assert infer_tags("BAAI/bge-m3") == ["embedding"]
    assert infer_tags("jina-reranker-v2-base-multilingual") == ["rerank"]
    assert infer_tags("BAAI/bge-reranker-v2-m3") == ["rerank"]
    assert infer_tags("mock-embed") == ["embedding"] and infer_tags("mock-rerank") == ["rerank"]


def test_parse_rerank_shapes():
    assert llm_mod.parse_rerank({"results": [{"index": 1, "relevance_score": 0.2}, {"index": 0, "relevance_score": 0.9}]}, 2) == [(0, 0.9), (1, 0.2)]
    assert llm_mod.parse_rerank({"object": "list", "data": [{"index": 0, "relevance_score": 0.1}]}, 1) == [(0, 0.1)]
    assert llm_mod.parse_rerank([{"index": 0, "score": 3}, {"index": 1, "score": 5}], 2) == [(1, 5.0), (0, 3.0)]
    assert llm_mod.parse_rerank({"data": {"results": [{"index": 0, "relevance_score": 1}]}}, 1) == [(0, 1.0)]
    for bad in ({"nope": 1}, {"results": [{"index": 5, "relevance_score": 1}]}, {"results": [{"index": 0}]},
                {"results": ["x"]}, {"results": [{"index": True, "relevance_score": 1}]}):
        with pytest.raises(AppError) as e:
            llm_mod.parse_rerank(bad, 2)
        assert e.value.code == "llm.bad_rerank_response"


@pytest.mark.parametrize("base,limit_key", [("https://api.jina.ai/v1", "top_n"), ("https://api.voyageai.com/v1", "top_k")])
async def test_rerank_client_request(base, limit_key):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": [{"index": 2, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.5}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        p = Provider("p1", "x", base, "rk-test", ["r"], "db")
        out = await llm_mod.rerank(http, p, "r", "q", ["a", "b", "c"], top_n=2)
    assert out == [(2, 0.8), (0, 0.5)]
    assert seen["url"] == base + "/rerank" and seen["auth"] == "Bearer rk-test"
    assert seen["body"] == {"model": "r", "query": "q", "documents": ["a", "b", "c"], limit_key: 2}


async def test_rerank_client_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        p = Provider("p1", "x", "https://example.com/v1", "", ["r"], "db")
        with pytest.raises(AppError) as e:
            await llm_mod.rerank(http, p, "r", "q", ["a"])
        assert e.value.code == "llm.http_error" and e.value.params["status"] == 429
        assert await llm_mod.rerank(http, p, "r", "q", []) == []


async def test_model_tags_api(client):
    provs = (await client.get("/api/providers")).json()
    env = next(p for p in provs if p["id"] == "env1")
    tags = {mt["model"]: mt for mt in env["model_tags"]}
    assert tags["mock-chat"]["tags"] == ["chat"] and tags["mock-chat"]["inferred"] is True
    assert tags["mock-rerank"]["tags"] == ["rerank"]
    # env providers are read-only, but their models can still be tagged
    r = await client.put("/api/providers/env1/tags", json={"model": "mock-chat", "tags": ["rerank", "chat"]})
    assert r.status_code == 200 and r.json()["tags"] == ["chat", "rerank"]
    m = next(x for x in (await client.get("/api/models")).json() if x["model"] == "mock-chat")
    assert m["tags"] == ["chat", "rerank"] and m["inferred"] is False
    r = await client.put("/api/providers/env1/tags", json={"model": "mock-chat", "tags": ["vision"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "provider.invalid_tags"
    r = await client.put("/api/providers/env1/tags", json={"model": "nope", "tags": ["chat"]})
    assert r.status_code == 404 and r.json()["error"]["code"] == "provider.unknown_model"
    r = await client.put("/api/providers/env1/tags", json={"model": "mock-chat", "tags": None})
    assert r.json() == {"model": "mock-chat", "tags": ["chat"], "inferred": True}
    # tags of a DB provider are dropped with it
    p = (await client.post("/api/providers", json={"name": "Tmp", "base_url": "https://example.com/v1", "models": "m1"})).json()
    await client.put(f"/api/providers/{p['id']}/tags", json={"model": "m1", "tags": ["embedding"]})
    await client.delete(f"/api/providers/{p['id']}")
    svc_rows = (await client.get("/api/providers")).json()
    assert all(x["id"] != p["id"] for x in svc_rows)


async def test_rerank_settings_validation(client):
    r = await client.patch("/api/settings", json={"rerank_candidates": 2})
    assert r.status_code == 400
    r = await client.patch("/api/settings", json={"default_rerank_model": "env1::mock-rerank", "rerank_candidates": 12})
    assert r.json()["default_rerank_model"] == "env1::mock-rerank" and r.json()["rerank_candidates"] == 12
    await client.patch("/api/settings", json={"default_rerank_model": "", "rerank_candidates": 20})


async def test_knowledge_search_with_rerank(client, llm, app_server):
    ctl = llm["ctl"]
    files = []
    try:
        # the first file matches the query terms more often, so hybrid search ranks it first
        files.append(await upload(client, "a.txt", b"otter otter otter habitat survey along the river", "text/plain"))
        files.append(await upload(client, "b.txt", b"otter sighting near the zebra crossing", "text/plain"))
        for f in files:
            await wait_file(client, f["id"], app_server)

        async def search():
            r = await client.post("/api/knowledge/search", json={"query": "otter"})
            return r.json()["results"]

        base = await search()
        assert base[0]["filename"] == "a.txt" and "rerank_score" not in base[0]
        await client.patch("/api/settings", json={"default_rerank_model": "env1::mock-rerank"})
        ctl.rerank_favorite = "zebra"
        hits = await search()
        assert hits[0]["filename"] == "b.txt" and hits[0]["rerank_score"] > hits[1]["rerank_score"]
        call = ctl.rerank_calls[-1]
        assert call["model"] == "mock-rerank" and call["query"] == "otter" and call["top_n"] == min(8, len(call["documents"]))
        assert call["authorization"] == "Bearer env-key-abcdef123" and len(call["documents"]) >= 2
        ctl.rerank_mode = "data"  # Voyage-style response shape
        assert (await search())[0]["filename"] == "b.txt"
        ctl.rerank_mode = "list"  # TEI-style bare list
        assert (await search())[0]["filename"] == "b.txt"
        for mode in ("fail", "bad"):  # graceful fallback to the hybrid order
            ctl.rerank_mode = mode
            hits = await search()
            assert [h["file_id"] for h in hits] == [h["file_id"] for h in base] and "rerank_score" not in hits[0]
        # an unknown rerank model is ignored as well
        await client.patch("/api/settings", json={"default_rerank_model": "ghost::model"})
        assert [h["file_id"] for h in await search()] == [h["file_id"] for h in base]
    finally:
        await client.patch("/api/settings", json={"default_rerank_model": ""})
        for f in files:
            await client.delete(f"/api/files/{f['id']}")
