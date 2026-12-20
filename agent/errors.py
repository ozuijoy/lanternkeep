"""Application errors carry a stable code; the message is localized per request.

The response body is {"error": {"code": "...", "message": "...", "params": {...}}}.
The locale files hold the messages under the key "err.<code>".
"""
from __future__ import annotations

from typing import Any


class AppError(Exception):
    def __init__(self, code: str, status: int = 400, /, **params: Any) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.params = params


def not_found(what: str = "item") -> AppError:
    return AppError("not_found", 404, what=what)
