"""真实 LLM provider 的流式边界：超时语义、错误可读性、响应释放。

为什么需要这些断言
------------------
这几条都是**实测踩过的线上故障**，而不是假想：

* `httpx.Response` 不支持 `async with`，用错时每一轮问答都返回
  `'Response' object does not support the asynchronous context manager protocol`；
* `httpx.ReadTimeout` 的 `str()` 是空串，直接透出去就是
  `{"code":50000,"message":""}`，用户只看到空白回答；
* 推理模型要先吐几百个 reasoning token 才出正文，把整个响应限成 60 秒会误杀
  正常回答。

这些路径不依赖真实网络：用一个假的 AsyncClient 复现响应行为即可。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from conftest import REPO_ROOT  # noqa: F401  (确保 backend 在 sys.path)


class _FakeResponse:
    """最小可用的流式响应替身。"""

    def __init__(self, status_code: int = 200, lines: list[str] | None = None) -> None:
        self.status_code = status_code
        self._lines = lines or []
        self.closed = False
        self.body_bytes = b"boom"

    async def aread(self) -> bytes:
        return self.body_bytes

    async def aclose(self) -> None:
        self.closed = True

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    # 关键：故意**不实现** __aenter__/__aexit__，让「误用 async with」立刻暴露。


class _FakeClient:
    def __init__(self, response: _FakeResponse) -> None:
        self.response = response

    def build_request(self, *args: Any, **kwargs: Any):
        return httpx.Request("POST", "http://fake/chat/completions")

    async def send(self, request, stream: bool = False):
        return self.response


def _provider(monkeypatch, response: _FakeResponse):
    from app.config import get_settings
    from app.core.llm.provider import OpenAiProvider

    provider = OpenAiProvider(get_settings())

    class _AsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> None:
            return None

        def build_request(self, *args: Any, **kwargs: Any):
            return httpx.Request("POST", "http://fake/chat/completions")

        async def send(self, request, stream: bool = False):
            return response

    monkeypatch.setattr(httpx, "AsyncClient", _AsyncClient)
    return provider


def _collect(provider, question: str = "借几本") -> list[str]:
    async def run() -> list[str]:
        return [chunk async for chunk in provider.answer(question, [], direct=False)]

    return asyncio.run(run())


def test_stream_yields_content_and_closes_response(monkeypatch):
    chunk = {
        "choices": [{"delta": {"content": "4 本"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    response = _FakeResponse(lines=[f"data: {json.dumps(chunk, ensure_ascii=False)}", "data: [DONE]"])
    provider = _provider(monkeypatch, response)

    assert _collect(provider) == ["4 本"]
    assert response.closed is True
    assert provider.usage("q", "a") == {"prompt_tokens": 3, "completion_tokens": 2}


def test_reasoning_only_chunks_do_not_break_stream(monkeypatch):
    """推理模型的 delta 只有 reasoning_content 时不能当成错误。"""
    reasoning = {"choices": [{"delta": {"reasoning_content": "思考中"}}]}
    content = {"choices": [{"delta": {"content": "答案"}}]}
    response = _FakeResponse(
        lines=[
            f"data: {json.dumps(reasoning, ensure_ascii=False)}",
            f"data: {json.dumps(content, ensure_ascii=False)}",
            "data: [DONE]",
        ]
    )
    provider = _provider(monkeypatch, response)
    assert _collect(provider) == ["答案"]


def test_http_error_status_mentions_status_code(monkeypatch):
    response = _FakeResponse(status_code=502)
    provider = _provider(monkeypatch, response)

    try:
        _collect(provider)
    except RuntimeError as exc:
        assert "502" in str(exc)
    else:  # pragma: no cover - 走到这里说明错误被吞了
        raise AssertionError("502 应当抛错")


def test_timeout_error_is_readable(monkeypatch):
    """`ReadTimeout` 的 str() 是空串，必须被翻译成可读文案。"""
    provider = _provider(monkeypatch, _FakeResponse())

    described = provider._describe(httpx.ReadTimeout(""))
    assert described.strip(), "错误文案不能为空"
    assert "超时" in described
