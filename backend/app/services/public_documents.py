"""资料、建库与片段浏览：知识库管理的业务逻辑集中在这里。"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

from ..config import get_settings
from ..errors import fail
from ..schemas.models import ParseDocument, ParseRequest
from ..schemas.public import UpdateDocumentRequest
from . import ingest, public_state, state, storage

_FIRST_H1 = re.compile(r"^#[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_ALLOWED_STATUS = {"UPLOADING", "PARSING", "INDEXED", "FAILED", "NEEDS_REBUILD", "DISABLED"}
_MAX_DOCS = 99


def _first_heading(text: str, filename: str) -> str:
    match = _FIRST_H1.search(text)
    if match:
        heading = match.group(1).strip()
        if heading:
            return heading[:255]
    return filename[:255]


def _require_document(user_id: int, doc_id: str) -> dict[str, Any]:
    document = public_state.get_document_meta(user_id, doc_id)
    if document is None:
        fail(404, 40401, "资料不存在")
    return document


def upload_documents(user_id: int, files: list[tuple[str, bytes]]) -> dict[str, Any]:
    if not files:
        fail(400, 40001, "请至少上传一个文件（字段名 files）")
    existing = public_state.count_active_documents(user_id)
    if existing + len(files) > _MAX_DOCS:
        fail(400, 40001, f"资料数已达上限：同时最多 {_MAX_DOCS} 份，请先删除不再需要的资料")

    accepted: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for original_name, data in files:
        shown = original_name or ""
        filename = storage.safe_filename(shown)
        lowered = filename.lower()
        if not filename or not lowered.endswith(storage.ALLOWED_EXTENSIONS):
            skipped.append({"name": shown, "reason": storage.REASON_EXT})
            continue
        if len(data) > storage.MAX_BYTES:
            skipped.append({"name": shown, "reason": storage.REASON_SIZE})
            continue
        try:
            text = storage.decode_utf8(data)
        except UnicodeDecodeError:
            skipped.append({"name": shown, "reason": storage.REASON_ENCODING})
            continue
        if not text.strip():
            skipped.append({"name": shown, "reason": storage.REASON_EMPTY})
            continue

        digest = storage.sha256_hex(data)
        duplicated = public_state.find_document_by_sha(user_id, digest)
        if duplicated is not None:
            existing_doc = public_state.get_document_meta(user_id, duplicated["doc_id"])
            if existing_doc is not None:
                accepted.append(existing_doc)
            continue

        doc_id = public_state.allocate_document_id()
        title = _first_heading(text, filename)
        try:
            storage_key = storage.save(user_id, doc_id, filename, data)
            state.upsert_document(user_id, doc_id, title, "UPLOADING", 0)
            public_state.insert_document_meta(
                user_id,
                doc_id,
                filename,
                digest,
                title,
                [],
                "v1",
                len(text),
                storage_key,
            )
        except Exception:
            storage.delete(f"{user_id}/{doc_id}/{filename}")
            try:
                public_state.delete_document(user_id, doc_id)
            except Exception:  # noqa: BLE001 - 清理失败不掩盖原始错误
                pass
            skipped.append({"name": shown, "reason": storage.REASON_EMPTY})
            continue
        document = public_state.get_document_meta(user_id, doc_id)
        if document is not None:
            accepted.append(document)

    if accepted:
        public_state.mark_needs_rebuild(user_id)
    return {"accepted": accepted, "skipped": skipped}


def list_documents(user_id: int) -> list[dict[str, Any]]:
    return public_state.list_documents(user_id)


def update_document(user_id: int, doc_id: str, request: UpdateDocumentRequest) -> dict[str, Any]:
    document = _require_document(user_id, doc_id)
    status = request.status
    if status is not None and status not in _ALLOWED_STATUS:
        fail(400, 40001, f"非法资料状态：{status}")
    public_state.update_document_meta(
        user_id,
        doc_id,
        title=request.title.strip()[:255] if request.title and request.title.strip() else None,
        tags=request.tags,
        version=request.version.strip() if request.version and request.version.strip() else None,
        status=status,
    )
    public_state.mark_needs_rebuild(user_id)
    updated = public_state.get_document_meta(user_id, doc_id)
    if updated is None:
        fail(404, 40401, "资料不存在")
    return updated


def delete_document(user_id: int, doc_id: str) -> None:
    document = _require_document(user_id, doc_id)
    storage.delete(str(document.get("storage_key") or ""))
    connection = state.connect()
    with connection:
        now = int(time.time())
        connection.execute(
            "UPDATE tasks SET status = 'FAILED', stage = 'done', progress = 100, "
            "error = '资料已删除，建库任务中止', finished_at = ? "
            "WHERE user_id = ? AND status IN ('PENDING', 'RUNNING')",
            (now, user_id),
        )
    public_state.delete_document(user_id, doc_id)
    public_state.mark_needs_rebuild(user_id)


def _task_view(user_id: int, task_id: str) -> dict[str, Any]:
    connection = state.connect()
    row = connection.execute(
        "SELECT * FROM tasks WHERE task_id = ? AND user_id = ?", (task_id, user_id)
    ).fetchone()
    if row is None:
        fail(404, 40402, "任务不存在")
    return {
        "id": row["task_id"],
        "status": row["status"],
        "stage": row["stage"],
        "progress": int(row["progress"]),
        "chunkSize": int(row["chunk_size"]),
        "overlap": int(row["overlap"]),
        "docCount": int(row["doc_count"]),
        "chunkCount": int(row["chunk_count"]),
        "error": row["error"] or None,
        "startedAt": int(row["created_at"]),
        "finishedAt": int(row["finished_at"]) if row["finished_at"] is not None else None,
    }


def get_index_task(user_id: int, task_id: str) -> dict[str, Any]:
    return _task_view(user_id, task_id)


def index_status(user_id: int) -> dict[str, Any]:
    settings = get_settings()
    manifest = ingest.index_manifest(
        user_id,
        settings.embedding_model,
        ingest.DEFAULT_CHUNK_SIZE,
        ingest.DEFAULT_OVERLAP,
    )
    documents = public_state.list_documents(user_id)
    active = [item for item in documents if item["status"] != "DISABLED"]
    dirty = any(
        item["status"] in {"UPLOADING", "PARSING", "NEEDS_REBUILD", "FAILED"} for item in active
    )
    # 建库时实际使用的模型。旧任务没有记录这一列（空串），不当作「不匹配」——
    # 那会把所有存量环境一律判成 needs_rebuild，而实际能正常检索。
    built_model = str(manifest.get("embedding_model") or "")
    current_model = settings.embedding_model
    model_changed = bool(built_model and current_model and built_model != current_model)
    status = "ready"
    reason = None
    if not active:
        status = "needs_rebuild"
        reason = "还没有可检索的资料"
    elif dirty:
        status = "needs_rebuild"
        reason = "资料已变更，需要重新建库"
    elif model_changed:
        # 换向量模型 = 旧向量与新模型不在同一向量空间，两者不能互相比较；
        # 不提醒的话用户会以为索引还能用，实际拿到的是一堆无关片段。
        status = "needs_rebuild"
        reason = f"向量模型已由 {built_model} 变为 {current_model}，需要重新建库"
    elif int(manifest.get("doc_count") or 0) != len(active) or int(manifest.get("chunk_count") or 0) == 0:
        status = "needs_rebuild"
        reason = "当前索引与资料清单不一致"
    return {
        "status": status,
        "docCount": len(active),
        "chunkCount": int(manifest.get("chunk_count") or 0),
        "chunkSize": int(manifest.get("chunk_size") or ingest.DEFAULT_CHUNK_SIZE),
        "overlap": int(manifest.get("overlap") or ingest.DEFAULT_OVERLAP),
        "embeddingModel": current_model,
        "lastBuiltAt": manifest.get("built_at"),
        "reason": reason,
        # 契约 additionalProperties: false，只给已声明的字段；
        # 「建库时用的模型」放在 embeddingModel 里如实汇报，不另开新字段。
        "manifest": {
            "embeddingModel": built_model or current_model,
            "chunkSize": int(manifest.get("chunk_size") or ingest.DEFAULT_CHUNK_SIZE),
            "overlap": int(manifest.get("overlap") or ingest.DEFAULT_OVERLAP),
            "docCount": int(manifest.get("doc_count") or 0),
            "chunkCount": int(manifest.get("chunk_count") or 0),
            "builtAt": manifest.get("built_at"),
            "sha256": manifest.get("sha256") or "",
        },
    }


def rebuild_index(user_id: int, chunk_size: int, overlap: int) -> dict[str, Any]:
    if not 50 <= chunk_size <= 1000:
        fail(400, 40002, "chunkSize 需在 50-1000 之间")
    if overlap < 0 or overlap >= chunk_size:
        fail(400, 40003, "overlap 需大于等于 0 且小于 chunkSize")
    documents = public_state.active_documents(user_id)
    if not documents:
        fail(400, 40001, "没有可建库的资料")

    parsed: list[ParseDocument] = []
    failed_docs: list[str] = []
    for document in documents:
        try:
            text = storage.read_text(str(document.get("storage_key") or ""))
        except (OSError, UnicodeDecodeError):
            failed_docs.append(str(document["doc_id"]))
            continue
        parsed.append(
            ParseDocument(
                doc_id=str(document["doc_id"]),
                name=str(document.get("filename") or ""),
                title=str(document.get("title") or ""),
                text=text,
                tags=[tag.strip() for tag in str(document.get("tags") or "").split(",") if tag.strip()],
                version=str(document.get("version") or "v1"),
            )
        )
    if failed_docs:
        public_state.set_document_statuses(user_id, failed_docs, "FAILED")
    if not parsed:
        fail(400, 40001, "资料文件缺失，无法建库")

    submission_key = f"{user_id}-{int(time.time())}-{secrets.token_hex(4)}"
    request = ParseRequest(
        documents=parsed,
        chunk_size=chunk_size,
        overlap=overlap,
        submission_key=submission_key,
        generation=submission_key,
        gen_summary=True,
    )
    task_id, created = state.create_task(
        user_id,
        submission_key,
        submission_key,
        len(parsed),
        chunk_size,
        overlap,
        # 记下本次建库实际使用的向量模型：换模型后靠它判定索引是否还可用。
        get_settings().embedding_model,
    )
    public_state.set_document_statuses(user_id, [doc.doc_id for doc in parsed], "PARSING")
    if created:
        # 后台线程由路由层用 BackgroundTasks 注入；这里只返回任务视图。
        pass
    view = _task_view(user_id, task_id)
    view["_request"] = request
    view["_created"] = created
    return view


def run_rebuild(user_id: int, task_id: str, request: ParseRequest) -> None:
    doc_ids = [doc.doc_id for doc in request.documents]
    try:
        ingest.run_ingest(user_id, task_id, request)
    except Exception:  # noqa: BLE001 - run_ingest 内部已把任务置 FAILED
        public_state.set_document_statuses(user_id, doc_ids, "FAILED")
        return
    task = state.get_task(user_id, task_id)
    if task is not None and task.get("status") == "SUCCEEDED":
        public_state.set_document_statuses(user_id, doc_ids, "INDEXED")
    else:
        public_state.set_document_statuses(user_id, doc_ids, "FAILED")


def list_chunks(
    user_id: int,
    *,
    doc_id: str | None = None,
    query: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    latest = state.latest_succeeded_task(user_id)
    if latest is None:
        return []
    rows = state.list_chunks_filtered(
        user_id,
        task_id=str(latest["task_id"]),
        doc_id=doc_id,
        query=query,
        kind=kind,
    )
    return [
        {
            "chunkId": row["chunk_id"],
            "docId": str(row["doc_id"]),
            "docTitle": row["doc_title"],
            "headingPath": row["heading_path"],
            "text": row["excerpt"],
            "start": row["start"],
            "end": row["end"],
            "kind": row["kind"],
            "verified": row["verified"],
            "index": index,
        }
        for index, row in enumerate(rows)
    ]
