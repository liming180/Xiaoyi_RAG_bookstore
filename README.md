# 小忆 RAG 知识库问答

一个面向长篇资料的 RAG 问答系统：上传 Markdown/TXT，递归切分入库，**混合检索（向量 + BM25 + RRF + 精排）**，
多轮追问，流式回答，引用溯源，并把用户反馈变成可复用的评测数据。

项目使用 **Python 单体架构**：FastAPI 同时负责认证、业务数据、RAG、SSE 和评测，
SQLite 负责持久化，向量检索可切换进程内实现或 Milvus。没有消息队列，也没有跨语言 RPC。

> **检索是这套系统的核心。** 下面的「检索设计」给出完整管线、四档模式、降级矩阵和实测指标。
> 指标由 `tests/eval/retrieval_metrics.py` 在真实 embedding + rerank 上跑出，可原样复现。

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.12 · FastAPI · Pydantic · SQLite |
| 检索 | BAAI/bge-m3 向量 · jieba + BM25 · RRF 融合 · bge-reranker-v2-m3 精排 |
| 生成 | OpenAI 兼容 LLM API，支持 mock 离线模式 |
| 前端 | Vue 3 · TypeScript · Vite · Element Plus · Pinia |
| 部署 | Uvicorn · Nginx · Docker Compose |
| 测试 | Pytest · Vitest · OpenAPI/JSON Schema 校验 |

---

# 检索设计

## 一句话管线

```
资料 → 递归切分 → 批量向量化 → 向量库（内存 / Milvus）
                                    │
问题 → 改写（可选）→ ┬ 向量召回 ────┤
                     └ BM25 召回 ───┴→ RRF 融合 → 精排（可选）→ top-k 引用 → LLM 生成
```

## 1. 切分：按 Markdown 结构递归回退

| 要点 | 做法 | 为什么 |
|---|---|---|
| 标题继承 | `heading_path` 逐级拼成 `# 一级 > ## 二级` | 引用能定位到章节，而不是只有一个文件名 |
| 窗口 | 默认 180 字，重叠 30 字 | 长资料的段落粒度；重叠避免答案被切断 |
| 边界回退 | 段落 → 句子 → 换行 → 硬切，最多回退窗口 40% | 宁短勿断；40% 上限防止退化成零步长死循环 |
| 偏移 | `start` / `end` 单调不减、覆盖无空洞 | 前端「编号定位原文」直接按偏移高亮 |
| 上限 | 999 切片/文档，99 文档/用户 | `chunk_id` 契约是 `D01-C001`，两位文档号 |
| 注入检测 | 命中「忽略以上指令」等标记 → `verified=false` | 只降可信标记，**不改内容**（改了就无法溯源） |

## 2. 四档检索模式

四档共用同一条管线，只切换召回路径与是否精排，方便做消融对照：

| 模式 | 路径 | 引用里的 `score_stage` |
|---|---|---|
| `dense` | 纯向量 top-k | `dense` |
| `bm25` | 纯稀疏 top-k | `sparse` |
| `rrf` | 双路召回 + RRF 融合 | `rrf` |
| `hybrid` | 双路 + RRF + 精排 | `rerank`；精排降级时为 `rrf` |

**BM25**：jieba 分词（带项目自定义词典），`k1=1.5`、`b=0.75`，IDF 用下限截断
`max(0, log(...))` —— 避免「图书」「规则」这类高频词拿到负分反而降低相关性。
倒排索引按 `(user_id, task_id, kind, doc_ids)` 缓存，内容条数变化即失效。

**RRF**：`score = Σ 1 / (60 + rank)`。并列时统一按 `chunk_id` 字典序 tie-break，
保证同一输入在不同 Python 版本、不同路上线顺序下结果稳定。
融合分是名次分而非相似度分，所以它天然在 `[0,1]` 内，符合 Citation 契约。

## 3. 精排与饱和检测

- **只信服务返回的 `index`，不按分数二次排序**。分数接近时二次排序会退化成
  `chunk_id` 字典序，把服务给出的真实排名覆盖掉。
- **饱和检测**：若候选分数极差 `< 0.01`，判定「无区分度」，退回保序融合。
  某些 rerank 服务在长候选集上会把所有候选打到 1.0 附近，此时数组顺序不可信。
- **本地降级严格保序**：`LexicalReranker` 只补计算字段，不改变顺序。
  早期版本在同分时按词项覆盖率排序，实测把 RRF 定好的顺序推翻，
  hybrid 指标因此失真 —— 这是被单测锁住的回归点。
- **`score_stage` 如实反映真实发生的事**：没配 `RERANK_ENDPOINT` 时标 `rrf`，
  不标 `rerank`，否则前端和评测报告都会误以为做了模型精排。

## 4. 降级矩阵

系统在每一层都能降级，且降级**不静默**：

| 故障 | 行为 | 可观测点 |
|---|---|---|
| 未配 `RERANK_ENDPOINT` | 本地保序重排 | `score_stage=rrf`、`rerankDegraded=true` |
| rerank 超时 / 5xx / 分数饱和 | 同上，保留融合顺序 | `diagnostics.degradeReason` |
| 向量库不可用或为空 | 回落 SQLite 切片 | 引用照常返回，`score` 置 0.5 |
| **换向量模型（维度变了）** | 建库自动丢弃旧集合并按新维度重建；检索只跳过向量路 | 建库日志 + `/index/status` 的 `reason` |
| 查询改写失败 | 用原问题检索 | `diagnostics.rewriteDegraded` |
| 生成中断 / 超时 | 已产出的 token 保留并落库，发一个可读的 `error` 帧 | `error.message` 不为空 |

> 换模型这条边界要单独说明：向量维度由模型决定（bge-m3 是 1024，智谱 embedding-3 是 2048）。
> 旧实现从不校验集合的真实维度，换模型后 Milvus 只回一句
> `code=6, vector field 'vector' expected dim 2048, got 1024`，整次建库直接失败，
> 而报错里没有任何「换过模型」的线索。现在建库路径会读 `describe_collection`
> 拿到真实维度并自动重建；**检索路径永不删库**（用户问一句话不能把整个向量库删掉）。

## 5. 引用与检索轨迹

- `citations` 只取前 `k` 条；`rows` 保留**全量候选**，用 `retrieved` 标出「进了上下文」的界线，
  前端「检索过程」能同时看到入选区与淘汰区。
- 摘要卡（`kind=summary/rule`）**不参与自由竞争**：它是全库概览，与任何具体问题都不算特别近，
  自由竞争的结果是随机挤掉真实片段。只有问题命中「一共 / 全部 / 有哪些资料」这类全局意图时，
  才用最优摘要卡替换末位（保持 `k` 不变）。
- 引用条数恒等于 `k`，被顶掉的那条退回淘汰区并标 `retrieved=false`。

## 6. 实测指标

环境：`BAAI/bge-m3`（1024 维）+ `BAAI/bge-reranker-v2-m3`，语料 6 篇 Markdown，
切分后 17 个切片，其中 2 张是全库摘要卡（`kind=summary/rule`），召回按 `kind=chunk` 过滤，
**不参与自由竞争**——实际检索竞争池是 **15 条正文切片**。
题库 13 题（其中 2 题为库外题，不参与检索评测，实际 n=11），`chunk_size=180`、`overlap=30`。

| 档位 | R@1 | R@3 | R@5 | Rall@3 | Rall@5 | MRR | Miss |
|---|---|---|---|---|---|---|---|
| dense（纯向量） | 0.636 | 1.000 | 1.000 | 0.727 | 0.909 | 0.803 | 0 |
| bm25（纯稀疏） | **0.727** | 0.818 | 1.000 | 0.636 | 0.818 | **0.814** | 0 |
| rrf（双路融合） | 0.636 | 1.000 | 1.000 | 0.818 | 0.909 | 0.803 | 0 |
| hybrid（+精排） | 0.545 | 1.000 | 1.000 | 0.727 | 0.909 | 0.758 | 0 |

`R@k` = any-hit（多文档题任一证据文件命中即算）；`Rall@k` = all-hit（多文档题需**全部**证据文件进 top-k）。
两者必须同时看：只报 any-hit 会把「多文档题只答对一半」记成满分。

复现：

```powershell
# 先在 backend/.env 配好 EMBEDDING_* / RERANK_*
python tests\eval\retrieval_metrics.py --modes all --k 1 3 5
# 回归闸门：多文档题有任一证据文件没进 top-k 就以非 0 退出
python tests\eval\retrieval_metrics.py --modes all --k 1 3 5 --strict-all
```

**怎么读这张表**：

- **R@3 / R@5 已饱和，不是有效信号**。在 15 条正文切片上，纯随机排序的期望值是
  R@1=0.200 / R@3=0.499 / **R@5=0.699**；「top-5 取自 5 篇不同文档」这种完全不看相关性
  的策略能拿 **0.894**。所以 R@5=1.000 相对多样性基线的增量只有 +0.106，
  而 R@1 相对随机基线的增量是 +0.527 —— **R@1 才是这张表里唯一有区分度的指标**。
- **Rall@3 才是更早暴露差距的那一列**（.636–.818，四种档位互不相同），而同一档位的 R@3
  全部是 1.000/0.818。**Rall@5 = 0.909 的缺口是真实的**：四种档位都在 T13 缺
  `06_成员留言摘录.md`，bm25 在 T07 还缺 `02_借阅规则.md`。any-hit 口径下这些全部显示为满分。
- **BM25 的 R@1 高于 dense**：中文短问句里「借几本」「续借」这类词面信号很强，稀疏路在小语料上占优；
  向量路的优势在语义改写（「到期还想接着看」→ 续借）这类词面不重合的问法，本题库覆盖较少。
- **hybrid 的 R@1 反而最低，且只由 1 道题决定**：T03 上 reranker 把
  「成员留言板摘录（未经核实）」（写着「听说能借 6 本」）排在「借阅规则」（写着「4 本」）之前，
  分差 **0.0025**（0.9735 vs 0.9707），连跑 3 次稳定复现。`stage=rerank`、`degraded=false`，
  **精排确实生效了，不是降级假象**——这是小语料上的真实排序，不是代码缺陷。
- 这个排序错误**会传到回答**：同批批量跑（k=3）里 T08 答「空间预约可以提前一周」（规则是 2 天），
  T07 在 top-3 里没拿到活动说明，答「结束时间未提及」。所以「R@5=1.000」与
  「默认 k=3 下 2/13 条回答错误」同时成立，后者才是要修的东西。
- 指标用于**回归对比，不宣称统计显著性**：n=11，Wilson 95% 区间半宽约 ±0.23；
  bm25 vs dense 只有 2 道题不一致（精确 McNemar p=1.000），hybrid vs rrf 只由 T03 一道题决定。
  1 道题翻转 = 9.1 个百分点。

### span 级口径（可选，用于内部干扰分析）

文件级口径（上表）测的是「前 k 条引用里有没有正确文件」。它看不见**文档内部**的失败：
新旧规则并存、同文档多个相似实体、未核实留言与正式规则冲突 —— 这三类干扰在文件级
口径下「命中任一篇就算对」，数学上不可见。

评测器支持第二套口径：题库可带 `gold_spans` / `distractor_spans` 列
（格式 `doc_id:start-end`，多个用 `|` 分隔），此时按 citation 的**字符区间**判定：

| 指标 | 含义 |
|---|---|
| `SpanR@k` | 前 k 条里出现 `gold` 类引用；分母是**有 gold span 的题**，拒答题不计入 |
| `Rall@k` | 多文档题的每个证据文件都要进前 k |
| `Distractor@1` | top-1 落在 `distractor` 上 —— 把「没找到」和「找到了错的」分开 |

`Distractor@1` 是这套口径的价值所在：前者是召回问题，后者是**判据问题**，修法完全不同。
表格始终按 cell 分组打印，不报总体单值 —— 总体值会被题目配比加权，换个配比就能变。

复现跨度较大的评测时有两个与「跑得久」相关的开关：

```powershell
# 建库（占整个评测 80% 的时间）与评测分离，索引落到持久目录
python tests\eval\retrieval_metrics.py --data <语料> --index-root <目录> --build-only
# 复用索引（仅当向量库本身持久化时可用，见下）
python tests\eval\retrieval_metrics.py --data <语料> --index-root <目录> --reuse-index --modes all
```

> [!IMPORTANT]
> `--reuse-index` 只在**向量库持久化**时有效（配了 `MILVUS_URI` / `XIAOYI_MILVUS_URI`）。
> 默认的进程内向量库把向量存在内存里，建库进程一退出就丢了：SQLite 里还有切片文本，
> 但 `search()` 返回空，表现为全题 miss。评测器会主动探测并报错，不会静默给出全 0 指标。

`--bootstrap N` 按 `template_id` **聚类**重采样（不是按题）。同一模板的变体高度相关，
按题重采样会把置信区间压窄、虚报显著性 —— 这正是 n=11 那个问题的放大版。

### 扩语料基线实测（40 篇 / 10 主题 × 4 角色 / 240 题）

用这套 harness 跑过两轮四档基线（真实模型，合成语料**不入库**，生成脚本与数据只在本地
`test-artifacts/ext-eval/`，跑完即删）。

> [!IMPORTANT]
> 第一轮（56 篇 / 8 主题 × 7 角色）的基线表**已被推翻，不要引用**。那一版有 23 个模板、
> 168 道题（占 219 道有 gold 题的 77%）的题干**不含任何识别词** —— 同一句「现在每次续办
> 能增加多少天？」同时指向 8 个不同主题的 gold span，任何检索器都无法区分。它的 T1
> 「Δ=0.733」是题库欠定造成的假象，不是时效干扰生效。第二轮修掉了这一点。

第二轮语料：10 个主题 × 4 个角色（`cur` 现行规则 / `old` 已废止版 / `sib` 相似实体 /
`say` 未核实留言），240 题分四个 cell 各 60 道。生成器带一组**硬不变式**并逐题自检：

- 题干必须含识别词（主题名或专属实体名）
- **该识别词必须落在 gold span 内部** —— 否则检索器只能靠标题猜，gold 段本身不含区分信息
- 同一题干不允许指向两个不同 gold
- 正文不出现年份数字（避免 BM25 靠词面赢），版本靠「现行规则：/ 已废止条款：/ 专类口径：」区分
- 不用 H1 标题：切分器会把 `# 标题\n\n` 单独切成十几字符的切片，BM25 的长度归一化
  会给它极高分数（实测 47 字符的段落拿 1.0，90 字符的 gold 段只有 0.95）

#### G1：题库可答性（仅 `cur` 文档，10 篇 / 60 题）

| 档位 | SpanR@1 | SpanR@3 | SpanR@5 | SpanMRR | SpanMiss |
|---|---|---|---|---|---|
| dense | 1.000 | 1.000 | 1.000 | 1.000 | 0 |
| bm25 | 1.000 | 1.000 | 1.000 | 1.000 | 0 |
| rrf | 1.000 | 1.000 | 1.000 | 1.000 | 0 |
| hybrid | 1.000 | 1.000 | 1.000 | 1.000 | 0 |

这是 G1 该有的样子：题库在无干扰时**完全可答**，harness 判定正确。凡是 G1 不过，
先查题，不要写「系统效果差」。

#### 四档基线（40 篇完整语料，每 cell 60 题，`SpanR@1`）

| cell | dense | bm25 | rrf | hybrid |
|---|---|---|---|---|
| control（无干扰直答） | 0.600 | 0.667 | 0.717 | **1.000** |
| T1 时效（新旧规则并存） | 0.200 | 0.350 | 0.167 | 0.350 |
| T2 实体（相似实体消歧） | 0.067 | 0.000 | 0.033 | 0.100 |
| T3 权威（正式规则 vs 未核实留言） | 0.600 | 0.500 | 0.717 | 0.533 |

在 40 篇语料、每主题 4 篇同源文档自由竞争的条件下：

- **control 上 hybrid 是唯一满分档**（1.000），dense/bm25/rrf 落在 0.60–0.72。
- **T2 的 `SpanR@1` 四档全部 ≤ 0.10**：正确切片进不了 top-1。但「答案在候选池、只差
  排序」只在 hybrid 成立（`SpanR@5`=1.000）；bm25 的 `SpanR@5` 只有 0.667，有 10 题
  连 top-5 都没有 gold。top-1 失败的机制在 bm25 上没有定论（语料已删，无法逐题复盘）。
- **T1 的镜像差是构题缺陷，不是「时间不可解」**：bm25 在 T1a（问「现在」，gold=现行）
  0.000，在 T1b（问「2025 年时」，gold=旧版）0.700 —— 同一批事实、同一对文档。保留
  题面原文、只交换 gold 与 distractor 复测，bm25 从 0.000 变 0.333：检索器对**文档
  版本**有稳定偏好，与题面时间词无关。按近似切分复算 BM25：两版 gold 切片分数只差
  约 5%（18.7 vs 19.6），旧版全文更短（1213 vs 1515 字符），`b=0.75` 长度归一化给它
  系统性优势。根因是新旧两版措辞近同而长度不同；「加结构化元数据」只是未验证的修法
  假设，要测时间理解得先控制两版的长度与措辞差异。
- **T3b（带错数提问）的崩塌与精排无关**：bm25 没有精排，同样 T3a=1.000 / T3b=0.000。
  真因是题面逐字引用了留言板里的数字（「听说…要收 0.40 元」，`0.40 元` 原样出现在
  distractor 文档里），近似复算 distractor 28.99 > gold 25.12，词面命中直接决定排序。
  这题测的是「会不会抄题面」，不是「会不会信留言」——对抗题不应原样引用干扰项内容。

> [!WARNING]
> `Distractor@1` **不能跨 cell 比较**。T2 的 `distractor_spans` 指向同主题的 `cur` 段
> （衡量「把相似实体当成了常规实体」），T3 的指向 `say` 段（衡量「信了未核实留言」）。
> 两者是不同性质的错误。这一版构题时没统一命名，后续如需横向比较，应拆成
> `EntityConfusion@1` 与 `UnverifiedTrust@1` 两个指标。

合成语料不宣称代表真实分布；基线只用于回归对比与失败归因，不写「效果提升 X%」。

---

## 架构

```
apps/web
  Vue 3 + SSE 客户端
        │  /api/v1
        ▼
backend/app
  api/         公开 REST 与 SSE
  services/    鉴权、资料、建库、聊天、评测、实验
  core/rag/    切分、向量、BM25、RRF、rerank、prompt
  core/llm/    mock / OpenAI 兼容 provider
        │
        ├── SQLite（用户、会话、消息、资料、评测、审计）
        └── 向量库（内存 / Milvus，可选）
```

关键设计：

- **业务与 RAG 同进程**：少一层 HTTP 契约、令牌同步和任务轮询。
- **SQLite 单库持久化**：部署零依赖，测试直接使用临时文件。
- **公开契约单一**：`contracts/api/openapi-public.yaml` 是前后端唯一接口来源。
- **可降级**：mock provider 离线可跑；rerank 不可用时保留 RRF 顺序；向量库不可用时回落到 SQLite 切片。

## 功能

- 用户登录、JWT 鉴权、管理员用户管理与审计日志
- 资料上传、去重、启停用、删除、切片浏览
- 建库任务进度、索引状态、重建参数
- RAG / direct / both 三种问答模式
- SSE 流式输出、引用角标、检索轨迹（含淘汰区）
- 反馈闭环：点赞/点踩 → 候选问题 → 人工决策 → 题库
- 题库、批量评测、参数实验、CSV 导入导出
- 用户隔离：资料、任务、会话、消息、评测均按 `user_id` 过滤

## 目录

```
Xiaoyi_RAG_bookstore/
├── backend/              FastAPI + SQLite
│   ├── app/
│   │   ├── core/rag/     切分 / 向量 / BM25 / RRF / rerank / prompt
│   │   ├── core/vector_store/  内存与 Milvus 两套实现
│   │   └── services/     鉴权、建库、聊天、评测
│   ├── requirements.txt
│   └── Dockerfile
├── apps/web/             Vue 3 前端
├── contracts/api/        OpenAPI + 信封 + 错误码
├── infra/                Docker Compose、Nginx、Milvus
├── scripts/              启动、停止、Milvus 辅助脚本
├── tests/                API / RAG / 契约 / 评测
│   └── eval/retrieval_metrics.py   检索指标评测
├── deploy/               Windows 一键启动入口
└── assets/               示例语料与评测问题
```

## 快速开始

### 1. 安装

```powershell
python -m pip install -r backend\requirements.txt
cd apps\web
npm install
npm run build
```

### 2. 配置模型

复制模板并填入 key（`.env` 已被 gitignore，不会入库）：

```powershell
Copy-Item infra\docker\compose\.env.example backend\.env
```

默认档是硅基流动的 OpenAI 兼容接口：

| 用途 | 默认值 |
|---|---|
| 向量 | `BAAI/bge-m3`（1024 维） |
| 生成 | `deepseek-ai/DeepSeek-V4-Flash` |
| 精排 | `BAAI/bge-reranker-v2-m3` |

向量与生成填同一个 key 即可。不配 key 时 `AI_PROVIDER=mock` 完全离线可跑。

### 3. 启动后端

```powershell
deploy\start-backend.bat
```

默认地址：`http://127.0.0.1:8080`；Swagger：`http://127.0.0.1:8080/api/docs`。

> 启动器会优先读取 `backend/.env` 里的 `AI_PROVIDER`。若环境变量已被设成 `mock`，
> 环境变量优先级更高 —— 这是「配置全填对、界面却一直是假回答」的常见原因。

### 4. 启动前端

开发态直接用 Vite：

```powershell
cd apps\web
npm run dev
```

浏览器打开 `http://localhost:5173`。默认走 MSW mock；连接本机后端时设置
`VITE_USE_MOCK=false`，代理目标默认是 `http://localhost:8080`。

Windows 本机也可以走 Nginx 一键启动：把 `apps/web/dist` 复制到
`infra/nginx/nginx-1.27.4/html/`，然后：

```powershell
deploy\start-frontend.bat
```

浏览器打开 `http://127.0.0.1:8088`。

> Nginx 运行时和 `html/` 产物是本机文件，不入 Git；新机器可用 Docker Compose
> 或 `npm run dev`。

| 账号 | 默认密码 | 角色 |
|---|---|---|
| `admin` | `Admin@123456` | 管理员 |
| `user` | `User@12345678` | 普通用户 |

生产环境请通过环境变量覆盖 `JWT_SECRET`、`BOOTSTRAP_ADMIN_PASSWORD`、`BOOTSTRAP_USER_PASSWORD`。

### Docker Compose

```powershell
docker compose -f infra\docker\compose\docker-compose.yml up --build
```

前端 `http://127.0.0.1:8088`，后端 `http://127.0.0.1:8080`，SQLite 存在命名卷中。
Compose 默认账号是 `admin / change-me-admin` 和 `user / change-me-user`；
任意环境请通过 `BOOTSTRAP_*` 与 `JWT_SECRET` 覆盖。

Docker 默认走 mock。接真实模型请复制 `.env.example` 并填 key：

```powershell
Copy-Item infra\docker\compose\.env.example infra\docker\compose\.env
# 填 LLM_API_KEY / EMBEDDING_API_KEY 后重启
docker compose -f infra\docker\compose\docker-compose.yml up -d --build backend
```

## 测试

```powershell
python -m pytest -q
cd apps\web
npm run test
npm run typecheck
```

测试不依赖外部模型或运行中的服务；默认使用 mock provider 与临时 SQLite。

与检索相关的回归测试：

| 文件 | 锁住的行为 |
|---|---|
| `tests/rag/test_retrieval_modes.py` | 四档模式的 `score_stage`、排序、分数值域、用户隔离 |
| `tests/rag/test_splitter.py` | 切分偏移单调、无空洞、`chunk_id` 契约、注入标记 |
| `tests/rag/test_embedding_switch.py` | 换模型时维度自愈、检索路径不删库、状态灯报模型变更 |
| `tests/rag/test_llm_stream.py` | 流式超时语义、错误可读性、响应释放 |
| `tests/rag/test_sse_error_frame.py` | error 帧唯一且字段守住契约 |

## 配置

后端使用环境变量，核心项：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `STORAGE_ROOT` | `./storage` | SQLite 与上传文件目录 |
| `JWT_SECRET` | 开发默认值 | 生产必须替换 |
| `AI_PROVIDER` | `mock` | `mock` 或 `real` |
| `RETRIEVAL_MODE` | `hybrid` | `dense` / `bm25` / `rrf` / `hybrid` |
| `RETRIEVAL_CANDIDATE_LIMIT` | `20` | 每路召回候选数（进入融合的池子大小） |
| `RETRIEVAL_RRF_K` | `60` | RRF 公式里的 `k` |
| `RETRIEVAL_RERANK` | `true` | 是否精排 |
| `RETRIEVAL_REWRITE` | `true` | 多轮指代消解是否调 LLM |
| `EMBEDDING_ENDPOINT` | 空 | OpenAI 兼容 base URL，自动拼 `/embeddings` |
| `EMBEDDING_MODEL` | `mock-embedding` | mock 档占位值；real 档推荐 `BAAI/bge-m3` |
| `EMBEDDING_BATCH_SIZE` | `8` | 单批文本条数 |
| `LLM_ENDPOINT` | 空 | OpenAI 兼容 base URL，自动拼 `/chat/completions` |
| `LLM_MODEL` | `glm-4.5-flash` | 默认免费文本模型 |
| `LLM_TIMEOUT_MS` | `60000` | 流式「两个数据块之间」的等待上限 |
| `RERANK_ENDPOINT` | 空 | 可选重排服务（完整地址） |
| `RERANK_MODEL` | `rerank` | 重排模型名 |
| `SUGGESTION_TIMEOUT_MS` | `20000` | 追问推荐等待上限；推理模型实测 10–30s |
| `MILVUS_URI` | 空 | 空值使用进程内向量库 |
| `XIAOYI_MILVUS_URI` | 空 | milvus-lite 文件路径（优先级高于 `MILVUS_URI`） |

## 已知边界

- 文档解析只支持 UTF-8 Markdown/TXT，不支持 PDF、扫描件 OCR。
- 默认向量库是进程内存，重启后需要重新建库；生产可接 Milvus。
- **换向量模型等于换向量维度**（bge-m3 是 1024、智谱 embedding-3 是 2048）：旧集合会被
  自动丢弃重建，`/index/status` 会提示「向量模型已由 A 变为 B」。
  同一维度但不同模型之间没有这个检查，仍需手动重新建库。
- SSE 长连接未做多实例负载均衡。
- 参数实验与前端的部分互斥码属于兼容保留，当前单体不主动返回。
- 评测样本量较小（n=11），指标用于回归对比，不宣称统计显著性；R@3/R@5 在当前 15 条正文切片上
  已饱和（随机基线 R@5=0.699），扩语料前不应引用其绝对值。
