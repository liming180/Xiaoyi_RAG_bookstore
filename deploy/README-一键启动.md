# 一键启动（Windows 本机）

## 正常使用顺序

1. 双击 `start-backend.bat`，等待输出“健康检查通过”。
2. 双击 `start-frontend.bat`，浏览器会自动打开 `http://127.0.0.1:8088`。
3. 使用内置账号登录：

| 账号 | 默认密码 | 角色 |
|---|---|---|
| `admin` | `Admin@123456` | 管理员 |
| `user` | `User@12345678` | 普通用户 |

生产或公网环境必须通过环境变量覆盖 `JWT_SECRET`、两个 bootstrap 密码。

关闭时先 `stop-frontend.bat`，再 `stop-backend.bat`。服务由独立进程运行，关闭启动窗口不会停服。

## 端口

| 端口 | 服务 | 说明 |
|---|---|---|
| 8088 | Nginx | 浏览器入口 |
| 8080 | FastAPI | API 与 Swagger（`/api/docs`） |

SQLite 与上传文件默认在 `backend/storage/`，不需要额外数据库服务。

## 前置条件

```powershell
python -m pip install -r backend\requirements.txt
cd apps\web
npm install
npm run build
```

首次启动前端前，把构建产物复制到本机 Nginx：

```powershell
$nginxHtml = "infra\nginx\nginx-1.27.4\html"
Remove-Item "$nginxHtml\*" -Recurse -Force
Copy-Item "apps\web\dist\*" $nginxHtml -Recurse -Force
```

Windows Nginx 运行时和 `html/` 构建产物属于本机文件，不入 Git。换机器时二选一：

- 下载 [Nginx 1.27.4](https://nginx.org/download/nginx-1.27.4.zip)，解压到
  `infra/nginx/nginx-1.27.4/`，再按上面的命令复制 `dist`；
- 或直接用 `docker compose -f infra\docker\compose\docker-compose.yml up --build`
  启动完整前后端。

## 接真实模型

默认 `AI_PROVIDER=mock`，完全离线。接入 OpenAI 兼容服务时设置：

```powershell
$env:AI_PROVIDER = "real"
$env:EMBEDDING_ENDPOINT = "https://open.bigmodel.cn/api/paas/v4"
$env:EMBEDDING_MODEL = "embedding-3"
$env:EMBEDDING_API_KEY = "..."
$env:LLM_ENDPOINT = "https://open.bigmodel.cn/api/paas/v4"
$env:LLM_MODEL = "glm-4.5-flash"
$env:LLM_API_KEY = "..."
```

`glm-4.5-flash` 是免费文本模型；`LLM_ENDPOINT` / `EMBEDDING_ENDPOINT`
只填到 `/v4`，程序会自己拼 `/chat/completions` 和 `/embeddings`。

向量库默认走进程内存，适合单机演示；需要持久化时配置 `MILVUS_URI` 或
`XIAOYI_MILVUS_URI`。

## 排错

| 现象 | 处理 |
|---|---|
| 后端未就绪 | 看 `test-artifacts/backend.err.log` |
| 页面能开但登录失败 | 确认 8080 正在监听，且后端健康检查码为 0 |
| 前端 404 | 重新 `npm run build` 并复制 `dist` 到 Nginx `html/` |
| 端口被占用 | 先运行对应的 `stop-*.bat` |
| 修改了前端代码 | 重新构建并复制后再运行 `start-frontend.bat` |
