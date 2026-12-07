"""Planning, safety checks, and robocopy execution."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import Config
from .drives import CameraInfo, Volume, detect_camera
from .fingerprint import Fingerprint, compute_fingerprint
from .manifest import (
    LOG_DIR,
    MANIFEST_NAME,
    PAYLOAD_DIR,
    backup_dir,
    build_manifest,
    judge_status,
    read_manifest,
    safe_label,
    utc_now,
    write_manifest,
    write_state,
)


class BackupError(RuntimeError):
    """A user-facing, non-fatal error (bad path, disconnected drive, ...)."""


class UnsafePathError(BackupError):
    """Raised when a source/destination combination could recurse or is banned."""


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    try:
        return os.path.commonpath([_norm(child), _norm(parent)]) == _norm(parent)
    except ValueError:
        return False


def normalize_abs(value: str | os.PathLike[str]) -> Path:
    text = os.path.expandvars(str(value)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text:
        raise BackupError("パスが空です。")
    return Path(os.path.abspath(os.path.expanduser(text)))


def drive_letter(value: str | os.PathLike[str]) -> str:
    text = str(value).strip().rstrip(":\\/").upper()
    if len(text) == 1 and "A" <= text <= "Z":
        return text
    path = Path(str(value))
    drive = path.drive
    if len(drive) == 2 and drive[1] == ":":
        return drive[0].upper()
    raise BackupError(f"ドライブ文字を判定できません: {value!r}")


def resolve_destination(config: Config, dest: str | None = None) -> Path:
    path = normalize_abs(dest or config.default_destination)
    letter = drive_letter(path)
    if letter in config.excluded_drives:
        raise UnsafePathError(f"保存先にできないドライブです: {letter}:")
    drive_root = Path(f"{letter}:\\")
    if not drive_root.exists():
        raise BackupError(f"保存先ドライブが接続されていません: {letter}:")
    if path.exists() and not path.is_dir():
        raise BackupError(f"保存先がフォルダではありません: {path}")
    return path


def _volume_for_letter(volumes: Iterable[Volume], letter: str) -> Volume:
    for volume in volumes:
        if volume.letter == letter:
            return volume
    raise BackupError(f"ドライブ {letter}: は接続されていません。")


def _normalize_drive_arg(value: str) -> str:
    return drive_letter(value)


@dataclass(frozen=True)
class SourceSelection:
    volume: Volume
    folders: tuple[Path, ...]
    camera: CameraInfo
    auto: bool
    reason: str
    alternatives: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "volume": self.volume.to_dict(),
            "folders": [str(p) for p in self.folders],
            "camera": self.camera.to_dict(),
            "auto": self.auto,
            "reason": self.reason,
            "alternatives": list(self.alternatives),
        }


def resolve_sources(
    volumes: list[Volume],
    config: Config,
    drive: str | None = None,
    sources: Iterable[str] | None = None,
    avoid_drives: Iterable[str] = (),
) -> SourceSelection:
    """Resolve explicit --source paths, --drive, or a safe automatic source."""
    explicit_sources = [str(s) for s in (sources or []) if str(s).strip()]

    if explicit_sources:
        paths = [normalize_abs(s) for s in explicit_sources]
        letters = {drive_letter(p) for p in paths}
        if len(letters) != 1:
            raise BackupError("--source は同じドライブ内で指定してください。")
        letter = letters.pop()
        if letter in config.excluded_drives:
            raise UnsafePathError(f"ソースにできないドライブです: {letter}:")
        volume = _volume_for_letter(volumes, letter)
        for path in paths:
            if not path.exists() or not path.is_dir():
                raise BackupError(f"ソースフォルダがありません: {path}")
        folders = tuple(sorted({Path(os.path.normpath(str(p))) for p in paths}))
        camera = CameraInfo(
            is_camera=True,
            folders=tuple(str(p) for p in folders),
            reasons=("明示指定",),
            markers_found=(),
            extension_hits={},
            sampled_files=0,
        )
        return SourceSelection(
            volume=volume,
            folders=folders,
            camera=camera,
            auto=False,
            reason="明示指定",
        )

    if drive:
        letter = _normalize_drive_arg(drive)
        if letter in config.excluded_drives:
            raise UnsafePathError(f"ソースにできないドライブです: {letter}:")
        volume = _volume_for_letter(volumes, letter)
        camera = detect_camera(
            volume,
            config.camera_presets,
            config.camera_markers,
            config.camera_extensions,
        )
        folders = tuple(Path(p) for p in camera.folders)
        reason = "ドライブ内のカメラフォルダ"
        if not folders:
            folders = (Path(volume.root),)
            reason = "カメラ判定なし: ドライブ全体を明示指定として使用"
        return SourceSelection(
            volume=volume,
            folders=folders,
            camera=camera,
            auto=False,
            reason=reason,
        )

    avoid = {str(x).upper().rstrip(":\\/") for x in avoid_drives}
    candidates: list[tuple[Volume, CameraInfo]] = []
    fallback: list[tuple[Volume, CameraInfo]] = []
    for volume in volumes:
        if volume.letter in config.excluded_drives:
            continue
        camera = detect_camera(
            volume,
            config.camera_presets,
            config.camera_markers,
            config.camera_extensions,
        )
        if not camera.is_camera:
            continue
        if volume.letter in avoid:
            fallback.append((volume, camera))
        else:
            candidates.append((volume, camera))

    if not candidates and fallback:
        candidates = fallback
    if not candidates:
        raise BackupError(
            "カメラ候補が見つかりません。--drive か --source で指定してください。"
        )

    candidates.sort(key=lambda item: (not item[0].is_usb, item[0].letter))
    selected_volume, selected_camera = candidates[0]
    alternatives = tuple(
        {
            "letter": v.letter,
            "label": v.label,
            "is_usb": v.is_usb,
            "folders": list(c.folders),
        }
        for v, c in candidates[1:]
    )
    folders = tuple(Path(p) for p in selected_camera.folders)
    if not folders:
        folders = (Path(selected_volume.root),)
    reason = (
        f"自動選択: {'USB' if selected_volume.is_usb else '内蔵/その他'} "
        f"カメラドライブ {selected_volume.letter}:"
    )
    return SourceSelection(
        volume=selected_volume,
        folders=folders,
        camera=selected_camera,
        auto=True,
        reason=reason,
        alternatives=alternatives,
    )


@dataclass(frozen=True)
class PlanItem:
    source: str
    target: str
    file_count: int
    bytes: int
    latest_mtime: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "file_count": self.file_count,
            "bytes": self.bytes,
            "latest_mtime": self.latest_mtime,
        }


def _target_label(source: Path, volume: Volume) -> str:
    try:
        rel = os.path.relpath(str(source), volume.root)
    except ValueError:
        rel = source.name
    if rel in (".", ""):
        return f"root_{volume.letter}"
    parts = [safe_label(part) for part in Path(rel).parts if part not in ("", ".")]
    return str(Path(*parts)) if parts else f"root_{volume.letter}"


def _robocopy_executable() -> str:
    found = shutil.which("robocopy")
    if found:
        return found
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(system_root) / "System32" / "robocopy.exe"
    if candidate.exists():
        return str(candidate)
    return "robocopy"


def build_command(
    source: str | os.PathLike[str],
    target: str | os.PathLike[str],
    config: Config,
    log_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Build a shell=False robocopy argv, with no delete/purge flags."""
    command = [
        _robocopy_executable(),
        str(source),
        str(target),
        *config.robocopy_args,
        "/XD",
        "$RECYCLE.BIN",
        "System Volume Information",
    ]
    if log_path is not None:
        command.append(f"/LOG+:{log_path}")
    return command


@dataclass(frozen=True)
class Plan:
    selection: SourceSelection
    dest_root: Path
    dest_dir: Path
    fingerprint: Fingerprint
    status: dict[str, Any]
    items: tuple[PlanItem, ...]
    warnings: tuple[str, ...]
    generated_at: str

    @property
    def action(self) -> str:
        if self.status.get("status") == "complete":
            return "skip"
        if self.status.get("status") == "missing":
            return "create"
        return "update"

    @property
    def action_ja(self) -> str:
        return {
            "skip": "済（コピー不要）",
            "create": "新規バックアップ",
            "update": "差分更新",
        }.get(self.action, self.action)

    @property
    def exit_code(self) -> int:
        return 0 if self.action == "skip" else 2

    def commands(self, config: Config, log_dir: str | os.PathLike[str] | None = None) -> list[list[str]]:
        commands = []
        for index, item in enumerate(self.items):
            log_path = None
            if log_dir is not None:
                log_path = Path(log_dir) / f"robocopy-{index + 1:02d}.log"
            commands.append(build_command(item.source, item.target, config, log_path))
        return commands

    def to_dict(self, config: Config) -> dict[str, Any]:
        total_files = sum(item.file_count for item in self.items)
        total_bytes = sum(item.bytes for item in self.items)
        return {
            "ok": True,
            "command": "plan",
            "generated_at": self.generated_at,
            "action": self.action,
            "action_ja": self.action_ja,
            "source": self.selection.to_dict(),
            "fingerprint": self.fingerprint.to_dict(),
            "destination": {
                "root": str(self.dest_root),
                "backup_dir": str(self.dest_dir),
                "payload_dir": str(self.dest_dir / PAYLOAD_DIR),
                "manifest_path": str(self.dest_dir / MANIFEST_NAME),
                **self.status,
            },
            "items": [item.to_dict() for item in self.items],
            "totals": {
                "file_count": total_files,
                "bytes": total_bytes,
            },
            "warnings": list(self.warnings),
            "commands": self.commands(config),
            "exit_code": self.exit_code,
        }


def _free_bytes(path: Path) -> int | None:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return None


def build_plan(
    selection: SourceSelection,
    dest_root: Path,
    config: Config,
    cancel: threading.Event | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> Plan:
    volume = selection.volume
    folders = [str(p) for p in selection.folders]
    fingerprint = compute_fingerprint(
        volume, folders, progress=progress, cancel=cancel
    )
    dest_dir = backup_dir(dest_root, volume, config.destination_subdir)
    status = judge_status(dest_dir, fingerprint)

    for folder in selection.folders:
        if _is_within(dest_dir, folder):
            raise UnsafePathError(
                f"保存先がソース内に入っています（再帰コピー防止）: {dest_dir} in {folder}"
            )
        if _is_within(folder, dest_dir):
            raise UnsafePathError(
                f"ソースが保存先の中にあります: {folder} in {dest_dir}"
            )

    scope_map = {_norm(s.path): s for s in fingerprint.scopes}
    items: list[PlanItem] = []
    for folder in selection.folders:
        label = _target_label(folder, volume)
        target = dest_dir / PAYLOAD_DIR / label
        scope = scope_map.get(_norm(folder))
        items.append(
            PlanItem(
                source=str(folder),
                target=str(target),
                file_count=scope.file_count if scope else 0,
                bytes=scope.bytes if scope else 0,
                latest_mtime=scope.latest_mtime if scope else "",
            )
        )

    warnings: list[str] = []
    reason = status.get("reason")
    if status["status"] == "partial":
        if reason == "manifest_missing":
            warnings.append(
                "保存先にマニフェストがありません。中断されたバックアップとして部分と判定しました。"
            )
        elif reason == "fingerprint_changed":
            warnings.append(
                "前回のマニフェストと現在のソース指紋が異なります。差分のみコピーします。"
            )
        else:
            warnings.append(f"部分バックアップ: {reason}")
    free = _free_bytes(dest_root)
    if free is not None and fingerprint.source_bytes > free:
        warnings.append(
            "ソース合計が保存先の空き容量を超えています。robocopy は差分のみコピーしますが、"
            "新規時は容量不足に注意してください。"
        )
    if drive_letter(dest_root) == volume.letter:
        warnings.append(
            "保存先とソースが同じドライブです。同じ物理ディスクへのバックアップは耐障害性がありません。"
        )

    return Plan(
        selection=selection,
        dest_root=dest_root,
        dest_dir=dest_dir,
        fingerprint=fingerprint,
        status=status,
        items=tuple(items),
        warnings=tuple(warnings),
        generated_at=utc_now(),
    )


def _tail(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return "...\n" + text[-limit:]


def execute_plan(
    plan: Plan,
    config: Config,
    cancel: threading.Event | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    """Run robocopy for a plan. No file is ever deleted by backupkit."""
    if cancel is not None and cancel.is_set():
        raise BackupError("キャンセルされました。")
    if plan.action == "skip":
        return {
            "ok": True,
            "skipped": True,
            "action": plan.action,
            "message": "既に完了済みのためコピーしません。",
            "exit_code": 0,
            "status_after": plan.status,
        }

    if os.name != "nt":
        raise BackupError("robocopy は Windows でのみ利用できます。")

    started = time.monotonic()
    log_dir = plan.dest_dir / LOG_DIR
    plan.dest_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    existing, _ = read_manifest(plan.dest_dir)
    created_at = existing.get("created_at") if isinstance(existing, dict) else None

    write_state(
        plan.dest_dir,
        "in_progress",
        message="robocopy 実行中",
        detail={"source": str(plan.selection.volume.root), "folders": [str(p) for p in plan.selection.folders]},
    )

    runs: list[dict[str, Any]] = []
    try:
        for index, item in enumerate(plan.items):
            if cancel is not None and cancel.is_set():
                raise BackupError("キャンセルされました。")
            if progress is not None:
                progress("copy", index, len(plan.items))
            log_path = log_dir / f"robocopy-{index + 1:02d}.log"
            command = build_command(item.source, item.target, config, log_path)
            completed = subprocess.run(
                command,
                shell=False,
                capture_output=True,
                text=True,
                encoding="cp932",
                errors="replace",
                check=False,
            )
            runs.append(
                {
                    "source": item.source,
                    "target": item.target,
                    "exit_code": completed.returncode,
                    "ok": completed.returncode < 8,
                    "log": str(log_path),
                    "stdout_tail": _tail(completed.stdout or ""),
                    "stderr_tail": _tail(completed.stderr or ""),
                }
            )
            if progress is not None:
                progress("copy", index + 1, len(plan.items))
            if completed.returncode >= 8:
                break
    except Exception as exc:  # noqa: BLE001 - surfaced to CLI/UI as a job error
        write_state(plan.dest_dir, "failed", message=str(exc))
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"robocopy 起動/実行に失敗しました: {exc}",
            "runs": runs,
        }

    duration = round(time.monotonic() - started, 3)
    failed = [r for r in runs if not r["ok"]]
    if failed:
        write_state(
            plan.dest_dir,
            "failed",
            message="robocopy が失敗しました",
            detail={"runs": runs},
        )
        return {
            "ok": False,
            "exit_code": 1,
            "error": "robocopy が致命的なエラーを返しました（終了コード 8 以上）。",
            "duration_sec": duration,
            "runs": runs,
            "status_after": judge_status(plan.dest_dir, plan.fingerprint),
        }

    stats = {
        "duration_sec": duration,
        "file_count": plan.fingerprint.file_count,
        "source_bytes": plan.fingerprint.source_bytes,
        "robocopy_exit_codes": [r["exit_code"] for r in runs],
        "finished_at": utc_now(),
    }
    manifest = build_manifest(
        plan.selection.volume,
        plan.fingerprint,
        plan.dest_root,
        plan.dest_dir,
        stats=stats,
        created_at=created_at,
    )
    manifest_path = write_manifest(plan.dest_dir, manifest)
    write_state(plan.dest_dir, "complete", message="manifest 更新済み")
    after = judge_status(plan.dest_dir, plan.fingerprint)
    return {
        "ok": True if after.get("status") == "complete" else False,
        "exit_code": 0 if after.get("status") == "complete" else 1,
        "duration_sec": duration,
        "runs": runs,
        "manifest_path": str(manifest_path),
        "status_after": after,
    }


def run_plan(
    plan: Plan,
    config: Config,
    dry_run: bool = False,
    cancel: threading.Event | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    if dry_run:
        if cancel is not None and cancel.is_set():
            raise BackupError("キャンセルされました。")
        commands = plan.commands(config)
        return {
            "ok": True,
            "dry_run": True,
            "action": plan.action,
            "action_ja": plan.action_ja,
            "exit_code": plan.exit_code,
            "commands": commands,
            "would_copy": plan.action != "skip",
            "plan": plan.to_dict(config),
        }
    return execute_plan(plan, config, cancel=cancel, progress=progress)
