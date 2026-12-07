"""对外 /api/v1 的请求模型（字段名与前端 camelCase 对齐）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _CamelModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class LoginRequest(_CamelModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class CreateConversationRequest(_CamelModel):
    title: str = "新会话"


class ChatRequestPublic(_CamelModel):
    conversation_id: str = Field(default="", alias="conversationId")
    question: str = Field(min_length=1)
    mode: Literal["rag", "direct", "both"] = "rag"
    k: int = Field(3, ge=1, le=10)


class UpdateDocumentRequest(_CamelModel):
    title: str | None = None
    tags: list[str] | None = None
    version: str | None = None
    status: str | None = None


class RebuildRequest(_CamelModel):
    chunk_size: int = Field(180, alias="chunkSize", ge=50, le=1000)
    overlap: int = Field(30, ge=0, le=1000)


class FeedbackRequest(_CamelModel):
    rating: Literal["up", "down"]
    tags: list[str] = Field(default_factory=list)
    comment: str = ""


class EvalBatchRequest(_CamelModel):
    question_ids: list[str] = Field(default_factory=list, alias="questionIds")
    types: list[str] = Field(default_factory=list)
    limit: int | None = Field(None, ge=0)
    sample: bool = False
    mode: Literal["rag", "direct", "both"] = "both"
    k: int = Field(3, ge=1, le=10)


class EvalQuestionRequest(_CamelModel):
    code: str | None = None
    type: str = "single"
    question: str = Field(min_length=1)
    keywords: str = ""
    evidence: str = ""


class QuestionEnabledRequest(_CamelModel):
    enabled: bool = True


class QuestionImportRequest(_CamelModel):
    csv: str = ""


class CandidateDecisionRequest(_CamelModel):
    status: Literal["accepted", "ignored"]
    keywords: str | None = None


class ExperimentAxis(_CamelModel):
    chunkSize: list[int] = Field(default_factory=lambda: [180])
    overlap: list[int] = Field(default_factory=lambda: [30])
    k: list[int] = Field(default_factory=lambda: [3])
    rerank: list[bool] = Field(default_factory=lambda: [True])
    summary: list[bool] = Field(default_factory=lambda: [True])


class CreateExperimentRequest(_CamelModel):
    name: str = Field(min_length=1)
    question_ids: list[str] = Field(default_factory=list, alias="questionIds")
    axes: ExperimentAxis = Field(default_factory=ExperimentAxis)


class AdminUserCreateRequest(_CamelModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
    display_name: str = Field("", alias="displayName")


class AdminUserUpdateRequest(_CamelModel):
    display_name: str = Field("", alias="displayName")


class AdminUserPasswordRequest(_CamelModel):
    new_password: str = Field(min_length=1, max_length=128, alias="newPassword")


def public_citation(citation: dict[str, Any]) -> dict[str, Any]:
    """内部 citation（snake_case / excerpt）→ 对外 Citation（camelCase / text）。"""
    return {
        "ref": citation.get("ref", citation.get("chunk_id", "")),
        "chunkId": citation.get("chunk_id") or citation.get("chunkId") or "",
        "docId": str(citation.get("doc_id") or citation.get("docId") or ""),
        "docTitle": citation.get("doc_title") or citation.get("docTitle") or "",
        "headingPath": citation.get("heading_path") or citation.get("headingPath") or "",
        "text": citation.get("excerpt") or citation.get("text") or "",
        "start": int(citation.get("start") or 0),
        "end": int(citation.get("end") or 0),
        "score": float(citation.get("score") or 0.0),
        "stage": citation.get("score_stage") or citation.get("stage") or "dense",
        "kind": citation.get("kind") or "chunk",
        "verified": bool(citation.get("verified", True)),
    }


def public_trace(question: str, k: int, chunk_size: int, overlap: int, citations: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    for index, citation in enumerate(citations, start=1):
        rows.append(
            {
                "rank": index,
                "chunkId": citation.get("chunkId", ""),
                "docId": citation.get("docId", ""),
                "docTitle": citation.get("docTitle", ""),
                "headingPath": citation.get("headingPath", ""),
                "text": citation.get("text", ""),
                "start": citation.get("start", 0),
                "end": citation.get("end", 0),
                "score": citation.get("score", 0.0),
                "retrieved": True,
                "kind": citation.get("kind", "chunk"),
                "verified": citation.get("verified", True),
            }
        )
    return {
        "question": question,
        "k": k,
        "chunkSize": chunk_size,
        "overlap": overlap,
        "rows": rows,
    }
