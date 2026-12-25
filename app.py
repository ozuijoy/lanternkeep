"""Lanternkeep entry point: `python app.py`. Listens on 0.0.0.0 at $PORT (set by most platforms), else
$SERVER_PORT (panels), else 8080. The port opens at once; the database is connected in the background,
so a slow or unreachable database never keeps the server from listening (see /healthz)."""
from __future__ import annotations

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.config import load_config  # noqa: E402


def main() -> None:
    cfg = load_config(".env")
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("lanternkeep")
    for note in cfg.config_notes:
        log.warning("config: %s", note)
    log.info("starting on 0.0.0.0:%s (port from %s); health check: GET /healthz", cfg.port, cfg.port_source)
    import uvicorn

    from agent.web.app import create_app

    app = create_app(cfg)
    uvicorn.run(
        app, host=cfg.host, port=cfg.port, workers=1, log_level=cfg.log_level,
        proxy_headers=cfg.trust_proxy, forwarded_allow_ips="*" if cfg.trust_proxy else None,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
