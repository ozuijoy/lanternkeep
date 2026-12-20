"""i18n: pluggable locale files, key parity, no hard-coded UI strings or language identifiers in source."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from agent.i18n import Locales

ROOT = Path(__file__).resolve().parents[1]
LOCALES_DIR = ROOT / "agent" / "locales"
STATIC = ROOT / "static"
SOURCES = [p for p in [*ROOT.glob("*.py"), *(ROOT / "agent").rglob("*.py"), *STATIC.glob("*.js"), *STATIC.glob("*.html")]]
LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")


def load_files() -> dict[str, dict]:
    return {p.name: json.loads(p.read_text(encoding="utf-8")) for p in LOCALES_DIR.glob("*.json") if not p.name.startswith("_")}


def fallback_strings() -> dict[str, str]:
    loc = Locales(LOCALES_DIR)
    return loc.locales[loc.fallback].strings


# ------------------------------------------------------------------ locale files
def test_locale_files_have_metadata_and_same_keys():
    files = load_files()
    assert len(files) >= 2
    fb = set(fallback_strings())
    for name, data in files.items():
        meta = data["meta"]
        assert meta["code"] and meta["name"] and meta["match"], name
        assert meta.get("dir", "ltr") in ("ltr", "rtl")
        keys = set(data["strings"])
        assert keys == fb, f"{name}: missing {sorted(fb - keys)[:10]} extra {sorted(keys - fb)[:10]}"
        for k, v in data["strings"].items():
            assert isinstance(v, str) and v.strip(), f"{name}:{k} is empty"
            # placeholders must match the fallback's
            assert set(re.findall(r"\{(\w+)\}", v)) == set(re.findall(r"\{(\w+)\}", fallback_strings()[k])), f"{name}:{k}"


def test_drop_in_locale_and_runtime_fallback(tmp_path):
    for p in LOCALES_DIR.glob("*.json"):
        (tmp_path / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    fb_strings = fallback_strings()
    some_key = next(iter(fb_strings))
    (tmp_path / "xx-Test.json").write_text(json.dumps({
        "meta": {"code": "xx-Test", "name": "Testish", "match": ["xx", "yy-ZZ"], "dir": "rtl"},
        "strings": {some_key: "TRANSLATED"},
    }), encoding="utf-8")
    loc = Locales(tmp_path)
    assert "xx-Test" in [l["code"] for l in loc.list()]
    assert loc.dir_of("xx-Test") == "rtl"
    merged = loc.strings("xx-Test")
    assert merged[some_key] == "TRANSLATED"
    other = next(k for k in fb_strings if k != some_key)
    assert merged[other] == fb_strings[other]  # missing keys fall back
    assert loc.negotiate("xx-AA,en;q=0.5") == "xx-Test"
    assert loc.negotiate("yy-ZZ") == "xx-Test"
    assert loc.negotiate("qq") == loc.fallback
    assert loc.t("xx-Test", "no.such.key") == "no.such.key"
    # DEFAULT_LOCALE overrides the file's fallback hint
    assert Locales(tmp_path, "xx-test").fallback == "xx-Test"


def test_negotiation_uses_match_prefixes():
    loc = Locales(LOCALES_DIR)
    for code, l in loc.locales.items():
        for prefix in l.match:
            assert loc.negotiate(f"{prefix};q=0.9") == code or any(
                prefix.lower() in [m.lower() for m in o.match] for c2, o in loc.locales.items() if c2 != code
            )
            assert loc.negotiate(f"{prefix}-XX") in loc.locales
    assert loc.negotiate("") == loc.fallback
    assert loc.negotiate("*") == loc.fallback


# ------------------------------------------------------------------ keys used by the UI exist
def js_keys() -> set[str]:
    keys: set[str] = set()
    namespaces = {k.split(".")[0] for k in fallback_strings()}
    for p in STATIC.glob("*.js"):
        src = p.read_text(encoding="utf-8")
        for m in re.finditer(r"'([a-z]+\.[a-z0-9_.]+)'", src):
            if m.group(1).split(".")[0] in namespaces:
                keys.add(m.group(1))
    return keys


def html_keys() -> set[str]:
    keys = set()
    for p in STATIC.glob("*.html"):
        keys |= set(re.findall(r'data-i18n(?:-[a-z-]+)?="([^"]+)"', p.read_text(encoding="utf-8")))
    return keys


def test_all_ui_keys_exist():
    fb = fallback_strings()
    used = js_keys() | html_keys()
    prefixes = {k for k in used if k.endswith("_") or k.endswith(".")}
    missing = sorted(k for k in used - prefixes if k not in fb)
    assert not missing, missing
    for pre in prefixes:
        assert any(k.startswith(pre) and k != pre for k in fb), pre


def test_every_error_code_has_a_message():
    fb = fallback_strings()
    codes: set[str] = set()
    for p in (ROOT / "agent").rglob("*.py"):
        src = p.read_text(encoding="utf-8")
        codes |= set(re.findall(r'AppError\(\s*"([a-z_.]+)"', src))
        codes |= set(re.findall(r'error_body\(request, "([a-z_.]+)"', src))
        codes |= set(re.findall(r'\d{3}: "([a-z_.]+)"', src))
    codes |= {"internal", "network"}
    missing = sorted(c for c in codes if f"err.{c}" not in fb)
    assert not missing, missing


# ------------------------------------------------------------------ nothing hard-coded
class _TextNodes(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.bad: list[str] = []
        self.stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for attr in ("placeholder", "title", "aria-label", "alt", "label"):
            if a.get(attr) and LETTER.search(a[attr]):
                self.bad.append(f"<{tag} {attr}={a[attr]!r}>")
        if tag == "html" and "lang" in a:
            self.bad.append("<html lang> must be set at runtime")
        if tag not in ("br", "meta", "link", "input", "img", "hr"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_data(self, data):
        if self.stack and self.stack[-1] in ("script", "style"):
            return
        if LETTER.search(data):
            self.bad.append(data.strip())


def test_no_hardcoded_text_in_html():
    for p in STATIC.glob("*.html"):
        parser = _TextNodes()
        parser.feed(p.read_text(encoding="utf-8"))
        assert not parser.bad, f"{p.name}: {parser.bad}"


JS_PATTERNS = [
    re.compile(r"\.(textContent|innerText|placeholder|title|value)\s*=\s*(['\"])(?:(?!\2).)*[^\W\d_](?:(?!\2).)*\2"),
    re.compile(r"\b(text|title|placeholder|label|'aria-label')\s*:\s*(['\"])(?:(?!\2).)*[^\W\d_](?:(?!\2).)*\2"),
    re.compile(r"\b(alert|confirm|prompt|toast)\(\s*['\"]"),
    re.compile(r"createTextNode\(\s*['\"][^'\"]*[^\W\d_]"),
]


def test_no_hardcoded_text_in_js():
    for p in STATIC.glob("*.js"):
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            line = re.sub(r"\\u[0-9A-Fa-f]{4}", "", line)  # escaped symbols are not text
            for pat in JS_PATTERNS:
                assert not pat.search(line), f"{p.name}:{i}: {line.strip()}"


def test_no_language_identifiers_in_source():
    files = load_files()
    idents: set[str] = set()
    names: set[str] = set()
    for data in files.values():
        meta = data["meta"]
        idents.add(meta["code"].lower())
        idents |= {m.lower() for m in meta["match"]}
        names.add(meta["name"])
    for p in SOURCES:
        src = p.read_text(encoding="utf-8")
        assert not CJK.search(src), f"{p.name} contains CJK text"
        for name in names:
            assert name not in src, f"{p.name} mentions language name {name!r}"
        for ident in idents:
            pat = re.compile(r"""(['"`])""" + re.escape(ident) + r"""\1""", re.IGNORECASE)
            assert not pat.search(src), f"{p.name} hard-codes language code {ident!r}"
            assert not re.search(r"lang\s*=\s*['\"]?" + re.escape(ident) + r"\b", src, re.IGNORECASE), p.name


# ------------------------------------------------------------------ API behaviour
async def test_locale_api_and_negotiation(anon, app_server):
    svc = app_server["svc"]
    loc = svc.locales
    others = [c for c in loc.locales if c != loc.fallback]
    assert others
    target = others[0]
    header = loc.locales[target].match[-1] + "-XX,en;q=0.1"
    r = await anon.get("/api/i18n/locales", headers={"Accept-Language": header})
    d = r.json()
    assert {l["code"] for l in d["locales"]} == set(loc.locales) and d["current"] == target and d["fallback"] == loc.fallback
    r = await anon.get("/api/i18n/locales", headers={"Accept-Language": "qq-QQ"})
    assert r.json()["current"] == loc.fallback
    r = await anon.get(f"/api/i18n/strings/{target}")
    assert r.json()["strings"] == loc.strings(target)
    r = await anon.get("/api/i18n/strings/does-not-exist")
    assert r.json()["code"] == loc.fallback
    # localized server errors follow Accept-Language, then the cookie set by PUT /api/locale
    r = await anon.post("/api/login", json={"password": "bad"}, headers={"Accept-Language": header})
    assert r.json()["error"]["message"] == loc.t(target, "err.auth.invalid_password")
    r = await anon.put("/api/locale", json={"code": loc.fallback})
    assert r.status_code == 200 and "lang=" in r.headers["set-cookie"]
    r = await anon.post("/api/login", json={"password": "bad"}, headers={"Accept-Language": header})
    assert r.json()["error"]["message"] == loc.t(loc.fallback, "err.auth.invalid_password")
    r = await anon.put("/api/locale", json={"code": "nope-NOPE"})
    assert r.json()["error"]["code"] == "i18n.unknown_locale"
    svc.limiter.fails.clear()
    svc.limiter.global_fails.clear()


async def test_locale_saved_as_server_setting(client, app_server):
    loc = app_server["svc"].locales
    target = next(c for c in loc.locales if c != loc.fallback)
    await client.put("/api/locale", json={"code": target})
    assert (await client.get("/api/settings")).json()["ui_locale"] == target
    client.cookies.delete("lang")
    r = await client.get("/api/conversations/does-not-exist")
    assert r.json()["error"]["message"] == loc.t(target, "err.chat.not_found")
    await client.patch("/api/settings", json={"ui_locale": ""})


def test_zh_tw_code_and_old_alias():
    from pathlib import Path
    from agent.i18n import Locales
    loc = Locales(Path(__file__).resolve().parent.parent / "agent" / "locales", "zh-Hant")
    assert "zh-TW" in loc.locales and "zh-Hant" not in loc.locales
    assert loc.fallback == "zh-TW"  # old DEFAULT_LOCALE value still works
    assert loc.resolve("zh-hant") == "zh-TW"
    assert loc.resolve("zh-Hant-TW") == "zh-TW"
    assert loc.negotiate("zh-TW,zh;q=0.9") == "zh-TW"
