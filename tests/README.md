# 测试

```powershell
python -m pip install -r backend\requirements.txt -r tests\requirements-test.txt
python -m pytest -q
```

| 目录 | 覆盖内容 |
| --- | --- |
| `api/` | 登录、用户隔离、资料上传、建库、SSE 问答、反馈、题库、管理员操作 |
| `rag/` | Markdown 切分、偏移、投毒标记、dense/BM25/RRF/hybrid 检索 |
| `contract/` | OpenAPI 与统一响应信封 |
| `eval/` | 离线检索指标评测 |

测试全部使用临时目录与 SQLite，不依赖外部模型、外网或运行中的服务。
