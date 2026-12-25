"""Configuration: environment variables, optionally loaded from a `.env` file.

Real environment variables always win over values in `.env`.
"""
from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR.parent / "static"


def load_dotenv(path: str | os.PathLike[str] = ".env") -> None:
    """Minimal .env loader (KEY=VALUE, optional quotes, # comments). Does not override existing env."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in os.environ:
            os.environ[key] = value


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(v: str | None, default: int) -> int:
    try:
        return int(v) if v not in (None, "") else default
    except ValueError:
        return default


@dataclass
class EnvProvider:
    id: str
    name: str
    base_url: str
    api_key: str
    models: list[str]


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    database_url: str = ""
    app_password: str = ""
    encryption_key: bytes | None = None
    session_secret: bytes = b""
    session_ttl_hours: int = 24 * 14
    cookie_secure: str = "auto"  # auto | true | false
    trust_proxy: bool = False
    allowed_origins: list[str] = field(default_factory=list)
    s3_endpoint: str = ""
    s3_region: str = "auto"
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_force_path_style: bool = False
    s3_prefix: str = ""
    max_upload_mb: int = 25
    default_locale: str = ""
    locales_dir: Path = BASE_DIR / "locales"
    db_pool_max: int = 5
    log_level: str = "info"
    env_providers: list[EnvProvider] = field(default_factory=list)
    config_errors: list[str] = field(default_factory=list)
    config_notes: list[str] = field(default_factory=list)
    port_source: str = "default"

    @property
    def s3_enabled(self) -> bool:
        return bool(self.s3_bucket and self.s3_access_key_id and self.s3_secret_access_key)


def load_config(env_file: str | None = ".env") -> Config:
    if env_file:
        load_dotenv(env_file)
    e = os.environ.get
    c = Config()
    # Always listen on every interface: a platform may set HOST to its own hostname, which would
    # leave the app unreachable from the platform's router.
    c.host = "0.0.0.0"
    errors: list[str] = []
    notes: list[str] = []
    port_env, server_port_env = (e("PORT") or "").strip(), (e("SERVER_PORT") or "").strip()
    c.port, c.port_source = 8080, "default"
    for name, raw in (("PORT", port_env), ("SERVER_PORT", server_port_env)):  # the platform's PORT wins
        if not raw:
            continue
        v = _int(raw, -1)
        if 1 <= v <= 65535:
            c.port, c.port_source = v, name
            break
        errors.append(f"{name}={raw!r} is not a valid port; ignored")
    if port_env and server_port_env and port_env != server_port_env:
        notes.append(f"PORT={port_env} and SERVER_PORT={server_port_env} differ; listening on {c.port} ({c.port_source})")
    c.database_url = (e("DATABASE_URL") or "").strip()
    c.app_password = e("APP_PASSWORD") or ""
    raw_key = (e("ENCRYPTION_KEY") or "").strip()
    if raw_key:
        try:
            norm = raw_key.replace("-", "+").replace("_", "/").rstrip("=")
            key = base64.b64decode(norm + "=" * (-len(norm) % 4), validate=True)
            if len(key) != 32:
                raise ValueError
            c.encryption_key = key
        except Exception:
            errors.append("ENCRYPTION_KEY must be base64 of exactly 32 bytes")
    secret = (e("SESSION_SECRET") or "").strip()
    if secret:
        c.session_secret = secret.encode()
    else:
        # Derive from other secrets so sessions survive restarts without extra config.
        seed = (c.encryption_key or b"") + c.app_password.encode()
        c.session_secret = hashlib.sha256(b"lanternkeep-session|" + seed).digest()
    c.session_ttl_hours = _int(e("SESSION_TTL_HOURS"), 24 * 14)
    cs = (e("COOKIE_SECURE") or "auto").strip().lower()
    c.cookie_secure = cs if cs in ("auto", "true", "false") else "auto"
    c.trust_proxy = _bool(e("TRUST_PROXY"))
    c.allowed_origins = [o.strip().rstrip("/") for o in (e("ALLOWED_ORIGINS") or "").split(",") if o.strip()]
    c.s3_endpoint = (e("S3_ENDPOINT") or "").strip()
    c.s3_region = (e("S3_REGION") or "auto").strip() or "auto"
    c.s3_bucket = (e("S3_BUCKET") or "").strip()
    c.s3_access_key_id = (e("S3_ACCESS_KEY_ID") or "").strip()
    c.s3_secret_access_key = (e("S3_SECRET_ACCESS_KEY") or "").strip()
    c.s3_force_path_style = _bool(e("S3_FORCE_PATH_STYLE"))
    c.s3_prefix = (e("S3_PREFIX") or "").strip().strip("/")
    c.max_upload_mb = max(1, _int(e("MAX_UPLOAD_MB"), 25))
    c.default_locale = (e("DEFAULT_LOCALE") or "").strip()
    ld = (e("LOCALES_DIR") or "").strip()
    if ld:
        c.locales_dir = Path(ld)
    c.db_pool_max = max(2, _int(e("DB_POOL_MAX"), 5))
    c.log_level = (e("LOG_LEVEL") or "info").strip().lower()
    if c.log_level not in ("critical", "error", "warning", "info", "debug", "trace"):
        errors.append(f"LOG_LEVEL={c.log_level!r} is not one of critical/error/warning/info/debug; using info")
        c.log_level = "info"
    for n in range(1, 21):
        base = (e(f"PROVIDER_{n}_BASE_URL") or "").strip()
        if not base:
            continue
        models = [m.strip() for m in (e(f"PROVIDER_{n}_MODELS") or "").split(",") if m.strip()]
        c.env_providers.append(
            EnvProvider(
                id=f"env{n}",
                name=(e(f"PROVIDER_{n}_NAME") or f"Provider {n}").strip(),
                base_url=base.rstrip("/"),
                api_key=(e(f"PROVIDER_{n}_API_KEY") or "").strip(),
                models=models,
            )
        )
    if not c.database_url:
        errors.append("DATABASE_URL is not set")
    if not c.app_password:
        errors.append("APP_PASSWORD is not set")
    c.config_errors = errors
    c.config_notes = notes
    return c
