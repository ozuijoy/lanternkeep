"""web_search (Jina, Tavily, Serper, LangSearch, SearXNG or DuckDuckGo) and web_fetch (direct with SSRF guard, or via Jina Reader)."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from ..errors import AppError
from ..netguard import assert_public_url, guarded_get

MAX_FETCH_CHARS = 20_000


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre", "table", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[override]
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    p = _TextExtractor()
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass
    text = "".join(p.out)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return p.title.strip(), text.strip()


# provider -> what it needs: "key" (an API key secret), "url" (a base URL setting) or "" (nothing)
SEARCH_NEEDS: dict[str, str] = {
    "jina": "key", "tavily": "key", "serper": "key", "langsearch": "key", "searxng": "url", "duckduckgo": "",
}
DDG_URL = "https://html.duckduckgo.com/html/"
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"


def search_ready(provider: str, api_key: str = "", base_url: str = "") -> bool:
    need = SEARCH_NEEDS.get(provider or "")
    if need is None:
        return False
    return (need == "key" and bool(api_key)) or (need == "url" and bool(base_url)) or need == ""


class _DDGParser(HTMLParser):
    """Results of DuckDuckGo's HTML endpoint: a.result__a (title/link), .result__snippet."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._field: str | None = None
        self._ad_depth = 0
        self._depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[override]
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "div":
            self._depth += 1
            if "result--ad" in cls and not self._ad_depth:
                self._ad_depth = self._depth
        if self._ad_depth:
            return
        if tag == "a" and "result__a" in cls:
            href = _ddg_target(a.get("href") or "")
            if href:
                self.results.append({"title": "", "url": href, "content": ""})
                self._field = "title"
        elif "result__snippet" in cls and self.results:
            self._field = "content"

    def handle_endtag(self, tag: str) -> None:
        if tag == "div":
            if self._ad_depth and self._depth == self._ad_depth:
                self._ad_depth = 0
            self._depth = max(0, self._depth - 1)
        if tag in ("a", "td", "div") and self._field:
            self._field = None

    def handle_data(self, data: str) -> None:
        if self._field and self.results and not self._ad_depth:
            self.results[-1][self._field] += data


def _ddg_target(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    parts = urlsplit(href)
    if parts.netloc.endswith("duckduckgo.com"):
        if parts.path.startswith("/y.js"):
            return ""  # ad click-through
        target = parse_qs(parts.query).get("uddg", [""])[0]
        return target if target.startswith(("http://", "https://")) else ""
    return href if href.startswith(("http://", "https://")) else ""


def parse_ddg_html(html: str, n: int) -> list[dict[str, str]]:
    p = _DDGParser()
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass
    out = []
    for r in p.results:
        r = {k: " ".join(v.split()) for k, v in r.items()}
        if r["url"] and r not in out:
            out.append(r)
    return out[:n]


async def web_search(
    http: httpx.AsyncClient, provider: str, api_key: str, query: str, n: int = 5, base_url: str = "",
) -> str:
    if not search_ready(provider, api_key, base_url):
        raise AppError("tools.web_search_not_configured", 400)
    n = max(1, min(int(n or 5), 10))
    results: list[dict[str, str]] = []

    def add(title: Any, url: Any, content: Any) -> None:
        results.append({"title": str(title or ""), "url": str(url or ""), "content": str(content or "")[:1500]})

    try:
        if provider == "tavily":
            r = await http.post(
                "https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"query": query, "max_results": n},
                timeout=30,
            )
            r.raise_for_status()
            for it in r.json().get("results", [])[:n]:
                add(it.get("title"), it.get("url"), it.get("content"))
        elif provider == "jina":
            r = await http.get(
                f"https://s.jina.ai/?q={quote(query)}",
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json", "X-Respond-With": "no-content"},
                timeout=40,
            )
            r.raise_for_status()
            for it in (r.json().get("data") or [])[:n]:
                add(it.get("title"), it.get("url"), it.get("description") or it.get("content"))
        elif provider == "serper":
            r = await http.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json={"q": query, "num": n},
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            box = data.get("answerBox") or {}
            if box.get("answer") or box.get("snippet"):
                add(box.get("title"), box.get("link"), box.get("answer") or box.get("snippet"))
            for it in data.get("organic", []):
                if len(results) >= n:
                    break
                add(it.get("title"), it.get("link"), it.get("snippet"))
        elif provider == "langsearch":
            r = await http.post(
                "https://api.langsearch.com/v1/web-search",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"query": query, "count": n},
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            if str(data.get("code", 200)) != "200":
                return json.dumps({"error": f"search failed: {str(data.get('msg') or data.get('message') or data.get('code'))[:200]}"})
            pages = ((data.get("data") or {}).get("webPages") or {}).get("value") or []
            for it in pages[:n]:
                add(it.get("name"), it.get("url"), it.get("summary") or it.get("snippet") or it.get("text"))
        elif provider == "searxng":
            # Admin-configured, usually on a private network: not routed through the SSRF guard.
            r = await http.get(
                f"{base_url.rstrip('/')}/search",
                params={"q": query, "format": "json"},
                headers={"Accept": "application/json"},
                timeout=30,
            )
            if r.status_code == 403:
                return json.dumps({"error": "search failed: SearXNG refused the JSON format (enable 'json' in search.formats of settings.yml)"})
            r.raise_for_status()
            for it in (r.json().get("results") or [])[:n]:
                add(it.get("title"), it.get("url"), it.get("content"))
        elif provider == "duckduckgo":
            r = await http.post(
                DDG_URL, data={"q": query, "kl": "wt-wt"},
                headers={"User-Agent": BROWSER_UA, "Accept": "text/html", "Referer": "https://html.duckduckgo.com/"},
                timeout=20,
            )
            if r.status_code == 202 or (r.status_code == 200 and "anomaly" in r.text[:5000] and "result__a" not in r.text):
                return json.dumps({"error": "search failed: DuckDuckGo rate-limited this server; try again later or use another provider"})
            r.raise_for_status()
            results = parse_ddg_html(r.text, n)
    except httpx.HTTPStatusError as exc:
        return json.dumps({"error": f"search failed: HTTP {exc.response.status_code}"})
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"search failed: {type(exc).__name__}"})
    except ValueError:
        return json.dumps({"error": "search failed: unexpected response"})
    return json.dumps({"provider": provider, "results": results}, ensure_ascii=False)


async def web_fetch(http: httpx.AsyncClient, url: str, jina_key: str = "", via_jina: bool = False) -> str:
    url = (url or "").strip()
    await assert_public_url(url)  # validate target even when going through Jina
    if via_jina and jina_key:
        try:
            r = await http.get(
                f"https://r.jina.ai/{url}",
                headers={"Authorization": f"Bearer {jina_key}", "Accept": "text/plain"},
                timeout=60,
            )
            r.raise_for_status()
            return json.dumps({"url": url, "content": r.text[:MAX_FETCH_CHARS]}, ensure_ascii=False)
        except httpx.HTTPError as exc:
            return json.dumps({"error": f"fetch failed: {type(exc).__name__}"})
    try:
        resp, body, final = await guarded_get(
            http, url, headers={"User-Agent": "Mozilla/5.0 (compatible; lanternkeep/1.0)", "Accept": "text/html,text/plain,*/*"}
        )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"fetch failed: {type(exc).__name__}"})
    ctype = resp.headers.get("content-type", "")
    charset = resp.charset_encoding or "utf-8"
    try:
        raw = body.decode(charset, errors="replace")
    except LookupError:
        raw = body.decode("utf-8", errors="replace")
    title = ""
    if "html" in ctype or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        title, text = html_to_text(raw)
    elif ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
        text = raw
    else:
        return json.dumps({"url": final, "status": resp.status_code, "error": f"unsupported content type {ctype}"})
    return json.dumps(
        {"url": final, "status": resp.status_code, "title": title, "content": text[:MAX_FETCH_CHARS],
         "truncated": len(text) > MAX_FETCH_CHARS},
        ensure_ascii=False,
    )


HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
HTTP_BODY_CAP = 100_000
_DROP_REQ_HEADERS = {"host", "content-length", "transfer-encoding", "connection"}


async def http_request(http: httpx.AsyncClient, args: dict[str, Any]) -> dict[str, Any]:
    """The http_request tool: any method to a public URL (SSRF-guarded), body capped."""
    from ..netguard import guarded_request

    method = str(args.get("method") or "GET").upper()
    if method not in HTTP_METHODS:
        return {"error": f"unsupported method {method}"}
    url = str(args.get("url") or "").strip()
    headers: dict[str, str] = {"User-Agent": "lanternkeep/2.0"}
    raw_h = args.get("headers") or {}
    if not isinstance(raw_h, dict):
        return {"error": "headers must be an object"}
    for k, v in list(raw_h.items())[:50]:
        if str(k).lower() not in _DROP_REQ_HEADERS:
            headers[str(k)[:200]] = str(v)[:4000]
    content: bytes | None = None
    if args.get("json") is not None:
        content = json.dumps(args["json"], ensure_ascii=False).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    elif args.get("body") is not None:
        content = str(args["body"]).encode("utf-8")
    if content is not None and len(content) > 1_000_000:
        return {"error": "request body is larger than 1 MB"}
    try:
        timeout = max(1.0, min(float(args.get("timeout") or 20), 60.0))
    except (TypeError, ValueError):
        timeout = 20.0
    try:
        resp, body, final, truncated = await guarded_request(
            http, method, url, headers=headers, content=content, max_bytes=HTTP_BODY_CAP, timeout=timeout,
        )
    except httpx.HTTPError as exc:
        return {"error": f"request failed: {type(exc).__name__}"}
    ctype = resp.headers.get("content-type", "")
    out: dict[str, Any] = {
        "url": final, "status": resp.status_code,
        "headers": {k: v for k, v in list(resp.headers.items())[:40] if k.lower() != "set-cookie"},
    }
    textual = not body or ctype.startswith("text/") or any(t in ctype for t in ("json", "xml", "javascript", "form-urlencoded"))
    if textual:
        try:
            out["body"] = body.decode(resp.charset_encoding or "utf-8", errors="replace")
        except LookupError:
            out["body"] = body.decode("utf-8", errors="replace")
    else:
        out["body"] = None
        out["body_note"] = f"binary content ({ctype or 'unknown type'}), {len(body)} bytes not shown"
    if truncated:
        out["truncated"] = True
    return out
