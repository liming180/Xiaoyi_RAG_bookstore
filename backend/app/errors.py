"""业务异常，放在中性模块里，避免 services 反向依赖 api。"""

from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status_code: int, code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def fail(status_code: int, code: int, message: str) -> None:
    raise ApiError(status_code, code, message)
