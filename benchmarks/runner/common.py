"""Small shared helpers: hashing, atomic JSON writes, result-text extraction."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def json_dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def atomic_json(path: Path, value: Any) -> None:
    """Write a JSON file atomically so a crash never leaves a torn checkpoint."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    json_dump(temporary, value)
    os.replace(temporary, path)


def atomic_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    os.replace(temporary, path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def result_text(result: dict[str, Any]) -> str:
    """Extract the final answer from a runtime result without assuming event shape."""
    for key in ("final_text", "final_message", "final_response", "answer", "message", "text"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for key in ("events", "trajectory"):
        events = result.get(key)
        if isinstance(events, list):
            for event in reversed(events):
                if isinstance(event, dict):
                    payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
                    for inner in ("message", "content", "text"):
                        value = payload.get(inner) if isinstance(payload, dict) else None
                        if isinstance(value, str) and value.strip():
                            return value
    return ""


def stage_timestamps(runtime_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact per-stage timestamps taken from runtime events, where present."""
    rows: list[dict[str, Any]] = []
    for event in runtime_result.get("events") or []:
        if not isinstance(event, dict):
            continue
        occurred = event.get("occurred_at")
        if occurred is None:
            continue
        rows.append({
            "event_type": event.get("event_type"),
            "sequence": event.get("sequence"),
            "occurred_at": occurred,
        })
    return rows
