from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Request

if TYPE_CHECKING:
    from ..main import Services


def svc(request: Request) -> "Services":
    return request.app.state.svc


def current_user(request: Request) -> dict | None:
    """The user the route's auth dependency resolved (None = guest)."""
    return getattr(request.state, "user", None)


def client_name(request: Request) -> str:
    """'<username> (ip)' for logs; 'guest (ip)' when not signed in."""
    ip = request.client.host if request.client else "?"
    u = current_user(request)
    return f"{u['username'] if u else 'guest'} ({ip})"


def submitter(request: Request) -> str:
    """What new videos record as 'Sent by'."""
    u = current_user(request)
    return u["username"] if u else "guest"
