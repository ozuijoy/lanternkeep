from __future__ import annotations

import httpx
import pytest

from agent.errors import AppError
from agent.netguard import assert_public_url, guarded_get, ip_is_public
from agent.tools.web import html_to_text


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost:8080/", "http://10.1.2.3/", "http://192.168.0.1/",
    "http://172.16.5.4/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "http://0.0.0.0/",
    "http://[::ffff:127.0.0.1]/", "http://100.64.0.1/", "http://foo.localhost/", "http://printer.local/",
])
async def test_blocked_targets(url):
    with pytest.raises(AppError) as e:
        await assert_public_url(url)
    assert e.value.code in ("netguard.blocked", "netguard.dns_failed")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/", "gopher://x", "http:///nohost"])
async def test_bad_schemes(url):
    with pytest.raises(AppError) as e:
        await assert_public_url(url)
    assert e.value.code == "netguard.bad_url"


def test_ip_classification():
    assert ip_is_public("93.184.216.34") and ip_is_public("2606:4700::1111")
    for ip in ("127.0.0.1", "10.0.0.1", "169.254.1.1", "::1", "fc00::1", "fe80::1", "224.0.0.1", "::ffff:10.0.0.1"):
        assert not ip_is_public(ip)


async def test_redirect_to_private_is_blocked():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:6379/"})
        return httpx.Response(200, text="internal secret")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(AppError) as e:
            await guarded_get(http, "http://93.184.216.34/start")
        assert e.value.code == "netguard.blocked"


async def test_body_capped():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 50_000))) as http:
        resp, body, final = await guarded_get(http, "http://93.184.216.34/", max_bytes=1000)
        assert len(body) == 1000


def test_html_to_text():
    title, text = html_to_text("<html><head><title>T</title><script>evil()</script></head><body><h1>Hi</h1><p>a &amp; b</p></body></html>")
    assert title == "T" and "evil" not in text and "Hi" in text and "a & b" in text
