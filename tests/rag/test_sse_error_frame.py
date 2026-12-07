"""SSE 错误帧：只能有一个，且字段必须守住契约。

实测踩过的两个问题
------------------
1. `chat.sse_events` 与 `public_chat.stream_answer` 两层各自发了一帧 error，
   前端收到**重复**的同一条错误（一次失败变成两条错误消息）。
2. 契约 `contracts/api/openapi-public.yaml` 里 error 帧只有
   `{code, message, fallback?}`；往里加 `partial` 之类的字段就是违约。

这两条 JSON Schema 都校验不到（SSE 帧不在响应体里），所以必须专门断言。
"""

from __future__ import annotations

import asyncio
import json

from conftest import REPO_ROOT  # noqa: F401  (确保 backend 在 sys.path)


class _FailingProvider:
    """吐两个 token 后失败，模拟「模型写到一半超时」。"""

    is_mock = False

    async def answer(self, question, citations=None, direct=False):
        yield "根据资料，"
        yield "普通图书"
        raise RuntimeError("LLM 响应超时（120 秒无数据）")

    def usage(self, question: str, answer: str) -> dict[str, int]:
        return {"prompt_tokens": 0, "completion_tokens": 0}


def _frames(text: str) -> list[tuple[str, dict]]:
    """解析本服务的 `event:` + 单行 `data:` 帧。"""
    frames: list[tuple[str, dict]] = []
    event = "message"
    data_lines: list[str] = []
    for line in text.splitlines():
        if not line:
            if data_lines:
                frames.append((event, json.loads("\n".join(data_lines))))
            event, data_lines = "message", []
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
    if data_lines:
        frames.append((event, json.loads("\n".join(data_lines))))
    return frames


def test_failed_generation_keeps_tokens_and_emits_no_duplicate_error():
    from app.schemas.models import ChatRequest
    from app.services import chat

    req = ChatRequest(question="借几本", history=[], mode="rag", k=3)

    async def collect() -> tuple[str, BaseException | None]:
        """收集已经产出的帧；异常必须继续向上抛给 public_chat 统一处理。"""
        parts: list[str] = []
        generator = chat.sse_events(1, req, _FailingProvider())
        try:
            async for frame in generator:
                parts.append(frame)
        except BaseException as error:  # noqa: BLE001 - 这里就是要验证它会上抛
            return "".join(parts), error
        return "".join(parts), None

    text, error = asyncio.run(collect())
    frames = _frames(text)

    # 内部层不自己发 error（由 public_chat 统一发，避免重复），
    # 而是把异常上抛，同时保留已经产出的 token。
    assert error is not None, frames
    assert [data for event, data in frames if event == "error"] == [], frames
    # 失败前的 token 必须已经流出，前端才有「半句话」可保留。
    assert [data.get("content") for event, data in frames if event == "token"] == [
        "根据资料，",
        "普通图书",
    ]


def test_error_frame_shape_matches_contract():
    """契约只允许 {code, message, fallback?}。"""
    from app.services import public_chat

    frame = public_chat._frame("error", {"code": 50000, "message": "LLM 响应超时"})
    event, data = _frames(frame)[0]

    assert event == "error"
    assert set(data) <= {"code", "message", "fallback"}, data
    assert isinstance(data["code"], int)
    assert isinstance(data["message"], str) and data["message"].strip()
