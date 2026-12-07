# 脚本索引

产品代码在 `backend/`（FastAPI + SQLite）与 `apps/web/`（Vue 3）。

## 启动与停止

| 脚本 | 用途 |
|---|---|
| `start-backend.ps1` | 启动 FastAPI（默认 `127.0.0.1:8080`），等待 `/api/v1/health` 通过 |
| `stop-backend.ps1` | 按 PID 与端口停止后端 |
| `start-frontend.ps1` | 启动本机 Nginx（默认 8088），反代 `/api/` 到 8080 |
| `stop-frontend.ps1` | 停止 Nginx |

一般不需要直接执行 PowerShell，双击 `deploy/start-backend.bat` / `start-frontend.bat` 即可。

## 辅助脚本

| 脚本 | 用途 |
|---|---|
| `setup_milvus_auth.py` | 给可选 Milvus 实例创建带鉴权的用户，并输出环境变量模板 |

## 环境变量

- `PYTHON`：指定 Python 解释器；缺省时依次尝试 `.venv`、`backend/.venv`、`python`。
- `STORAGE_ROOT`：SQLite 与上传文件的根目录；默认 `backend/storage`。
- `JWT_SECRET`：生产环境必须改成长随机串。
- `AI_PROVIDER`：`mock`（默认，离线）或 `real`。
- `EMBEDDING_*` / `LLM_*` / `RERANK_*`：接入 OpenAI 兼容模型服务时使用。
- `MILVUS_URI` / `XIAOYI_MILVUS_URI`：可选向量库；都不填时使用内存向量库。
