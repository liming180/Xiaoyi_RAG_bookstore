"""Python 后端测试的共享 fixture。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, TypeVar

import pytest

T = TypeVar("T")

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parent
CONTRACTS = REPO_ROOT / "contracts" / "api"
FIXTURES = TEST_DIR / "fixtures"

PUBLIC_YAML = CONTRACTS / "openapi-public.yaml"
ENVELOPE_SCHEMA = CONTRACTS / "envelope.schema.json"
ERROR_CODES_MD = CONTRACTS / "error-codes.md"

USER_USERNAME = "user"
USER_PASSWORD = "{{SECRET_ztq3u7jl}}"
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "{{SECRET_ph2n5d8m}}"


def wait_until(
    fn: Callable[[], T],
    timeout: float = 20.0,
    interval: float = 0.1,
    message: str = "",
) -> T:
    """反复调用 ``fn`` 直到返回真值。"""
    deadline = time.monotonic() + timeout
    last: Any = None
    last_exc: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            last = fn()
        except BaseException as exc:  # noqa: BLE001 - 轮询时保留最后一次异常用于报错
            last_exc = exc
            last = None
        else:
            if last:
                return last  # type: ignore[return-value]
            last_exc = None
        time.sleep(interval)
    detail = message or getattr(fn, "__name__", repr(fn))
    raise AssertionError(
        f"等待超时（{timeout}s）：{detail}；最后返回值={last!r}，异常={last_exc!r}"
    )


def assert_envelope(body: Any) -> dict[str, Any]:
    """断言响应是统一信封并返回响应体。"""
    assert isinstance(body, dict), f"响应体不是对象：{body!r}"
    assert set(body) == {"code", "message", "data", "timestamp"}, body
    assert isinstance(body["code"], int), body
    assert isinstance(body["message"], str), body
    assert isinstance(body["timestamp"], int), body
    return body


def unwrap(response) -> Any:
    """断言 HTTP 200 + code=0 并取出 data。"""
    assert response.status_code == 200, (response.status_code, response.text)
    body = assert_envelope(response.json())
    assert body["code"] == 0, body
    return body["data"]


def parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    """解析本服务使用的 ``event`` + 单行 ``data`` SSE 帧。"""
    import json

    events: list[tuple[str, dict[str, Any]]] = []
    event = "message"
    data_lines: list[str] = []

    def flush() -> None:
        nonlocal event, data_lines
        if data_lines:
            payload = json.loads("\n".join(data_lines))
            events.append((event, payload))
        event = "message"
        data_lines = []

    for line in text.splitlines():
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
    flush()
    return events


def login(client, username: str, password: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    return unwrap(response)


def auth_headers(session: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {session['token']}"}


@pytest.fixture()
def app_module(monkeypatch, tmp_path):
    from app_loader import load_app

    return load_app(monkeypatch, tmp_path / "data")


@pytest.fixture()
def client(app_module):
    from fastapi.testclient import TestClient

    with TestClient(app_module.app) as test_client:
        yield test_client


@pytest.fixture()
def user_session(client) -> dict[str, Any]:
    return login(client, USER_USERNAME, USER_PASSWORD)


@pytest.fixture()
def user_headers(user_session) -> dict[str, str]:
    return auth_headers(user_session)


@pytest.fixture()
def admin_session(client) -> dict[str, Any]:
    return login(client, ADMIN_USERNAME, ADMIN_PASSWORD)


@pytest.fixture()
def admin_headers(admin_session) -> dict[str, str]:
    return auth_headers(admin_session)
