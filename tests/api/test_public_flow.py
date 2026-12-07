"""公开 API 的端到端主链路：登录 → 上传 → 建库 → 问答 → 反馈 → 题库。"""

from __future__ import annotations

import time

from conftest import assert_envelope, parse_sse, unwrap


CORPUS = """# 星河读书会借阅规则

已登记成员每人最多同时借阅 4 本普通图书，每本借期 21 天。

## 续借

普通图书在到期前可续借 1 次，续借增加 7 天。
"""


def upload(client, headers, filename: str = "rules.md", text: str = CORPUS):
    response = client.post(
        "/api/v1/documents",
        headers=headers,
        files=[("files", (filename, text.encode("utf-8"), "text/markdown"))],
    )
    return unwrap(response)


def rebuild(client, headers):
    task = unwrap(
        client.post(
            "/api/v1/index/rebuild",
            headers=headers,
            json={"chunkSize": 180, "overlap": 30},
        )
    )
    for _ in range(100):
        if task["status"] in {"SUCCEEDED", "FAILED"}:
            break
        time.sleep(0.1)
        task = unwrap(client.get(f"/api/v1/index/tasks/{task['id']}", headers=headers))
    assert task["status"] == "SUCCEEDED", task
    return task


def test_health_is_public(client):
    body = assert_envelope(client.get("/api/v1/health").json())
    assert body["code"] == 0
    assert body["data"]["status"] == "UP"


def test_auth_profile_and_error_envelope(client, user_headers):
    profile = unwrap(client.get("/api/v1/auth/profile", headers=user_headers))
    assert profile["username"] == "user"
    assert profile["role"] == "USER"

    missing = client.get("/api/v1/auth/profile")
    assert missing.status_code == 401
    assert missing.json()["code"] == 40100

    bad = client.post(
        "/api/v1/auth/login",
        json={"username": "user", "password": "wrong"},
    )
    assert bad.status_code == 401
    assert bad.json()["code"] == 40100


def test_document_upload_rebuild_and_chunks(client, user_headers):
    first = upload(client, user_headers)
    assert len(first["accepted"]) == 1
    assert first["skipped"] == []
    doc_id = first["accepted"][0]["id"]

    duplicate = upload(client, user_headers)
    assert duplicate["accepted"][0]["id"] == doc_id

    listed = unwrap(client.get("/api/v1/documents", headers=user_headers))
    assert [item["id"] for item in listed] == [doc_id]

    status = unwrap(client.get("/api/v1/index/status", headers=user_headers))
    assert status["status"] == "needs_rebuild"

    task = rebuild(client, user_headers)
    assert task["chunkCount"] > 0

    chunks = unwrap(client.get("/api/v1/chunks", headers=user_headers))
    assert chunks
    assert doc_id in {item["docId"] for item in chunks}
    assert any(item["docId"] == doc_id for item in chunks)
    assert all(item["headingPath"] for item in chunks)
    assert all(item["text"] for item in chunks)

    status = unwrap(client.get("/api/v1/index/status", headers=user_headers))
    assert status["status"] == "ready"
    assert status["docCount"] == 1


def test_chat_stream_persists_camel_case_citations_and_trace(client, user_headers):
    upload(client, user_headers)
    rebuild(client, user_headers)

    conversation = unwrap(
        client.post("/api/v1/conversations", headers=user_headers, json={"title": "测试会话"})
    )
    response = client.post(
        "/api/v1/chat/stream",
        headers=user_headers,
        json={
            "conversationId": str(conversation["id"]),
            "question": "普通图书最多借几本？",
            "mode": "rag",
            "k": 2,
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert "retrieval" in names and "token" in names and "done" in names

    retrieval = next(data for name, data in events if name == "retrieval")
    citations = retrieval["citations"]
    assert citations
    for citation in citations:
        assert {
            "ref",
            "chunkId",
            "docId",
            "docTitle",
            "headingPath",
            "text",
            "start",
            "end",
            "score",
            "stage",
            "kind",
            "verified",
        } <= set(citation)
        assert "excerpt" not in citation

    messages = unwrap(
        client.get(
            f"/api/v1/conversations/{conversation['id']}/messages",
            headers=user_headers,
        )
    )
    assert [item["role"] for item in messages] == ["user", "assistant"]
    assistant = messages[-1]
    assert assistant["content"]
    assert assistant["citations"]

    trace = unwrap(
        client.get(f"/api/v1/messages/{assistant['id']}/trace", headers=user_headers)
    )
    assert trace["question"] == "普通图书最多借几本？"
    assert trace["rows"]

    unwrap(
        client.post(
            f"/api/v1/messages/{assistant['id']}/feedback",
            headers=user_headers,
            json={"rating": "down", "tags": ["引用有误"], "comment": "再准一点"},
        )
    )
    summary = unwrap(client.get("/api/v1/feedback/summary", headers=user_headers))
    assert summary["down"] == 1
    assert summary["candidates"] == 1

    candidates = unwrap(client.get("/api/v1/eval/candidates", headers=user_headers))
    assert candidates
    assert candidates[0]["question"] == "普通图书最多借几本？"


def test_question_bank_eval_run_and_export(client, user_headers):
    questions = unwrap(client.get("/api/v1/eval/questions", headers=user_headers))
    assert len(questions) >= 13

    created = unwrap(
        client.post(
            "/api/v1/eval/questions",
            headers=user_headers,
            json={
                "code": "T-CUSTOM",
                "type": "single",
                "question": "普通图书最多借几本？",
                "keywords": "4本/四本",
                "evidence": "rules.md",
            },
        )
    )
    assert created["id"] == "T-CUSTOM"

    run = unwrap(
        client.post(
            "/api/v1/eval/batch",
            headers=user_headers,
            json={"questionIds": ["T-CUSTOM"], "mode": "both", "k": 2},
        )
    )
    for _ in range(100):
        run = unwrap(client.get(f"/api/v1/eval/runs/{run['id']}", headers=user_headers))
        if run["status"] in {"SUCCEEDED", "FAILED"}:
            break
        time.sleep(0.1)
    assert run["status"] == "SUCCEEDED", run
    assert len(run["cases"]) == 1

    exported = client.get("/api/v1/eval/questions/export", headers=user_headers)
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert "T-CUSTOM" in exported.text
