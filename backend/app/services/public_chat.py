"""对外问答：校验会话、持久化消息、转发 SSE、保存引用与检索轨迹。"""

from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator

from ..config import get_settings
from ..core.llm.provider import provider_from_settings
from ..errors import fail
from ..schemas.models import ChatRequest as InternalChatRequest
from ..schemas.models import HistoryTurn
from ..schemas.public import public_citation, public_trace
from . import chat, public_state, state


def _require_conversation(user_id: int, conversation_id: int):
    conversation = public_state.get_conversation(user_id, conversation_id)
    if conversation is None:
        fail(404, 40406, "会话不存在")
    return conversation


def _parse_frame(frame: str) -> tuple[str, dict[str, Any]]:
    event = "message"
    data_lines: list[str] = []
    for line in frame.splitlines():
        if not line or line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
    try:
        data = json.loads("\n".join(data_lines)) if data_lines else {}
    except json.JSONDecodeError:
        data = {}
    return event, data


def _frame(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream_answer(
    user_id: int,
    conversation_id: int,
    question: str,
    mode: str,
    k: int,
) -> AsyncIterator[str]:
    _require_conversation(user_id, conversation_id)
    history_rows = public_state.list_messages(user_id, conversation_id, limit=8)
    history = [
        HistoryTurn(role=row["role"], content=row["content"])
        for row in history_rows
        if row["role"] in ("user", "assistant") and row["content"]
    ]

    public_state.add_message(
        user_id, conversation_id, "user", question, mode=mode, top_k=k
    )
    public_state.retitle_conversation(conversation_id, question.strip()[:40] or "新会话")
    assistant = public_state.add_message(
        user_id, conversation_id, "assistant", "", mode=mode, top_k=k
    )
    direct = (
        public_state.add_message(
            user_id, conversation_id, "assistant", "", mode="direct", top_k=k
        )
        if mode == "both"
        else None
    )

    request = InternalChatRequest(question=question, history=history, mode=mode, k=k)
    provider = provider_from_settings(get_settings())

    answer_parts: list[str] = []
    citations: list[dict[str, Any]] = []
    done_payload: dict[str, Any] | None = None
    failed: str | None = None
    try:
        async for frame in chat.sse_events(
            user_id,
            request,
            provider,
            message_id=str(assistant["id"]),
            direct_message_id=str(direct["id"]) if direct else None,
            citation_mapper=public_citation,
        ):
            event, data = _parse_frame(frame)
            if event == "token":
                answer_parts.append(str(data.get("content") or ""))
            elif event == "retrieval":
                citations = [item for item in data.get("citations", []) if isinstance(item, dict)]
            elif event == "done":
                done_payload = data
            yield frame
    except Exception as error:  # noqa: BLE001 - SSE 内错误用 error 事件返回
        # 不能直接用 str(error)：`ReadTimeout` 这类异常的 str() 是空串，
        # 前端会拿到 `{"code":50000,"message":""}`，用户只看到空白回答。
        failed = str(error).strip() or f"{type(error).__name__}：回答生成中断，请重试"
        # 契约（contracts/api/openapi-public.yaml）对 error 帧的字段集是
        # `{code, message, fallback?}`，不能多塞 `partial` —— 多一个字段就是违约。
        # 已生成的半句话不用丢：它已经在上面作为 token 帧流出去了，前端 reducer
        # 的 `...state` 会保留 draft，下面也会把已收到的内容落库。
        yield _frame("error", {"code": 50000, "message": failed})

    latest = state.latest_succeeded_task(user_id)
    chunk_size = int(latest.get("chunk_size", 180)) if latest else 180
    overlap = int(latest.get("overlap", 30)) if latest else 30
    trace = public_trace(question, k, chunk_size, overlap, citations)
    content = "".join(answer_parts)
    done_payload = done_payload or {}
    public_state.update_message(
        int(assistant["id"]),
        content=content,
        citations_json=json.dumps(citations, ensure_ascii=False),
        trace_json=json.dumps(trace, ensure_ascii=False),
        usage_json=json.dumps(done_payload.get("usage"), ensure_ascii=False)
        if done_payload.get("usage") is not None
        else None,
        elapsed_ms=done_payload.get("elapsed_ms"),
        degraded=1 if done_payload.get("degraded") else 0,
        suggestions_json=json.dumps(done_payload.get("suggestions") or [], ensure_ascii=False),
        error=failed,
    )
    if direct is not None:
        public_state.update_message(
            int(direct["id"]),
            content=str(done_payload.get("direct_content") or ""),
            error=failed,
        )
    if failed is None and done_payload:
        public_state.touch_conversation(conversation_id, int(time.time()) + 1)


def get_trace(user_id: int, message_id: str) -> dict[str, Any] | None:
    try:
        parsed = int(message_id)
    except (TypeError, ValueError):
        fail(404, 40407, "消息不存在")
    message = public_state.get_message(user_id, parsed)
    if message is None:
        fail(404, 40407, "消息不存在")
    return message.get("trace")


def submit_feedback(
    user_id: int,
    message_id: str,
    rating: str,
    tags: list[str],
    comment: str,
) -> None:
    try:
        parsed = int(message_id)
    except (TypeError, ValueError):
        fail(404, 40407, "消息不存在")
    message, question = public_state.message_context(user_id, parsed)
    if message is None:
        fail(404, 40407, "消息不存在")
    public_state.add_feedback(user_id, parsed, rating, tags, comment)
    if rating == "down" and question is not None:
        public_state.add_candidate(user_id, question["content"], "feedback")


def feedback_summary(user_id: int) -> dict[str, int]:
    return public_state.feedback_summary(user_id)
