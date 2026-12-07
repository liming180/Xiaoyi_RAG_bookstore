"""换向量模型：维度变化必须能自愈，且状态灯必须如实报告。

为什么单独一个文件
------------------
这是「改一个环境变量」就能把整个知识库打挂的路径，而它的失败信息对用户毫无指向性：

* 旧集合是 2048 维（智谱 embedding-3），新模型 BAAI/bge-m3 是 1024 维；
* Milvus 只回 `code=6, vector field 'vector' expected dim 2048, got 1024`，
  任务直接 FAILED，报错里看不出「换过模型」；
* 更隐蔽的是：即便不报错，旧向量与新模型也不在同一向量空间，检索会返回一堆
  看似正常、实际无关的片段。

所以这里锁两件事：
1. 建库路径遇到维度不一致要**丢弃旧集合按新维度重建**，任务照常 SUCCEEDED；
2. `GET /index/status` 必须把「建库时用的模型」与「当前配置的模型」的差异
   如实报成 `needs_rebuild` + 可读原因。
"""

from __future__ import annotations

import time

from conftest import REPO_ROOT, unwrap

CORPUS = (REPO_ROOT / "assets" / "data" / "02_借阅规则.md").read_text(encoding="utf-8")


class _FakeCollection:
    """只实现维度相关的最小行为，替代真实 Milvus。"""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.dropped = False


class _FakeClient:
    def __init__(self, dim: int) -> None:
        self.collection = _FakeCollection(dim)
        self.created_dim: int | None = None

    def has_collection(self, collection_name: str) -> bool:
        return not self.collection.dropped

    def describe_collection(self, collection_name: str) -> dict:
        if self.collection.dropped:
            raise ValueError("collection not found")
        return {
            "fields": [
                {"name": "id", "dtype": "int64"},
                {"name": "vector", "dtype": "float_vector", "params": {"dim": self.collection.dim}},
            ]
        }

    def drop_collection(self, collection_name: str) -> None:
        self.collection.dropped = True

    def create_collection(self, **kwargs) -> None:
        self.created_dim = int(kwargs["dimension"])
        self.collection = _FakeCollection(self.created_dim)


def _store_with(client: _FakeClient):
    from app.core.vector_store.store import MilvusVectorStore

    store = MilvusVectorStore.__new__(MilvusVectorStore)
    store._uri = "fake"
    store._collection = "xiaoyi_chunks"
    store._user = ""
    store._password = ""
    store._client = client
    store._dim = 0
    store._existing_dim_cache = None
    return store


def test_existing_dim_is_read_from_collection_schema():
    store = _store_with(_FakeClient(2048))
    assert store.existing_dim() == 2048


def test_ingest_path_rebuilds_collection_when_dim_changes():
    """建库路径：维度不符 → 丢弃旧集合，按新维度重建。"""
    client = _FakeClient(2048)
    store = _store_with(client)

    store.ensure(1024, rebuild_on_mismatch=True)

    assert client.collection.dropped is False  # 旧集合被丢弃后换成了新对象
    assert client.created_dim == 1024
    assert store.existing_dim() == 1024


def test_search_path_never_drops_collection():
    """检索路径：维度不符时只跳过向量路，绝不删库。

    这是必须守住的安全边界 —— 用户问一句话不能把整个向量库删掉。
    """
    client = _FakeClient(2048)
    store = _store_with(client)

    store.ensure(1024, rebuild_on_mismatch=False)

    assert client.collection.dropped is False
    assert client.created_dim is None
    assert store.existing_dim() == 2048


def _build_index(client, headers) -> None:
    """上传一份资料并建库到 SUCCEEDED。"""
    unwrap(
        client.post(
            "/api/v1/documents",
            headers=headers,
            files={"files": ("rule.md", CORPUS.encode("utf-8"), "text/markdown")},
        )
    )
    task = unwrap(client.post("/api/v1/index/rebuild", headers=headers, json={}))
    for _ in range(100):
        if task["status"] in {"SUCCEEDED", "FAILED"}:
            break
        time.sleep(0.1)
        task = unwrap(client.get(f"/api/v1/index/tasks/{task['id']}", headers=headers))
    assert task["status"] == "SUCCEEDED", task


def test_built_index_is_ready_after_rebuild(client, user_headers):
    """基线：刚建完库时状态灯是 ready，避免下面的断言因为「本来就黄」而假通过。"""
    _build_index(client, user_headers)
    status = unwrap(client.get("/api/v1/index/status", headers=user_headers))
    assert status["status"] == "ready", status


def test_index_status_reports_embedding_model_change(
    client, user_headers, user_session, app_module
):
    """建库用的模型与当前配置不一致时，状态灯必须变黄并说明原因。"""
    from app.config import get_settings
    from app.services import state

    user_id = int(user_session["user"]["id"])
    _build_index(client, user_headers)
    settings = get_settings()
    latest = state.latest_succeeded_task(user_id)
    assert latest is not None
    # 把「建库时用的模型」改成另一个名字，等价于用户换了 EMBEDDING_MODEL 后还没重建。
    connection = state.connect()
    connection.execute(
        "UPDATE tasks SET embedding_model = ? WHERE task_id = ?",
        ("old-embedding", str(latest["task_id"])),
    )
    connection.commit()

    status = unwrap(client.get("/api/v1/index/status", headers=user_headers))

    assert status["status"] == "needs_rebuild", status
    assert "向量模型" in (status.get("reason") or ""), status
    assert status["embeddingModel"] == settings.embedding_model
    assert status["manifest"]["embeddingModel"] == "old-embedding"
