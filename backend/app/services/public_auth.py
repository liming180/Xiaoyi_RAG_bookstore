"""登录、用户管理与审计。"""

from __future__ import annotations

from typing import Any

from ..config import get_settings
from ..errors import fail
from ..security import create_token, verify_password
from . import public_state


def login(username: str, password: str) -> dict[str, Any]:
    row = public_state.get_user_by_username(username.strip())
    if row is None or row["deleted"] or not verify_password(password, row["password_hash"]):
        fail(401, 40100, "用户名或密码错误")
    settings = get_settings()
    token = create_token(
        int(row["id"]), row["role"], settings.jwt_secret, settings.jwt_ttl_seconds
    )
    return {
        "token": token,
        "expiresIn": settings.jwt_ttl_seconds,
        "user": {
            "id": int(row["id"]),
            "username": row["username"],
            "displayName": row["display_name"] or row["username"],
            "role": row["role"],
        },
    }


def profile(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": user["id"],
        "username": user["username"],
        "displayName": user["displayName"],
        "role": user["role"],
    }


def list_users(page: int, size: int, keyword: str | None, include_deleted: bool) -> dict[str, Any]:
    return public_state.list_users(max(page, 1), min(max(size, 1), 200), keyword, include_deleted)


def create_user(operator: dict[str, Any], request) -> dict[str, Any]:
    if public_state.get_user_by_username(request.username.strip()) is not None:
        fail(400, 40001, "用户名已存在")
    user = public_state.create_user(
        request.username.strip(), request.password, request.display_name.strip(), "USER"
    )
    public_state.audit(
        operator["id"],
        "admin.user.create",
        f"user:{user['id']}",
        {"username": user["username"]},
    )
    return user


def update_user(operator: dict[str, Any], user_id: int, request) -> dict[str, Any]:
    target = public_state.get_user(user_id)
    if target is None:
        fail(404, 40401, "用户不存在")
    updated = public_state.update_user(user_id, request.display_name.strip())
    public_state.audit(operator["id"], "admin.user.update", f"user:{user_id}")
    return updated


def update_password(operator: dict[str, Any], user_id: int, request) -> dict[str, Any]:
    target = public_state.get_user(user_id)
    if target is None:
        fail(404, 40401, "用户不存在")
    public_state.update_user_password(user_id, request.new_password)
    public_state.audit(operator["id"], "admin.user.reset_password", f"user:{user_id}")
    return target


def delete_user(operator: dict[str, Any], user_id: int) -> None:
    target = public_state.get_user(user_id)
    if target is None:
        fail(404, 40401, "用户不存在")
    if target["role"] == "ADMIN":
        fail(400, 40001, "不能删除管理员账号")
    public_state.delete_user(user_id)
    public_state.audit(operator["id"], "admin.user.delete", f"user:{user_id}")


def list_audit(
    page: int,
    size: int,
    action: str | None,
    operator_id: int | None,
    keyword: str | None,
) -> dict[str, Any]:
    return public_state.list_audit(
        max(page, 1), min(max(size, 1), 200), action, operator_id, keyword
    )


def audit_actions() -> list[str]:
    return public_state.audit_actions()
