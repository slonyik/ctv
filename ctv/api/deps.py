from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Request

if TYPE_CHECKING:
    from ..main import Services


def svc(request: Request) -> "Services":
    return request.app.state.svc


def client_name(request: Request, nickname: str | None = None) -> str:
    ip = request.client.host if request.client else "?"
    nick = (nickname or request.cookies.get("ctv_name") or "").strip()[:40]
    return f"{nick} ({ip})" if nick else ip
