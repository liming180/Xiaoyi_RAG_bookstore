"""对外业务 API：认证、知识库、问答、评测与管理。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, UploadFile
from fastapi.responses import PlainTextResponse, StreamingResponse

from ..errors import fail
from ..schemas.public import (
    AdminUserCreateRequest,
    AdminUserPasswordRequest,
    AdminUserUpdateRequest,
    CandidateDecisionRequest,
    ChatRequestPublic,
    CreateConversationRequest,
    CreateExperimentRequest,
    EvalBatchRequest,
    EvalQuestionRequest,
    FeedbackRequest,
    LoginRequest,
    QuestionEnabledRequest,
    QuestionImportRequest,
    RebuildRequest,
    UpdateDocumentRequest,
)
from ..services import (
    public_auth,
    public_chat,
    public_documents,
    public_eval,
    public_state,
)
from .envelope import envelope
from .public_deps import current_user, parse_int_id, require_admin

router = APIRouter(prefix="/api/v1")


# ------------------------------------------------------------------ health


@router.get("/health")
def health() -> dict[str, Any]:
    return envelope({"status": "UP"})


# -------------------------------------------------------------------- auth


@router.post("/auth/login")
def login(request: LoginRequest) -> dict[str, Any]:
    return envelope(public_auth.login(request.username, request.password))


@router.get("/auth/profile")
def profile(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_auth.profile(user))


# ------------------------------------------------------------ conversations


@router.get("/conversations")
def list_conversations(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_state.list_conversations(user["id"]))


@router.post("/conversations")
def create_conversation(
    request: CreateConversationRequest | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    title = request.title if request and request.title else "新会话"
    return envelope(public_state.create_conversation(user["id"], title))


@router.delete("/conversations/{conversation_id}")
def delete_conversation(
    conversation_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    parsed = parse_int_id(conversation_id, 40406, "会话不存在")
    if public_state.get_conversation(user["id"], parsed) is None:
        fail(404, 40406, "会话不存在")
    public_state.delete_conversation(user["id"], parsed)
    return envelope(None)


@router.get("/conversations/{conversation_id}/messages")
def list_messages(
    conversation_id: str,
    limit: int = Query(50, ge=1, le=200),
    before: int | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    parsed = parse_int_id(conversation_id, 40406, "会话不存在")
    if public_state.get_conversation(user["id"], parsed) is None:
        fail(404, 40406, "会话不存在")
    return envelope(public_state.list_messages(user["id"], parsed, limit, before))


@router.delete("/conversations/{conversation_id}/messages")
def clear_messages(
    conversation_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    parsed = parse_int_id(conversation_id, 40406, "会话不存在")
    if public_state.get_conversation(user["id"], parsed) is None:
        fail(404, 40406, "会话不存在")
    public_state.clear_messages(user["id"], parsed)
    return envelope(None)


# ---------------------------------------------------------------- documents


@router.get("/documents")
def list_documents(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_documents.list_documents(user["id"]))


@router.post("/documents")
async def upload_documents(
    files: list[UploadFile] = File(default=[]),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    payload: list[tuple[str, bytes]] = []
    for item in files:
        payload.append((item.filename or "", await item.read()))
    return envelope(public_documents.upload_documents(user["id"], payload))


@router.put("/documents/{document_id}")
def update_document(
    document_id: str,
    request: UpdateDocumentRequest | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    parsed = parse_int_id(document_id, 40401, "资料不存在")
    return envelope(
        public_documents.update_document(
            user["id"], str(parsed), request or UpdateDocumentRequest()
        )
    )


@router.delete("/documents/{document_id}")
def delete_document(
    document_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    parsed = parse_int_id(document_id, 40401, "资料不存在")
    public_documents.delete_document(user["id"], str(parsed))
    return envelope(None)


@router.get("/chunks")
def list_chunks(
    docId: str | None = None,
    q: str | None = None,
    kind: str | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return envelope(
        public_documents.list_chunks(
            user["id"], doc_id=docId, query=q, kind=kind
        )
    )


# -------------------------------------------------------------------- index


@router.get("/index/status")
def index_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_documents.index_status(user["id"]))


@router.post("/index/rebuild")
def rebuild_index(
    background: BackgroundTasks,
    request: RebuildRequest | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    options = request or RebuildRequest()
    task = public_documents.rebuild_index(user["id"], options.chunk_size, options.overlap)
    parse_request = task.pop("_request")
    created = task.pop("_created", False)
    if created:
        background.add_task(
            public_documents.run_rebuild, user["id"], str(task["id"]), parse_request
        )
    return envelope(task)


@router.get("/index/tasks/{task_id}")
def get_index_task(
    task_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return envelope(public_documents.get_index_task(user["id"], task_id))


# --------------------------------------------------------------------- chat


@router.post("/chat/stream")
def chat_stream(
    request: ChatRequestPublic,
    user: dict[str, Any] = Depends(current_user),
) -> StreamingResponse:
    conversation_id = parse_int_id(request.conversation_id, 40406, "会话不存在")
    return StreamingResponse(
        public_chat.stream_answer(
            user["id"], conversation_id, request.question, request.mode, request.k
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/messages/{message_id}/trace")
def get_trace(
    message_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return envelope(public_chat.get_trace(user["id"], message_id))


# ----------------------------------------------------------------- feedback


@router.post("/messages/{message_id}/feedback")
def submit_feedback(
    message_id: str,
    request: FeedbackRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    public_chat.submit_feedback(
        user["id"], message_id, request.rating, request.tags, request.comment
    )
    return envelope(None)


@router.get("/feedback/summary")
def feedback_summary(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_chat.feedback_summary(user["id"]))


# --------------------------------------------------------------------- eval


@router.get("/eval/questions")
def list_questions(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_state.list_questions(user["id"], enabled_only=True))


@router.get("/eval/questions/all")
def list_all_questions(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_state.list_questions(user["id"], enabled_only=False))


@router.post("/eval/questions")
def create_question(
    request: EvalQuestionRequest, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return envelope(public_eval.create_question(user["id"], request))


@router.put("/eval/questions/{code}")
def update_question(
    code: str,
    request: EvalQuestionRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return envelope(public_eval.update_question(user["id"], code, request))


@router.post("/eval/questions/{code}/enabled")
def set_question_enabled(
    code: str,
    request: QuestionEnabledRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return envelope(public_eval.set_question_enabled(user["id"], code, request.enabled))


@router.delete("/eval/questions/{code}")
def delete_question(
    code: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    public_eval.delete_question(user["id"], code)
    return envelope(None)


@router.get("/eval/questions/export")
def export_questions(user: dict[str, Any] = Depends(current_user)) -> PlainTextResponse:
    return PlainTextResponse(
        public_state.questions_csv(user["id"]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="eval-questions.csv"'},
    )


@router.post("/eval/questions/import")
def import_questions(
    request: QuestionImportRequest, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return envelope(public_state.import_questions(user["id"], request.csv))


@router.post("/eval/batch")
def start_batch(
    request: EvalBatchRequest,
    background: BackgroundTasks,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    run = public_eval.start_batch(user["id"], request)
    selected = run.pop("_questions")
    background.add_task(
        public_eval.run_batch, user["id"], int(run["id"]), selected, request.mode, request.k
    )
    return envelope(run)


@router.get("/eval/runs")
def list_runs(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_eval.list_runs(user["id"]))


@router.get("/eval/runs/{run_id}")
def get_run(run_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_eval.get_run(user["id"], run_id))


@router.get("/eval/candidates")
def list_candidates(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return envelope(public_state.list_candidates(user["id"]))


@router.post("/eval/candidates/{candidate_id}/decision")
def decide_candidate(
    candidate_id: str,
    request: CandidateDecisionRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    parsed = parse_int_id(candidate_id, 40401, "候选不存在")
    public_state.decide_candidate(user["id"], parsed, request.status, request.keywords)
    return envelope(None)


@router.get("/eval/candidates/export")
def export_candidates(user: dict[str, Any] = Depends(current_user)) -> PlainTextResponse:
    return PlainTextResponse(
        public_state.candidate_csv(user["id"]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="eval-candidates.csv"'},
    )


@router.post("/eval/experiments")
def create_experiment(
    request: CreateExperimentRequest,
    background: BackgroundTasks,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    experiment = public_eval.create_experiment(user["id"], request)
    groups = experiment.pop("_groups")
    question_ids = experiment.pop("_question_ids")
    background.add_task(
        public_eval.run_experiment,
        user["id"],
        int(experiment["id"]),
        groups,
        question_ids,
    )
    return envelope(experiment)


@router.get("/eval/experiments/{experiment_id}")
def get_experiment(
    experiment_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return envelope(public_eval.get_experiment(user["id"], experiment_id))


@router.get("/eval/experiments/{experiment_id}/report")
def get_experiment_report(
    experiment_id: str, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return envelope(public_eval.get_experiment_report(user["id"], experiment_id))


# -------------------------------------------------------------------- admin


@router.get("/admin/users")
def admin_list_users(
    page: int = 1,
    size: int = 20,
    keyword: str | None = None,
    includeDeleted: bool = False,
    _admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return envelope(public_auth.list_users(page, size, keyword, includeDeleted))


@router.post("/admin/users")
def admin_create_user(
    request: AdminUserCreateRequest,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return envelope(public_auth.create_user(admin, request))


@router.put("/admin/users/{user_id}")
def admin_update_user(
    user_id: int,
    request: AdminUserUpdateRequest,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return envelope(public_auth.update_user(admin, user_id, request))


@router.put("/admin/users/{user_id}/password")
def admin_update_password(
    user_id: int,
    request: AdminUserPasswordRequest,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return envelope(public_auth.update_password(admin, user_id, request))


@router.delete("/admin/users/{user_id}")
def admin_delete_user(
    user_id: int, admin: dict[str, Any] = Depends(require_admin)
) -> dict[str, Any]:
    public_auth.delete_user(admin, user_id)
    return envelope(None)


@router.get("/admin/audit-logs")
def admin_list_audit(
    page: int = 1,
    size: int = 20,
    action: str | None = None,
    operatorId: int | None = None,
    keyword: str | None = None,
    _admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return envelope(public_auth.list_audit(page, size, action, operatorId, keyword))


@router.get("/admin/audit-logs/actions")
def admin_audit_actions(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    return envelope(public_auth.audit_actions())
