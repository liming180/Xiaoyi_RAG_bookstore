"""混合检索四档：dense / bm25 / rrf / hybrid。"""

from __future__ import annotations

import time

from conftest import REPO_ROOT, unwrap


CORPUS = {
    name: (REPO_ROOT / "assets" / "data" / name).read_text(encoding="utf-8")
    for name in ("01_活动说明.md", "02_借阅规则.md", "03_空间预约.md")
}


def build_index(client, headers):
    files = [
        ("files", (name, text.encode("utf-8"), "text/markdown"))
        for name, text in CORPUS.items()
    ]
    unwrap(client.post("/api/v1/documents", headers=headers, files=files))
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


def retrieve(app_module, user_id: int, mode: str, question: str = "普通图书最多借几本？"):
    from app.schemas.models import RetrieveRequest
    from app.services import ingest

    return ingest.retrieve(
        user_id,
        RetrieveRequest(question=question, k=3),
        mode=mode,
    )


def test_four_retrieval_modes_return_traceable_results(
    client, user_headers, user_session, app_module
):
    build_index(client, user_headers)
    user_id = int(user_session["user"]["id"])

    for mode, stage in (
        ("dense", "dense"),
        ("bm25", "sparse"),
        ("rrf", "rrf"),
        ("hybrid", "rrf"),
    ):
        result = retrieve(app_module, user_id, mode)
        assert result.citations, (mode, result.diagnostics)
        assert result.rows, mode
        assert all(item["score_stage"] == stage for item in result.citations), mode
        assert [row["rank"] for row in result.rows] == list(range(1, len(result.rows) + 1))
        assert all(0.0 <= item["score"] <= 1.0 for item in result.citations)
        assert len({item["chunk_id"] for item in result.citations}) == len(result.citations)


def test_cross_user_retrieval_is_empty(client, user_headers, admin_headers, app_module):
    build_index(client, user_headers)
    create_other = unwrap(
        client.post(
            "/api/v1/admin/users",
            headers=admin_headers,
            json={"username": "reader", "password": "{{SECRET_nk2p6s9c}}"},
        )
    )
    other_id = int(create_other["id"])

    result = retrieve(app_module, other_id, "hybrid")
    assert result.citations == []
    assert result.rows == []


def test_direct_mode_does_not_emit_retrieval_frame(client, user_headers):
    conversation = unwrap(
        client.post("/api/v1/conversations", headers=user_headers, json={"title": "直答"})
    )
    response = client.post(
        "/api/v1/chat/stream",
        headers=user_headers,
        json={
            "conversationId": str(conversation["id"]),
            "question": "你好",
            "mode": "direct",
            "k": 3,
        },
    )
    assert response.status_code == 200
    assert "event: retrieval" not in response.text
    assert "event: done" in response.text
