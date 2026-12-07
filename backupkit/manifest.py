"""Backup manifests, destination judgment, and atomic state files.

Destination layout:
    <dest>\\<destination_subdir>\\<serial>_<label>\\files\\...
    <dest>\\<destination_subdir>\\<serial>_<label>\\backup-manifest.json
    <dest>\\<destination_subdir>\\<serial>_<label>\\backup-state.json
    <dest>\\<destination_subdir>\\<serial>_<label>\\logs\\

The manifest is written only after a successful copy. A missing manifest with
existing files means a partial/interrupted backup, not a complete one.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import APP_NAME, IDENTITY, __version__
from .drives import EXCLUDED_DIR_NAMES, Volume
from .fingerprint import Fingerprint

SCHEMA = "backupkit.manifest/v1"
MANIFEST_NAME = "backup-manifest.json"
STATE_NAME = "backup-state.json"
PAYLOAD_DIR = "files"
LOG_DIR = "logs"

STATUS_JA = {
    "complete": "済",
    "partial": "部分",
    "missing": "未",
    "unknown": "不明",
}

_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ManifestError(RuntimeError):
    """Raised when a manifest cannot be written or is structurally invalid."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def safe_label(label: str) -> str:
    cleaned = _INVALID_NAME.sub("_", label or "").strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "volume"
    return cleaned[:40]


def backup_dir(dest_root: str | os.PathLike[str], volume: Volume, subdir: str) -> Path:
    root = Path(dest_root)
    return root / subdir / f"{volume.serial.upper()}_{safe_label(volume.label)}"


def payload_dir(backup_path: str | os.PathLike[str]) -> Path:
    return Path(backup_path) / PAYLOAD_DIR


def read_manifest(backup_path: str | os.PathLike[str]) -> tuple[dict | None, str | None]:
    path = Path(backup_path) / MANIFEST_NAME
    if not path.exists():
        return None, "manifest_missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        return None, f"manifest_unreadable: {exc}"
    except json.JSONDecodeError as exc:
        return None, f"manifest_invalid_json: {exc}"
    if not isinstance(data, dict):
        return None, "manifest_not_object"
    if data.get("schema") != SCHEMA:
        return None, f"manifest_schema_mismatch: {data.get('schema')!r}"
    return data, None


def read_state(backup_path: str | os.PathLike[str]) -> dict | None:
    path = Path(backup_path) / STATE_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ManifestError(f"書き込みに失敗しました: {path}: {exc}") from exc


def write_manifest(backup_path: str | os.PathLike[str], manifest: dict[str, Any]) -> Path:
    target = Path(backup_path) / MANIFEST_NAME
    _atomic_json(target, manifest)
    return target


def write_state(
    backup_path: str | os.PathLike[str],
    status: str,
    *,
    message: str = "",
    detail: dict[str, Any] | None = None,
) -> Path:
    target = Path(backup_path) / STATE_NAME
    data: dict[str, Any] = {
        "schema": "backupkit.state/v1",
        "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        "status": status,
        "updated_at": utc_now(),
    }
    if message:
        data["message"] = message
    if detail:
        data["detail"] = detail
    _atomic_json(target, data)
    return target


def _fingerprint_equal(a: Fingerprint, b: Fingerprint) -> bool:
    if a.key and b.key and a.key == b.key:
        return True
    return (
        a.volume_serial == b.volume_serial
        and a.volume_label == b.volume_label
        and a.total_bytes == b.total_bytes
        and a.file_count == b.file_count
        and a.latest_mtime == b.latest_mtime
    )


def judge_status(
    backup_path: str | os.PathLike[str],
    current: Fingerprint | None = None,
) -> dict[str, Any]:
    """Scan the destination and return 済 / 部分 / 未 (plus an ASCII status).

    - no backup dir / empty dir -> missing / 未
    - files but no valid manifest -> partial / 部分 (interrupted)
    - valid manifest whose fingerprint equals current -> complete / 済
    - valid manifest whose fingerprint differs -> partial / 部分 (差分あり)
    - manifest exists but current fingerprint was not computed -> unknown / 不明
    """
    path = Path(backup_path)
    result: dict[str, Any] = {
        "status": "missing",
        "verdict": STATUS_JA["missing"],
        "backup_dir": str(path),
        "manifest_path": str(path / MANIFEST_NAME),
        "manifest_present": False,
        "reason": "backup_dir_missing",
        "stored_fingerprint": None,
        "current_fingerprint": current.to_dict() if current else None,
    }
    if not path.exists() or not path.is_dir():
        return result

    try:
        with os.scandir(path) as scan:
            entries = list(scan)
    except OSError as exc:
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason=f"destination_unreadable: {exc}",
        )
        return result
    if not entries:
        result["reason"] = "backup_dir_empty"
        return result

    manifest, error = read_manifest(path)
    state = read_state(path)
    if manifest is None:
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason=error or "manifest_missing",
            manifest_present=(path / MANIFEST_NAME).exists(),
        )
        return result

    stored_raw = manifest.get("fingerprint")
    try:
        stored = Fingerprint.from_dict(stored_raw) if isinstance(stored_raw, dict) else None
    except (TypeError, ValueError) as exc:
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason=f"stored_fingerprint_invalid: {exc}",
            manifest_present=True,
        )
        return result

    result.update(
        manifest_present=True,
        stored_fingerprint=stored.to_dict() if stored else None,
        manifest_updated_at=manifest.get("updated_at"),
        manifest_status=manifest.get("status"),
    )

    if state and state.get("status") in ("in_progress", "running", "failed"):
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason=f"state_{state.get('status')}",
        )
        return result

    if stored is None:
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason="stored_fingerprint_missing",
        )
        return result

    if not payload_dir(path).exists():
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason="payload_missing",
        )
        return result

    if current is None:
        result.update(
            status="unknown",
            verdict=STATUS_JA["unknown"],
            reason="current_fingerprint_not_computed",
        )
        return result

    if manifest.get("status") != "complete":
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason="manifest_not_complete",
        )
        return result

    if _fingerprint_equal(stored, current):
        result.update(
            status="complete",
            verdict=STATUS_JA["complete"],
            reason="fingerprint_match",
        )
    else:
        result.update(
            status="partial",
            verdict=STATUS_JA["partial"],
            reason="fingerprint_changed",
        )
    return result


def build_manifest(
    volume: Volume,
    fingerprint: Fingerprint,
    dest_root: str | os.PathLike[str],
    backup_path: str | os.PathLike[str],
    stats: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    now = utc_now()
    return {
        "schema": SCHEMA,
        "tool": {
            "name": APP_NAME,
            "version": __version__,
            "identity": IDENTITY,
        },
        "created_at": created_at or now,
        "updated_at": now,
        "status": "complete",
        "source": {
            **volume.to_dict(),
            "folders": list(fingerprint.sources),
            "excluded_dir_names": sorted(EXCLUDED_DIR_NAMES),
        },
        "fingerprint": fingerprint.to_dict(),
        "destination": {
            "root": str(dest_root),
            "backup_dir": str(backup_path),
            "payload": PAYLOAD_DIR,
        },
        "stats": stats or {},
    }
