"""对外 API 的错误、鉴权与身份依赖。"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Header

from ..config import get_settings
from ..errors import fail
from ..security import bearer_token, decode_token
from ..services import public_state


def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    token = bearer_token(authorization)
    if not token:
        fail(401, 40100, "未登录或登录已过期")
    try:
        payload = decode_token(token, get_settings().jwt_secret)
        user_id = int(payload.get("sub", "0"))
    except (ValueError, TypeError):
        fail(401, 40100, "未登录或登录已过期")
    user = public_state.get_user(user_id)
    if user is None or user["deleted"]:
        fail(401, 40100, "未登录或登录已过期")
    return user


def require_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user.get("role") != "ADMIN":
        fail(403, 40101, "需要管理员权限")
    return user


def parse_int_id(raw: str, code: int, message: str) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        fail(404, code, message)
    if value <= 0:
        fail(404, code, message)
    return value
