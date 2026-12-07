"""Shared operations used by both the CLI and the local web UI."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import Config
from . import dedup
from .drives import detect_camera, enumerate_volumes
from .fingerprint import compute_fingerprint
from .manifest import backup_dir, judge_status, utc_now
from .planner import (
    BackupError,
    build_plan,
    normalize_abs,
    resolve_destination,
    resolve_sources,
    run_plan,
)


def _destination_letters(config: Config, dest_root: Path) -> set[str]:
    letters = {
        str(Path(p).drive)[0].upper()
        for p in config.destination_roots
        if len(Path(p).drive) == 2
    }
    letters.add(str(dest_root.drive)[0].upper())
    return letters


def scan(
    config: Config,
    dest: str | None = None,
    fingerprint: bool = False,
    drive: str | None = None,
    sources: Iterable[str] | None = None,
    cancel: threading.Event | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Quick volume scan; optionally compute one exact fingerprint/status."""
    volumes = enumerate_volumes(config.excluded_drives)
    dest_path = normalize_abs(dest or config.default_destination)
    dest_error: str | None = None
    try:
        dest_root = resolve_destination(config, str(dest_path))
    except BackupError as exc:
        dest_root = dest_path
        dest_error = str(exc)

    selected = None
    selected_fp = None
    if fingerprint or drive or sources:
        avoid = _destination_letters(config, dest_root)
        selected = resolve_sources(
            volumes,
            config,
            drive=drive,
            sources=sources,
            avoid_drives=avoid,
        )
        if fingerprint:
            selected_fp = compute_fingerprint(
                selected.volume,
                [str(p) for p in selected.folders],
                progress=progress,
                cancel=cancel,
            )

    camera_by_letter = {}
    if selected is not None:
        camera_by_letter[selected.volume.letter] = selected.camera

    rows: list[dict[str, Any]] = []
    for volume in volumes:
        camera = camera_by_letter.get(volume.letter)
        if camera is None:
            camera = detect_camera(
                volume,
                config.camera_presets,
                config.camera_markers,
                config.camera_extensions,
            )
        backup_path = backup_dir(dest_root, volume, config.destination_subdir)
        if dest_error:
            status = {
                "status": "unknown",
                "verdict": "不明",
                "reason": "destination_unavailable",
                "backup_dir": str(backup_path),
                "manifest_present": False,
                "stored_fingerprint": None,
                "current_fingerprint": None,
            }
        else:
            current = (
                selected_fp
                if selected is not None and selected.volume.letter == volume.letter
                else None
            )
            status = judge_status(backup_path, current)
        rows.append(
            {
                **volume.to_dict(),
                "camera": camera.to_dict(),
                "backup": status,
            }
        )

    warnings: list[str] = []
    if dest_error:
        warnings.append(dest_error)
    if selected is not None and selected.auto and selected.alternatives:
        warnings.append(
            "自動選択しました。他のカメラ候補: "
            + ", ".join(
                f"{a['letter']}:{a.get('label') or '(no label)'}"
                for a in selected.alternatives
            )
        )

    return {
        "ok": True,
        "command": "scan",
        "generated_at": utc_now(),
        "config": config.to_public_dict(),
        "destination": {
            "root": str(dest_path),
            "available": dest_error is None,
            "error": dest_error,
        },
        "excluded_drives": list(config.excluded_drives),
        "volumes": rows,
        "selected": selected.to_dict() if selected is not None else None,
        "fingerprint": selected_fp.to_dict() if selected_fp is not None else None,
        "warnings": warnings,
    }


def make_plan(
    config: Config,
    dest: str | None = None,
    drive: str | None = None,
    sources: Iterable[str] | None = None,
    cancel: threading.Event | None = None,
    progress: Callable[[int, int], None] | None = None,
):
    volumes = enumerate_volumes(config.excluded_drives)
    dest_root = resolve_destination(config, dest)
    avoid = _destination_letters(config, dest_root)
    selection = resolve_sources(
        volumes,
        config,
        drive=drive,
        sources=sources,
        avoid_drives=avoid,
    )
    return build_plan(
        selection,
        dest_root,
        config,
        cancel=cancel,
        progress=progress,
    )


def run(
    config: Config,
    dest: str | None = None,
    drive: str | None = None,
    sources: Iterable[str] | None = None,
    dry_run: bool = False,
    confirm: bool = False,
    cancel: threading.Event | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    plan = make_plan(
        config,
        dest=dest,
        drive=drive,
        sources=sources,
        cancel=cancel,
    )
    if not dry_run and not confirm:
        raise BackupError("実コピーには confirm（--yes）が必要です。")
    result = run_plan(
        plan,
        config,
        dry_run=dry_run,
        cancel=cancel,
        progress=progress,
    )
    if "plan" not in result:
        result["plan"] = plan.to_dict(config)
    return result


def dedup_scan(
    config: Config,
    roots: Iterable[str],
    options: dedup.ScanOptions | None = None,
    progress: dedup.Progress | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Read-only duplicate detection shared by the CLI and the desktop UI.

    There is no execution counterpart on purpose: backupkit does not delete.
    """
    return dedup.plan_dedup(
        roots,
        options,
        excluded_drives=config.excluded_drives,
        progress=progress,
        cancel=cancel,
    )
