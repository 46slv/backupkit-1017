"""Approval-gated deletion of mirror-verified candidates (phase 2).

`mirror index` proves that ``src`` and ``dst`` files are byte identical.  This
module turns that proof into a controlled deletion workflow:

``mirror plan``
    build an approval CSV / Markdown / JSON plan from ``status == equal`` rows.
    Nothing is deleted, no target file is opened.

``mirror apply``
    dry-run by default; with ``--apply`` it re-verifies every approved file
    immediately before ``os.remove`` and writes one JSONL line per attempt.

``mirror restore-plan``
    list every deleted file with its identical copy on the ``dst`` side plus
    ready-to-run robocopy restoration commands.

Safety invariants
-----------------
* only paths listed in the approval CSV are ever considered;
* only DB rows with ``status == equal`` are eligible;
* path must resolve inside the DB ``src`` root (no ``..`` escapes, no C:/S:);
* immediately before deletion: regular file, not a reparse point, size match,
  mtime within +/-2 s, recomputed src SHA-256 equals the indexed value, dst file
  exists with the indexed size (optionally re-hashed with ``--rehash-dst``);
* ``G:`` / ``J:`` are read only; nothing is written to either target tree;
* an interrupt leaves the already-flushed JSONL lines in place.

Deletion is deliberately confined to this module so the read-only phase-1
module keeps its "no destructive call" guarantee.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import sqlite3
import stat
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import APP_NAME, IDENTITY, __version__
from . import dedup, mirror
from .config import HARD_EXCLUDED_DRIVES

PLAN_SCHEMA = "backupkit.mirror-delete-plan/v1"
LOG_SCHEMA = "backupkit.mirror-delete-log/v1"
DEFAULT_MAX_FILES = 5000
DEFAULT_MAX_BYTES = 100 * 1024**3  # 100 GiB per run
MTIME_TOLERANCE_NS = 2 * 10**9  # +/- 2 seconds
ROBOCOPY_FILES_PER_LINE = 20

APPROVAL_HEADERS = (
    "path",
    "absolute_path",
    "src",
    "src_path",
    "source",
    "パス",
    "絶対パス",
)
RELATIVE_HEADERS = ("relative_path", "rel_path", "相対パス")


class MirrorApplyError(RuntimeError):
    """A mirror plan/apply request is malformed or unsafe as a whole."""


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _size(num: int | float | None) -> str:
    return mirror._size(num)


def _bytes_text(num: int | float | None) -> str:
    if num is None:
        return "-"
    return f"{_size(num)} ({float(num) / 1024**3:,.3f} GiB)"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _absolute(text: str | os.PathLike[str]) -> Path:
    value = os.path.expandvars(str(text)).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return Path(os.path.abspath(os.path.expanduser(value)))


def _banned_drive(path: str | os.PathLike[str], excluded_drives: Iterable[str]) -> bool:
    drive = Path(str(path)).drive
    if len(drive) != 2 or drive[1] != ":":
        return True
    return drive[0].upper() in mirror._banned_drives(excluded_drives)


def _reason_key(reason: str) -> str:
    return reason.split(":", 1)[0].strip() or "unknown"


# --------------------------------------------------------------------- db


@dataclass
class _DbContext:
    db: Path
    conn: sqlite3.Connection
    src: Path
    dst: Path
    run_id: int
    run_status: str


def _open_db(
    db_path: str | os.PathLike[str],
    excluded_drives: Iterable[str],
) -> _DbContext:
    path = _absolute(db_path)
    if not path.is_file():
        raise MirrorApplyError(f"DB がありません: {path}")
    conn = mirror._connect_readonly(path)
    try:
        meta = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM meta")}
        src_text = meta.get("src")
        dst_text = meta.get("dst")
        if not src_text or not dst_text:
            raise MirrorApplyError(
                "DB に src/dst がありません。mirror index の DB を指定してください。"
            )
        src = Path(os.path.normpath(src_text))
        dst = Path(os.path.normpath(dst_text))
        run = conn.execute(
            "SELECT run_id, status FROM runs ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        if run is None:
            raise MirrorApplyError(
                "DB に実行記録がありません。先に mirror index を実行してください。"
            )
    except sqlite3.Error as exc:
        conn.close()
        raise MirrorApplyError(f"DB を読めません: {path}: {exc}") from exc
    except Exception:
        conn.close()
        raise
    if _banned_drive(src, excluded_drives) or _banned_drive(dst, excluded_drives):
        conn.close()
        raise MirrorApplyError(f"src/dst に対象外ドライブが含まれています: {src} / {dst}")
    return _DbContext(
        db=path,
        conn=conn,
        src=src,
        dst=dst,
        run_id=int(run["run_id"]),
        run_status=str(run["status"]),
    )


def _db_row(ctx: _DbContext, rel_key: str) -> sqlite3.Row | None:
    return ctx.conn.execute(
        "SELECT rel_path, kind, status, size, dst_size, src_hash, dst_hash,"
        " src_mtime_ns, dst_mtime_ns, hardlink FROM files"
        " WHERE run_id = ? AND rel_key = ?",
        (ctx.run_id, rel_key),
    ).fetchone()


def _equal_rows(ctx: _DbContext) -> list[sqlite3.Row]:
    return list(
        ctx.conn.execute(
            "SELECT rel_path, size, dst_size, src_hash, dst_hash, src_mtime_ns,"
            " dst_mtime_ns, hardlink FROM files"
            " WHERE run_id = ? AND status = 'equal' AND kind = 'file'"
            " ORDER BY size DESC, rel_path COLLATE NOCASE",
            (ctx.run_id,),
        )
    )


# ----------------------------------------------------------------- helpers


def _resolve_approval_path(raw: str, src_root: Path) -> Path | None:
    text = os.path.expandvars(str(raw)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text:
        return None
    path = Path(text)
    if not path.is_absolute():
        path = src_root / path
    try:
        resolved = Path(os.path.abspath(str(path)))
    except OSError:
        return None
    if not dedup._is_within(resolved, src_root):
        return None
    return resolved


def _rel_from_src(path: Path, src_root: Path) -> str | None:
    try:
        rel = os.path.relpath(str(path), str(src_root))
    except ValueError:
        return None
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return None
    return rel


def _read_csv_rows(path: Path) -> list[list[str]]:
    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "cp932"):
        try:
            with path.open("r", encoding=encoding, newline="") as handle:
                return [row for row in csv.reader(handle)]
        except UnicodeDecodeError as exc:
            last_error = exc
            continue
        except OSError as exc:
            raise MirrorApplyError(f"承認 CSV を読めません: {path}: {exc}") from exc
    raise MirrorApplyError(f"承認 CSV の文字コードを判定できません: {path}: {last_error}")


def load_approval(path: str | os.PathLike[str]) -> list[str]:
    """Read the approved paths. Only the path column matters.

    The CSV written by ``mirror plan`` (header ``path``) is accepted as-is.
    A headerless CSV uses its first column. A ``relative_path`` header is
    resolved against the DB src root later.
    """
    target = _absolute(path)
    if not target.is_file():
        raise MirrorApplyError(f"承認 CSV がありません: {target}")
    rows = _read_csv_rows(target)
    if not rows:
        return []
    header = [cell.strip().casefold() for cell in rows[0]]
    index: int | None = None
    for name in APPROVAL_HEADERS:
        if name.casefold() in header:
            index = header.index(name.casefold())
            break
    if index is None:
        for name in RELATIVE_HEADERS:
            if name.casefold() in header:
                index = header.index(name.casefold())
                break
    if index is None:
        # No recognisable header: treat every row (including the first) as data.
        return [row[0].strip() for row in rows if row and row[0].strip()]
    paths: list[str] = []
    for row in rows[1:]:
        if index >= len(row):
            continue
        value = row[index].strip()
        if value:
            paths.append(value)
    return paths


# -------------------------------------------------------------------- plan


def plan_mirror(
    db: str | os.PathLike[str],
    out: str | os.PathLike[str],
    *,
    top: str | None = None,
    limit_files: int | None = None,
    limit_bytes: int | None = None,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> dict[str, Any]:
    """Write an approval CSV / Markdown / JSON plan for equal files."""
    if limit_files is not None and limit_files < 1:
        raise MirrorApplyError("--limit-files は 1 以上にしてください。")
    if limit_bytes is not None and limit_bytes < 1:
        raise MirrorApplyError("--limit-bytes は 1 以上にしてください。")
    ctx = _open_db(db, excluded_drives)
    try:
        out_path = mirror._validate_output_dir(
            out, [str(ctx.src), str(ctx.dst)], excluded_drives
        )
        out_path.mkdir(parents=True, exist_ok=True)
        rows = _equal_rows(ctx)
        top_key = top.strip().casefold() if top and top.strip() else None
        selected = [
            row
            for row in rows
            if top_key is None
            or mirror._top_of(str(row["rel_path"])).casefold() == top_key
            or (
                top_key in ("(root)", "root", "")
                and os.sep not in str(row["rel_path"])
                and "/" not in str(row["rel_path"])
            )
        ]
        available_files = len(selected)
        available_bytes = sum(int(row["size"]) for row in selected)

        planned: list[sqlite3.Row] = []
        planned_bytes = 0
        for row in selected:
            size = int(row["size"])
            if limit_files is not None and len(planned) >= limit_files:
                break
            if limit_bytes is not None and planned_bytes + size > limit_bytes:
                break
            planned.append(row)
            planned_bytes += size

        folders: dict[str, dict[str, Any]] = {}
        for row in planned:
            folder = mirror._top_of(str(row["rel_path"]))
            bucket = folders.setdefault(folder, {"folder": folder, "files": 0, "bytes": 0})
            bucket["files"] += 1
            bucket["bytes"] += int(row["size"])
        folder_rows = sorted(
            folders.values(), key=lambda item: (-item["bytes"], item["folder"].casefold())
        )

        approval_csv = out_path / "approval.csv"
        with approval_csv.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["path", "size", "sha256_d", "sha256_g", "dst_path"])
            for row in planned:
                rel = str(row["rel_path"])
                writer.writerow(
                    [
                        str(ctx.src / rel),
                        int(row["size"]),
                        row["src_hash"] or "",
                        row["dst_hash"] or "",
                        str(ctx.dst / rel),
                    ]
                )

        plan_md = out_path / "plan.md"
        plan_md.write_text(
            _render_plan_md(
                ctx,
                planned,
                planned_bytes,
                available_files,
                available_bytes,
                folder_rows,
                top,
                limit_files,
                limit_bytes,
                out_path,
                approval_csv,
            ),
            encoding="utf-8",
        )

        plan_json = out_path / "plan.json"
        payload = {
            "ok": True,
            "command": "mirror",
            "mode": "plan",
            "schema": PLAN_SCHEMA,
            "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
            "generated_at": _now_iso(),
            "src": str(ctx.src),
            "dst": str(ctx.dst),
            "db": str(ctx.db),
            "run": {"run_id": ctx.run_id, "status": ctx.run_status},
            "filter": {"top": top},
            "limits": {"limit_files": limit_files, "limit_bytes": limit_bytes},
            "summary": {
                "available_files": available_files,
                "available_bytes": available_bytes,
                "files": len(planned),
                "bytes": planned_bytes,
                "folders": folder_rows,
                "delete_implemented": True,
            },
            "approval_csv": str(approval_csv),
            "plan_md": str(plan_md),
            "plan_json": str(plan_json),
            "safety": {
                "nothing_deleted": True,
                "approval_required": True,
                "note": (
                    "plan は一覧を作るだけで削除しません。削除は mirror apply --approval "
                    "<approval.csv> --apply のみです。"
                ),
            },
        }
        plan_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return payload
    finally:
        ctx.conn.close()


def _render_plan_md(
    ctx: _DbContext,
    planned: list[sqlite3.Row],
    planned_bytes: int,
    available_files: int,
    available_bytes: int,
    folder_rows: list[dict[str, Any]],
    top: str | None,
    limit_files: int | None,
    limit_bytes: int | None,
    out_path: Path,
    approval_csv: Path,
) -> str:
    lines = [
        "# mirror 削除計画（このファイルは削除を実行しません）",
        "",
        f"- D側 (src): `{ctx.src}`",
        f"- G側 (dst): `{ctx.dst}`",
        f"- DB: `{ctx.db}` / run {ctx.run_id} ({ctx.run_status})",
        f"- 生成: {_now_iso()}",
        f"- 絞り込み: top={top or '-'} / limit_files={limit_files or '-'} / "
        f"limit_bytes={limit_bytes or '-'}",
        "",
        "> 承認 CSV に載っているパスだけが `mirror apply --apply` の対象になります。",
        "> plan 自体は 1 ファイルも削除しません。",
        "",
        "## 合計",
        "",
        f"- 計画ファイル数: **{len(planned):,}**",
        f"- 計画容量: **{_bytes_text(planned_bytes)}**",
        f"- 対象候補（equal 全体）: {available_files:,} ファイル / "
        f"{_bytes_text(available_bytes)}",
        "",
    ]
    if planned:
        lines += [
            "## フォルダ別（計画分）",
            "",
            "| フォルダ | ファイル | 容量 |",
            "| --- | ---: | ---: |",
        ]
        for bucket in folder_rows:
            lines.append(
                f"| {bucket['folder']} | {bucket['files']:,} | {_size(bucket['bytes'])} |"
            )
        lines += [
            "",
            "## 大きい順（上位 20 件）",
            "",
            "| 相対パス | サイズ | G側の同一コピー |",
            "| --- | ---: | --- |",
        ]
        for row in planned[:20]:
            rel = str(row["rel_path"])
            lines.append(f"| `{rel}` | {_size(int(row['size']))} | `{ctx.dst / rel}` |")
        if len(planned) > 20:
            lines.append(f"| ... 他 {len(planned) - 20:,} 件 | | |")
    else:
        lines += [
            "計画は 0 件です。",
            "",
            "`mirror index` の DB に `status=equal` のファイルが無いか、"
            "`--top` の条件に一致していません。",
        ]
    lines += [
        "",
        "## 承認と実行",
        "",
        "承認 CSV（この計画の全件）:",
        "",
        "```",
        str(approval_csv),
        "```",
        "",
        "オーケストレーターの承認後にだけ実行してください:",
        "",
        "```",
        f'python -m backupkit mirror apply --db "{ctx.db}" '
        f'--approval "{approval_csv}"',
        f'python -m backupkit mirror apply --db "{ctx.db}" '
        f'--approval "{approval_csv}" --apply --log "<log.jsonl>"',
        "```",
        "",
        "## 注意",
        "",
        "- 削除直前に size / mtime / D 側 SHA-256 / G 側の存在を再確認し、"
        "崩れていれば skip します。",
        "- G: と J: へは書き込みません。ログ・サマリは E: など対象外へ出してください。",
        "",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------- apply


@dataclass
class _Entry:
    raw: str
    path: Path | None
    rel_key: str
    rel_path: str
    row: sqlite3.Row | None
    pre_skip: str | None = None


def _build_entries(
    ctx: _DbContext,
    approved: list[str],
    excluded_drives: Iterable[str],
) -> tuple[list[_Entry], int]:
    entries: list[_Entry] = []
    seen: set[str] = set()
    duplicates = 0
    for raw in approved:
        resolved = _resolve_approval_path(raw, ctx.src)
        if resolved is not None and _banned_drive(resolved, excluded_drives):
            resolved = None
        if resolved is None:
            entries.append(
                _Entry(raw=raw, path=None, rel_key="", rel_path="", row=None,
                       pre_skip="outside_src")
            )
            continue
        key = os.path.normcase(str(resolved))
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        rel = _rel_from_src(resolved, ctx.src)
        if not rel:
            entries.append(
                _Entry(raw=raw, path=resolved, rel_key="", rel_path="", row=None,
                       pre_skip="outside_src")
            )
            continue
        rel_key = mirror._rel_key(rel)
        row = _db_row(ctx, rel_key)
        if row is None:
            entries.append(
                _Entry(raw=raw, path=resolved, rel_key=rel_key, rel_path=rel,
                       row=None, pre_skip="db_not_found")
            )
            continue
        status = str(row["status"])
        if status != "equal":
            entries.append(
                _Entry(raw=raw, path=resolved, rel_key=rel_key, rel_path=rel,
                       row=row, pre_skip=f"not_equal:{status}")
            )
            continue
        if str(row["kind"]) != "file":
            entries.append(
                _Entry(raw=raw, path=resolved, rel_key=rel_key, rel_path=rel,
                       row=row, pre_skip="not_file")
            )
            continue
        expected = Path(os.path.abspath(str(ctx.src / str(row["rel_path"]))))
        if os.path.normcase(str(expected)) != os.path.normcase(str(resolved)):
            entries.append(
                _Entry(raw=raw, path=resolved, rel_key=rel_key, rel_path=rel,
                       row=row, pre_skip="path_mismatch")
            )
            continue
        entries.append(
            _Entry(raw=raw, path=resolved, rel_key=rel_key,
                   rel_path=str(row["rel_path"]), row=row)
        )
    return entries, duplicates


def _verify_and_remove(
    entry: _Entry,
    ctx: _DbContext,
    *,
    rehash_dst: bool,
    chunk_bytes: int = mirror.DEFAULT_CHUNK_BYTES,
) -> tuple[bool, str]:
    """Return ``(deleted, reason)``. Any doubt means ``(False, reason)``."""
    row = entry.row
    path = entry.path
    assert row is not None and path is not None
    try:
        st = os.lstat(path)
    except OSError as exc:
        return False, f"stat_error: {exc}"
    if dedup._reparse_point(st):
        return False, "reparse_point"
    if not stat.S_ISREG(st.st_mode):
        return False, "not_regular"
    expected_size = int(row["size"])
    if int(st.st_size) != expected_size:
        return False, f"size_changed: db={expected_size} now={st.st_size}"
    expected_mtime = int(row["src_mtime_ns"] or 0)
    if abs(int(st.st_mtime_ns) - expected_mtime) > MTIME_TOLERANCE_NS:
        return False, (
            f"mtime_changed: db={expected_mtime} now={st.st_mtime_ns}"
        )
    expected_hash = row["src_hash"]
    if not expected_hash:
        return False, "missing_hash"
    current_hash, _hashed, error = mirror.hash_file(path, chunk_bytes)
    if error:
        return False, f"read_error: {error}"
    if current_hash != expected_hash:
        return False, f"hash_changed: db={expected_hash}"
    dst_path = ctx.dst / str(row["rel_path"])
    try:
        dst_st = os.lstat(dst_path)
    except OSError as exc:
        return False, f"dst_missing: {exc}"
    if dedup._reparse_point(dst_st):
        return False, "dst_reparse_point"
    if not stat.S_ISREG(dst_st.st_mode):
        return False, "dst_not_regular"
    expected_dst_size = row["dst_size"]
    if expected_dst_size is None:
        expected_dst_size = expected_size
    if int(dst_st.st_size) != int(expected_dst_size):
        return False, (
            f"dst_size_changed: db={int(expected_dst_size)} now={dst_st.st_size}"
        )
    if rehash_dst:
        expected_dst_hash = row["dst_hash"]
        if not expected_dst_hash:
            return False, "missing_dst_hash"
        dst_hash, _n, dst_error = mirror.hash_file(dst_path, chunk_bytes)
        if dst_error:
            return False, f"dst_read_error: {dst_error}"
        if dst_hash != expected_dst_hash:
            return False, f"dst_hash_changed: db={expected_dst_hash}"
    try:
        os.remove(path)
    except OSError as exc:
        return False, f"remove_failed: {exc}"
    return True, ""


def _resolve_log_path(
    raw: str | os.PathLike[str] | None,
    db_path: Path,
    src: Path,
    dst: Path,
) -> Path:
    path = (
        mirror._scratch_path(raw, (src, dst), "削除ログ")
        if raw
        else db_path.parent / f"mirror-apply-{_stamp()}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _write_log_line(handle: Any, record: dict[str, Any]) -> None:
    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    handle.flush()


def _prune_empty_dirs(src_root: Path) -> list[str]:
    """Remove empty directories bottom-up, keeping src and its first level.

    The operator opts in with ``--prune-empty``; directories that still hold a
    file are never touched, reparse points are never followed or removed.
    """
    removed: list[str] = []
    try:
        entries = list(os.walk(str(src_root), topdown=False, followlinks=False))
    except OSError:
        return removed
    root_key = os.path.normcase(str(src_root))
    for current, _dirs, _files in entries:
        directory = Path(current)
        if os.path.normcase(str(directory)) == root_key:
            continue
        try:
            rel = directory.relative_to(src_root)
        except ValueError:
            continue
        if len(rel.parts) <= 1:
            continue  # keep D:\Projects\<project> itself
        try:
            st = os.stat(directory, follow_symlinks=False)
        except OSError:
            continue
        if dedup._reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            with os.scandir(directory) as iterator:
                if next(iterator, None) is not None:
                    continue
            os.rmdir(directory)
            removed.append(str(directory))
        except OSError:
            continue
    return removed


def apply_mirror(
    db: str | os.PathLike[str],
    approval: str | os.PathLike[str],
    *,
    apply: bool = False,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    prune_empty: bool = False,
    log_path: str | os.PathLike[str] | None = None,
    rehash_dst: bool = False,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    echo: Any = None,
) -> dict[str, Any]:
    """Dry-run by default; with ``apply=True`` delete approved, re-verified files."""
    if max_files < 0:
        raise MirrorApplyError("--max-files は 0 以上にしてください。")
    if max_bytes < 0:
        raise MirrorApplyError("--max-bytes は 0 以上にしてください。")
    started = time.monotonic()
    ctx = _open_db(db, excluded_drives)
    log_handle = None
    try:
        approved = load_approval(approval)
        entries, duplicates = _build_entries(ctx, approved, excluded_drives)
        free_before = (
            int(shutil.disk_usage(str(ctx.src)).free) if apply else None
        )
        log_file = (
            _resolve_log_path(log_path, ctx.db, ctx.src, ctx.dst)
            if apply
            else None
        )
        if log_file is not None:
            log_handle = log_file.open("a", encoding="utf-8")

        deleted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        planned_files = 0
        planned_bytes = 0
        remaining = 0
        deleted_bytes = 0
        eligible_files = 0
        eligible_bytes = 0
        consumed_files = 0
        consumed_bytes = 0
        stopped = False

        for entry in entries:
            if entry.pre_skip is None:
                assert entry.row is not None
                eligible_files += 1
                eligible_bytes += int(entry.row["size"])
            if stopped:
                if entry.pre_skip is None:
                    remaining += 1
                continue
            if entry.pre_skip is not None:
                record = {
                    "ts": _now_iso(),
                    "src": str(entry.path or entry.raw),
                    "dst": str(ctx.dst / entry.rel_path) if entry.rel_path else "",
                    "size": int(entry.row["size"]) if entry.row is not None else 0,
                    "sha256": (entry.row["src_hash"] if entry.row is not None else "") or "",
                    "result": "skipped",
                    "reason": entry.pre_skip,
                }
                skipped.append(record)
                if log_handle is not None:
                    _write_log_line(log_handle, record)
                continue

            row = entry.row
            assert row is not None and entry.path is not None
            size = int(row["size"])
            if consumed_files >= max_files or consumed_bytes + size > max_bytes:
                stopped = True
                remaining += 1
                continue

            if not apply:
                planned_files += 1
                planned_bytes += size
                consumed_files += 1
                consumed_bytes += size
                continue

            ok, reason = _verify_and_remove(
                entry, ctx, rehash_dst=rehash_dst
            )
            record = {
                "ts": _now_iso(),
                "src": str(entry.path),
                "dst": str(ctx.dst / entry.rel_path),
                "size": size,
                "sha256": row["src_hash"] or "",
                "result": "deleted" if ok else "skipped",
                "reason": "" if ok else reason,
            }
            if log_handle is not None:
                _write_log_line(log_handle, record)
            if ok:
                deleted.append(record)
                deleted_bytes += size
                consumed_files += 1
                consumed_bytes += size
            else:
                skipped.append(record)

        pruned = _prune_empty_dirs(ctx.src) if (
            apply and prune_empty and deleted
        ) else []
        free_after = int(shutil.disk_usage(str(ctx.src)).free) if apply else None
        elapsed = time.monotonic() - started
        reason_counts = Counter(_reason_key(item["reason"]) for item in skipped)
        summary = {
            "approved_rows": len(approved),
            "unique_rows": len(entries),
            "duplicates": duplicates,
            "eligible_files": eligible_files,
            "eligible_bytes": eligible_bytes,
            "candidates": eligible_files,
            "deleted": len(deleted) if apply else 0,
            "deleted_bytes": deleted_bytes if apply else 0,
            "planned": planned_files if not apply else 0,
            "planned_bytes": planned_bytes if not apply else 0,
            "skipped": len(skipped),
            "skip_reasons": dict(sorted(reason_counts.items())),
            "remaining": remaining,
            "pruned_dirs": len(pruned),
            "free_bytes_before": free_before,
            "free_bytes_after": free_after,
            "elapsed_sec": round(elapsed, 3),
        }
        summary_md = None
        if apply and log_file is not None:
            summary_md = log_file.with_suffix(".summary.md")
            summary_md.write_text(
                _render_apply_md(
                    ctx,
                    _absolute(approval),
                    log_file,
                    summary,
                    skipped,
                    pruned,
                    max_files,
                    max_bytes,
                    rehash_dst,
                ),
                encoding="utf-8",
            )

        if not apply:
            exit_code = 2 if planned_files else 0
        else:
            exit_code = 1 if skipped else 0
        return {
            "ok": True,
            "command": "mirror",
            "mode": "apply",
            "dry_run": not apply,
            "schema": LOG_SCHEMA,
            "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
            "generated_at": _now_iso(),
            "src": str(ctx.src),
            "dst": str(ctx.dst),
            "db": str(ctx.db),
            "run": {"run_id": ctx.run_id, "status": ctx.run_status},
            "approval": str(_absolute(approval)),
            "log": str(log_file) if log_file else None,
            "summary_md": str(summary_md) if summary_md else None,
            "limits": {
                "max_files": max_files,
                "max_bytes": max_bytes,
                "prune_empty": prune_empty,
                "rehash_dst": rehash_dst,
            },
            "summary": summary,
            "deleted": deleted,
            "skipped": skipped,
            "exit_code": exit_code,
            "safety": {
                "apply": apply,
                "approval_required": True,
                "only_equal_rows": True,
                "reverified_before_delete": apply,
                "note": (
                    "承認 CSV にあるパスだけを、DB の equal 行かつ直前再検証が"
                    "すべて一致した場合にだけ削除しました。"
                    if apply
                    else "ドライランです。1 ファイルも削除していません。"
                ),
            },
        }
    finally:
        if log_handle is not None:
            log_handle.close()
        ctx.conn.close()


def _render_apply_md(
    ctx: _DbContext,
    approval_path: Path,
    log_file: Path,
    summary: dict[str, Any],
    skipped: list[dict[str, Any]],
    pruned: list[str],
    max_files: int,
    max_bytes: int,
    rehash_dst: bool,
) -> str:
    lines = [
        "# mirror apply 実行サマリ",
        "",
        f"- D側 (src): `{ctx.src}`",
        f"- G側 (dst): `{ctx.dst}`",
        f"- DB: `{ctx.db}` / run {ctx.run_id} ({ctx.run_status})",
        f"- 承認 CSV: `{approval_path}`",
        f"- JSONL ログ: `{log_file}`",
        f"- 実行: {_now_iso()} / 所要 {summary['elapsed_sec']} 秒",
        f"- 制限: max_files={max_files} / max_bytes={max_bytes} / "
        f"rehash_dst={rehash_dst}",
        "",
        "## 結果",
        "",
        f"- 対象候補（承認 CSV と DB equal の積）: {summary['eligible_files']:,} ファイル / "
        f"{_bytes_text(summary['eligible_bytes'])}",
        f"- 削除: **{summary['deleted']:,} ファイル / {_bytes_text(summary['deleted_bytes'])}**",
        f"- skip: {summary['skipped']:,} 件",
        f"- 次回に残した候補: {summary['remaining']:,} 件",
        f"- 空ディレクトリ削除: {summary['pruned_dirs']:,} 件（第1階層は保持）",
        f"- D: 空き容量: {_bytes_text(summary['free_bytes_before'])} -> "
        f"{_bytes_text(summary['free_bytes_after'])}",
        "",
        "## skip 理由の内訳",
        "",
    ]
    if summary["skip_reasons"]:
        lines += ["| 理由 | 件数 |", "| --- | ---: |"]
        for reason, count in summary["skip_reasons"].items():
            lines.append(f"| {reason} | {count:,} |")
    else:
        lines.append("skip はありません。")
    if skipped:
        lines += [
            "",
            "## skip の実例（先頭 50 件）",
            "",
            "| パス | サイズ | 理由 |",
            "| --- | ---: | --- |",
        ]
        for item in skipped[:50]:
            lines.append(
                f"| `{item['src']}` | {_size(item['size'])} | {item['reason']} |"
            )
    if pruned:
        lines += [
            "",
            "## 削除した空ディレクトリ（先頭 50 件）",
            "",
        ]
        for directory in pruned[:50]:
            lines.append(f"- `{directory}`")
    lines += [
        "",
        "## 復元",
        "",
        "```",
        f'python -m backupkit mirror restore-plan --db "{ctx.db}" '
        f'--log "{log_file}" --out "<dir or .md/.csv>"',
        "```",
        "",
        "G: と J: へは書き込みしていません。削除は D 側の承認済みファイルだけです。",
        "",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------- restore plan


def _read_log(path: Path) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if isinstance(record, dict):
                    records.append(record)
                else:
                    malformed += 1
    except OSError as exc:
        raise MirrorApplyError(f"ログを読めません: {path}: {exc}") from exc
    return records, malformed


def _quote(path: str) -> str:
    return f'"{path}"' if (" " in path or not path) else path


def _robocopy_commands(rows: list[dict[str, Any]], src_root: Path, dst_root: Path) -> list[str]:
    grouped: dict[str, list[str]] = {}
    for row in rows:
        rel = Path(str(row["relative_path"]))
        parent = str(rel.parent)
        if parent in ("", "."):
            parent = ""
        grouped.setdefault(parent, []).append(rel.name)
    commands: list[str] = []
    for parent in sorted(grouped, key=str.casefold):
        names = sorted(grouped[parent], key=str.casefold)
        source = str(dst_root / parent) if parent else str(dst_root)
        dest = str(src_root / parent) if parent else str(src_root)
        for offset in range(0, len(names), ROBOCOPY_FILES_PER_LINE):
            chunk = names[offset : offset + ROBOCOPY_FILES_PER_LINE]
            file_args = " ".join(_quote(name) for name in chunk)
            commands.append(
                f"robocopy {_quote(source)} {_quote(dest)} {file_args} /R:1 /W:1 /NP"
            )
    return commands


def restore_plan(
    db: str | os.PathLike[str],
    log: str | os.PathLike[str],
    out: str | os.PathLike[str],
    *,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> dict[str, Any]:
    """List deleted files and their identical dst copies, with restore commands."""
    ctx = _open_db(db, excluded_drives)
    try:
        log_path = _absolute(log)
        if not log_path.is_file():
            raise MirrorApplyError(f"削除ログがありません: {log_path}")
        records, malformed = _read_log(log_path)
        deleted = [
            record
            for record in records
            if str(record.get("result") or "") == "deleted"
            and str(record.get("src") or "").strip()
        ]
        rows: list[dict[str, Any]] = []
        outside = 0
        for record in deleted:
            src_path = Path(os.path.abspath(str(record["src"])))
            if not dedup._is_within(src_path, ctx.src):
                outside += 1
                continue
            rel = _rel_from_src(src_path, ctx.src)
            if not rel:
                outside += 1
                continue
            dst_path = str(record.get("dst") or (ctx.dst / rel))
            rows.append(
                {
                    "relative_path": rel,
                    "src_path": str(src_path),
                    "dst_path": dst_path,
                    "size": int(record.get("size") or 0),
                    "sha256": str(record.get("sha256") or ""),
                    "deleted_at": str(record.get("ts") or ""),
                }
            )
        rows.sort(key=lambda item: item["relative_path"].casefold())
        totals = {
            "files": len(rows),
            "bytes": sum(item["size"] for item in rows),
            "malformed_log_lines": malformed,
            "outside_src": outside,
        }
        commands = _robocopy_commands(rows, ctx.src, ctx.dst)
        for row in rows:
            parent = str(Path(row["relative_path"]).parent)
            if parent in ("", "."):
                parent = ""
            source = str(ctx.dst / parent) if parent else str(ctx.dst)
            dest = str(ctx.src / parent) if parent else str(ctx.src)
            name = Path(row["relative_path"]).name
            row["restore_command"] = (
                f"robocopy {_quote(source)} {_quote(dest)} {_quote(name)} /R:1 /W:1 /NP"
            )

        target = _absolute(out)
        outputs: dict[str, str] = {}
        csv_path: Path | None = None
        md_path: Path | None = None
        suffix = target.suffix.casefold()
        if suffix == ".csv":
            csv_path = target
        elif suffix in (".md", ".markdown", ".txt"):
            md_path = target
        else:
            target.mkdir(parents=True, exist_ok=True)
            csv_path = target / "restore-plan.csv"
            md_path = target / "restore-plan.md"
        for path in (csv_path, md_path):
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)

        if csv_path is not None:
            with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    [
                        "relative_path",
                        "src_path",
                        "dst_path",
                        "size",
                        "sha256",
                        "deleted_at",
                        "restore_command",
                    ]
                )
                for row in rows:
                    writer.writerow(
                        [
                            row["relative_path"],
                            row["src_path"],
                            row["dst_path"],
                            row["size"],
                            row["sha256"],
                            row["deleted_at"],
                            row["restore_command"],
                        ]
                    )
            outputs["restore_csv"] = str(csv_path)

        markdown = _render_restore_md(ctx, log_path, rows, totals, commands)
        if md_path is not None:
            md_path.write_text(markdown, encoding="utf-8")
            outputs["restore_md"] = str(md_path)

        return {
            "ok": True,
            "command": "mirror",
            "mode": "restore-plan",
            "schema": LOG_SCHEMA,
            "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
            "generated_at": _now_iso(),
            "src": str(ctx.src),
            "dst": str(ctx.dst),
            "db": str(ctx.db),
            "log": str(log_path),
            "summary": totals,
            "rows": rows,
            "commands": commands,
            "outputs": outputs,
            "exit_code": 0,
        }
    finally:
        ctx.conn.close()


def _render_restore_md(
    ctx: _DbContext,
    log_path: Path,
    rows: list[dict[str, Any]],
    totals: dict[str, Any],
    commands: list[str],
) -> str:
    lines = [
        "# mirror 削除ファイルの復元計画",
        "",
        f"- D側 (src): `{ctx.src}`",
        f"- G側 (dst): `{ctx.dst}`",
        f"- 削除ログ: `{log_path}`",
        f"- 生成: {_now_iso()}",
        f"- 対象: **{totals['files']:,} ファイル / "
        f"{_bytes_text(totals['bytes'])}**",
        "",
        "> `result=deleted` のログ行だけを列挙しています。G 側の同一コピーから戻せます。",
        "",
        "## 一覧",
        "",
        "| 相対パス | サイズ | SHA-256 | G側の同一コピー |",
        "| --- | ---: | --- | --- |",
    ]
    for row in rows[:500]:
        lines.append(
            f"| `{row['relative_path']}` | {_size(row['size'])} | "
            f"`{(row['sha256'] or '')[:23]}` | `{row['dst_path']}` |"
        )
    if len(rows) > 500:
        lines.append(f"| ... 他 {len(rows) - 500:,} 件 | | | |")
    if not rows:
        lines.append("| （削除実績なし） | | | |")
    lines += [
        "",
        "## 復元コマンド（robocopy / フォルダ単位・20 ファイルずつ）",
        "",
        "```",
        *commands,
        "```",
        "",
        "## 注意",
        "",
        "- 復元先の同名ファイルは robocopy の既定動作でスキップされます。",
        "  上書きが必要な場合は `/IS` を追加してください。",
        "- G:, J: へは書き込んでいません。",
        "",
    ]
    return "\n".join(lines)
