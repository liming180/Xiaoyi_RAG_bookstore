"""用户隔离与管理员权限。"""

from __future__ import annotations

from conftest import auth_headers, login, unwrap


def create_user(client, admin_headers, username: str, password: str):
    return unwrap(
        client.post(
            "/api/v1/admin/users",
            headers=admin_headers,
            json={"username": username, "password": password, "displayName": username},
        )
    )


def test_cross_user_access_is_denied(client, user_headers, admin_headers):
    create_user(client, admin_headers, "gate-b", "{{SECRET_qm4v8t2x}}")
    other = login(client, "gate-b", "{{SECRET_qm4v8t2x}}")
    other_headers = auth_headers(other)

    uploaded = unwrap(
        client.post(
            "/api/v1/documents",
            headers=user_headers,
            files=[("files", ("private.md", "# 私有资料\n\n只有甲能看到。".encode("utf-8"), "text/markdown"))],
        )
    )
    assert uploaded["accepted"]
    assert unwrap(client.get("/api/v1/documents", headers=other_headers)) == []

    session = unwrap(
        client.post("/api/v1/conversations", headers=user_headers, json={"title": "甲的会话"})
    )
    forbidden = client.get(
        f"/api/v1/conversations/{session['id']}/messages", headers=other_headers
    )
    assert forbidden.status_code == 404
    assert forbidden.json()["code"] == 40406


def test_admin_user_lifecycle_and_audit(client, admin_headers, user_headers):
    forbidden = client.get("/api/v1/admin/users", headers=user_headers)
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == 40101

    created = create_user(client, admin_headers, "alice", "{{SECRET_fr7n5k1w}}")
    assert created["username"] == "alice"

    updated = unwrap(
        client.put(
            f"/api/v1/admin/users/{created['id']}",
            headers=admin_headers,
            json={"displayName": "Alice"},
        )
    )
    assert updated["displayName"] == "Alice"

    unwrap(
        client.put(
            f"/api/v1/admin/users/{created['id']}/password",
            headers=admin_headers,
            json={"newPassword": "{{SECRET_wm8r4b6v}}"},
        )
    )
    assert login(client, "alice", "{{SECRET_wm8r4b6v}}")["user"]["displayName"] == "Alice"

    unwrap(client.delete(f"/api/v1/admin/users/{created['id']}", headers=admin_headers))
    deleted_login = client.post(
        "/api/v1/auth/login",
        json={"username": "alice", "password": "{{SECRET_wm8r4b6v}}"},
    )
    assert deleted_login.status_code == 401

    logs = unwrap(client.get("/api/v1/admin/audit-logs", headers=admin_headers))
    actions = {item["action"] for item in logs["items"]}
    assert {"admin.user.create", "admin.user.update", "admin.user.delete"} <= actions
