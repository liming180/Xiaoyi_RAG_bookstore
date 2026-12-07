"""把 ``backend`` 注入 ``sys.path`` 并装配一个干净的测试应用。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"


def load_app(monkeypatch, storage_root: Path):
    """加载新 app 实例；环境变量与模块缓存都由 pytest 隔离。"""
    monkeypatch.syspath_prepend(str(BACKEND))
    monkeypatch.setenv("STORAGE_ROOT", str(storage_root))
    monkeypatch.setenv("AI_PROVIDER", "mock")
    monkeypatch.setenv("MILVUS_URI", "")
    monkeypatch.setenv("XIAOYI_MILVUS_URI", "")
    monkeypatch.setenv("INGEST_STAGE_DELAY_MS", "0")
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-with-at-least-32-bytes")
    monkeypatch.setenv("BOOTSTRAP_USER_USERNAME", "user")
    monkeypatch.setenv("BOOTSTRAP_USER_PASSWORD", "{{SECRET_ztq3u7jl}}")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "{{SECRET_ph2n5d8m}}")

    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    return importlib.import_module("app.main")
