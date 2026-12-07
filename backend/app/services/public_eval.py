"""评测、题库、候选池与参数实验。"""

from __future__ import annotations

import itertools
import json
import time
from typing import Any

from ..config import get_settings
from ..core.llm.provider import provider_from_settings
from ..errors import fail
from ..schemas.public import CreateExperimentRequest, EvalBatchRequest
from . import ingest, public_state


def judge(answer: str, keywords: str) -> bool:
    if not keywords:
        return False
    normalized = "".join(answer.split())
    for group in keywords.split("|"):
        alternatives = ["".join(word.split()) for word in group.split("/") if word.strip()]
        if not alternatives:
            continue
        if not any(word in normalized for word in alternatives):
            return False
    return True


def _select_questions(user_id: int, request: EvalBatchRequest) -> list[dict[str, Any]]:
    enabled = public_state.list_questions(user_id, enabled_only=True)
    if request.question_ids:
        selected: list[dict[str, Any]] = []
        by_code = {item["id"]: item for item in enabled}
        for code in request.question_ids:
            item = by_code.get(str(code).strip())
            if item is None:
                fail(400, 40001, f"题目不存在: {code}")
            if item not in selected:
                selected.append(item)
        return selected
    filtered = enabled
    if request.types:
        filtered = [item for item in filtered if item["type"] in set(request.types)]
    if request.sample:
        import random

        filtered = list(filtered)
        random.shuffle(filtered)
    if request.limit and request.limit > 0:
        filtered = filtered[: request.limit]
    return list(filtered)


async def _collect(provider, question: str, citations: list[dict[str, Any]], direct: bool = False) -> str:
    pieces: list[str] = []
    async for token in provider.answer(question, citations, direct=direct):
        pieces.append(token)
    return "".join(pieces)


async def _evaluate_questions(
    user_id: int,
    questions: list[dict[str, Any]],
    k: int,
    *,
    rerank: bool | None = None,
) -> list[dict[str, Any]]:
    provider = provider_from_settings(get_settings())
    cases: list[dict[str, Any]] = []
    for question in questions:
        started = time.perf_counter()
        direct_answer = await _collect(provider, question["question"], [], direct=True)
        internal_citations = ingest.context_citations(
            user_id, question["question"], k, [], rerank=rerank
        )
        rag_answer = await _collect(provider, question["question"], internal_citations)
        sources = [str(item.get("chunk_id") or "") for item in internal_citations]
        cases.append(
            {
                "questionId": question["id"],
                "type": question["type"],
                "question": question["question"],
                "directAnswer": direct_answer,
                "directPassed": judge(direct_answer, question["keywords"]),
                "ragAnswer": rag_answer,
                "ragPassed": judge(rag_answer, question["keywords"]),
                "ragSources": sources,
                "elapsedMs": int((time.perf_counter() - started) * 1000),
            }
        )
    return cases


def start_batch(user_id: int, request: EvalBatchRequest) -> dict[str, Any]:
    selected = _select_questions(user_id, request)
    if not selected:
        fail(400, 40001, "没有可评测的题目")
    run = public_state.create_eval_run(user_id, request.mode, request.k, len(selected))
    run["_questions"] = selected
    return run


async def run_batch(user_id: int, run_id: int, selected: list[dict[str, Any]], mode: str, k: int) -> None:
    public_state.update_eval_run(run_id, status="RUNNING", progress=0)
    cases: list[dict[str, Any]] = []
    try:
        for index, question in enumerate(selected, start=1):
            cases.extend(await _evaluate_questions(user_id, [question], k))
            stats = _stats(cases)
            public_state.update_eval_run(
                run_id,
                status="RUNNING",
                progress=int(index * 100 / len(selected)),
                cases=cases,
                stats=stats,
            )
        public_state.update_eval_run(
            run_id,
            status="SUCCEEDED",
            progress=100,
            cases=cases,
            stats=_stats(cases),
            finished=True,
        )
    except Exception as error:  # noqa: BLE001 - 评测失败要落库而不是挂住
        public_state.update_eval_run(
            run_id,
            status="FAILED",
            cases=cases,
            stats=_stats(cases),
            error=str(error),
            finished=True,
        )


def _stats(cases: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(cases),
        "passedDirect": sum(1 for item in cases if item["directPassed"]),
        "passedRag": sum(1 for item in cases if item["ragPassed"]),
    }


def get_run(user_id: int, run_id: str) -> dict[str, Any]:
    try:
        parsed = int(run_id)
    except (TypeError, ValueError):
        fail(404, 40403, "评测批次不存在")
    run = public_state.get_eval_run(user_id, parsed)
    if run is None:
        fail(404, 40403, "评测批次不存在")
    return run


def list_runs(user_id: int) -> list[dict[str, Any]]:
    return public_state.list_eval_runs(user_id)


def create_question(user_id: int, request) -> dict[str, Any]:
    try:
        return public_state.create_question(
            user_id,
            request.code,
            request.type,
            request.question,
            request.keywords,
            request.evidence,
            "manual",
        )
    except Exception as error:  # noqa: BLE001 - 题号冲突等
        fail(400, 40001, f"新增题目失败：{error}")


def update_question(user_id: int, code: str, request) -> dict[str, Any]:
    if public_state.get_question(user_id, code) is None:
        fail(404, 40404, "题目不存在")
    return public_state.update_question(
        user_id, code, request.type, request.question, request.keywords, request.evidence
    )


def set_question_enabled(user_id: int, code: str, enabled: bool) -> dict[str, Any]:
    if public_state.get_question(user_id, code) is None:
        fail(404, 40404, "题目不存在")
    return public_state.set_question_enabled(user_id, code, enabled)


def delete_question(user_id: int, code: str) -> None:
    row = public_state.get_question(user_id, code)
    if row is None:
        fail(404, 40404, "题目不存在")
    if row["source"] == "seed":
        fail(400, 40001, "内置种子题不可删除，只能停用")
    public_state.delete_question(user_id, code)


# --------------------------------------------------------------- experiments


def _groups(axes) -> list[dict[str, Any]]:
    values = {
        "chunkSize": axes.chunkSize or [180],
        "overlap": axes.overlap or [30],
        "k": axes.k or [3],
        "rerank": axes.rerank or [True],
        "summary": axes.summary or [True],
    }
    groups = []
    for combo in itertools.product(
        values["chunkSize"],
        values["overlap"],
        values["k"],
        values["rerank"],
        values["summary"],
    ):
        groups.append(
            {
                "chunkSize": int(combo[0]),
                "overlap": int(combo[1]),
                "k": int(combo[2]),
                "rerank": bool(combo[3]),
                "summary": bool(combo[4]),
            }
        )
        if len(groups) >= 60:
            break
    return groups


def create_experiment(user_id: int, request: CreateExperimentRequest) -> dict[str, Any]:
    groups = _groups(request.axes)
    if not groups:
        fail(400, 40001, "实验参数为空")
    experiment = public_state.create_experiment(
        user_id,
        request.name,
        request.axes.model_dump(),
        len(groups),
    )
    experiment["_groups"] = groups
    experiment["_question_ids"] = request.question_ids
    return experiment


async def run_experiment(
    user_id: int,
    experiment_id: int,
    groups: list[dict[str, Any]],
    question_ids: list[str],
) -> None:
    public_state.update_experiment(experiment_id, status="RUNNING", progress=0)
    questions = public_state.list_questions(user_id, enabled_only=True)
    if question_ids:
        wanted = {str(item) for item in question_ids}
        questions = [item for item in questions if item["id"] in wanted]
    if not questions:
        public_state.update_experiment(
            experiment_id, status="FAILED", error="没有可实验的题目", finished=True
        )
        return
    finished = 0
    try:
        for group in groups:
            started = time.perf_counter()
            cases = await _evaluate_questions(
                user_id, questions, group["k"], rerank=group["rerank"]
            )
            elapsed = int((time.perf_counter() - started) * 1000)
            scored = [item for item in cases if item["ragPassed"] is not None]
            passed = sum(1 for item in scored if item["ragPassed"])
            metrics = {
                "hitRate": (passed / len(scored)) if scored else 0.0,
                "avgElapsedMs": int(sum(item["elapsedMs"] for item in cases) / max(len(cases), 1)),
                "avgSources": (
                    sum(len(item["ragSources"]) for item in cases) / max(len(cases), 1)
                ),
                "failed": sum(1 for item in cases if not item["ragAnswer"]),
                "effective": {
                    "k": True,
                    "rerank": True,
                    "chunkSize": False,
                    "overlap": False,
                    "summary": False,
                },
                "scored": len(scored),
                "unscored": len(cases) - len(scored),
            }
            public_state.add_experiment_run(
                experiment_id, user_id, group, metrics, elapsed
            )
            finished += 1
            public_state.update_experiment(
                experiment_id,
                progress=int(finished * 100 / len(groups)),
                finished_groups=finished,
            )
        public_state.update_experiment(
            experiment_id, status="SUCCEEDED", progress=100, finished=True
        )
    except Exception as error:  # noqa: BLE001
        public_state.update_experiment(
            experiment_id, status="FAILED", error=str(error), finished=True
        )


def get_experiment(user_id: int, experiment_id: str) -> dict[str, Any]:
    try:
        parsed = int(experiment_id)
    except (TypeError, ValueError):
        fail(404, 40405, "实验不存在")
    experiment = public_state.get_experiment(user_id, parsed)
    if experiment is None:
        fail(404, 40405, "实验不存在")
    return experiment


def get_experiment_report(user_id: int, experiment_id: str) -> dict[str, Any]:
    experiment = get_experiment(user_id, experiment_id)
    return {
        "experiment": experiment,
        "runs": public_state.list_experiment_runs(int(experiment["id"])),
    }
