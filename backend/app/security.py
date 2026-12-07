"""密码哈希与 HS256 JWT。

刻意只用标准库：这个项目是单机简历项目，不引入 passlib / python-jose 这类
额外依赖也能把认证讲清楚；token 仍是标准 JWT 形状，前端只负责携带。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

_ITERATIONS = 260_000
_ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    """PBKDF2-SHA256，格式：pbkdf2_sha256$iterations$salt$hex。"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, expected = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def create_token(
    user_id: int,
    role: str,
    secret: str,
    ttl_seconds: int,
    *,
    now: int | None = None,
) -> str:
    issued = int(now if now is not None else time.time())
    header = {"alg": _ALGORITHM, "typ": "JWT"}
    payload = {"sub": str(user_id), "role": role, "iat": issued, "exp": issued + ttl_seconds}
    signing_input = ".".join(
        [
            _b64encode(json.dumps(header, separators=(",", ":")).encode("utf-8")),
            _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")),
        ]
    )
    signature = hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64encode(signature)}"


def decode_token(token: str, secret: str) -> dict[str, Any]:
    """校验签名与过期时间，失败抛 ValueError。"""
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
    except ValueError as error:
        raise ValueError("token 格式非法") from error
    signing_input = f"{header_b64}.{payload_b64}"
    expected = hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    try:
        actual = _b64decode(signature_b64)
    except Exception as error:  # noqa: BLE001 - 统一转成非法 token
        raise ValueError("token 签名非法") from error
    if not hmac.compare_digest(actual, expected):
        raise ValueError("token 签名非法")
    try:
        header = json.loads(_b64decode(header_b64))
        payload = json.loads(_b64decode(payload_b64))
    except (ValueError, json.JSONDecodeError) as error:
        raise ValueError("token 内容非法") from error
    if header.get("alg") != _ALGORITHM:
        raise ValueError("token 算法非法")
    if int(payload.get("exp", 0)) < int(time.time()):
        raise ValueError("token 已过期")
    return payload


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return None
    token = authorization[len(prefix) :].strip()
    return token or None
