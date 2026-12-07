# 独立 Milvus（可选）

默认后端不依赖这个目录：不配置 `MILVUS_URI` 时使用进程内向量库，SQLite 保存切片，
mock 档、单测和本地演示都能直接跑。

只有下面这些场景才需要独立 Milvus：

- 希望向量索引跨进程重启保留，不必重新建库；
- 多个后端实例共享同一份向量数据；
- 语料规模超出单机进程内检索的适用范围。

## 启动

```powershell
cd infra\milvus
Copy-Item user.yaml.example user.yaml
# 按需修改 user.yaml 里的鉴权与模型 key
docker compose up -d
docker compose ps
```

服务端口：

| 端口 | 服务 |
|---|---|
| 19530 | Milvus |
| 9091 | Milvus metrics |
| 9000 / 9001 | MinIO API / Console |
| 3000 | Attu（可选 Web 管理界面） |

首次启动需要初始化 etcd / MinIO / Milvus 元数据，通常要 40–60 秒。

## 让后端连上 Milvus

本机直接运行 FastAPI 时：

```powershell
$env:MILVUS_URI = "http://127.0.0.1:19530"
$env:MILVUS_USER = "root"
$env:MILVUS_PASSWORD = "你的密码"
deploy\start-backend.bat
```

如果后端跑在 Docker Compose 里，`127.0.0.1` 指向的是后端容器自身；需要改成
宿主机地址（例如 `host.docker.internal`）并确保两个 Compose 网络互通。

相关变量：

| 变量 | 说明 |
|---|---|
| `MILVUS_URI` | Milvus HTTP 地址；为空时使用进程内向量库 |
| `XIAOYI_MILVUS_URI` | 优先级更高，预留给本地文件型 Milvus |
| `MILVUS_USER` / `MILVUS_PASSWORD` | 开启鉴权时必填 |
| `MILVUS_COLLECTION` | 集合名，默认 `xiaoyi_chunks` |

切换向量库后旧数据不会自动迁移，需要在页面「知识库」里重建索引。

## 鉴权

`user.yaml` 属于本地配置，已在 `.gitignore` 中忽略；仓库只保留
`user.yaml.example`。开启 `authorizationEnabled` 后，所有连接都必须带账号密码。

```powershell
python scripts\setup_milvus_auth.py --status
python scripts\setup_milvus_auth.py --set-password
python scripts\setup_milvus_auth.py --verify
```

## 实现边界

- 向量由 Python 侧计算（`backend/app/core/rag/embedder.py`），Milvus 只负责存储与检索。
- 读写都带 `user_id` 过滤，用户隔离不依赖调用方自行拼条件。
- Milvus 不可用时，未配置 `MILVUS_URI` 的路径仍可回落到进程内实现。
