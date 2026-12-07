"""统一响应信封。"""

from __future__ import annotations

import time
from typing import Any


def envelope(data: Any = None, code: int = 0, message: str = "success") -> dict[str, Any]:
    """返回前端统一消费的响应结构。"""
    return {
        "code": code,
        "message": message,
        "data": data,
        "timestamp": int(time.time()),
    }
