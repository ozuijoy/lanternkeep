"""Single-user auth: password login, signed session cookie, rate limiting, Origin-based CSRF guard."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from starlette.requests import Request

from .config import Config

SESSION_COOKIE = "lanternkeep_session"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class SessionSigner:
    def __init__(self, secret: bytes, ttl_hours: int) -> None:
        self.secret = secret
        self.ttl = ttl_hours * 3600

    def issue(self) -> str:
        exp = int(time.time()) + self.ttl
        payload = f"{exp}.{_b64(os.urandom(12))}"
        sig = hmac.new(self.secret, payload.encode(), hashlib.sha256).digest()
        return f"{payload}.{_b64(sig)}"

    def verify(self, token: str | None) -> bool:
        if not token or token.count(".") != 2:
            return False
        exp_s, nonce, sig = token.split(".")
        payload = f"{exp_s}.{nonce}"
        expected = _b64(hmac.new(self.secret, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, sig):
            return False
        try:
            return int(exp_s) > time.time()
        except ValueError:
            return False


def check_password(cfg: Config, given: str) -> bool:
    if not cfg.app_password:
        return False
    return hmac.compare_digest(
        hashlib.sha256(given.encode()).digest(), hashlib.sha256(cfg.app_password.encode()).digest()
    )


class LoginRateLimiter:
    """Failure-based limiter: per client IP and a global ceiling, over a sliding window."""

    def __init__(self, per_ip: int = 5, global_max: int = 30, window: int = 900) -> None:
        self.per_ip = per_ip
        self.global_max = global_max
        self.window = window
        self.fails: dict[str, deque[float]] = defaultdict(deque)
        self.global_fails: deque[float] = deque()

    def _prune(self, q: deque[float], now: float) -> None:
        while q and q[0] < now - self.window:
            q.popleft()

    def retry_after(self, ip: str) -> int:
        now = time.time()
        q = self.fails[ip]
        self._prune(q, now)
        self._prune(self.global_fails, now)
        if len(q) >= self.per_ip:
            return int(q[0] + self.window - now) + 1
        if len(self.global_fails) >= self.global_max:
            return int(self.global_fails[0] + self.window - now) + 1
        return 0

    def fail(self, ip: str) -> None:
        now = time.time()
        self.fails[ip].append(now)
        self.global_fails.append(now)
        if len(self.fails) > 10_000:  # bound memory
            self.fails.clear()

    def success(self, ip: str) -> None:
        self.fails.pop(ip, None)


def client_ip(request: Request, cfg: Config) -> str:
    if cfg.trust_proxy:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def is_https(request: Request, cfg: Config) -> bool:
    if cfg.trust_proxy and request.headers.get("x-forwarded-proto", "").lower() == "https":
        return True
    return request.url.scheme == "https"


def cookie_secure(request: Request, cfg: Config) -> bool:
    if cfg.cookie_secure == "true":
        return True
    if cfg.cookie_secure == "false":
        return False
    return is_https(request, cfg)


def origin_ok(request: Request, cfg: Config) -> bool:
    """CSRF guard for unsafe methods: Origin (or Referer) must match this host or ALLOWED_ORIGINS."""
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        ref = request.headers.get("referer")
        if not ref:
            return False
        parts = urlsplit(ref)
        origin = f"{parts.scheme}://{parts.netloc}"
    origin = origin.rstrip("/")
    if origin in cfg.allowed_origins:
        return True
    host = request.headers.get("host", "")
    if cfg.trust_proxy and request.headers.get("x-forwarded-host"):
        host = request.headers["x-forwarded-host"].split(",")[0].strip()
    return bool(host) and urlsplit(origin).netloc.lower() == host.lower()
