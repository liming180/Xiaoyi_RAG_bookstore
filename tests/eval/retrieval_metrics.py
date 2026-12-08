"""检索质量评测：Recall@K / MRR / nDCG@K。

简历上写「混合检索 + RRF 融合」不如写「Recall@5 从 0.62 → 0.81」。
本脚本在单进程内把 ``assets/data`` 下的 Markdown 装进临时 SQLite，
直接调用 ``app.services.ingest`` 的建库与检索函数，用
``assets/eval/questions.csv`` 的「证据文件」列作为 ground truth，
算出可写进简历的硬指标。整个过程不依赖运行中的服务、内部令牌或外网。

判定口径（三套，逐层加严）：

* **any-hit**（`Recall@K`）：一个 citation 命中，当且仅当它所属的文档文件名出现在
  该题的「证据文件」列里。多文档题**任一**命中即算命中。
* **all-hit**（`Rall@K`）：多文档题必须**所有**证据文件都进前 K 个引用。
  单文档题与 any-hit 同值。只报 any-hit 会把「多文档题只答对一半」记成满分
  （实测 T13 在四种档位下都缺 `06_成员留言摘录.md`，any-hit 仍显示 1.000）。
* **span 级**（`SpanR@K` / `Distractor@1`）：题库带 `gold_spans` / `distractor_spans`
  列时启用。判定依据是 citation 的**字符区间**，不是文件名 —— 新旧规则并存、
  同文档多个相似实体、未核实留言与正式规则冲突这三类干扰全部发生在文档内部，
  文件级口径下「命中任一篇就算对」，数学上不可见。拒答题（`应拒答=是`）没有
  gold span，只计入 `Distractor@1`：它的对错在于 top-1 有没有踩到干扰项。

CSV 的粒度是「文件」而不是「chunk」，所以前两套衡量的都是「前 K 个引用里能否找到正确文件」。
另：正文切片外的摘要卡（`kind=summary/rule`）召回时按 `kind=chunk` 过滤，不参与自由竞争。

用法::

    python tests/eval/retrieval_metrics.py
    python tests/eval/retrieval_metrics.py --k 1 3 5 10
    python tests/eval/retrieval_metrics.py --modes all --k 1 3 5
    python tests/eval/retrieval_metrics.py --modes all --k 1 3 5 --strict-all
    python tests/eval/retrieval_metrics.py --modes dense bm25 rrf hybrid --json out.json
    # 建库与评测分离（建库占整个评测 80% 的时间）
    python tests/eval/retrieval_metrics.py --index-root ../idx --build-only
    python tests/eval/retrieval_metrics.py --index-root ../idx --reuse-index --modes all

`--strict-all` 是回归闸门：多文档题只要有任一证据文件没进 top-k 就以非 0 退出。
表格本身永远同时打印 any-hit 与 all-hit 两列 —— 否则漏掉这个 flag 时，
all-hit 数字会被静默跳过。

`--reuse-index` 只在**向量库持久化**时有效。默认的进程内向量库把向量存在内存里，
建库进程退出即丢失：SQLite 仍有切片文本，但 `search()` 返回空，表现为全题 miss。
所以复用前会先探测一条向量，读不到就报出可操作的错误，而不是静默算出一张全 0 的表。

`--bootstrap N` 按 `template_id` **聚类**重采样。同一模板的变体高度相关，
按题重采样会把 CI 压窄、虚报显著性 —— 这正是 n=11 那个问题的放大版。

默认使用 mock provider（确定性哈希向量 + 词法重排），完全离线；
要跑真实模型，先在 ``backend/.env`` 配好 ``AI_PROVIDER=real`` 等变量再执行。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
DEFAULT_CSV = REPO_ROOT / "assets" / "eval" / "questions.csv"
DATA_DIR = REPO_ROOT / "assets" / "data"

# 检索档位：dense=纯向量，bm25=纯稀疏，rrf=双路 RRF 融合，hybrid=RRF+精排。
# 档位名必须与服务端 ``retrieve()`` 一致；写错会静默回落默认档，
# 结果就是四档指标完全一样。
ALL_MODES = ["dense", "bm25", "rrf", "hybrid"]

# 评测数据只属于这个虚拟用户，建库与检索都按它隔离。
EVAL_USER_ID = 1


def load_questions(path: Path) -> list[dict]:
    raw = io.open(path, encoding="utf-8-sig").read()
    rows = list(csv.DictReader(io.StringIO(raw)))
    out = []
    for row in rows:
        evidence = (row.get("证据文件") or "").strip()
        gold_spans = parse_spans(row.get("gold_spans") or "")
        distractor_spans = parse_spans(row.get("distractor_spans") or "")
        # 「无」表示该题不依赖资料（库外题）。但 span 级题库里，
        # 「应拒答」题（如 T2b 无解题）本来就 evidence 为空且 gold 为空，
        # 它必须计入评测 —— 否则「该拒答却给了错档位」会被静默跳过。
        abstain = (row.get("应拒答") or "").strip() in ("是", "true", "True", "1")
        # 旧题库没有 gold_spans / 应拒答 列：回退到「有证据文件即纳入」。
        # 新题库里，「应拒答」题（T2b 无解题）evidence 为空且 gold 为空，
        # 它必须计入评测 —— 否则「该拒答却给了错档位」会被静默跳过。
        has_span_columns = "gold_spans" in row or "应拒答" in row
        if has_span_columns:
            if not gold_spans and not abstain:
                continue
        else:
            if not evidence or evidence == "无":
                continue
        # 多文档题的证据文件用「与」「、」或「|」分隔。先用扩展名锚定
        # 「.md与」这种写法，避免把「04_期刊与工具书.md」这类文件名拆开。
        text = re.sub(r"(\.md)\s*[与、|]\s*", r"\1|", evidence)
        files = [f.strip() for f in re.split(r"[、|]", text) if f.strip()]
        out.append(
            {
                "code": row.get("编号", ""),
                "type": row.get("类型", ""),
                "question": row.get("问题", ""),
                "files": files,
                "cell": (row.get("cell") or "legacy").strip(),
                "template_id": (row.get("template_id") or "").strip() or row.get("编号", ""),
                "gold_spans": gold_spans,
                "distractor_spans": distractor_spans,
                "abstain": abstain,
            }
        )
    return out


def parse_spans(raw: str) -> list[tuple[str, int, int]]:
    """解析 `doc_id:start-end|doc_id:start-end` 形式的 span 列表。"""
    out: list[tuple[str, int, int]] = []
    for chunk in raw.split("|"):
        piece = chunk.strip()
        if not piece:
            continue
        doc_id, _, rng_text = piece.partition(":")
        start_text, _, end_text = rng_text.partition("-")
        try:
            out.append((doc_id.strip(), int(start_text), int(end_text)))
        except ValueError:
            raise SystemExit(f"gold/distractor span 格式非法：{piece!r}")
    return out


def _overlap(left: tuple[int, int], right: tuple[int, int]) -> int:
    return max(0, min(left[1], right[1]) - max(left[0], right[0]))


def classify(citation: dict, gold_spans: list[tuple[str, int, int]],
             distractor_spans: list[tuple[str, int, int]]) -> str:
    """把一个 citation 归为 gold / distractor / neutral。

    判定依据是 citation 在**原文中的字符区间**（`doc_id` + `start/end`），
    不是文件名。这是 span 级评测的核心：三类干扰都发生在文档内部，
    文件级口径下它们在数学上不可见。

    gold 优先于 distractor：同一 citation 与两者都重叠时算 gold，
    避免把「正确切片恰好覆盖到干扰句」误判成找错。
    """
    doc = str(citation.get("doc_id") or "")
    span = (int(citation.get("start") or 0), int(citation.get("end") or 0))
    if any(doc == d and _overlap(span, (s, e)) > 0 for d, s, e in gold_spans):
        return "gold"
    if any(doc == d and _overlap(span, (s, e)) > 0 for d, s, e in distractor_spans):
        return "distractor"
    return "neutral"


def load_documents(data_dir: Path) -> list:
    """把 assets/data 下的 Markdown 读成建库请求里的 ParseDocument。"""
    from app.schemas.models import ParseDocument

    documents = []
    for path in sorted(data_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title = ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                title = stripped[2:].strip()
                break
        documents.append(
            ParseDocument(
                doc_id=path.stem,
                name=path.name,
                title=title or path.name,
                text=text,
                tags=["eval"],
                version="v1",
            )
        )
    if not documents:
        raise SystemExit(f"{data_dir} 下没有可评测的 Markdown 文件")
    return documents


def build_index(documents: list, chunk_size: int, overlap: int) -> str:
    """同步建库并返回任务号；失败直接抛出，避免拿空索引算指标。"""
    from app.schemas.models import ParseRequest
    from app.services import ingest, state

    submission = f"retrieval-eval-{os.getpid()}"
    task_id, _created = state.create_task(
        EVAL_USER_ID, submission, submission, len(documents), chunk_size, overlap
    )
    request = ParseRequest(
        documents=documents,
        chunk_size=chunk_size,
        overlap=overlap,
        submission_key=submission,
        generation=submission,
        gen_summary=False,
    )
    ingest.run_ingest(EVAL_USER_ID, task_id, request)
    task = state.get_task(EVAL_USER_ID, task_id)
    if task is None or task.get("status") != "SUCCEEDED":
        error = (task or {}).get("error") or "未知错误"
        raise SystemExit(f"建库失败：{error}")
    return task_id


def citation_file(citation: dict) -> str:
    """从 citation 里取出所属文件名，用于和 CSV 的「证据文件」比对。"""
    for key in ("doc_title", "file_name", "fileName", "doc_name", "source", "title", "name"):
        value = citation.get(key)
        if isinstance(value, str) and value.strip():
            return os.path.basename(value.strip())
    doc_id = citation.get("doc_id") or citation.get("docId")
    if isinstance(doc_id, str):
        return os.path.basename(doc_id)
    return ""


def _normalize(name: str) -> str:
    """归一化文件名/标题后用于比对。

    同一份资料在两次索引里 doc_title 可能是原始文件名（``04_期刊与工具书.md``），
    也可能是 H1 标题（``星河读书会期刊与工具书借阅规则``）。这里去掉扩展名、
    序号码前缀、空白与分隔符，再做双向包含判断。
    """
    text = (name or "").strip()
    text = re.sub(r"\.[A-Za-z0-9]+$", "", text)
    text = re.sub(r"^[0-9A-Za-z]{1,4}[_-]", "", text)
    text = re.sub(r"[\s\-_/\\]+", "", text)
    return text.lower()


def _is_hit(filename: str, files: list[str]) -> bool:
    """判断一个 citation 是否命中 ground truth 里的任一证据文件。"""
    actual = _normalize(filename)
    if not actual:
        return False
    for expected in files:
        wanted = _normalize(expected)
        if not wanted:
            continue
        if actual == wanted or wanted in actual or actual in wanted:
            return True
    return False


def evaluate_one(question: dict, k: int, mode: str) -> dict:
    """跑一题，同时产出文件级与 span 级两套判定。

    文件级（`rank` / `file_ranks`）保留是为了与历史表可比；
    span 级（`span_rank` / `span_kinds` / `distractor_at_1`）才是本次新增的主口径 ——
    三类干扰全部发生在文档内部，文件级口径下它们在数学上不可见。

    `span_rank` = 第一个 `gold` 类 citation 的名次（1-based，0 表示前 k 条里没有）。
    拒答题（`abstain`）没有 gold span，`span_rank` 恒为 0，其正确性体现在
    `distractor_at_1`（top-1 是否踩到干扰项）。
    """
    from app.schemas.models import RetrieveRequest
    from app.services import ingest

    files = question["files"]
    gold_spans = question.get("gold_spans") or []
    distractor_spans = question.get("distractor_spans") or []

    result = ingest.retrieve(
        EVAL_USER_ID,
        RetrieveRequest(question=question["question"], k=k),
        mode=mode,
    )

    first_hit = 0
    hit_files: list[str] = []
    file_ranks = {expected: 0 for expected in files}
    span_rank = 0
    span_kinds: list[str] = []
    span_gold_ranks: list[int] = []

    for index, citation in enumerate(result.citations, start=1):
        filename = citation_file(citation)
        if _is_hit(filename, files):
            if first_hit == 0:
                first_hit = index
            hit_files.append(filename)
        for expected in files:
            if file_ranks[expected] == 0 and _is_hit(filename, [expected]):
                file_ranks[expected] = index

        kind = classify(citation, gold_spans, distractor_spans)
        span_kinds.append(kind)
        if kind == "gold":
            if span_rank == 0:
                span_rank = index
            span_gold_ranks.append(index)

    # SpanAll@k：每个 gold span 都被至少一条 citation 覆盖。
    # 按 span 逐个核对，而不是看「有没有 gold」—— 跨文档题要求两篇都覆盖。
    covered = set()
    for index, citation in enumerate(result.citations, start=1):
        doc = str(citation.get("doc_id") or "")
        span = (int(citation.get("start") or 0), int(citation.get("end") or 0))
        for pos, (d, s, e) in enumerate(gold_spans):
            if doc == d and _overlap(span, (s, e)) > 0:
                covered.add(pos)

    return {
        "rank": first_hit,
        "returned": len(result.citations),
        "hit_files": hit_files[:3],
        "file_ranks": file_ranks,
        "span_rank": span_rank,
        "span_kinds": span_kinds,
        "span_all": bool(gold_spans) and len(covered) == len(gold_spans),
        "distractor_at_1": bool(span_kinds) and span_kinds[0] == "distractor",
        "harmful_at_1": bool(span_kinds) and span_kinds[0] == "distractor",
    }


def dcg(relevances: list[int], k: int) -> float:
    return sum(r / math.log2(i + 2) for i, r in enumerate(relevances[:k]))


def _all_hit(record: dict, k: int) -> bool:
    """多文档题是否所有证据文件都进了前 k。单文档题退化为 any-hit。"""
    ranks = record.get("file_ranks") or {}
    if not ranks:
        return False
    return all(0 < rank <= k for rank in ranks.values())


def summarize(records: list[dict], ks: list[int]) -> dict:
    total = len(records)
    if total == 0:
        return {}
    out = {"n": total}
    for k in ks:
        hit = sum(1 for r in records if 0 < r["rank"] <= k)
        out[f"Recall@{k}"] = round(hit / total, 4)
        # all-hit：多文档题的每个证据文件都要进前 k。只报 any-hit 会把
        # 「多文档题只答对一半」记成满分（实测 T13 四种档位都缺一份证据文件）。
        strict = sum(1 for r in records if _all_hit(r, k))
        out[f"Rall@{k}"] = round(strict / total, 4)
        ndcg = 0.0
        for record in records:
            relevances = [1 if record["rank"] == i + 1 else 0 for i in range(k)]
            ideal = dcg([1] + [0] * (k - 1), k)
            ndcg += dcg(relevances, k) / ideal if ideal else 0.0
        out[f"nDCG@{k}"] = round(ndcg / total, 4)
    mrr = sum(1.0 / r["rank"] for r in records if r["rank"] > 0) / total
    out["MRR"] = round(mrr, 4)
    out["Miss"] = sum(1 for r in records if r["rank"] == 0)
    return out


def span_summary(records: list[dict], ks: list[int]) -> dict:
    """span 级汇总。分母是**有 gold span 的题**，拒答题不进 SpanR 的分母。

    拒答题（T2b 无解题）没有 gold span，把它们算进 SpanR 分母会让
    「正确地没找到任何 gold」被记成失败 —— 它们的价值在 Distractor@1。
    """
    scored = [r for r in records if r.get("gold_spans")]
    total = len(scored)
    out = {
        "n": len(records),
        "scored": total,
        "abstain": sum(1 for r in records if r.get("abstain")),
        "Distractor@1": round(sum(1 for r in records if r.get("distractor_at_1"))
                              / max(1, len(records)), 4),
    }
    if not scored:
        return out
    for k in ks:
        out[f"SpanR@{k}"] = round(
            sum(1 for r in scored if 0 < r.get("span_rank", 0) <= k) / total, 4
        )
    out["SpanAll@maxk"] = round(sum(1 for r in scored if r.get("span_all")) / total, 4)
    out["SpanMRR"] = round(
        sum(1.0 / r["span_rank"] for r in scored if r.get("span_rank", 0) > 0) / total, 4
    )
    out["SpanMiss"] = sum(1 for r in scored if not r.get("span_rank"))
    return out


def cluster_bootstrap(records: list[dict], cluster_key: str = "template_id",
                      n_boot: int = 2000, seed: int = 0) -> dict[str, list[float]]:
    """按模板聚类 bootstrap 置信区间。

    同一模板的 8 个变体高度相关，按题重采样会把 CI 压窄、虚报显著性 ——
    这正是 n=11 那个问题的放大版。这里整组进出（cluster resampling）。
    """
    import random
    from collections import defaultdict

    groups: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        groups[record.get(cluster_key) or record["code"]].append(record)
    keys = list(groups)
    if not keys:
        return {}

    rng = random.Random(seed)
    stats: dict[str, list[float]] = defaultdict(list)
    for _ in range(n_boot):
        sample: list[dict] = []
        for _ in range(len(keys)):
            sample.extend(groups[rng.choice(keys)])
        summary = span_summary(sample, [1, 3, 5])
        for metric in ("SpanR@1", "SpanR@3", "SpanR@5", "Distractor@1"):
            if metric in summary:
                stats[metric].append(summary[metric])

    return {
        metric: [
            round(sorted(values)[int(0.025 * n_boot)], 4),
            round(sorted(values)[int(0.975 * n_boot)], 4),
        ]
        for metric, values in stats.items()
    }


class CachingEmbedder:
    """把 ``embed()`` 包一层内存缓存，供评测批量预取后逐题查表。

    为什么需要它：``ingest.retrieve()`` 内部对**每一题单独**调一次
    ``embed([question])``。240 题 × 4 档 = 960 次 HTTP 往返，这是评测
    跑一小时的真正原因（不是检索慢）。预取一次、之后全部命中缓存，
    调用次数从 960 降到 1（一批）。

    只包 ``embed``，其余属性透传给被包装的实例，所以对 ``retrieve()``
    完全透明 —— 不改检索代码，也不改它的行为（同一文本 → 同一向量）。
    """

    def __init__(self, inner, prefetch: list[str] | None = None) -> None:
        self._inner = inner
        self._cache: dict[str, list[float]] = {}
        self.dim = getattr(inner, "dim", 0)
        if prefetch:
            self.warm(prefetch)

    def warm(self, texts: list[str]) -> None:
        """把不在缓存里的文本一次性批量 embed。"""
        missing = [text for text in dict.fromkeys(texts) if text not in self._cache]
        if not missing:
            return
        vectors = self._inner.embed(missing)
        for text, vector in zip(missing, vectors):
            self._cache[text] = vector
        if not self.dim and vectors:
            self.dim = len(vectors[0])
            self._inner.dim = self.dim

    def embed(self, texts):
        missing = [text for text in dict.fromkeys(texts) if text not in self._cache]
        if missing:
            # 兜底：预取没覆盖到的文本（例如查询改写后的新问法）仍然按批补。
            vectors = self._inner.embed(missing)
            for text, vector in zip(missing, vectors):
                self._cache[text] = vector
        return [self._cache[text] for text in texts]

    def __getattr__(self, name):
        return getattr(self._inner, name)


def install_caching_embedder(questions: list[dict]) -> None:
    """把全局 runtime 的 embedder 换成就绪了缓存的包装器。

    必须在第一次 ``retrieve()`` 之前调用；之后所有档位共享同一份缓存。
    """
    from app.services import ingest

    runtime = ingest.runtime
    inner = runtime.embedder()
    texts: list[str] = []
    for question in questions:
        texts.append(question["question"])
    wrapper = CachingEmbedder(inner, prefetch=texts)
    runtime._embedder = wrapper
    print(f"embedding 预取完成：{len(texts)} 条问题，缓存 {len(wrapper._cache)} 条唯一文本")


def resolve_index(documents: list, args, *, reuse: bool) -> str:
    """拿到可用的索引任务号：复用已有的，或新建一个。

    `--reuse-index` 的判据是「该用户的最近一次成功任务」是否存在且切片数 > 0。
    不做指纹校验（不比对语料 sha256）：评测场景下语料目录是我们自己生成的，
    多一层校验只会让「改了语料忘了重建」这种错误更难发现。要重建就不加这个 flag。

    **重要约束**：向量必须真的落盘才能跨进程复用。进程内向量库（`MILVUS_URI`
    为空时的默认实现）把向量存在内存里，建库进程一退出就没了 —— 此时 SQLite
    里仍有切片文本，但 `dense.search()` 返回空，表现为全部 miss。
    所以复用前必须显式检查向量是否可读，否则会拿一个「有切片、没向量」的索引
    算出全 0 指标，看起来像模型崩了。
    """
    from app.services import ingest, state

    if reuse:
        task_id = ingest._latest_task(EVAL_USER_ID)
        if task_id is None:
            raise SystemExit("--reuse-index：--index-root 下没有可用索引，请先跑一次 --build-only")
        chunks = state.list_chunks_filtered(EVAL_USER_ID, task_id=task_id)
        if not chunks:
            raise SystemExit(f"--reuse-index：索引任务 {task_id} 没有切片，请重建")
        probe_vectors(task_id, chunks[0])
        print(f"复用已有索引：task_id={task_id}，切片 {len(chunks)} 条，向量可读")
        return task_id

    return build_index(documents, args.chunk_size, args.overlap)


def probe_vectors(task_id: str, sample: dict) -> None:
    """确认向量库里真的有这条切片的向量，否则给出可操作的报错。"""
    from app.services import ingest

    store = ingest.runtime.store()
    dim = int(getattr(store, "dim", 0) or 0) or getattr(ingest.runtime.embedder(), "dim", 0) or 1
    probe = [0.0] * int(dim)
    probe[0] = 1.0
    try:
        hits = store.search(
            user_id=EVAL_USER_ID, task_id=task_id, vector=probe,
            k=1, doc_ids=[], kind="chunk",
        )
    except Exception as exc:  # noqa: BLE001 - 任何失败都转成可操作提示
        raise SystemExit(f"--reuse-index：向量库检索失败：{exc}") from exc
    if not hits:
        raise SystemExit(
            "--reuse-index：索引里有切片但向量库为空。\n"
            "  原因：进程内向量库把向量存在内存里，建库进程退出即丢失。\n"
            "  解决：建库与评测必须在同一进程（不加 --reuse-index），\n"
            "        或改用持久化向量库（配 MILVUS_URI / XIAOYI_MILVUS_URI）。"
        )


def configure_environment(storage_root: Path) -> None:
    """在导入 app 之前固定评测环境：临时库、mock、无外部向量库。"""
    os.environ["STORAGE_ROOT"] = str(storage_root)
    os.environ.setdefault("AI_PROVIDER", "mock")
    os.environ["MILVUS_URI"] = ""
    os.environ["XIAOYI_MILVUS_URI"] = ""
    os.environ["INGEST_STAGE_DELAY_MS"] = "0"
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))


def main() -> int:
    parser = argparse.ArgumentParser(description="进程内检索质量评测")
    parser.add_argument("--csv", default=str(DEFAULT_CSV), help="评测题库 CSV")
    parser.add_argument("--data", default=str(DATA_DIR), help="待建库的 Markdown 目录")
    parser.add_argument("--k", type=int, nargs="+", default=[1, 3, 5, 10])
    parser.add_argument(
        "--modes",
        nargs="+",
        default=["hybrid"],
        help=f"可选 {'/'.join(ALL_MODES)}；传 all 跑全部档位对比",
    )
    parser.add_argument("--chunk-size", type=int, default=180)
    parser.add_argument("--overlap", type=int, default=30)
    parser.add_argument("--json", help="把逐题明细写到这个路径")
    parser.add_argument(
        "--strict-all",
        action="store_true",
        help="回归闸门：多文档题有任一证据文件没进 top-k 就以非 0 退出",
    )
    parser.add_argument(
        "--cell",
        nargs="+",
        help="按 cell 分组报告（control/T1/T2/T3）；传入则只跑这些 cell",
    )
    parser.add_argument(
        "--bootstrap",
        type=int,
        default=0,
        metavar="N",
        help="按 template_id 聚类 bootstrap 的次数；0 表示不算",
    )
    parser.add_argument("--max-questions", type=int, default=0, help="只跑前 N 题（调试用）")
    parser.add_argument("--mode-delay-ms", type=int, default=0, help="每题之间的等待毫秒数")
    parser.add_argument(
        "--index-root",
        help="索引持久化目录；给出时建库结果落在这里，脚本退出不删。"
             "配合 --reuse-index 可跳过建库（建库占整个评测 80% 的时间）",
    )
    parser.add_argument(
        "--reuse-index",
        action="store_true",
        help="复用 --index-root 下已有的索引，不重新建库；没有可用索引时报错退出",
    )
    parser.add_argument(
        "--build-only",
        action="store_true",
        help="只建库并落盘，不跑评测。用于先把索引准备好",
    )
    args = parser.parse_args()

    questions = load_questions(Path(args.csv))
    if args.cell:
        questions = [q for q in questions if q["cell"] in args.cell]
    if args.max_questions:
        questions = questions[: args.max_questions]
    if not questions:
        raise SystemExit("题库里没有可评测的题目")
    modes = ALL_MODES if args.modes == ["all"] else args.modes
    unknown = [mode for mode in modes if mode not in ALL_MODES]
    if unknown:
        raise SystemExit(f"未知档位 {unknown}；可选 {ALL_MODES}")
    max_k = max(args.k)

    index_root = Path(args.index_root).resolve() if args.index_root else None
    if args.reuse_index and index_root is None:
        raise SystemExit("--reuse-index 必须配合 --index-root 使用")
    if index_root is not None:
        index_root.mkdir(parents=True, exist_ok=True)

    # 有 --index-root 就用持久目录（退出不删），否则用一次性临时目录。
    temp_holder = None if index_root is not None else tempfile.TemporaryDirectory(prefix="xiaoyi-eval-")
    storage_root = index_root if index_root is not None else Path(temp_holder.name)
    try:
        configure_environment(storage_root)

        from app.services import ingest, state

        try:
            documents = load_documents(Path(args.data))
            print(f"资料 {len(documents)} 份，题目 {len(questions)} 道（已剔除无证据文件题），K={args.k}")

            task_id = resolve_index(documents, args, reuse=args.reuse_index)
            print(f"索引就绪：task_id={task_id}，chunk_size={args.chunk_size}，overlap={args.overlap}\n")

            if args.build_only:
                print("--build-only：已建库并落盘，退出。")
                return 0

            # 先把所有问题一次性 embed 进缓存：retrieve() 内部是逐题单条调用的，
            # 960 次 HTTP 往返会吃掉绝大部分评测时间。
            install_caching_embedder(questions)

            all_report = {}
            cells = sorted({q["cell"] for q in questions})
            has_span = any(q["gold_spans"] or q["distractor_spans"] for q in questions)
            for mode in modes:
                records = []
                print(f"── 档位 {mode} " + "─" * 40)
                for question in questions:
                    try:
                        record = evaluate_one(question, max_k, mode)
                    except Exception as exc:  # noqa: BLE001 - 单题失败不应中断整档评测
                        print(f"  [{question['code']}] 调用失败: {exc}")
                        record = {
                            "rank": 0, "returned": 0, "hit_files": [],
                            "file_ranks": {expected: 0 for expected in question["files"]},
                            "span_rank": 0, "span_kinds": [], "span_all": False,
                            "distractor_at_1": False, "harmful_at_1": False,
                        }
                    record.update(question)
                    records.append(record)
                    if args.mode_delay_ms:
                        import time as _time
                        _time.sleep(args.mode_delay_ms / 1000)
                    # 逐题行：有 span 时以 span 判定为主，文件级仅作对照
                    if has_span:
                        mark = "[GOLD]" if 0 < record["span_rank"] <= max_k else (
                            "[ABSTAIN]" if question["abstain"] else "[MISS]")
                        flag = "  [DISTRACT@1]" if record["distractor_at_1"] else ""
                        print(
                            f"  {mark} [{question['code']}] span_rank={record['span_rank'] or '-'} "
                            f"kinds={','.join(record['span_kinds'][:5]) or '-'}{flag}"
                        )
                    else:
                        mark = "[HIT]" if 0 < record["rank"] <= max_k else "[MISS]"
                        strict_marks = ""
                        if len(question["files"]) > 1:
                            missing = [
                                name for name, rank in record["file_ranks"].items()
                                if not 0 < rank <= max_k
                            ]
                            strict_marks = ("  [ALL-HIT]" if not missing
                                            else f"  [PARTIAL 缺 {','.join(missing)}]")
                        print(
                            f"  {mark} [{question['code']}] rank={record['rank'] or '-'} "
                            f"expect={','.join(question['files'])[:40]}{strict_marks}"
                        )

                summary = summarize(records, args.k)
                entry = {"summary": summary, "records": records}
                if has_span:
                    entry["span_summary"] = span_summary(records, args.k)
                    # 按 cell 分组：禁止只报总体 —— 总体值被 cell 配比加权，可被随意调节
                    entry["cells"] = {}
                    for cell in cells:
                        cell_records = [r for r in records if r["cell"] == cell]
                        entry["cells"][cell] = span_summary(cell_records, args.k)
                        if args.bootstrap:
                            entry["cells"][cell]["ci"] = cluster_bootstrap(
                                cell_records, n_boot=args.bootstrap
                            )
                all_report[mode] = entry
                if has_span:
                    ss = entry["span_summary"]
                    print("\n  span 汇总: " + "  ".join(f"{k}={v}" for k, v in ss.items()))
                print("\n  汇总: " + "  ".join(f"{key}={value}" for key, value in summary.items()))
                print()

            if len(modes) > 1:
                print("=" * 78)
                header = f"{'档位':<14}"
                header += "".join(f"{f'R@{k}':>8}" for k in args.k)
                header += "".join(f"{f'Rall@{k}':>9}" for k in args.k)
                header += f"{'MRR':>8}{'Miss':>6}"
                print(header)
                print("-" * 78)
                for mode in modes:
                    summary = all_report[mode]["summary"]
                    line = f"{mode:<14}"
                    line += "".join(f"{summary.get(f'Recall@{k}', 0):>8.3f}" for k in args.k)
                    line += "".join(f"{summary.get(f'Rall@{k}', 0):>9.3f}" for k in args.k)
                    line += f"{summary.get('MRR', 0):>8.3f}{summary.get('Miss', 0):>6}"
                    print(line)
                print("=" * 78)
                print("R@k = any-hit（任一证据文件命中）；Rall@k = all-hit（多文档题需全部命中）")

            # span 级分组表：主口径。按 cell 分别报，禁止只报总体。
            if has_span:
                print()
                print("=" * 100)
                print("SPAN 级（按 cell 分组；SpanR 分母 = 有 gold span 的题，拒答题只计入 Distractor@1）")
                print("=" * 100)
                header = f"{'cell':<10}{'n':>4}{'n_gold':>7}{'abstain':>8}"
                header += "".join(f"{f'SpanR@{k}':>10}" for k in args.k)
                header += f"{'Distr@1':>10}{'SpanMRR':>9}"
                print(header)
                print("-" * 100)
                for mode in modes:
                    print(f"[{mode}]")
                    for cell, ss in all_report[mode].get("cells", {}).items():
                        line = f"{cell:<10}{ss['n']:>4}{ss['scored']:>7}{ss['abstain']:>8}"
                        line += "".join(f"{ss.get(f'SpanR@{k}', 0):>10.3f}" for k in args.k)
                        line += f"{ss.get('Distractor@1', 0):>10.3f}{ss.get('SpanMRR', 0):>9.3f}"
                        print(line)
                        ci = ss.get("ci") or {}
                        if ci:
                            ci_text = "  ".join(f"{m}=[{v[0]}, {v[1]}]" for m, v in ci.items())
                            print(f"{'  CI95(聚类)':<21}{ci_text}")
                print("=" * 100)

            if args.json:
                Path(args.json).write_text(
                    json.dumps(all_report, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                print(f"\n逐题明细已写入 {args.json}")

            # 闸门放在最后：先把表打印完，再决定退出码 —— 否则 CI 上看不到到底是哪题掉的。
            if args.strict_all:
                failures = []
                for mode in modes:
                    for record in all_report[mode]["records"]:
                        if not _all_hit(record, max_k):
                            failures.append(f"{mode}/{record['code']}")
                if failures:
                    print(f"\n[FAIL] strict all-hit：{len(failures)} 个档位/题未全部命中 -> "
                          + ", ".join(failures))
                    return 1
                print("\n[OK] strict all-hit：所有多文档题的全部证据文件均进入 top-%d" % max_k)
        finally:
            state.close()
            ingest.runtime.reset()
    finally:
        if temp_holder is not None:
            temp_holder.cleanup()

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UnicodeEncodeError:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
        raise SystemExit(main())
