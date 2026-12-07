"""Lightweight, append-only change history.

Design goals (from the owner's request): keep the history cheap.

- One JSONL line per inventory change (`history/changes.jsonl`). Nothing is
  rewritten, so a 200k-file drive does not turn into a 200k-line rewrite.
- Records hold counts plus a bounded sample of paths, never the full file list.
- A small `history/state.json` index (tmp file + os.replace) gives O(1) current
  state without replaying the log.
- Writes go to the state directory only; scanned folders are never written.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = "backupkit.history/v1"
HISTORY_DIR = "history"
CHANGES_NAME = "changes.jsonl"
STATE_NAME = "state.json"
DEFAULT_SAMPLE_PATHS = 20


class HistoryError(RuntimeError):
    """Raised when the change history cannot be read or written safely."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def changes_path(state_dir: str | os.PathLike[str]) -> Path:
    return Path(state_dir) / HISTORY_DIR / CHANGES_NAME


def state_path(state_dir: str | os.PathLike[str]) -> Path:
    return Path(state_dir) / HISTORY_DIR / STATE_NAME


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=False) + "\n"
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise HistoryError(f"書き込みに失敗しました: {path}: {exc}") from exc


def read_state(state_dir: str | os.PathLike[str]) -> dict[str, Any]:
    path = state_path(state_dir)
    if not path.exists():
        return {"schema": SCHEMA, "updated_at": "", "roots": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema": SCHEMA, "updated_at": "", "roots": {}}
    if not isinstance(data, dict):
        return {"schema": SCHEMA, "updated_at": "", "roots": {}}
    data.setdefault("roots", {})
    return data


def read_changes(
    state_dir: str | os.PathLike[str],
    limit: int | None = 50,
    root: str | None = None,
) -> list[dict[str, Any]]:
    """Read the newest `limit` records (bottom-up scan; bounded memory)."""
    path = changes_path(state_dir)
    if not path.exists():
        return []
    lines: list[str] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                lines.append(line)
                if limit is not None and len(lines) > limit * 4:
                    lines = lines[-limit * 4 :]
    except OSError as exc:
        raise HistoryError(f"履歴を読めません: {path}: {exc}") from exc
    records: list[dict[str, Any]] = []
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if root is not None and record.get("root") != root:
            continue
        records.append(record)
        if limit is not None and len(records) >= limit:
            break
    return records


def diff_entries(
    previous: dict[str, tuple[int, int]],
    current: dict[str, tuple[int, int]],
    sample_limit: int = DEFAULT_SAMPLE_PATHS,
) -> dict[str, Any]:
    """Cheap added / removed / changed diff keyed by relative path."""
    previous_keys = set(previous)
    current_keys = set(current)
    added = sorted(current_keys - previous_keys)
    removed = sorted(previous_keys - current_keys)
    changed = sorted(
        key
        for key in previous_keys & current_keys
        if previous[key] != current[key]
    )
    return {
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "unchanged": len(previous_keys & current_keys) - len(changed),
        "sample_added": added[:sample_limit],
        "sample_removed": removed[:sample_limit],
        "sample_changed": changed[:sample_limit],
    }


def append_change(
    state_dir: str | os.PathLike[str],
    record: dict[str, Any],
) -> dict[str, Any]:
    """Append one change record and refresh the O(1) state index."""
    state_dir = Path(state_dir)
    changes_file = changes_path(state_dir)
    changes_file.parent.mkdir(parents=True, exist_ok=True)

    entry = {
        "schema": SCHEMA,
        "id": f"chg-{uuid.uuid4().hex[:12]}",
        "ts": utc_now(),
        **record,
    }
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with changes_file.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise HistoryError(f"履歴を追記できません: {changes_file}: {exc}") from exc

    state = read_state(state_dir)
    root = str(entry.get("root") or "")
    roots = state.setdefault("roots", {})
    previous = roots.get(root, {})
    roots[root] = {
        "root": root,
        "updated_at": entry["ts"],
        "fingerprint": entry.get("fingerprint") or "",
        "files": entry.get("files"),
        "bytes": entry.get("bytes"),
        "last_change": {
            key: entry.get(key)
            for key in ("id", "ts", "trigger", "added", "removed", "changed", "history_file")
        },
        "changed_runs": int(previous.get("changed_runs", 0)) + (1 if entry.get("delta") else 0),
        "records": int(previous.get("records", 0)) + 1,
    }
    state["schema"] = SCHEMA
    state["updated_at"] = entry["ts"]
    _atomic_json(state_path(state_dir), state)
    return entry


def history_summary(state_dir: str | os.PathLike[str]) -> dict[str, Any]:
    path = changes_path(state_dir)
    size = path.stat().st_size if path.exists() else 0
    state = read_state(state_dir)
    return {
        "schema": SCHEMA,
        "path": str(path),
        "bytes": size,
        "records": sum(
            int(item.get("records", 0)) for item in (state.get("roots") or {}).values()
        ),
        "updated_at": state.get("updated_at") or "",
        "roots": sorted((state.get("roots") or {}).keys()),
    }


def elapsed_seconds(start: float) -> float:
    return round(time.monotonic() - start, 3)
