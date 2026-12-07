"""LLM provider：mock（确定性模板）与 real（OpenAI 兼容 /chat/completions 流式）。

`answer()` 是异步生成器，两条实现都只吐增量文本，SSE 层不需要区分档位；
`usage()` 只在 real 档有真实数字，mock 档按字符数估算。

真实档的实现要点：
* 用 httpx 的流式接口逐行读 `data:`，遇 `[DONE]` 结束；
* 连接层错误与 5xx / 429 各重试一次，仍失败则抛出，由 SSE 层转成 error 帧；
* 401 / 403 直接抛，重试没有意义。
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator

import httpx

from ...config import Settings

MOCK_PREFIX = "这是针对"


class LlmProvider(ABC):
    """生成接口。"""

    #: 是否为 mock provider。摘要卡（N3）用它决定「直接给确定性卡片」还是「真调模型」：
    #: 让 mock 去拼一份假 JSON 再解析一遍没有意义，而 real 档绝不能拿确定性卡片冒充模型输出。
    is_mock: bool = False

    @abstractmethod
    async def answer(
        self,
        question: str,
        citations: list[dict[str, Any]] | None = None,
        direct: bool = False,
    ) -> AsyncIterator[str]: ...

    @abstractmethod
    def usage(self, question: str, answer: str) -> dict[str, int]: ...

    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.3,
        max_tokens: int = 200,
    ) -> str:
        """一次性（非流式）补全，返回完整文本。

        N2 的追问推荐需要它：流式接口只适合「边生成边展示」，而推荐是最终 JSON
        数组，攒完再解析才对。默认实现抛 NotImplementedError，让没实现的 provider
        在门禁里立刻暴露，而不是静默返回空串（那会让「推荐没生成」看起来像
        「模型没话说」）。

        @param messages OpenAI 兼容 messages
        @param temperature 采样温度
        @param max_tokens 输出上限
        @return 完整文本
        """
        raise NotImplementedError(f"{type(self).__name__} 未实现 complete()")

    def complete_sync(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int = 600,
    ) -> str:
        """同步版本的一次性补全，供建库后台任务使用（N3 摘要卡）。

        默认实现把异步版本跑进一个新事件循环 —— 只在**没有正在运行的事件循环**时安全。
        建库跑在 FastAPI 的 BackgroundTasks 里（同步函数、线程池线程），满足这个前提；
        请求处理路径上要用异步版本，不要用这个。
        """
        import asyncio

        return asyncio.run(self.complete(messages, temperature, max_tokens))


class MockProvider(LlmProvider):
    """离线模板回答：不联网、不随机，门禁断言可以写死。"""

    is_mock = True

    async def answer(
        self,
        question: str,
        citations: list[dict[str, Any]] | None = None,
        direct: bool = False,
    ) -> AsyncIterator[str]:
        text = f"{MOCK_PREFIX}“{question}”的模拟回答。"
        if citations:
            refs = "".join(f"[{item['ref']}]" for item in citations[:3])
            text = f"{text}来源：{refs}"
        for start in range(0, len(text), 4):
            yield text[start : start + 4]

    def usage(self, question: str, answer: str) -> dict[str, int]:
        return {"prompt_tokens": len(question), "completion_tokens": len(answer)}

    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.3,
        max_tokens: int = 200,
    ) -> str:
        """从 prompt 里取回本轮问题，返回确定性的 JSON 数组。

        为什么让 mock 去解析 prompt：追问推荐的输入只有 prompt，如果 mock 从别处
        取问题，那么「生成结果是否随问题变化」这条断言就没有说服力 —— 它证明不了
        调用方真的把问题传进来了。

        @param messages 提示词
        @param temperature 采样温度（mock 忽略）
        @param max_tokens 输出上限（mock 忽略）
        @return JSON 数组文本
        """
        from ...services.suggestions import mock_suggestions

        question = ""
        for message in messages:
            # 只认 user 消息：system 里也写着「【本轮问题】」这个标记（那是给模型看的
            # 指代说明），先匹配到它就会把整段说明当成问题，推荐全都一样。
            if message.get("role") != "user":
                continue
            content = message.get("content") or ""
            marker = "【本轮问题】"
            if marker in content:
                tail = content.split(marker, 1)[1]
                question = tail.split("\n", 1)[0].strip()
                break
        items = mock_suggestions(question)
        return json.dumps(items, ensure_ascii=False)


class OpenAiProvider(LlmProvider):
    """OpenAI 兼容的流式 provider（智谱 glm-4.5-flash / vLLM / 官方 API 均可）。"""

    def __init__(self, settings: Settings) -> None:
        self._endpoint = settings.llm_endpoint.rstrip("/")
        self._model = settings.llm_model
        self._api_key = settings.llm_api_key
        self._timeout = max(1, settings.llm_timeout_ms) / 1000.0
        self._last_usage: dict[str, int] = {}

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _describe(self, error: BaseException) -> str:
        """把异常翻成一句人能看懂的话。

        为什么必须自己做：`httpx.ReadTimeout` / `asyncio.TimeoutError` 这类异常的
        `str()` **是空串**，直接透出去前端只能看到 `{"code":50000,"message":""}`，
        用户既不知道发生了什么，也不知道该改哪里。实测踩过：某个问题卡 66 秒后
        回答整个空白，而日志里只有一行空错误。
        """
        detail = str(error).strip()
        if isinstance(error, httpx.TimeoutException):
            return (
                f"LLM 响应超时（{self._timeout:.0f} 秒无数据）：推理模型较慢时"
                "可调大 LLM_TIMEOUT_MS"
            )
        if detail:
            return f"{type(error).__name__}: {detail}"
        return type(error).__name__

    async def _open_stream(self, client: httpx.AsyncClient, payload: dict[str, Any]):
        """发起流式请求；连接层错误与 5xx / 429 各重试一次。

        docstring 一直写着「各重试一次」但旧实现没有任何重试，把一次网关的
        瞬时 502 直接变成用户看到的空白答案。真正重试一次的成本极低，
        而流式回答中途失败是无法补偿的。
        """
        last_error: BaseException | None = None
        for attempt in (1, 2):
            try:
                request = client.build_request(
                    "POST",
                    f"{self._endpoint}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                )
                response = await client.send(request, stream=True)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == 2:
                    break
                await asyncio.sleep(0.5)
                continue
            if response.status_code in (429,) or response.status_code >= 500:
                body = await response.aread()
                await response.aclose()
                last_error = RuntimeError(
                    f"LLM 暂时不可用（HTTP {response.status_code}）："
                    f"{body[:200].decode('utf-8', 'replace')}"
                )
                if attempt == 2:
                    break
                await asyncio.sleep(0.5)
                continue
            return response
        assert last_error is not None
        raise last_error


    async def answer(
        self,
        question: str,
        citations: list[dict[str, Any]] | None = None,
        direct: bool = False,
    ) -> AsyncIterator[str]:
        from ..rag.prompt import build_messages

        payload = {
            "model": self._model,
            "messages": build_messages(question, citations or [], direct=direct),
            "stream": True,
            "temperature": 0.2,
        }
        self._last_usage = {}
        # 分开设超时：read 是「两个数据块之间最多等多久」，不再是整个响应 60 秒。
        # 推理模型要先吐几百个 reasoning token 才出正文，统一超时会把正常回答误杀。
        timeout = httpx.Timeout(
            connect=min(10.0, self._timeout),
            write=min(30.0, self._timeout),
            pool=min(10.0, self._timeout),
            read=self._timeout,
        )
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await self._open_stream(client, payload)
            # 注意：`httpx.Response` **不支持** async context manager（`async with response`
            # 会直接抛 `'Response' object does not support the asynchronous context
            # manager protocol`）——必须自己 try/finally + aclose()。
            try:
                if response.status_code in (401, 403):
                    body = await response.aread()
                    raise RuntimeError(
                        f"LLM 鉴权失败（HTTP {response.status_code}）："
                        f"{body[:200].decode('utf-8', 'replace')}"
                    )
                if response.status_code != 200:
                    body = await response.aread()
                    raise RuntimeError(
                        f"LLM 调用失败（HTTP {response.status_code}）："
                        f"{body[:200].decode('utf-8', 'replace')}"
                    )
                try:
                    async for line in response.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        usage = chunk.get("usage")
                        if isinstance(usage, dict):
                            self._last_usage = {
                                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                                "completion_tokens": int(usage.get("completion_tokens") or 0),
                            }
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            content = delta.get("content")
                            if content:
                                yield content
                except httpx.TimeoutException as exc:
                    # 已经吐了一半的正文不能丢：把超时包装成可读错误向上报，
                    # SSE 层会把已生成的内容与错误一起交给前端。
                    raise RuntimeError(self._describe(exc)) from exc
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"LLM 流中断：{self._describe(exc)}") from exc
            finally:
                await response.aclose()

    def usage(self, question: str, answer: str) -> dict[str, int]:
        if self._last_usage:
            return dict(self._last_usage)
        return {"prompt_tokens": len(question), "completion_tokens": len(answer)}

    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.3,
        max_tokens: int = 200,
    ) -> str:
        """一次性补全：温度 0.3、输出上限 200 token，与 N2 提示词的要求一致。

        刻意不复用 `answer()` 的流式路径：追问推荐需要完整 JSON 才能解析，
        把流拼起来再 parse 会多出「流中途断了怎么算」的分支，收益为零。
        """
        payload = {
            "model": self._model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"{self._endpoint}/chat/completions",
                json=payload,
                headers=self._headers(),
            )
            if response.status_code in (401, 403):
                raise RuntimeError(f"LLM 鉴权失败（HTTP {response.status_code}）")
            if response.status_code != 200:
                raise RuntimeError(
                    f"LLM 调用失败（HTTP {response.status_code}）："
                    f"{response.text[:200]}"
                )
            body = response.json()
        choices = body.get("choices") or []
        if not choices:
            return ""
        message = choices[0].get("message") or {}
        content = message.get("content")
        return content if isinstance(content, str) else ""


def provider_from_settings(settings: Settings) -> LlmProvider:
    """按 `AI_PROVIDER` 选实现；real 档的端点由 `Settings.validate()` 提前校验。"""
    if settings.ai_provider.lower() == "real":
        return OpenAiProvider(settings)
    return MockProvider()
