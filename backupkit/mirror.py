"""Mirror verification for a source tree against a (time-preserving) copy.

Purpose
-------
Answer one question, read-only: *which files under ``--src`` have a byte
identical copy under ``--dst`` at the same relative path (case-insensitive), as
proven by a full SHA-256 of both sides?*  Only those files become "deletion
candidates".  This module never deletes, moves, renames, or changes attributes,
and it never writes inside ``--src`` / ``--dst``: the SQLite database,
progress JSONL, and report outputs must point outside both trees.

Pipeline
--------
1. scan both trees iteratively with ``os.scandir`` and never follow reparse
   points / junctions (they are recorded, not traversed);
2. match by relative path with case-insensitive keys;
3. keep the pairs that cannot be equal before hashing (missing, kind mismatch,
   size mismatch);
4. hash both sides of the remaining pairs with SHA-256 (4 MiB ``readinto``,
   thread pool, default 4 workers) and classify equal / hash_diff;
5. persist every outcome in SQLite so an interrupted run resumes without
   re-reading already hashed pairs (``--resume``).

Safety invariants
-----------------
* no destructive filesystem call exists in this module (guarded by tests);
* ``--db``, ``--progress`` and ``report --out`` are refused inside the scanned
  roots, so the copy being judged can never be modified;
* unreadable files, stat failures, and size changes during hashing become
  ``error`` and are never deletion candidates;
* a hardlinked source file is flagged (``st_nlink > 1``) because deleting one
  link frees no space.

Exit codes are handled by ``cli.py``: 0 success / 2 work exists / 1 error.
"""

from __future__ import annotations

import csv
import hashlib
import heapq
import json
import os
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import APP_NAME, IDENTITY, __version__
from . import dedup
from .config import HARD_EXCLUDED_DRIVES

SCHEMA = "backupkit.mirror/v1"
HASH_ALGORITHM = "sha256"
DEFAULT_WORKERS = 4
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB readinto buffer
MIN_CHUNK_BYTES = 64 * 1024

STATUS_EQUAL = "equal"
STATUS_HASH_DIFF = "hash_diff"
STATUS_SIZE_DIFF = "size_diff"
STATUS_MISSING = "missing"
STATUS_KIND_MISMATCH = "kind_mismatch"
STATUS_ERROR = "error"
STATUS_REPARSE = "reparse"
STATUS_DIR = "dir"
STATUS_PENDING = "pending"

FILE_STATUSES = (
    STATUS_EQUAL,
    STATUS_HASH_DIFF,
    STATUS_SIZE_DIFF,
    STATUS_MISSING,
    STATUS_KIND_MISMATCH,
    STATUS_REPARSE,
    STATUS_ERROR,
    STATUS_PENDING,
)
KEEP_STATUSES = (
    STATUS_MISSING,
    STATUS_SIZE_DIFF,
    STATUS_HASH_DIFF,
    STATUS_KIND_MISMATCH,
    STATUS_REPARSE,
    STATUS_ERROR,
    STATUS_PENDING,
)
STATUS_ORDER = (STATUS_EQUAL, *KEEP_STATUSES)

STATUS_JA = {
    STATUS_EQUAL: "内容一致（削除候補）",
    STATUS_HASH_DIFF: "内容不一致（削除不可）",
    STATUS_SIZE_DIFF: "サイズ不一致（削除不可）",
    STATUS_MISSING: "G側に無い（keep）",
    STATUS_KIND_MISMATCH: "ファイル/フォルダ種別不一致（keep）",
    STATUS_REPARSE: "再解析ポイント（未追跡・keep）",
    STATUS_ERROR: "エラー（削除不可）",
    STATUS_PENDING: "未処理（削除不可）",
    STATUS_DIR: "フォルダ（一致）",
}

DIR_KINDS = ("dir", "reparse_dir")


class MirrorError(RuntimeError):
    """Raised when mirror verification cannot run safely."""


# ------------------------------------------------------------------ helpers


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _size(num: int | float | None) -> str:
    if num is None:
        return "-"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:,.1f} {unit}"
        value /= 1024
    return f"{value:,.1f} TB"


def _bytes_text(num: int | float | None) -> str:
    """Byte count plus a GB figure, for tables that mix tiny and huge values."""
    if num is None:
        return "-"
    return f"{_size(num)} ({float(num) / 1024**3:,.3f} GB)"


def _iso_ns(ns: int | None) -> str:
    return dedup._iso_ns(int(ns)) if ns else ""


def _rel_key(rel_path: str) -> str:
    """Case-insensitive key for a relative path (Windows semantics)."""
    return rel_path.replace("\\", "/").strip("/").casefold()


def _top_of(rel_path: str) -> str:
    parts = rel_path.replace("\\", "/").strip("/").split("/")
    if len(parts) <= 1:
        return "(root)"
    return parts[0]


def _banned_drives(excluded_drives: Iterable[str]) -> set[str]:
    banned = {
        str(value).strip().rstrip(":\\/").upper()
        for value in excluded_drives
        if str(value).strip()
    }
    banned |= set(HARD_EXCLUDED_DRIVES)
    return banned


def _normalize_root(
    raw: str | os.PathLike[str],
    label: str,
    excluded_drives: Iterable[str],
) -> Path:
    text = os.path.expandvars(str(raw)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text:
        raise MirrorError(f"{label} が空です。")
    path = Path(os.path.abspath(os.path.expanduser(text)))
    drive = path.drive
    if len(drive) != 2 or drive[1] != ":":
        raise MirrorError(f"{label} のドライブを判定できません: {path}")
    if drive[0].upper() in _banned_drives(excluded_drives):
        raise MirrorError(f"{label} に対象外のドライブは使えません: {path}")
    if not path.is_dir():
        raise MirrorError(f"{label} フォルダがありません: {path}")
    return Path(os.path.normpath(str(path)))


def _scratch_path(
    raw: str | os.PathLike[str],
    roots: Iterable[Path],
    label: str,
) -> Path:
    """A writable output path that must live outside every scanned root."""
    text = os.path.expandvars(str(raw)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text:
        raise MirrorError(f"{label} が空です。")
    path = Path(os.path.abspath(os.path.expanduser(text)))
    if not path.name:
        raise MirrorError(f"{label} にファイル名がありません: {path}")
    for root in roots:
        if dedup._is_within(path, root):
            raise MirrorError(
                f"{label} が走査対象の中にあります（対象への書込み防止）: {path} in {root}"
            )
    return path


# -------------------------------------------------------------------- model


@dataclass(frozen=True)
class TreeEntry:
    """One scanned filesystem entry (relative to its tree root)."""

    rel_path: str
    kind: str  # file / dir / reparse_file / reparse_dir / other / error
    size: int
    mtime_ns: int
    nlink: int
    error: str | None = None

    @property
    def is_file_like(self) -> bool:
        return self.kind not in DIR_KINDS

    @property
    def is_dir(self) -> bool:
        return self.kind in DIR_KINDS


@dataclass(frozen=True)
class MirrorOptions:
    """Knobs for one index run. Defaults are the safe production settings."""

    workers: int = DEFAULT_WORKERS
    chunk_bytes: int = DEFAULT_CHUNK_BYTES
    resume: bool = False
    max_seconds: float | None = None
    progress_path: str | None = None

    def __post_init__(self) -> None:
        if self.workers < 1:
            raise MirrorError("workers は 1 以上にしてください。")
        if self.chunk_bytes < MIN_CHUNK_BYTES:
            raise MirrorError(
                f"chunk_bytes は {MIN_CHUNK_BYTES} 以上にしてください。"
            )
        if self.max_seconds is not None and self.max_seconds < 0:
            raise MirrorError("max_seconds は 0 以上にしてください。")

    def to_dict(self) -> dict[str, Any]:
        return {
            "workers": self.workers,
            "chunk_bytes": self.chunk_bytes,
            "resume": self.resume,
            "max_seconds": self.max_seconds,
            "follow_symlinks": False,
            "hash_algorithm": HASH_ALGORITHM,
        }


@dataclass(frozen=True)
class _HashPair:
    rel_key: str
    rel_path: str
    src_path: str
    dst_path: str
    size: int
    top: str


# --------------------------------------------------------------------- scan


def scan_side(
    root: Path,
    reporter: "_Reporter | None" = None,
    label: str = "src",
    need_nlink: bool = False,
) -> tuple[dict[str, TreeEntry], dict[str, int], set[str]]:
    """Read metadata under ``root`` without following reparse points.

    Returns ``(entries, stats, case_conflicts)``.  ``entries`` is keyed by the
    case-insensitive relative path.  Directory reparse points are recorded but
    never descended into, so a junction cannot be judged or modified.

    ``need_nlink`` forces a full ``os.stat`` for regular files because the
    Windows ``DirEntry.stat()`` cache returns ``st_nlink == 0``; the hardlink
    flag (``st_nlink > 1``) is only needed on the source side.
    """
    entries: dict[str, TreeEntry] = {}
    conflicts: set[str] = set()
    stats = {
        "files": 0,
        "dirs": 0,
        "reparse_files": 0,
        "reparse_dirs": 0,
        "other": 0,
        "bytes": 0,
        "stat_errors": 0,
        "unreadable_dirs": 0,
    }
    scanned = 0
    stack: list[tuple[str, str]] = [(str(root), "")]
    while stack:
        current, rel_dir = stack.pop()
        try:
            iterator = os.scandir(current)
        except OSError as exc:
            stats["unreadable_dirs"] += 1
            if rel_dir:
                rel = rel_dir
                key = _rel_key(rel)
                if key in entries:
                    conflicts.add(key)
                else:
                    entries[key] = TreeEntry(
                        rel_path=rel,
                        kind="error",
                        size=0,
                        mtime_ns=0,
                        nlink=0,
                        error=str(exc),
                    )
            continue
        with iterator:
            for dirent in iterator:
                name = dirent.name
                rel = f"{rel_dir}{os.sep}{name}" if rel_dir else name
                key = _rel_key(rel)
                scanned += 1
                if reporter is not None and scanned % 5000 == 0:
                    reporter.scan_tick(
                        _top_of(rel_dir) if rel_dir else "",
                        len(entries),
                        stats["bytes"],
                    )
                try:
                    st = dirent.stat(follow_symlinks=False)
                except OSError as exc:
                    stats["stat_errors"] += 1
                    if key in entries:
                        conflicts.add(key)
                    else:
                        entries[key] = TreeEntry(
                            rel_path=rel,
                            kind="error",
                            size=0,
                            mtime_ns=0,
                            nlink=0,
                            error=str(exc),
                        )
                    continue
                if dedup._reparse_point(st):
                    if stat.S_ISDIR(st.st_mode):
                        kind = "reparse_dir"
                        size = 0
                        stats["reparse_dirs"] += 1
                        # never descend into a junction / symlinked directory
                    else:
                        kind = "reparse_file"
                        size = int(st.st_size)
                        stats["reparse_files"] += 1
                    entry = TreeEntry(
                        rel_path=rel,
                        kind=kind,
                        size=size,
                        mtime_ns=int(st.st_mtime_ns),
                        nlink=int(getattr(st, "st_nlink", 1) or 1),
                    )
                    if key in entries:
                        conflicts.add(key)
                    else:
                        entries[key] = entry
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if key in entries:
                        conflicts.add(key)
                    else:
                        entries[key] = TreeEntry(
                            rel_path=rel,
                            kind="dir",
                            size=0,
                            mtime_ns=int(st.st_mtime_ns),
                            nlink=int(getattr(st, "st_nlink", 1) or 1),
                        )
                    stats["dirs"] += 1
                    stack.append((dirent.path, rel))
                    continue
                if stat.S_ISREG(st.st_mode):
                    nlink = int(getattr(st, "st_nlink", 0) or 0)
                    if need_nlink and nlink <= 1:
                        # Windows scandir caches st_nlink=0; ask the file itself.
                        try:
                            full = os.stat(dirent.path, follow_symlinks=False)
                            nlink = int(getattr(full, "st_nlink", 0) or 0)
                        except OSError:
                            nlink = 1
                    elif nlink <= 0:
                        nlink = 1
                    entry = TreeEntry(
                        rel_path=rel,
                        kind="file",
                        size=int(st.st_size),
                        mtime_ns=int(st.st_mtime_ns),
                        nlink=nlink,
                    )
                    if key in entries:
                        conflicts.add(key)
                    else:
                        entries[key] = entry
                    stats["files"] += 1
                    stats["bytes"] += entry.size
                    continue
                if key in entries:
                    conflicts.add(key)
                else:
                    entries[key] = TreeEntry(
                        rel_path=rel,
                        kind="other",
                        size=0,
                        mtime_ns=int(st.st_mtime_ns),
                        nlink=1,
                    )
                stats["other"] += 1
    if reporter is not None:
        reporter.scan_tick("", len(entries), stats["bytes"], force=True)
    if label not in ("src", "dst"):  # pragma: no cover - internal guard
        raise MirrorError(f"不明な側です: {label}")
    return entries, stats, conflicts


def _classify(entry: TreeEntry, other: TreeEntry | None) -> tuple[str | None, str]:
    """Preliminary status; ``(None, "")`` means both sides must be hashed."""
    if entry.kind.startswith("reparse"):
        return STATUS_REPARSE, "src は再解析ポイント（未追跡）"
    if entry.kind == "error":
        return STATUS_ERROR, f"src の情報を読めません: {entry.error or 'unknown'}"
    if entry.kind == "other":
        return STATUS_ERROR, "通常ファイルではありません"
    if entry.is_dir:
        if other is None:
            return STATUS_MISSING, "G側に無い"
        if other.kind.startswith("reparse"):
            return STATUS_REPARSE, "G側は再解析ポイント（未追跡）"
        if other.kind == "error":
            return STATUS_ERROR, f"G側の情報を読めません: {other.error or 'unknown'}"
        if not other.is_dir:
            return STATUS_KIND_MISMATCH, "D側はフォルダ / G側はファイル"
        return STATUS_DIR, ""
    # src is a regular file
    if other is None:
        return STATUS_MISSING, "G側に無い"
    if other.kind.startswith("reparse"):
        return STATUS_REPARSE, "G側は再解析ポイント（未追跡）"
    if other.kind == "error":
        return STATUS_ERROR, f"G側の情報を読めません: {other.error or 'unknown'}"
    if other.is_dir:
        return STATUS_KIND_MISMATCH, "D側はファイル / G側はフォルダ"
    if other.kind != "file":
        return STATUS_ERROR, "G側が通常ファイルではありません"
    if other.size != entry.size:
        return STATUS_SIZE_DIFF, f"サイズ不一致 D={entry.size} G={other.size}"
    return None, ""


# ------------------------------------------------------------------ hashing


def hash_file(
    path: str | os.PathLike[str],
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> tuple[str | None, int, str | None]:
    """Full SHA-256 with a reused 4 MiB buffer. Returns (hash, bytes, error)."""
    digest = hashlib.sha256()
    total = 0
    buffer = bytearray(chunk_bytes)
    view = memoryview(buffer)
    try:
        with open(path, "rb") as handle:
            while True:
                count = handle.readinto(buffer)
                if not count:
                    break
                digest.update(view[:count])
                total += count
    except OSError as exc:
        return None, total, str(exc)
    return f"{HASH_ALGORITHM}:{digest.hexdigest()}", total, None


def _hash_pair(
    pair: _HashPair,
    chunk_bytes: int,
) -> tuple[str | None, str | None, str | None, int]:
    """Hash both sides of one pair. Returns (src, dst, error, bytes_read)."""
    src_hash, src_bytes, src_error = hash_file(pair.src_path, chunk_bytes)
    if src_error:
        return None, None, f"src を読めません: {src_error}", src_bytes
    if src_bytes != pair.size:
        return (
            None,
            None,
            f"src のサイズが照合中に変化: 期待={pair.size} 実際={src_bytes}",
            src_bytes,
        )
    dst_hash, dst_bytes, dst_error = hash_file(pair.dst_path, chunk_bytes)
    total = src_bytes + dst_bytes
    if dst_error:
        return src_hash, None, f"dst を読めません: {dst_error}", total
    if dst_bytes != pair.size:
        return (
            src_hash,
            None,
            f"dst のサイズが照合中に変化: 期待={pair.size} 実際={dst_bytes}",
            total,
        )
    return src_hash, dst_hash, None, total


# ----------------------------------------------------------------- progress


class _Reporter:
    """Append progress to SQLite, an optional JSONL file, and an optional echo."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        run_id: int,
        jsonl_path: Path | None,
        echo: Callable[[str], None] | None = None,
        interval: float = 10.0,
    ) -> None:
        self.conn = conn
        self.run_id = run_id
        self.jsonl_path = jsonl_path
        self.echo = echo
        self.interval = interval
        self.started = time.monotonic()
        self._last_emit = 0.0
        self._last_echo = 0.0
        self._last_top: str | None = None

    def _event(
        self,
        stage: str,
        top: str,
        files: int,
        hashed: int,
        nbytes: int,
        force: bool = False,
    ) -> None:
        now = time.monotonic()
        elapsed = now - self.started
        top_changed = top != self._last_top
        if not force and not top_changed and (now - self._last_emit) < self.interval:
            return
        ts = _now_iso()
        self.conn.execute(
            "INSERT INTO progress (run_id, ts, stage, top, files, hashed, bytes, elapsed_sec)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.run_id, ts, stage, top, files, hashed, nbytes, round(elapsed, 3)),
        )
        self.conn.commit()
        if self.jsonl_path is not None:
            line = json.dumps(
                {
                    "ts": ts,
                    "run_id": self.run_id,
                    "stage": stage,
                    "top": top,
                    "files": files,
                    "hashed": hashed,
                    "bytes": nbytes,
                    "elapsed_sec": round(elapsed, 3),
                },
                ensure_ascii=False,
            )
            with self.jsonl_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        if self.echo is not None and (
            force or top_changed or (now - self._last_echo) >= 30
        ):
            self.echo(
                f"進捗[{stage}] フォルダ={top or '-'} "
                f"処理={files:,} 件 / 照合={hashed:,} 件 / "
                f"{_size(nbytes)} / 経過={elapsed:.0f} 秒"
            )
            self._last_echo = now
        self._last_emit = now
        self._last_top = top

    def scan_tick(
        self,
        top: str,
        files: int,
        nbytes: int,
        force: bool = False,
    ) -> None:
        self._event("scan", top, files, 0, nbytes, force=force)

    def hash_tick(
        self,
        top: str,
        hashed: int,
        total: int,
        nbytes: int,
        force: bool = False,
    ) -> None:
        self._event("hash", top, total, hashed, nbytes, force=force)

    def done_tick(self, files: int, hashed: int, nbytes: int) -> None:
        self._event("done", "", files, hashed, nbytes, force=True)


# ----------------------------------------------------------------------- db

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    src TEXT,
    dst TEXT,
    workers INTEGER,
    chunk_bytes INTEGER,
    files INTEGER DEFAULT 0,
    bytes INTEGER DEFAULT 0,
    hashed_pairs INTEGER DEFAULT 0,
    reused_pairs INTEGER DEFAULT 0,
    elapsed_sec REAL,
    scan_json TEXT
);
CREATE TABLE IF NOT EXISTS files (
    rel_key TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    size INTEGER NOT NULL,
    dst_size INTEGER,
    src_hash TEXT,
    dst_hash TEXT,
    src_mtime_ns INTEGER,
    dst_mtime_ns INTEGER,
    src_nlink INTEGER,
    hardlink INTEGER NOT NULL DEFAULT 0,
    run_id INTEGER NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_run ON files(run_id);
CREATE TABLE IF NOT EXISTS progress (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    stage TEXT NOT NULL,
    top TEXT,
    files INTEGER DEFAULT 0,
    hashed INTEGER DEFAULT 0,
    bytes INTEGER DEFAULT 0,
    elapsed_sec REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_progress_run ON progress(run_id);
"""

_UPSERT_SQL = """
INSERT INTO files (
    rel_key, rel_path, kind, status, reason, size, dst_size,
    src_hash, dst_hash, src_mtime_ns, dst_mtime_ns, src_nlink,
    hardlink, run_id, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(rel_key) DO UPDATE SET
    rel_path = excluded.rel_path,
    kind = excluded.kind,
    status = excluded.status,
    reason = excluded.reason,
    size = excluded.size,
    dst_size = excluded.dst_size,
    src_hash = excluded.src_hash,
    dst_hash = excluded.dst_hash,
    src_mtime_ns = excluded.src_mtime_ns,
    dst_mtime_ns = excluded.dst_mtime_ns,
    src_nlink = excluded.src_nlink,
    hardlink = excluded.hardlink,
    run_id = excluded.run_id,
    updated_at = excluded.updated_at
"""


def _configure_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")


def _init_schema(conn: sqlite3.Connection, resume: bool) -> None:
    if not resume:
        for table in ("files", "progress", "runs", "meta"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    conn.executescript(_SCHEMA_SQL)
    conn.commit()


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {
            str(key): str(value)
            for key, value in conn.execute("SELECT key, value FROM meta")
        }
    except sqlite3.Error:
        return {}


def _check_resume_roots(
    conn: sqlite3.Connection,
    src_root: Path,
    dst_root: Path,
) -> None:
    meta = _read_meta(conn)
    old_src = meta.get("src")
    old_dst = meta.get("dst")
    if not old_src or not old_dst:
        return
    if os.path.normcase(old_src) != os.path.normcase(str(src_root)) or os.path.normcase(
        old_dst
    ) != os.path.normcase(str(dst_root)):
        raise MirrorError(
            "既存 DB の src/dst と一致しません。別の --db を指定するか、"
            f"--resume を外して作り直してください: DB={old_src} -> {old_dst} / "
            f"指定={src_root} -> {dst_root}"
        )


def _set_meta(conn: sqlite3.Connection, values: dict[str, str]) -> None:
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        list(values.items()),
    )
    conn.commit()


def _start_run(
    conn: sqlite3.Connection,
    src_root: Path,
    dst_root: Path,
    options: MirrorOptions,
) -> tuple[int, str]:
    started_at = _now_iso()
    cursor = conn.execute(
        "INSERT INTO runs (started_at, status, src, dst, workers, chunk_bytes)"
        " VALUES (?, 'running', ?, ?, ?, ?)",
        (
            started_at,
            str(src_root),
            str(dst_root),
            options.workers,
            options.chunk_bytes,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid), started_at


def _finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    summary: dict[str, Any] | None,
    elapsed: float,
    hashed_pairs: int = 0,
    reused_pairs: int = 0,
    scan: dict[str, Any] | None = None,
) -> None:
    files = int((summary or {}).get("files", 0))
    nbytes = int((summary or {}).get("bytes", 0))
    scan_json = json.dumps(scan, ensure_ascii=False) if scan is not None else None
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, elapsed_sec = ?, files = ?,"
        " bytes = ?, hashed_pairs = ?, reused_pairs = ?, scan_json = ?"
        " WHERE run_id = ?",
        (
            _now_iso(),
            status,
            round(elapsed, 3),
            files,
            nbytes,
            hashed_pairs,
            reused_pairs,
            scan_json,
            run_id,
        ),
    )
    conn.commit()


def _load_reusable(conn: sqlite3.Connection) -> dict[str, tuple]:
    """Previously proven pairs, reused only when size and mtime still match."""
    reusable: dict[str, tuple] = {}
    try:
        cursor = conn.execute(
            "SELECT rel_key, status, size, dst_size, src_hash, dst_hash,"
            " src_mtime_ns, dst_mtime_ns FROM files"
            " WHERE status IN (?, ?) AND src_hash IS NOT NULL AND dst_hash IS NOT NULL",
            (STATUS_EQUAL, STATUS_HASH_DIFF),
        )
    except sqlite3.Error:
        return reusable
    for rel_key, status, size, dst_size, src_hash, dst_hash, smt, dmt in cursor:
        reusable[str(rel_key)] = (
            str(status),
            int(size or 0),
            None if dst_size is None else int(dst_size),
            str(src_hash),
            str(dst_hash),
            int(smt or 0),
            int(dmt or 0),
        )
    return reusable


def _write_rows(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    if rows:
        conn.executemany(_UPSERT_SQL, rows)


def _row(
    entry: TreeEntry,
    other: TreeEntry | None,
    status: str,
    reason: str,
    src_hash: str | None,
    dst_hash: str | None,
    run_id: int,
    updated_at: str,
) -> tuple:
    hardlink = 1 if entry.nlink > 1 and entry.kind == "file" else 0
    dst_size = None
    dst_mtime = None
    if other is not None and not other.is_dir:
        dst_size = int(other.size)
        dst_mtime = int(other.mtime_ns)
    return (
        _rel_key(entry.rel_path),
        entry.rel_path,
        entry.kind,
        status,
        reason or "",
        int(entry.size),
        dst_size,
        src_hash,
        dst_hash,
        int(entry.mtime_ns),
        dst_mtime,
        int(entry.nlink) if entry.is_file_like else None,
        hardlink,
        run_id,
        updated_at,
    )


def _summary_from_db(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    file_filter = "kind IN ('file', 'reparse_file', 'other')"
    by_status: dict[str, dict[str, int]] = {}
    for status, files, nbytes in conn.execute(
        "SELECT status, COUNT(*), COALESCE(SUM(size), 0) FROM files"
        f" WHERE run_id = ? AND {file_filter} GROUP BY status",
        (run_id,),
    ):
        by_status[str(status)] = {"files": int(files), "bytes": int(nbytes)}
    files, nbytes = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files"
        " WHERE run_id = ? AND kind IN ('file', 'reparse_file', 'other')",
        (run_id,),
    ).fetchone()
    dirs = conn.execute(
        "SELECT COUNT(*) FROM files WHERE run_id = ? AND kind IN ('dir', 'reparse_dir')",
        (run_id,),
    ).fetchone()[0]
    hardlink_files, hardlink_bytes = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files"
        " WHERE run_id = ? AND hardlink = 1 AND status = ?",
        (run_id, STATUS_EQUAL),
    ).fetchone()
    equal = by_status.get(STATUS_EQUAL, {"files": 0, "bytes": 0})
    return {
        "files": int(files),
        "bytes": int(nbytes),
        "dirs": int(dirs),
        "by_status": by_status,
        "deletable_files": int(equal["files"]),
        "deletable_bytes": int(equal["bytes"]),
        "hardlink_deletable_files": int(hardlink_files),
        "hardlink_deletable_bytes": int(hardlink_bytes),
    }


# -------------------------------------------------------------------- index


def index_mirror(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    db: str | os.PathLike[str],
    options: MirrorOptions | None = None,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    echo: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Scan both trees, prove equality by SHA-256, and record the plan in SQLite."""
    options = options or MirrorOptions()
    started = time.monotonic()
    src_root = _normalize_root(src, "src", excluded_drives)
    dst_root = _normalize_root(dst, "dst", excluded_drives)
    if os.path.normcase(str(src_root)) == os.path.normcase(str(dst_root)):
        raise MirrorError("src と dst が同じフォルダです。")
    if dedup._is_within(src_root, dst_root) or dedup._is_within(dst_root, src_root):
        raise MirrorError(
            f"src と dst が入れ子になっています（判定不能のため中止）: {src_root} / {dst_root}"
        )
    db_path = _scratch_path(db, (src_root, dst_root), "DB")
    progress_path = (
        _scratch_path(options.progress_path, (src_root, dst_root), "進捗ファイル")
        if options.progress_path
        else None
    )
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if progress_path is not None:
        progress_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    run_id: int | None = None
    try:
        try:
            _configure_db(conn)
            _init_schema(conn, options.resume)
            if options.resume:
                _check_resume_roots(conn, src_root, dst_root)
            _set_meta(
                conn,
                {
                    "schema": SCHEMA,
                    "tool": f"{APP_NAME} {__version__} ({IDENTITY})",
                    "src": str(src_root),
                    "dst": str(dst_root),
                    "db": str(db_path),
                    "hash_algorithm": HASH_ALGORITHM,
                },
            )
            run_id, _ = _start_run(conn, src_root, dst_root, options)
            reporter = _Reporter(conn, run_id, progress_path, echo=echo)

            src_map, src_stats, src_conflicts = scan_side(
                src_root, reporter=reporter, label="src", need_nlink=True
            )
            dst_map, dst_stats, dst_conflicts = scan_side(
                dst_root, reporter=reporter, label="dst"
            )

            reusable = _load_reusable(conn) if options.resume else {}
            updated_at = _now_iso()
            queue: list[_HashPair] = []
            buffer: list[tuple] = []
            reused_pairs = 0
            for rel_key, entry in src_map.items():
                other = dst_map.get(rel_key)
                status, reason = _classify(entry, other)
                src_hash = None
                dst_hash = None
                if rel_key in src_conflicts:
                    status = STATUS_ERROR
                    reason = "相対パスの大文字小文字衝突（同一キーが複数）"
                elif rel_key in dst_conflicts:
                    status = STATUS_ERROR
                    reason = "G側の相対パスが大文字小文字で衝突"
                elif status is None:
                    previous = reusable.get(rel_key)
                    reusable_ok = (
                        previous is not None
                        and other is not None
                        and previous[1] == entry.size
                        and previous[2] == other.size
                        and previous[5] == int(entry.mtime_ns)
                        and previous[6] == int(other.mtime_ns)
                    )
                    if reusable_ok:
                        status = previous[0]
                        reason = "resume: 前回のハッシュ結果を再利用"
                        src_hash = previous[3]
                        dst_hash = previous[4]
                        reused_pairs += 1
                    else:
                        status = STATUS_PENDING
                        reason = "未照合"
                        queue.append(
                            _HashPair(
                                rel_key=rel_key,
                                rel_path=entry.rel_path,
                                src_path=str(src_root / entry.rel_path),
                                dst_path=str(dst_root / (other.rel_path if other else entry.rel_path)),
                                size=entry.size,
                                top=_top_of(entry.rel_path),
                            )
                        )
                buffer.append(
                    _row(
                        entry,
                        other,
                        status,
                        reason,
                        src_hash,
                        dst_hash,
                        run_id,
                        updated_at,
                    )
                )
                if len(buffer) >= 2000:
                    _write_rows(conn, buffer)
                    conn.commit()
                    buffer.clear()
            _write_rows(conn, buffer)
            conn.commit()
            buffer.clear()

            pairs_hashed = 0
            bytes_read = 0
            completed = True
            if queue:
                queue.sort(key=lambda pair: (pair.top.casefold(), pair.rel_key))
                reporter.hash_tick("", 0, len(queue), 0, force=True)
                batch = max(16, options.workers * 8)
                with ThreadPoolExecutor(max_workers=options.workers) as pool:
                    for offset in range(0, len(queue), batch):
                        if (
                            options.max_seconds is not None
                            and time.monotonic() - started >= options.max_seconds
                        ):
                            completed = False
                            break
                        chunk = queue[offset : offset + batch]
                        results = list(
                            pool.map(
                                lambda pair: _hash_pair(pair, options.chunk_bytes),
                                chunk,
                            )
                        )
                        rows: list[tuple] = []
                        for pair, (src_hash, dst_hash, error, nbytes) in zip(
                            chunk, results
                        ):
                            bytes_read += nbytes
                            if error:
                                status = STATUS_ERROR
                                reason = error
                            elif src_hash == dst_hash:
                                status = STATUS_EQUAL
                                reason = f"{HASH_ALGORITHM} 一致"
                            else:
                                status = STATUS_HASH_DIFF
                                reason = f"{HASH_ALGORITHM} 不一致"
                            entry = src_map[pair.rel_key]
                            other = dst_map.get(pair.rel_key)
                            rows.append(
                                _row(
                                    entry,
                                    other,
                                    status,
                                    reason,
                                    src_hash,
                                    dst_hash,
                                    run_id,
                                    _now_iso(),
                                )
                            )
                        _write_rows(conn, rows)
                        conn.commit()
                        pairs_hashed += len(chunk)
                        reporter.hash_tick(
                            chunk[-1].top,
                            pairs_hashed,
                            len(queue),
                            bytes_read,
                        )

            # Drop rows that no longer exist under --src (only if this run saw it).
            conn.execute("DELETE FROM files WHERE run_id <> ?", (run_id,))
            conn.commit()

            elapsed = time.monotonic() - started
            summary = _summary_from_db(conn, run_id)
            scan = {"src": src_stats, "dst": dst_stats}
            _finish_run(
                conn,
                run_id,
                "complete" if completed else "partial",
                summary,
                elapsed,
                hashed_pairs=pairs_hashed,
                reused_pairs=reused_pairs,
                scan=scan,
            )
            reporter.done_tick(summary["files"], pairs_hashed, bytes_read)
            conn.commit()

            dst_only_files = 0
            dst_only_bytes = 0
            for key, entry in dst_map.items():
                if key in src_map:
                    continue
                dst_only_files += 1
                dst_only_bytes += entry.size

            return {
                "ok": True,
                "command": "mirror",
                "mode": "index",
                "schema": SCHEMA,
                "tool": {
                    "name": APP_NAME,
                    "version": __version__,
                    "identity": IDENTITY,
                },
                "generated_at": _now_iso(),
                "src": str(src_root),
                "dst": str(dst_root),
                "db": str(db_path),
                "progress_path": str(progress_path) if progress_path else None,
                "run_id": run_id,
                "completed": completed,
                "resume": options.resume,
                "options": options.to_dict(),
                "summary": summary,
                "scan": scan,
                "dst_only": {
                    "files": dst_only_files,
                    "bytes": dst_only_bytes,
                },
                "hash": {
                    "algorithm": HASH_ALGORITHM,
                    "chunk_bytes": options.chunk_bytes,
                    "workers": options.workers,
                    "pairs_hashed": pairs_hashed,
                    "pairs_reused": reused_pairs,
                    "bytes_read": bytes_read,
                },
                "elapsed_sec": round(elapsed, 3),
                "safety": {
                    "delete_implemented": False,
                    "delete_command": None,
                    "write_operations": [
                        value
                        for value in (
                            f"sqlite:{db_path}",
                            f"jsonl:{progress_path}" if progress_path else None,
                        )
                        if value
                    ],
                    "reads_only_targets": True,
                    "targets": [str(src_root), str(dst_root)],
                    "note": (
                        "D/G 側は読み取りのみです。DB と進捗は --db / --progress にだけ書き、"
                        "どちらも走査対象の外側であることを検証しています。"
                    ),
                },
            }
        except sqlite3.Error as exc:
            raise MirrorError(f"DB エラー: {exc}") from exc
        except BaseException:
            if run_id is not None:
                try:
                    _finish_run(
                        conn,
                        run_id,
                        "interrupted",
                        None,
                        time.monotonic() - started,
                    )
                except Exception:  # pragma: no cover - best effort only
                    pass
            raise
    finally:
        conn.close()


# ------------------------------------------------------------------- report


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(
            f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10.0
        )
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM meta LIMIT 1")
        return conn
    except sqlite3.Error:
        try:
            conn.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        # Fall back to a normal connection; this module only issues SELECTs.
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn


def _validate_output_dir(
    raw: str | os.PathLike[str],
    roots: Iterable[str | os.PathLike[str]],
    excluded_drives: Iterable[str],
) -> Path:
    text = os.path.expandvars(str(raw)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text:
        raise MirrorError("--out が空です。")
    path = Path(os.path.abspath(os.path.expanduser(text)))
    drive = path.drive
    if len(drive) != 2 or drive[1] != ":":
        raise MirrorError(f"--out のドライブを判定できません: {path}")
    if drive[0].upper() in _banned_drives(excluded_drives):
        raise MirrorError(f"C: / S: には出力できません: {path}")
    for root in roots:
        if dedup._is_within(path, root):
            raise MirrorError(
                f"--out が照合対象の中にあります（対象への書込み防止）: {path} in {root}"
            )
    return path


def report_mirror(
    db: str | os.PathLike[str],
    out: str | os.PathLike[str],
    top: int = 15,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> dict[str, Any]:
    """Render Markdown / CSV / JSON from an index DB (read-only on the DB)."""
    if top < 1:
        raise MirrorError("--top は 1 以上にしてください。")
    started = time.monotonic()
    db_path = Path(os.path.abspath(os.path.expanduser(str(db))))
    if not db_path.is_file():
        raise MirrorError(f"DB がありません: {db_path}")
    conn = _connect_readonly(db_path)
    try:
        try:
            run = conn.execute(
                "SELECT * FROM runs ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
        except sqlite3.Error as exc:
            raise MirrorError(
                f"DB を読めません（mirror index の DB ですか）: {exc}"
            ) from exc
        if run is None:
            raise MirrorError(
                "DB に実行記録がありません。先に mirror index を実行してください。"
            )
        run_id = int(run["run_id"])
        src_root = str(run["src"] or "")
        dst_root = str(run["dst"] or "")
        out_path = _validate_output_dir(out, [src_root, dst_root], excluded_drives)
        out_path.mkdir(parents=True, exist_ok=True)

        by_status: dict[str, dict[str, int]] = {}
        for row in conn.execute(
            "SELECT status, COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes"
            " FROM files WHERE run_id = ? AND kind IN ('file', 'reparse_file', 'other')"
            " GROUP BY status",
            (run_id,),
        ):
            by_status[str(row["status"])] = {
                "files": int(row["files"]),
                "bytes": int(row["bytes"]),
            }

        files_total = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files"
            " WHERE run_id = ? AND kind IN ('file', 'reparse_file', 'other')",
            (run_id,),
        ).fetchone()
        dirs_total = conn.execute(
            "SELECT COUNT(*) FROM files WHERE run_id = ? AND kind IN ('dir', 'reparse_dir')",
            (run_id,),
        ).fetchone()[0]
        hardlink_files, hardlink_bytes = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files"
            " WHERE run_id = ? AND hardlink = 1 AND status = ?",
            (run_id, STATUS_EQUAL),
        ).fetchone()

        equal = by_status.get(STATUS_EQUAL, {"files": 0, "bytes": 0})
        keep_files = sum(
            values["files"]
            for status, values in by_status.items()
            if status != STATUS_EQUAL and status != STATUS_DIR
        )
        keep_bytes = sum(
            values["bytes"]
            for status, values in by_status.items()
            if status != STATUS_EQUAL and status != STATUS_DIR
        )
        summary = {
            "files": int(files_total[0]),
            "bytes": int(files_total[1]),
            "dirs": int(dirs_total),
            "deletable_files": int(equal["files"]),
            "deletable_bytes": int(equal["bytes"]),
            "keep_files": int(keep_files),
            "keep_bytes": int(keep_bytes),
            "hardlink_deletable_files": int(hardlink_files),
            "hardlink_deletable_bytes": int(hardlink_bytes),
            "by_status": by_status,
        }

        folders: dict[str, dict[str, Any]] = {}
        example_heap: list[tuple[int, str, dict[str, Any]]] = []
        for row in conn.execute(
            "SELECT rel_path, kind, size, status, hardlink, src_mtime_ns, src_hash"
            " FROM files WHERE run_id = ? ORDER BY rel_path COLLATE NOCASE",
            (run_id,),
        ):
            rel_path = str(row["rel_path"])
            kind = str(row["kind"])
            status = str(row["status"])
            size = int(row["size"] or 0)
            if kind in DIR_KINDS:
                continue
            folder = _top_of(rel_path)
            bucket = folders.setdefault(
                folder,
                {
                    "folder": folder,
                    "files": 0,
                    "bytes": 0,
                    "deletable_files": 0,
                    "deletable_bytes": 0,
                    "hardlink_files": 0,
                    "keep_files": {status: 0 for status in KEEP_STATUSES},
                    "keep_bytes": {status: 0 for status in KEEP_STATUSES},
                },
            )
            bucket["files"] += 1
            bucket["bytes"] += size
            if status == STATUS_EQUAL:
                bucket["deletable_files"] += 1
                bucket["deletable_bytes"] += size
                if int(row["hardlink"] or 0):
                    bucket["hardlink_files"] += 1
                example = {
                    "relative_path": rel_path,
                    "size": size,
                    "src_mtime": _iso_ns(row["src_mtime_ns"]),
                    "hardlink": bool(row["hardlink"]),
                }
                heap_item = (size, rel_path.casefold(), example)
                if len(example_heap) < 20:
                    heapq.heappush(example_heap, heap_item)
                elif size > example_heap[0][0]:
                    heapq.heapreplace(example_heap, heap_item)
            elif status in bucket["keep_bytes"]:
                bucket["keep_files"][status] += 1
                bucket["keep_bytes"][status] += size
        top_folders = sorted(
            folders.values(),
            key=lambda item: (-item["bytes"], item["folder"].casefold()),
        )
        top_examples = [
            example
            for _, _, example in sorted(example_heap, reverse=True)
        ]

        hash_diff_rows = [
            _report_row(row)
            for row in conn.execute(
                "SELECT rel_path, kind, size, status, reason, src_hash, dst_hash,"
                " src_mtime_ns, dst_mtime_ns, hardlink FROM files"
                " WHERE run_id = ? AND status = ?"
                " ORDER BY size DESC, rel_path COLLATE NOCASE",
                (run_id, STATUS_HASH_DIFF),
            )
        ]
        error_rows = [
            _report_row(row)
            for row in conn.execute(
                "SELECT rel_path, kind, size, status, reason, src_hash, dst_hash,"
                " src_mtime_ns, dst_mtime_ns, hardlink FROM files"
                " WHERE run_id = ? AND status = ?"
                " ORDER BY size DESC, rel_path COLLATE NOCASE",
                (run_id, STATUS_ERROR),
            )
        ]
        progress_rows = [
            {
                "ts": str(row["ts"]),
                "stage": str(row["stage"]),
                "top": str(row["top"] or ""),
                "files": int(row["files"] or 0),
                "hashed": int(row["hashed"] or 0),
                "bytes": int(row["bytes"] or 0),
                "elapsed_sec": float(row["elapsed_sec"] or 0.0),
            }
            for row in conn.execute(
                "SELECT ts, stage, top, files, hashed, bytes, elapsed_sec"
                " FROM progress WHERE run_id = ? ORDER BY id",
                (run_id,),
            )
        ]
        scan = {}
        if run["scan_json"]:
            try:
                scan = json.loads(run["scan_json"])
            except json.JSONDecodeError:
                scan = {}

        outputs = _write_report_files(
            conn,
            run_id,
            out_path,
            db_path,
            summary,
            top_folders,
            top_examples,
            hash_diff_rows,
            error_rows,
            progress_rows,
            run,
            scan,
            top,
        )
        elapsed = time.monotonic() - started
        return {
            "ok": True,
            "command": "mirror",
            "mode": "report",
            "schema": SCHEMA,
            "tool": {
                "name": APP_NAME,
                "version": __version__,
                "identity": IDENTITY,
            },
            "generated_at": _now_iso(),
            "src": src_root,
            "dst": dst_root,
            "db": str(db_path),
            "run": {
                "run_id": run_id,
                "started_at": run["started_at"],
                "finished_at": run["finished_at"],
                "status": run["status"],
                "elapsed_sec": run["elapsed_sec"],
                "workers": run["workers"],
                "hashed_pairs": run["hashed_pairs"],
                "reused_pairs": run["reused_pairs"],
            },
            "summary": summary,
            "top_folders": top_folders,
            "hash_diff": hash_diff_rows,
            "errors": error_rows,
            "examples": top_examples,
            "progress": progress_rows,
            "scan": scan,
            "outputs": outputs,
            "report_elapsed_sec": round(elapsed, 3),
            "safety": {
                "delete_implemented": False,
                "reads_only_targets": True,
                "targets": [src_root, dst_root],
                "note": "レポートは --out にだけ書き、D/G 側は読んでいません。",
            },
        }
    finally:
        conn.close()


def _report_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "relative_path": str(row["rel_path"]),
        "size": int(row["size"] or 0),
        "status": str(row["status"]),
        "reason": str(row["reason"] or ""),
        "src_hash": row["src_hash"],
        "dst_hash": row["dst_hash"],
        "src_mtime": _iso_ns(row["src_mtime_ns"]),
        "dst_mtime": _iso_ns(row["dst_mtime_ns"]),
        "hardlink": bool(row["hardlink"]),
    }


# ------------------------------------------------------------------ writers


def _write_report_files(
    conn: sqlite3.Connection,
    run_id: int,
    out_path: Path,
    db_path: Path,
    summary: dict[str, Any],
    top_folders: list[dict[str, Any]],
    examples: list[dict[str, Any]],
    hash_diff_rows: list[dict[str, Any]],
    error_rows: list[dict[str, Any]],
    progress_rows: list[dict[str, Any]],
    run: sqlite3.Row,
    scan: dict[str, Any],
    top: int,
) -> dict[str, str]:
    outputs: dict[str, str] = {}

    files_csv = out_path / "mirror-files.csv"
    with files_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "relative_path",
                "size",
                "status",
                "src_hash",
                "dst_hash",
                "src_mtime",
                "dst_mtime",
                "hardlink",
                "reason",
            ]
        )
        for row in conn.execute(
            "SELECT rel_path, size, status, src_hash, dst_hash, src_mtime_ns,"
            " dst_mtime_ns, hardlink, reason FROM files"
            " WHERE run_id = ? AND kind NOT IN ('dir', 'reparse_dir')"
            " ORDER BY rel_path COLLATE NOCASE",
            (run_id,),
        ):
            writer.writerow(
                [
                    row["rel_path"],
                    row["size"],
                    row["status"],
                    row["src_hash"] or "",
                    row["dst_hash"] or "",
                    _iso_ns(row["src_mtime_ns"]),
                    _iso_ns(row["dst_mtime_ns"]),
                    "true" if row["hardlink"] else "false",
                    row["reason"] or "",
                ]
            )
    outputs["files_csv"] = str(files_csv)

    deletable_csv = out_path / "mirror-deletable.csv"
    with deletable_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["relative_path", "size", "src_hash", "src_mtime", "hardlink"]
        )
        for row in conn.execute(
            "SELECT rel_path, size, src_hash, src_mtime_ns, hardlink FROM files"
            " WHERE run_id = ? AND status = ? ORDER BY size DESC, rel_path COLLATE NOCASE",
            (run_id, STATUS_EQUAL),
        ):
            writer.writerow(
                [
                    row["rel_path"],
                    row["size"],
                    row["src_hash"] or "",
                    _iso_ns(row["src_mtime_ns"]),
                    "true" if row["hardlink"] else "false",
                ]
            )
    outputs["deletable_csv"] = str(deletable_csv)

    diff_csv = out_path / "mirror-hash-diff.csv"
    with diff_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["relative_path", "size", "src_hash", "dst_hash", "reason"]
        )
        for row in hash_diff_rows:
            writer.writerow(
                [
                    row["relative_path"],
                    row["size"],
                    row["src_hash"] or "",
                    row["dst_hash"] or "",
                    row["reason"],
                ]
            )
    outputs["hash_diff_csv"] = str(diff_csv)

    error_csv = out_path / "mirror-error.csv"
    with error_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["relative_path", "size", "status", "reason", "src_mtime"]
        )
        for row in error_rows:
            writer.writerow(
                [
                    row["relative_path"],
                    row["size"],
                    row["status"],
                    row["reason"],
                    row["src_mtime"],
                ]
            )
    outputs["error_csv"] = str(error_csv)

    report_md = out_path / "mirror-report.md"
    plan_json = out_path / "mirror-plan.json"
    outputs["report_md"] = str(report_md)
    outputs["plan_json"] = str(plan_json)
    report_md.write_text(
        _render_markdown(
            summary,
            top_folders,
            examples,
            hash_diff_rows,
            error_rows,
            progress_rows,
            run,
            scan,
            top,
            outputs,
            db_path,
        ),
        encoding="utf-8",
    )

    plan = {
        "schema": SCHEMA,
        "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        "generated_at": _now_iso(),
        "src": str(run["src"] or ""),
        "dst": str(run["dst"] or ""),
        "run": {
            "run_id": int(run["run_id"]),
            "started_at": run["started_at"],
            "finished_at": run["finished_at"],
            "status": run["status"],
            "elapsed_sec": run["elapsed_sec"],
            "workers": run["workers"],
            "hashed_pairs": run["hashed_pairs"],
            "reused_pairs": run["reused_pairs"],
        },
        "summary": summary,
        "scan": scan,
        "top_folders": top_folders,
        "deletable": {
            "files": summary["deletable_files"],
            "bytes": summary["deletable_bytes"],
            "csv": outputs["deletable_csv"],
        },
        "hash_diff": hash_diff_rows,
        "errors": error_rows,
        "examples": examples,
        "progress": progress_rows,
        "outputs": outputs,
        "safety": {
            "delete_implemented": False,
            "note": "この plan は削除を実行しません。削除機能は別フェーズです。",
        },
    }
    plan_json.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return outputs


def _render_markdown(
    summary: dict[str, Any],
    top_folders: list[dict[str, Any]],
    examples: list[dict[str, Any]],
    hash_diff_rows: list[dict[str, Any]],
    error_rows: list[dict[str, Any]],
    progress_rows: list[dict[str, Any]],
    run: sqlite3.Row,
    scan: dict[str, Any],
    top: int,
    outputs: dict[str, str],
    db_path: Path,
) -> str:
    by_status = summary["by_status"]
    lines: list[str] = [
        "# ミラー照合レポート（読み取り専用 / 削除はしていません）",
        "",
        f"- D側 (src): `{run['src']}`",
        f"- G側 (dst): `{run['dst']}`",
        f"- 生成: {_now_iso()}",
        f"- 実行: run {run['run_id']} / {run['status']} / "
        f"開始 {run['started_at']} / 所要 {run['elapsed_sec']} 秒",
        f"- ハッシュ: {HASH_ALGORITHM}（両側とも全文）/ "
        f"並列 {run['workers']} / 照合済み {int(run['hashed_pairs'] or 0):,} 組 / "
        f"再利用率 {int(run['reused_pairs'] or 0):,} 組",
        "",
        "> このレポートは検証結果だけです。削除・移動・リネーム・属性変更は 1 件も実行していません。",
        "> 削除候補は「両側のフル SHA-256 が一致したファイル」だけです。",
        "",
        "## 1. 全体集計",
        "",
        "| 判定 | 件数 | 容量 | 意味 |",
        "| --- | ---: | ---: | --- |",
    ]
    for status in STATUS_ORDER:
        values = by_status.get(status)
        if not values:
            continue
        lines.append(
            f"| {status} | {values['files']:,} | {_size(values['bytes'])} | "
            f"{STATUS_JA.get(status, status)} |"
        )
    lines += [
        "",
        f"- **削除候補（内容一致）: {summary['deletable_files']:,} ファイル / "
        f"{_bytes_text(summary['deletable_bytes'])}**",
        f"- keep 合計: {summary['keep_files']:,} ファイル / "
        f"{_bytes_text(summary['keep_bytes'])}",
        f"- エラー: {by_status.get(STATUS_ERROR, {}).get('files', 0):,} 件 / "
        f"{_bytes_text(by_status.get(STATUS_ERROR, {}).get('bytes', 0))}",
        f"- 内容不一致（hash_diff）: "
        f"{by_status.get(STATUS_HASH_DIFF, {}).get('files', 0):,} 件 / "
        f"{_bytes_text(by_status.get(STATUS_HASH_DIFF, {}).get('bytes', 0))}",
        f"- 未処理（pending）: "
        f"{by_status.get(STATUS_PENDING, {}).get('files', 0):,} 件 / "
        f"{_bytes_text(by_status.get(STATUS_PENDING, {}).get('bytes', 0))}",
        f"- 対象: D側 {summary['files']:,} ファイル / {_bytes_text(summary['bytes'])} / "
        f"フォルダ {summary['dirs']:,}",
        f"- hardlink 付きの削除候補: {summary['hardlink_deletable_files']:,} 件 / "
        f"{_bytes_text(summary['hardlink_deletable_bytes'])}"
        "（別リンクが残るため、削除しても空き容量は増えない場合があります）",
        "",
    ]
    dst_stats = (scan or {}).get("dst") or {}
    src_stats = (scan or {}).get("src") or {}
    if src_stats or dst_stats:
        lines += [
            "### 走査の内訳",
            "",
            "| 側 | ファイル | フォルダ | 再解析ファイル | 再解析フォルダ | 読めないフォルダ | 容量 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for label, stats in (("D (src)", src_stats), ("G (dst)", dst_stats)):
            lines.append(
                f"| {label} | {stats.get('files', 0):,} | {stats.get('dirs', 0):,} | "
                f"{stats.get('reparse_files', 0):,} | {stats.get('reparse_dirs', 0):,} | "
                f"{stats.get('unreadable_dirs', 0):,} | {_size(stats.get('bytes'))} |"
            )
        lines.append("")

    lines += [
        f"## 2. 上位フォルダ別の内訳（D 容量順 / 上位 {min(top, len(top_folders))} 件）",
        "",
        "| フォルダ | Dファイル | D容量 | 削除候補 | missing | size_diff | hash_diff | error | その他keep |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for bucket in top_folders[:top]:
        keep_bytes = bucket["keep_bytes"]
        other_keep = sum(
            keep_bytes.get(status, 0)
            for status in KEEP_STATUSES
            if status
            not in (
                STATUS_MISSING,
                STATUS_SIZE_DIFF,
                STATUS_HASH_DIFF,
                STATUS_ERROR,
            )
        )
        lines.append(
            f"| {bucket['folder']} | {bucket['files']:,} | {_size(bucket['bytes'])} | "
            f"{_size(bucket['deletable_bytes'])} ({bucket['deletable_files']:,}) | "
            f"{_size(keep_bytes.get(STATUS_MISSING, 0))} | "
            f"{_size(keep_bytes.get(STATUS_SIZE_DIFF, 0))} | "
            f"{_size(keep_bytes.get(STATUS_HASH_DIFF, 0))} | "
            f"{_size(keep_bytes.get(STATUS_ERROR, 0))} | "
            f"{_size(other_keep)} |"
        )
    if len(top_folders) > top:
        lines.append(f"| ... 他 {len(top_folders) - top:,} フォルダ | | | | | | | | |")
    lines.append("")

    lines += [
        "## 3. 内容不一致（hash_diff）- 削除不可",
        "",
        f"件数: {len(hash_diff_rows):,} / "
        f"容量: {_bytes_text(sum(row['size'] for row in hash_diff_rows))}",
        "",
    ]
    if hash_diff_rows:
        lines += [
            "| 相対パス | サイズ | D側 SHA-256 | G側 SHA-256 | 理由 |",
            "| --- | ---: | --- | --- | --- |",
        ]
        for row in hash_diff_rows[:200]:
            lines.append(
                f"| `{row['relative_path']}` | {_size(row['size'])} | "
                f"`{(row['src_hash'] or '')[:23]}` | `{(row['dst_hash'] or '')[:23]}` | "
                f"{row['reason']} |"
            )
        if len(hash_diff_rows) > 200:
            lines.append(f"| ... 他 {len(hash_diff_rows) - 200:,} 件 | | | | |")
    else:
        lines.append("内容が一致しなかったファイルはありません。")
    lines.append("")

    lines += [
        "## 4. エラー（読めない・不明）- 削除不可",
        "",
        f"件数: {len(error_rows):,} / "
        f"容量: {_bytes_text(sum(row['size'] for row in error_rows))}",
        "",
    ]
    if error_rows:
        lines += [
            "| 相対パス | サイズ | 理由 |",
            "| --- | ---: | --- |",
        ]
        for row in error_rows[:200]:
            lines.append(
                f"| `{row['relative_path']}` | {_size(row['size'])} | {row['reason']} |"
            )
        if len(error_rows) > 200:
            lines.append(f"| ... 他 {len(error_rows) - 200:,} 件 | | |")
    else:
        lines.append("エラーはありません。")
    lines.append("")

    lines += [
        "## 5. 削除候補の代表例（大きい順）",
        "",
    ]
    if examples:
        lines += [
            "| 相対パス | サイズ | D側 mtime | hardlink |",
            "| --- | ---: | --- | --- |",
        ]
        for row in examples:
            lines.append(
                f"| `{row['relative_path']}` | {_size(row['size'])} | "
                f"{row['src_mtime'] or '-'} | {'yes' if row['hardlink'] else 'no'} |"
            )
    else:
        lines.append("削除候補はありません。")
    lines.append("")

    lines += [
        "## 6. 進捗（フォルダごと）",
        "",
        "| 時刻 | 段階 | フォルダ | 処理件数 | 照合件数 | 読んだ容量 | 経過 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for row in progress_rows[:300]:
        lines.append(
            f"| {row['ts']} | {row['stage']} | {row['top'] or '-'} | "
            f"{row['files']:,} | {row['hashed']:,} | {_size(row['bytes'])} | "
            f"{row['elapsed_sec']:.0f} 秒 |"
        )
    if len(progress_rows) > 300:
        lines.append(f"| ... 他 {len(progress_rows) - 300:,} 件 | | | | | | |")
    lines.append("")

    lines += ["## 7. 出力ファイル", ""]
    for label, path in outputs.items():
        lines.append(f"- {label}: `{path}`")
    src_text = str(run["src"] or "")
    dst_text = str(run["dst"] or "")
    db_text = str(db_path)
    out_text = str(Path(outputs["report_md"]).parent)
    lines += [
        "",
        "## 8. 再現コマンド",
        "",
        "```",
        f'python -m backupkit mirror index --src "{src_text}" --dst "{dst_text}" '
        f'--db "{db_text}" --resume',
        f'python -m backupkit mirror report --db "{db_text}" --out "{out_text}"',
        "```",
        "",
        "## 9. 注意",
        "",
        "- 判定は相対パスの大小文字無視の対応 + 両側フル SHA-256 一致だけです。",
        "- 再解析ポイント / ジャンクションは辿らず、reparse として keep にしています。",
        "- pending が残っている場合、その実行は途中です。同じ --db に --resume を付けて再実行してください。",
        "- hardlink（D側 st_nlink > 1）はフラグを立てています。削除しても容量が空かない可能性があります。",
        "- このツールに削除機能はありません（第2フェーズで別途実装）。",
        "",
    ]
    return "\n".join(lines)
