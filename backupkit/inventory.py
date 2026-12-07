"""Resident inventory: pre-recorded folder scans for fast startup.

A resident process (or a scheduled task on the NAS host) scans folder metadata
ahead of time and writes one record per root. CLI / UI then read the record
instead of walking millions of files at startup.

This module implements the record format, the state layout, and the update
triggers (manual / startup / interval / scheduled / fs-change label). It does
**not** run a background daemon; the design in `docs/resident-inventory.md`
explains how the resident service drives `update`.

Safety: records are written only under the state directory. The state directory
defaults to `<repo>/.state` and refuses C:/S: and any path inside a scanned
root. The scanned folders are opened read-only and never modified.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import APP_NAME, IDENTITY, __version__
from . import dedup, history
from .config import HARD_EXCLUDED_DRIVES, PROJECT_ROOT
from .scoring import keeper_score

SCHEMA = "backupkit.inventory/v1"
INVENTORY_DIR = "inventory"
INDEX_NAME = "index.json"
STATE_ENV = "BACKUPKIT_STATE"
TRIGGERS = ("manual", "startup", "interval", "scheduled", "fs-change")


class InventoryError(RuntimeError):
    """Raised when the inventory state cannot be used safely."""


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    try:
        return os.path.commonpath([_norm(child), _norm(parent)]) == _norm(parent)
    except ValueError:
        return False


def default_state_dir() -> Path:
    override = os.environ.get(STATE_ENV)
    if override:
        return Path(os.path.abspath(os.path.expanduser(os.path.expandvars(override))))
    return PROJECT_ROOT / ".state"


def resolve_state_dir(
    state_dir: str | os.PathLike[str] | None = None,
    scan_roots: Iterable[str | os.PathLike[str]] = (),
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    create: bool = True,
) -> Path:
    """Validate the state dir: never C:/S:, never inside a scanned root."""
    path = (
        Path(os.path.abspath(os.path.expanduser(os.path.expandvars(str(state_dir)))))
        if state_dir
        else default_state_dir()
    )
    drive = path.drive
    if len(drive) != 2 or drive[1] != ":":
        raise InventoryError(f"状態ディレクトリのドライブを判定できません: {path}")
    banned = {str(x).strip().rstrip(":\\/").upper() for x in excluded_drives}
    banned |= set(HARD_EXCLUDED_DRIVES)
    if drive[0].upper() in banned:
        raise InventoryError(f"C: / S: には状態を書きません: {path}")
    for root in scan_roots:
        if _is_within(path, root) or _is_within(root, path):
            raise InventoryError(
                f"状態ディレクトリが走査対象と重なっています（対象への書込み防止）: {path} / {root}"
            )
    if create:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InventoryError(f"状態ディレクトリを作れません: {path}: {exc}") from exc
    return path


def root_key(root: str) -> str:
    normalized = _norm(root)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    label = Path(normalized).name or normalized.rstrip(":\\/")
    safe = "".join(
        ch if ch.isalnum() or ch in "-_" else "_" for ch in label
    )[:24]
    return f"{safe}-{digest}" if safe else digest


def inventory_dir(state_dir: str | os.PathLike[str]) -> Path:
    return Path(state_dir) / INVENTORY_DIR


def record_path(state_dir: str | os.PathLike[str], root: str) -> Path:
    return inventory_dir(state_dir) / f"{root_key(root)}.json"


def load_record(state_dir: str | os.PathLike[str], root: str) -> dict[str, Any] | None:
    path = record_path(state_dir, root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def load_all(state_dir: str | os.PathLike[str]) -> list[dict[str, Any]]:
    folder = inventory_dir(state_dir)
    records: list[dict[str, Any]] = []
    if not folder.exists():
        return records
    for path in sorted(folder.glob("*.json")):
        if path.name == INDEX_NAME:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            records.append(data)
    return records


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise InventoryError(f"書き込みに失敗しました: {path}: {exc}") from exc


def _relative(path: str, root: str) -> str:
    try:
        return os.path.relpath(path, root)
    except ValueError:
        return path


def fingerprint_of(entries: list[list[Any]], latest_mtime: str) -> dict[str, Any]:
    digest = hashlib.sha256()
    total = 0
    latest_ns = 0
    for rel, size, mtime_ns in entries:
        total += int(size)
        latest_ns = max(latest_ns, int(mtime_ns))
        digest.update(str(rel).encode("utf-8", "replace"))
        digest.update(b"\x00")
        digest.update(str(size).encode("ascii"))
        digest.update(b"\x00")
        digest.update(str(mtime_ns).encode("ascii"))
        digest.update(b"\n")
    return {
        "file_count": len(entries),
        "bytes": total,
        "latest_mtime": latest_mtime or _iso_ns(latest_ns),
        "tree_digest": "sha256:" + digest.hexdigest(),
    }


def _iso_ns(ns: int) -> str:
    if not ns:
        return ""
    from datetime import timedelta

    base = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(microseconds=ns // 1000)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def metadata_duplicates(
    entries: list[tuple[str, int, int, str]],
    min_copies: int = 2,
) -> dict[str, Any]:
    """Name+size duplicate summary without reading any file content."""
    buckets: dict[tuple[str, int], list[tuple[str, int, int, str]]] = {}
    for rel, size, mtime_ns, kind in entries:
        name = os.path.basename(rel).casefold()
        buckets.setdefault((name, int(size)), []).append((rel, size, mtime_ns, kind))
    groups = [members for members in buckets.values() if len(members) >= min_copies]
    candidate_files = sum(len(group) - 1 for group in groups)
    candidate_bytes = sum(
        int(group[0][1]) * (len(group) - 1) for group in groups
    )
    by_kind: dict[str, int] = {}
    for group in groups:
        kind = max(
            (member[3] for member in group),
            key=lambda value: dedup.KIND_PENALTY.get(value, 25),
        )
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        "groups": len(groups),
        "candidate_files": candidate_files,
        "candidate_bytes": candidate_bytes,
        "by_kind": dict(sorted(by_kind.items(), key=lambda item: (-item[1], item[0]))),
    }


def update(
    roots: Iterable[str | os.PathLike[str]],
    state_dir: str | os.PathLike[str] | None = None,
    trigger: str = "manual",
    max_files: int | None = None,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> dict[str, Any]:
    """Scan metadata for each root, record it, and append a change record."""
    if trigger not in TRIGGERS:
        raise InventoryError(
            f"未対応の更新トリガーです: {trigger}（{' / '.join(TRIGGERS)}）"
        )
    started = time.monotonic()
    normalized = dedup.normalize_roots(roots, excluded_drives)
    state = resolve_state_dir(state_dir, normalized, excluded_drives)

    results: list[dict[str, Any]] = []
    for root in normalized:
        root_text = str(root)
        previous = load_record(state, root_text)
        scan_started = time.monotonic()
        entries, skipped, warnings = dedup.scan_tree(
            [root],
            dedup.ScanOptions(
                min_size=0,
                include_zero=False,
                full_hash=False,
                max_files=max_files,
            ),
        )
        rows: list[list[Any]] = [
            [_relative(entry.path, root_text), entry.size, entry.mtime_ns]
            for entry in entries
        ]
        latest_ns = max((entry.mtime_ns for entry in entries), default=0)
        fingerprint = fingerprint_of(rows, _iso_ns(latest_ns))
        duplicates = metadata_duplicates(
            [(row[0], row[1], row[2], entry.kind) for row, entry in zip(rows, entries)]
        )
        record = {
            "schema": SCHEMA,
            "root": root_text,
            "generated_at": datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "trigger": trigger,
            "duration_sec": round(time.monotonic() - scan_started, 3),
            "fingerprint": fingerprint,
            "duplicates": duplicates,
            "entries": rows,
            "skipped": skipped,
            "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        }
        path = record_path(state, root_text)
        _atomic_json(path, record)

        delta = _delta(previous, rows)
        change = history.append_change(
            state,
            {
                "root": root_text,
                "trigger": trigger,
                "fingerprint": fingerprint["tree_digest"],
                "files": fingerprint["file_count"],
                "bytes": fingerprint["bytes"],
                "duration_sec": record["duration_sec"],
                "history_file": str(history.changes_path(state)),
                **delta,
                "record_path": str(path),
            },
        )
        results.append(
            {
                "root": root_text,
                "record_path": str(path),
                "generated_at": record["generated_at"],
                "fingerprint": fingerprint,
                "duplicates": duplicates,
                "delta": {key: delta[key] for key in ("added", "removed", "changed")},
                "changed": bool(delta["added"] or delta["removed"] or delta["changed"]),
                "history_id": change["id"],
                "warnings": warnings,
            }
        )

    _write_index(state, results)
    return {
        "ok": True,
        "command": "inventory",
        "mode": "update",
        "schema": SCHEMA,
        "state_dir": str(state),
        "trigger": trigger,
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "roots": results,
        "summary": {
            "roots": len(results),
            "files": sum(item["fingerprint"]["file_count"] for item in results),
            "bytes": sum(item["fingerprint"]["bytes"] for item in results),
            "changed_roots": sum(1 for item in results if item["changed"]),
            "elapsed_sec": round(time.monotonic() - started, 3),
        },
        "safety": {
            "target_writes": [],
            "state_writes": [str(state)],
            "note": "対象フォルダは読み取りのみ。記録は状態ディレクトリへ書きます。",
        },
    }


def _delta(previous: dict[str, Any] | None, rows: list[list[Any]]) -> dict[str, Any]:
    current = {str(row[0]): (int(row[1]), int(row[2])) for row in rows}
    if not previous or not isinstance(previous.get("entries"), list):
        return {
            "added": len(current),
            "removed": 0,
            "changed": 0,
            "unchanged": 0,
            "sample_added": sorted(current)[:20],
            "sample_removed": [],
            "sample_changed": [],
            "delta": {"initial": True},
        }
    before = {
        str(row[0]): (int(row[1]), int(row[2]))
        for row in previous["entries"]
        if isinstance(row, list) and len(row) >= 3
    }
    diff = history.diff_entries(before, current)
    return {**diff, "delta": {"initial": False}}


def _write_index(state: Path, results: list[dict[str, Any]]) -> None:
    index_path = inventory_dir(state) / INDEX_NAME
    existing = {}
    if index_path.exists():
        try:
            existing = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}
    roots = existing.get("roots") if isinstance(existing, dict) else None
    index = {
        "schema": SCHEMA,
        "updated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "roots": dict(roots or {}),
    }
    for item in results:
        index["roots"][item["root"]] = {
            "generated_at": item["generated_at"],
            "record_path": item["record_path"],
            "file_count": item["fingerprint"]["file_count"],
            "bytes": item["fingerprint"]["bytes"],
            "tree_digest": item["fingerprint"]["tree_digest"],
            "candidate_files": item["duplicates"]["candidate_files"],
            "candidate_bytes": item["duplicates"]["candidate_bytes"],
        }
    _atomic_json(index_path, index)


def status(
    state_dir: str | os.PathLike[str] | None = None,
    interval_hours: float = 24.0,
) -> dict[str, Any]:
    """Report recorded roots and whether a refresh is due (read-only)."""
    state = resolve_state_dir(state_dir, create=False)
    records = load_all(state)
    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for record in records:
        generated = str(record.get("generated_at") or "")
        age_hours: float | None = None
        try:
            stamp = datetime.fromisoformat(generated.replace("Z", "+00:00"))
            age_hours = round((now - stamp).total_seconds() / 3600, 2)
        except ValueError:
            pass
        items.append(
            {
                "root": record.get("root"),
                "generated_at": generated,
                "age_hours": age_hours,
                "stale": age_hours is None or age_hours > interval_hours,
                "trigger": record.get("trigger"),
                "files": (record.get("fingerprint") or {}).get("file_count"),
                "bytes": (record.get("fingerprint") or {}).get("bytes"),
                "duplicates": record.get("duplicates"),
            }
        )
    return {
        "ok": True,
        "command": "inventory",
        "mode": "status",
        "schema": SCHEMA,
        "state_dir": str(state),
        "interval_hours": interval_hours,
        "records": sorted(items, key=lambda item: str(item["root"])),
        "due": [item["root"] for item in items if item["stale"]],
        "history": history.history_summary(state),
    }


def show(
    state_dir: str | os.PathLike[str] | None = None,
    root: str | None = None,
    include_files: bool = False,
    limit_files: int = 1000,
) -> dict[str, Any]:
    """Read the pre-recorded inventory (read-only; no scan)."""
    state = resolve_state_dir(state_dir, create=False)
    if root:
        records = [load_record(state, root)]
        records = [record for record in records if record]
        if not records:
            raise InventoryError(f"記録がありません: {root}（先に inventory update）")
    else:
        records = load_all(state)
    output = []
    for record in records:
        item = {
            "root": record.get("root"),
            "generated_at": record.get("generated_at"),
            "trigger": record.get("trigger"),
            "fingerprint": record.get("fingerprint"),
            "duplicates": record.get("duplicates"),
            "entries": len(record.get("entries") or []),
        }
        if include_files:
            item["files"] = [
                {
                    "path": os.path.join(str(record.get("root")), row[0]),
                    "size": row[1],
                    "mtime_ns": row[2],
                }
                for row in (record.get("entries") or [])[:limit_files]
            ]
        output.append(item)
    return {
        "ok": True,
        "command": "inventory",
        "mode": "show",
        "schema": SCHEMA,
        "state_dir": str(state),
        "records": output,
        "count": len(output),
    }


def candidate_preview(
    state_dir: str | os.PathLike[str] | None = None,
    root: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Metadata-only duplicate preview from a recorded inventory (no scan)."""
    state = resolve_state_dir(state_dir, create=False)
    records = load_all(state)
    if root:
        records = [record for record in records if record.get("root") == root]
    rows: list[dict[str, Any]] = []
    for record in records:
        entries = record.get("entries") or []
        buckets: dict[tuple[str, int], list[list[Any]]] = {}
        for entry in entries:
            if not isinstance(entry, list) or len(entry) < 3:
                continue
            name = os.path.basename(str(entry[0])).casefold()
            buckets.setdefault((name, int(entry[1])), []).append(entry)
        for (_, size), members in buckets.items():
            if len(members) < 2:
                continue
            members = sorted(
                members,
                key=lambda row: (
                    keeper_score(os.path.join(str(record.get("root")), str(row[0]))),
                    int(row[2]),
                    str(row[0]),
                ),
            )
            rows.append(
                {
                    "root": record.get("root"),
                    "name": os.path.basename(str(members[0][0])),
                    "size": size,
                    "copies": len(members),
                    "keeper": os.path.join(str(record.get("root")), str(members[0][0])),
                    "candidates": [
                        os.path.join(str(record.get("root")), str(row[0]))
                        for row in members[1:]
                    ],
                    "reclaim_bytes": size * (len(members) - 1),
                }
            )
    rows.sort(key=lambda item: (-item["reclaim_bytes"], item["name"].casefold()))
    return {
        "ok": True,
        "command": "inventory",
        "mode": "candidates",
        "schema": SCHEMA,
        "state_dir": str(state),
        "count": len(rows),
        "candidates": rows[:limit],
        "note": "メタデータのみの下見です。削除にはフルハッシュ照合と承認が必要です。",
    }
