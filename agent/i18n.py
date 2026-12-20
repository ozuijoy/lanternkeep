"""Data-driven, pluggable locales.

Every locale is one JSON file in the locales directory:

    {
      "meta": {"code": "...", "name": "<endonym>", "match": ["<bcp47 prefix>", ...],
               "dir": "ltr" | "rtl", "fallback": true?},
      "strings": {"key": "text with {param}", ...}
    }

Nothing in the code knows which languages exist. Adding a language means dropping
in one file. The fallback locale is DEFAULT_LOCALE (env) when it names a loaded
locale, else the file whose meta has "fallback": true, else the first by code.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("agent.i18n")

_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,34}$")


@dataclass
class Locale:
    code: str
    name: str
    match: list[str]
    dir: str
    strings: dict[str, str]
    is_fallback_hint: bool = False
    aliases: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {"code": self.code, "name": self.name, "dir": self.dir}


class Locales:
    def __init__(self, directory: Path, default_code: str = "") -> None:
        self.directory = Path(directory)
        self.locales: dict[str, Locale] = {}
        self._load()
        self.fallback = self._pick_fallback(default_code)
        self._merged: dict[str, dict[str, str]] = {}

    # ------------------------------------------------------------------ loading
    def _load(self) -> None:
        if not self.directory.is_dir():
            log.error("locales directory missing: %s", self.directory)
            return
        for path in sorted(self.directory.glob("*.json")):
            if path.name.startswith("_"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                meta = data.get("meta") or {}
                strings = data.get("strings") or {}
                code = str(meta.get("code") or path.stem)
                if not _CODE_RE.match(code):
                    raise ValueError("invalid code")
                if not isinstance(strings, dict):
                    raise ValueError("strings must be an object")
                match = [str(m) for m in (meta.get("match") or [code]) if str(m).strip()]
                d = "rtl" if str(meta.get("dir", "ltr")).lower() == "rtl" else "ltr"
                self.locales[code] = Locale(
                    code=code,
                    name=str(meta.get("name") or code),
                    match=match,
                    dir=d,
                    strings={str(k): str(v) for k, v in strings.items()},
                    is_fallback_hint=bool(meta.get("fallback")),
                    aliases=[str(a) for a in (meta.get("aliases") or []) if str(a).strip()],
                )
            except Exception as exc:  # pragma: no cover - defensive
                log.error("skipping locale file %s: %s", path.name, exc)

    def _pick_fallback(self, default_code: str) -> str:
        if default_code:
            found = self.resolve(default_code)
            if found:
                return found
            log.warning("DEFAULT_LOCALE %r not found among locale files", default_code)
        for code, loc in self.locales.items():
            if loc.is_fallback_hint:
                return code
        return next(iter(sorted(self.locales)), "")

    # ------------------------------------------------------------------ lookup
    def list(self) -> list[dict[str, Any]]:
        return [self.locales[c].public() for c in sorted(self.locales)]

    def resolve(self, code: str | None) -> str | None:
        """Return the canonical code for `code` (case-insensitive), or None."""
        if not code:
            return None
        low = code.strip().lower()
        for c in self.locales:
            if c.lower() == low:
                return c
        for c, loc in self.locales.items():  # old codes kept working after a rename
            if any(a.lower() == low for a in loc.aliases):
                return c
        return None

    def strings(self, code: str) -> dict[str, str]:
        """Strings of `code`, with keys missing from it filled from the fallback."""
        code = self.resolve(code) or self.fallback
        if code not in self._merged:
            base = dict(self.locales[self.fallback].strings) if self.fallback in self.locales else {}
            if code in self.locales:
                base.update(self.locales[code].strings)
            self._merged[code] = base
        return self._merged[code]

    def t(self, code: str | None, key: str, /, **params: Any) -> str:
        text = self.strings(code or self.fallback).get(key, key)
        if params:
            try:
                return text.format(**params)
            except (KeyError, IndexError, ValueError):
                return text
        return text

    def dir_of(self, code: str) -> str:
        loc = self.locales.get(code)
        return loc.dir if loc else "ltr"

    # ------------------------------------------------------------- negotiation
    def negotiate(self, accept_language: str | None) -> str:
        """Pick a locale for an Accept-Language header using each file's match prefixes."""
        if not accept_language:
            return self.fallback
        tags: list[tuple[float, int, str]] = []
        for i, part in enumerate(accept_language.split(",")):
            piece = part.strip()
            if not piece:
                continue
            tag, _, params = piece.partition(";")
            q = 1.0
            for p in params.split(";"):
                p = p.strip()
                if p.startswith("q="):
                    try:
                        q = float(p[2:])
                    except ValueError:
                        q = 0.0
            if q > 0 and tag.strip() != "*":
                tags.append((-q, i, tag.strip().lower()))
        for _, _, tag in sorted(tags):
            best: tuple[int, str] | None = None
            for code, loc in self.locales.items():
                for prefix in [code, *loc.match]:
                    p = prefix.lower()
                    if tag == p or tag.startswith(p + "-"):
                        score = len(p) + (1000 if tag == p else 0)
                        if best is None or score > best[0]:
                            best = (score, code)
            if best:
                return best[1]
        return self.fallback
