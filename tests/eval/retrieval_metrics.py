"""检索质量评测：Recall@K / MRR / nDCG@K。

简历上写「混合检索 + RRF 融合」不如写「Recall@5 从 0.62 → 0.81」。
本脚本在单进程内把 ``assets/data`` 下的 Markdown 装进临时 SQLite，
直接调用 ``app.services.ingest`` 的建库与检索函数，用
``assets/eval/questions.csv`` 的「证据文件」列作为 ground truth，
算出可写进简历的硬指标。整个过程不依赖运行中的服务、内部令牌或外网。

判定口径（两套，缺一不可）：

* **any-hit**（`Recall@K`）：一个 citation 命中，当且仅当它所属的文档文件名出现在
  该题的「证据文件」列里。多文档题**任一**命中即算命中。
* **all-hit**（`Rall@K`）：多文档题必须**所有**证据文件都进前 K 个引用。
  单文档题与 any-hit 同值。只报 any-hit 会把「多文档题只答对一半」记成满分
  （实测 T13 在四种档位下都缺 `06_成员留言摘录.md`，any-hit 仍显示 1.000）。

CSV 的粒度是「文件」而不是「chunk」，所以两者衡量的都是「前 K 个引用里能否找到正确文件」。

另外：17 个切片里有 2 张摘要卡（`kind=summary/rule`），召回时按 `kind=chunk`
过滤，不参与自由竞争，实际竞争池是 15 条正文切片。

用法::

    python tests/eval/retrieval_metrics.py
    python tests/eval/retrieval_metrics.py --k 1 3 5 10
    python tests/eval/retrieval_metrics.py --modes all --k 1 3 5
    python tests/eval/retrieval_metrics.py --modes all --k 1 3 5 --strict-all
    python tests/eval/retrieval_metrics.py --modes dense bm25 rrf hybrid --json out.json

`--strict-all` 是回归闸门：多文档题只要有任一证据文件没进 top-k 就以非 0 退出。
表格本身永远同时打印 any-hit 与 all-hit 两列 —— 否则漏掉这个 flag 时，
all-hit 数字会被静默跳过。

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
        # 「无」表示该题不依赖资料（库外题），不计入检索评测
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
            }
        )
    return out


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


def evaluate_one(question: str, files: list[str], k: int, mode: str) -> dict:
    """返回该题的 rank（第一个正确答案的名次，1-based；未命中为 0）。

    同时记录**每个证据文件**首次出现的名次（`file_ranks`）。多文档题的
    all-hit 口径靠它逐 k 计算：只有所有证据文件都进前 k 才算命中。
    只记一个 `rank` 做不到这一点 —— 它记的是「最早命中」的名次，
    多文档题只答对一半时 any-hit 仍是满分。
    """
    from app.schemas.models import RetrieveRequest
    from app.services import ingest

    result = ingest.retrieve(
        EVAL_USER_ID,
        RetrieveRequest(question=question, k=k),
        mode=mode,
    )
    first_hit = 0
    hit_files = []
    file_ranks = {expected: 0 for expected in files}
    for index, citation in enumerate(result.citations, start=1):
        filename = citation_file(citation)
        if _is_hit(filename, files):
            if first_hit == 0:
                first_hit = index
            hit_files.append(filename)
        for expected in files:
            if file_ranks[expected] == 0 and _is_hit(filename, [expected]):
                file_ranks[expected] = index
    return {
        "rank": first_hit,
        "returned": len(result.citations),
        "hit_files": hit_files[:3],
        "file_ranks": file_ranks,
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
    args = parser.parse_args()

    questions = load_questions(Path(args.csv))
    if not questions:
        raise SystemExit("题库里没有带证据文件的题目")
    modes = ALL_MODES if args.modes == ["all"] else args.modes
    unknown = [mode for mode in modes if mode not in ALL_MODES]
    if unknown:
        raise SystemExit(f"未知档位 {unknown}；可选 {ALL_MODES}")
    max_k = max(args.k)

    with tempfile.TemporaryDirectory(prefix="xiaoyi-eval-") as temp_dir:
        configure_environment(Path(temp_dir))

        from app.services import ingest, state

        try:
            documents = load_documents(Path(args.data))
            print(f"资料 {len(documents)} 份，题目 {len(questions)} 道（已剔除无证据文件题），K={args.k}")
            task_id = build_index(documents, args.chunk_size, args.overlap)
            print(f"建库完成：task_id={task_id}，chunk_size={args.chunk_size}，overlap={args.overlap}\n")

            all_report = {}
            for mode in modes:
                records = []
                print(f"── 档位 {mode} " + "─" * 40)
                for question in questions:
                    try:
                        record = evaluate_one(question["question"], question["files"], max_k, mode)
                    except Exception as exc:  # noqa: BLE001 - 单题失败不应中断整档评测
                        print(f"  [{question['code']}] 调用失败: {exc}")
                        record = {
                            "rank": 0,
                            "returned": 0,
                            "hit_files": [],
                            "file_ranks": {expected: 0 for expected in question["files"]},
                        }
                    record.update(question)
                    records.append(record)
                    mark = "[HIT]" if 0 < record["rank"] <= max_k else "[MISS]"
                    # 多文档题额外标出「只答对一半」：any-hit 是 HIT，all-hit 不是。
                    strict_marks = ""
                    if len(question["files"]) > 1:
                        missing = [
                            name for name, rank in record["file_ranks"].items()
                            if not 0 < rank <= max_k
                        ]
                        strict_marks = "  [ALL-HIT]" if not missing else f"  [PARTIAL 缺 {','.join(missing)}]"
                    print(
                        f"  {mark} [{question['code']}] rank={record['rank'] or '-'} "
                        f"expect={','.join(question['files'])[:40]}{strict_marks}"
                    )

                summary = summarize(records, args.k)
                all_report[mode] = {"summary": summary, "records": records}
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

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UnicodeEncodeError:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
        raise SystemExit(main())
