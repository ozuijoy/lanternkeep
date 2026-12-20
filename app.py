"""Lanternkeep entry point: `python app.py` (listens on 0.0.0.0:$SERVER_PORT, fallback $PORT, then 8080)."""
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
