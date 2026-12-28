"""InsightBench adapter. Prompts and protocol match the frozen driver."""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

import pandas as pd

from .. import bridge, scorer
from ..common import result_text, stage_timestamps
from ..timing import CaseTimer

NAME = "insight"


def _csv_for(flag: dict[str, Any], csv_dir: Path) -> list[Path]:
    refs = [flag.get("dataset_csv_path"), flag.get("user_dataset_csv_path")]
    result: list[Path] = []
    for ref in refs:
        if not ref:
            continue
        path = csv_dir / Path(str(ref)).name
        if not path.is_file():
            raise FileNotFoundError(path)
        result.append(path)
    if not result:
        raise FileNotFoundError("flag has no dataset CSV")
    return result


def _schema(paths: list[Path]) -> str:
    chunks: list[str] = []
    for path in paths:
        df = pd.read_csv(path, nrows=5)
        chunks.append(f"{path.name}: columns={list(df.columns)!r}, dtypes={df.dtypes.astype(str).to_dict()!r}")
    return "\n".join(chunks)


def tags(text: str, name: str) -> list[str]:
    return [value.strip() for value in re.findall(rf"(?is)<{name}>(.*?)</{name}>", text or "") if value.strip()]


def tag_one(text: str, name: str) -> str:
    values = tags(text, name)
    return values[0] if values else (text or "").strip()


def _flag_for(case: dict[str, Any], cfg) -> dict[str, Any]:
    flag_id = case["flag_id"]
    return json.loads(
        (cfg.require(cfg.insight_json_dir, "InsightBench json dir") /
         f"flag-{flag_id}.json").read_text(encoding="utf-8")
    )


def _score_generated(flag: dict[str, Any], cfg, result: dict[str, Any]) -> dict[str, Any]:
    """Apply the official scorer to a generated result without changing its evidence."""
    scored = dict(result)
    try:
        score_insights, score_summary, score_error = scorer.score_insight(
            list(scored.get("pred_insights") or []), str(scored.get("pred_summary") or ""),
            flag.get("insights", []), flag.get("summary", ""),
            cfg.evo_root, cfg.judge_deps, cfg.model, score_name="g_eval", api_base=cfg.api_base,
        )
    except Exception as exc:
        scored.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        return scored
    scored.update(
        status="scored_with_error" if score_error else "complete",
        score_insights=score_insights, score_summary=score_summary,
        score_error=score_error,
    )
    return scored


def load_cases(cfg) -> list[dict[str, Any]]:
    json_dir = cfg.require(cfg.insight_json_dir, "InsightBench json dir")
    ids = [int(path.stem.split("-")[1]) for path in sorted(json_dir.glob("flag-*.json"), key=lambda p: int(p.stem.split("-")[1]))]
    return [{"flag_id": flag_id, "case_id": f"insight-{flag_id}"} for flag_id in ids]


def dataset_hashes(cfg) -> dict[str, str]:
    import hashlib

    h = hashlib.sha256()
    json_dir = cfg.require(cfg.insight_json_dir, "InsightBench json dir")
    for path in sorted(json_dir.glob("flag-*.json")):
        h.update(path.name.encode())
        h.update(path.read_bytes())
    return {"flag_json_dir": h.hexdigest()}


def one(case: dict[str, Any], cfg, store, score: bool = True) -> dict[str, Any]:
    flag_id = case["flag_id"]
    case_id = case["case_id"]
    cached = store.reusable(case_id)
    if cached is not None:
        cached["resumed"] = True
        return cached

    timer = CaseTimer()
    timer.start_end_to_end()
    case_dir = store.case_dir(case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    trace_id = uuid.uuid4().hex
    started = time.perf_counter()

    flag = _flag_for(case, cfg)
    metadata = flag.get("metadata") or {}
    context = "\n".join(str(x) for x in (metadata.get("dataset_description"),
                                         f"Role: {metadata['role']}" if metadata.get("role") else None,
                                         f"Category: {metadata['category']}" if metadata.get("category") else None) if x) or "Dataset analysis"
    goal = str(metadata.get("goal") or "Find interesting trends and anomalies in this dataset")
    paths = _csv_for(flag, cfg.require(cfg.insight_csv_dir, "InsightBench csv dir"))
    schema = _schema(paths)
    path_hint = ", ".join(str(path) for path in paths)
    runtime_meta = {"benchmark": "insightbench", "flag_id": flag_id,
                    "csv_paths": [str(path) for path in paths], "goal": goal}
    csv_stems = [Path(str(ref)).stem for ref in
                 (flag.get("dataset_csv_path"), flag.get("user_dataset_csv_path")) if ref]
    task_base = {"goal": goal, "flag_id": flag_id, "csv_stems": csv_stems,
                 "context": context, "task_id": f"insight-{flag_id}"}
    trace: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    try:
        def invoke(prompt: str, stage_id: str, output_dir: Path,
                   task_input: dict[str, Any] | None = None) -> dict[str, Any]:
            metadata = runtime_meta if task_input is None else {**runtime_meta, "task_input": task_input}
            with timer.generation():
                value = bridge.run_case(source=paths, prompt=prompt, max_rounds=cfg.insight_max_rounds,
                                        output_dir=output_dir, metadata=metadata, trace_id=trace_id)
            if value.get("failed"):
                raise RuntimeError(f"runtime turn failed: {value['failed']}")
            if not result_text(value).strip():
                raise RuntimeError("runtime returned an empty final response")
            return value

        root_prompt = (
            "You are the manager of a data science team. Recommend at most "
            f"{cfg.insight_max_questions} single-part questions for this goal. Return each "
            "inside <question>...</question> tags.\n<context>" + context +
            "</context>\n<goal>" + goal + "</goal>\n<schema>" + schema + "</schema>"
        )
        root_result = invoke(root_prompt, f"insight-{flag_id}-root", case_dir / "root",
                             task_input={**task_base, "stage": "root"})
        root_text = result_text(root_result)
        questions = tags(root_text, "question")[:cfg.insight_max_questions]
        if not questions:
            questions = ["What are the most important trends in this dataset?"]
        trace.append({"stage": "root_questions", "runtime": root_result, "questions": questions})
        for index, question in enumerate(questions):
            current = question
            for depth in range(cfg.insight_branch_depth):
                analysis_prompt = (
                    "Analyze the supplied CSV dataset to answer this question. Use the "
                    "Ontexus Python analysis tool and cite concrete computed values. "
                    "Write Python that imports pandas as pd (and numpy as np if needed), "
                    "reads the exact CSV path(s) below, and prints the computed result. "
                    "Do not use os, glob, open, subprocess, or network access.\n"
                    f"CSV path(s): {path_hint}\n"
                    "Return a concise analysis that can be interpreted by another model.\n"
                    f"<context>{context}</context><goal>{goal}</goal><schema>{schema}</schema>"
                    f"<question>{current}</question>"
                )
                analysis_result = invoke(analysis_prompt, f"insight-{flag_id}-q{len(history)}-analysis",
                                         case_dir / f"question_{len(history)}" / "analysis",
                                         task_input={**task_base, "stage": "analysis", "question": current,
                                                     "step_index": len(history),
                                                     "followup": depth > 0,
                                                     "followup_depth": depth,
                                                     "branch_index": index,
                                                     "parent_question": (history[-1].get("question", "")
                                                                         if depth > 0 and history else ""),
                                                     "previous_insight": (history[-1].get("insight", "")
                                                                          if depth > 0 and history else ""),
                                                     "used_findings": [item["insight"] for item in history
                                                                       if item.get("insight")]})
                analysis_text = result_text(analysis_result)
                interpretation_prompt = (
                    "Interpret the analysis below. Return exactly one <answer>, one "
                    "<insight>, and one <justification> tag. The insight must be a "
                    "quantitative, grounded finding.\n"
                    f"<goal>{goal}</goal><question>{current}</question>"
                    f"<analysis>{analysis_text}</analysis>"
                )
                interpretation_result = invoke(interpretation_prompt, f"insight-{flag_id}-q{len(history)}-interpret",
                                               case_dir / f"question_{len(history)}" / "interpret",
                                               task_input={**task_base, "stage": "interpret", "question": current,
                                                           "step_index": len(history),
                                                           "used_findings": [item["insight"] for item in history
                                                                             if item.get("insight")]})
                interpretation_text = result_text(interpretation_result)
                item = {"question": current, "answer": tag_one(interpretation_text, "answer"),
                        "insight": tag_one(interpretation_text, "insight"),
                        "justification": tag_one(interpretation_text, "justification")}
                history.append(item)
                trace.append({"stage": "question", "depth": depth, "question": current,
                              "analysis_runtime": analysis_result,
                              "interpretation_runtime": interpretation_result})
                follow_prompt = (
                    "Suggest at most " + str(cfg.insight_max_questions) + " diverse follow-up "
                    "questions, each in <question> tags, avoiding the question already answered.\n"
                    f"<context>{context}</context><goal>{goal}</goal><schema>{schema}</schema>"
                    f"<question>{current}</question><answer>{item['answer']}</answer>"
                )
                follow_result = invoke(follow_prompt, f"insight-{flag_id}-q{len(history)-1}-follow",
                                       case_dir / f"question_{len(history)-1}" / "follow",
                                       task_input={**task_base, "stage": "follow", "question": current,
                                                   "step_index": len(history) - 1,
                                                   "previous_insight": item["insight"],
                                                   "used_findings": [entry["insight"] for entry in history
                                                                     if entry.get("insight")],
                                                   "used_questions": [entry["question"] for entry in history
                                                                      if entry.get("question")]})
                follow_questions = tags(result_text(follow_result), "question")
                trace.append({"stage": "followup_questions", "runtime": follow_result,
                              "questions": follow_questions})
                if not follow_questions:
                    break
                select_prompt = (
                    "Select one follow-up question that is most useful. Return only its "
                    "0-based index inside <question_id> tags.\n"
                    f"<goal>{goal}</goal><previous>{current}</previous>"
                    f"<followups>{''.join(f'<q{i}>{q}</q{i}>' for i, q in enumerate(follow_questions))}</followups>"
                )
                select_result = invoke(select_prompt, f"insight-{flag_id}-q{len(history)-1}-select",
                                       case_dir / f"question_{len(history)-1}" / "select",
                                       task_input={**task_base, "stage": "select", "question": current,
                                                   "step_index": len(history) - 1,
                                                   "follow_questions": follow_questions,
                                                   "previous_question": current,
                                                   "previous_insight": item["insight"]})
                selected_text = tag_one(result_text(select_result), "question_id")
                try:
                    selected = max(0, min(int(re.search(r"\d+", selected_text).group()), len(follow_questions) - 1))
                except (AttributeError, ValueError):
                    selected = 0
                trace.append({"stage": "select_question", "runtime": select_result,
                              "selected_index": selected})
                current = follow_questions[selected]
        history_text = "\n".join(
            f"<question_{i}>{x['question']}</question_{i}>\n"
            f"<answer_{i}>{x['answer']}</answer_{i}>\n"
            f"<insight_{i}>{x['insight']}</insight_{i}>\n"
            f"<justification_{i}>{x['justification']}</justification_{i}>"
            for i, x in enumerate(history)
        )
        summary_prompt = (
            "Summarize the three top actionable findings without proposing actions. "
            "Put each finding inside <insight> tags.\n"
            f"<context>{context}</context><goal>{goal}</goal><history>{history_text}</history>"
        )
        summary_result = invoke(summary_prompt, f"insight-{flag_id}-summary", case_dir / "summary",
                                task_input={**task_base, "stage": "summary",
                                            "history": [
                                                {"question": item.get("question", ""),
                                                 "answer": item.get("answer", ""),
                                                 "insight": item.get("insight", ""),
                                                 "justification": item.get("justification", "")}
                                                for item in history
                                            ]})
        predicted_summary = result_text(summary_result)
        # The Insight summary is the final usable answer.  Stop before trace
        # archival and external scoring so neither is part of service time.
        timer.stop_end_to_end()
        trace.append({"stage": "summary", "summary_runtime": summary_result,
                      "summary_text": predicted_summary})
        predicted_insights = [x["insight"] for x in history if x.get("insight")]
        result = {"flag_id": flag_id, "case_id": case_id,
                  "status": "generated_unscored", "goal": goal,
                  "pred_insights": predicted_insights, "pred_summary": predicted_summary,
                  "history": history, "trace": trace, "model": cfg.model,
                  "max_questions": cfg.insight_max_questions, "branch_depth": cfg.insight_branch_depth,
                  "max_rounds": cfg.insight_max_rounds}
        if score:
            with timer.scoring():
                result = _score_generated(flag, cfg, result)
    except Exception as exc:
        timer.stop_end_to_end()
        result = {"flag_id": flag_id, "case_id": case_id, "status": "failed",
                  "error": f"{type(exc).__name__}: {exc}", "trace": trace, "model": cfg.model}

    result.update(timer.as_dict())
    result["case_wall_seconds"] = round(time.perf_counter() - started, 3)
    result["model_requested"] = cfg.model
    result["model_returned"] = sorted({m for entry in trace
                                        for key in ("runtime", "analysis_runtime", "interpretation_runtime",
                                                    "summary_runtime")
                                        if isinstance(entry.get(key), dict)
                                        for m in (entry[key].get("models_returned") or [])})
    result["trace_id"] = trace_id
    result["stages"] = _stage_timestamps(trace)
    result["resumed"] = False
    store.save(case_id, result)
    return result


def score_generated(case: dict[str, Any], cfg, store,
                    result: dict[str, Any]) -> dict[str, Any]:
    """Score one saved, freshly generated result after the generation batch ends."""
    case_id = case["case_id"]
    if result.get("resumed") or result.get("status") != "generated_unscored":
        return result
    started = time.perf_counter()
    try:
        scored = _score_generated(_flag_for(case, cfg), cfg, result)
    except Exception as exc:
        scored = dict(result)
        scored.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    scoring_seconds = time.perf_counter() - started
    try:
        previous_scoring = float(result.get("scoring_seconds") or 0.0)
    except (TypeError, ValueError):
        previous_scoring = 0.0
    try:
        request_seconds = float(result.get("request_seconds") or 0.0)
    except (TypeError, ValueError):
        request_seconds = 0.0
    try:
        previous_wall = float(result.get("case_wall_seconds") or 0.0)
    except (TypeError, ValueError):
        previous_wall = 0.0
    scored["scoring_seconds"] = round(previous_scoring + scoring_seconds, 4)
    scored["elapsed_seconds"] = round(request_seconds + scored["scoring_seconds"], 4)
    scored["case_wall_seconds"] = round(previous_wall + scoring_seconds, 3)
    scored["resumed"] = False
    store.save(case_id, scored)
    return scored


def prepare(cases: list[dict[str, Any]], cfg) -> list[dict[str, Any]]:
    """Publish each CSV-source ontology before the timed steady-state batch."""
    rows = []
    for case in cases:
        flag_id = case["flag_id"]
        flag = json.loads((cfg.require(cfg.insight_json_dir, "InsightBench json dir") / f"flag-{flag_id}.json").read_text(encoding="utf-8"))
        goal = str((flag.get("metadata") or {}).get("goal") or "Find interesting trends and anomalies in this dataset")
        paths = _csv_for(flag, cfg.require(cfg.insight_csv_dir, "InsightBench csv dir"))
        started = time.perf_counter()
        meta = bridge.prepare_source(paths, goal)
        rows.append({"case_id": case["case_id"], "source_key": meta["key"],
                     "seconds": round(time.perf_counter() - started, 4)})
    return rows


def _stage_timestamps(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in trace:
        for key in ("runtime", "analysis_runtime", "interpretation_runtime", "summary_runtime"):
            runtime = entry.get(key)
            if isinstance(runtime, dict):
                rows.append({"stage": entry.get("stage"), "field": key,
                             "timestamps": stage_timestamps(runtime)})
    return rows


def score_row(row: dict[str, Any]) -> dict[str, Any]:
    return {"score_insights": row.get("score_insights"), "score_summary": row.get("score_summary"),
            "score_error": row.get("score_error")}


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    complete = [r for r in rows if r.get("status") == "complete"]
    return {
        "flag_count": len(rows),
        "complete_count": len(complete),
        "mean_score_insights": sum(float(r.get("score_insights") or 0) for r in complete) / len(complete) if complete else None,
        "mean_score_summary": sum(float(r.get("score_summary") or 0) for r in complete) / len(complete) if complete else None,
        "failed_count": len(rows) - len(complete),
    }
