"""Duplicate detection for backupkit (read-only, dry-run only).

Pipeline
--------
1. metadata grouping: same file name (case-insensitive by default) + exact
   byte size, at least two copies;
2. sample filter: SHA-256 over the head, middle, and tail N-byte samples of
   each copy. Two byte-identical files must have identical samples, so a group
   whose samples are all distinct cannot contain a duplicate;
3. full SHA-256 verification for the sample buckets that still collide;
4. keep-one candidate list: per content-identical subgroup, one copy is the
   keeper and the others are shown as deletion candidates.

`docs/dedup-safety.md` explains why step 3 is mandatory: the J: survey found
4 of 40 spot-checked groups where "same name + same size" was not the same
content (unfinished copies with a zero-filled tail). This module therefore
never treats name+size as evidence of equality.

SAFETY: this module never deletes, moves, renames, or writes a file. It opens
files read-only. Deletion is a separate, approval-gated command
(`backupctl dedup delete`, see `delete.py` and `docs/dedup-safety.md`).
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import APP_NAME, IDENTITY, __version__
from .config import HARD_EXCLUDED_DRIVES
from .drives import EXCLUDED_DIR_NAMES
from .scoring import keeper_score, keeper_sort_key

SCHEMA = "backupkit.dedup/v1"
HASH_ALGORITHMS = ("sha256", "sha1", "md5", "blake2b")
DEFAULT_ALGORITHM = "sha256"
DEFAULT_SAMPLE_BYTES = 64 * 1024  # head + middle + tail samples
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB
ZERO_TAIL_MIN_BYTES = 64 * 1024

# OS / tool metadata that must never be treated as user data.
SYSTEM_FILE_NAMES = frozenset(
    {
        "desktop.ini",
        "thumbs.db",
        "indexervolumeguid",
        "wpsettings.dat",
        "fseventsd-uuid",
        ".ds_store",
        ".localized",
        "ehthumbs.db",
    }
)
SYSTEM_FILE_PREFIXES = ("._",)

# Resolve-style throw-away caches and copies.
CACHE_DIR_NAMES = frozenset(
    {
        "cache",
        ".cache",
        "optimizedmedia",
        "optimized media",
        "proxy",
        "proxies",
        "gallery",
        "render cache",
    }
)
# Snapshot folders such as 20260311_120610_BMCC6K.
SNAPSHOT_DIR_RE = re.compile(r"^\d{8}[_-]\d{6}(?:[_-].*)?$")
# Folder mirrors seen on J: (Cam_Backup / Camera_BU / backupkit ...).
MIRROR_DIR_NAMES = frozenset(
    {"cam_backup", "camera_bu", "camera_bk", "backupkit", "_backup"}
)
# Resolve projects that copy media instead of referencing it.
MEDIA_DIR_NAMES = frozenset({"mediafiles"})
ARCHIVE_EXTENSIONS = frozenset(
    {".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".zst"}
)
CAMERA_FILE_RE = re.compile(r"^[a-z]\d{3}[_-]\d{8}[_-]c\d{3}", re.IGNORECASE)

# Lower penalty = better keeper. A zero-filled tail is a hard warning.
KIND_PENALTY = {
    "camera_dump": 0,
    "other": 5,
    "archive": 10,
    "project_media": 30,
    "backup_mirror": 40,
    "snapshot": 50,
    "cache": 60,
    "system_metadata": 90,
}

KIND_JA = {
    "camera_dump": "カメラ素材",
    "archive": "アーカイブ",
    "other": "その他",
    "project_media": "プロジェクト取込",
    "backup_mirror": "複製フォルダ",
    "snapshot": "日付スナップショット",
    "cache": "キャッシュ",
    "system_metadata": "システム",
}
STATUS_JA = {
    "verified": "内容一致",
    "split": "一部のみ一致",
    "mismatch": "内容不一致",
    "unverified": "未照合",
}
ROLE_JA = {
    "keeper": "保持",
    "candidate": "削除候補",
    "distinct": "別内容",
    "unverified": "未照合",
}
RISK_JA = {
    "zero_filled_tail": "末尾ゼロ埋め",
    "hash_error": "読取失敗",
    "size_changed": "照合中にサイズ変化",
}

Progress = Callable[[str, int, int], None]


class DedupError(RuntimeError):
    """Raised when a dedup scan cannot run safely (bad root, write attempt)."""


class CancelledError(DedupError):
    """Raised when a caller cancels a dedup scan."""


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CancelledError("キャンセルされました。")


def _effective_workers(workers: int) -> int:
    """Turn ``workers=0`` (auto) into a conservative thread count."""
    if workers > 0:
        return workers
    return min(4, max(1, os.cpu_count() or 2))


# ----------------------------------------------------------------- helpers


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    try:
        return os.path.commonpath([_norm(child), _norm(parent)]) == _norm(parent)
    except ValueError:
        return False


def _iso_ns(ns: int) -> str:
    if not ns:
        return ""
    base = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(microseconds=ns // 1000)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _reparse_point(st: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & mask) or stat.S_ISLNK(st.st_mode)


def is_system_metadata(name: str) -> bool:
    """True for OS/tool metadata files that are never dedup candidates."""
    lowered = str(name).casefold()
    return lowered in SYSTEM_FILE_NAMES or lowered.startswith(SYSTEM_FILE_PREFIXES)


def classify_path(path: str | os.PathLike[str], relative_dirs: Iterable[str] = ()) -> str:
    """Classify a file by its folder chain and name (no filesystem access).

    `relative_dirs` is the chain from the scan root down to the file's parent,
    so the root's own name (for example ``J:`` or a temp folder) never affects
    the classification.
    """
    name = Path(str(path)).name
    if is_system_metadata(name):
        return "system_metadata"
    dirs = [str(part).casefold() for part in relative_dirs if str(part) not in ("", ".")]
    if any(part in CACHE_DIR_NAMES for part in dirs):
        return "cache"
    if any(part in MEDIA_DIR_NAMES for part in dirs):
        return "project_media"
    if any(part in MIRROR_DIR_NAMES for part in dirs):
        return "backup_mirror"
    if any(SNAPSHOT_DIR_RE.match(part) for part in dirs):
        return "snapshot"
    if Path(name).suffix.casefold() in ARCHIVE_EXTENSIONS:
        return "archive"
    if CAMERA_FILE_RE.match(name):
        return "camera_dump"
    return "other"


def _hasher(algorithm: str):
    try:
        return hashlib.new(algorithm)
    except ValueError as exc:  # pragma: no cover - guarded by ScanOptions
        raise DedupError(f"未対応のハッシュ方式です: {algorithm}") from exc


def _trailing_zero_run(block: bytes | bytearray | memoryview) -> int:
    """Count trailing NUL bytes without scanning the common non-zero tail."""
    if not block or block[-1] != 0:
        return 0
    if isinstance(block, memoryview):
        block = block.tobytes()
    return len(block) - len(block.rstrip(b"\x00"))


def _zero_tail_flag(trailing_zero_bytes: int, sample_block: int) -> bool:
    """A whole zero tail sample is enough of a warning to mark, not to delete."""
    return trailing_zero_bytes > 0 and trailing_zero_bytes >= min(
        sample_block, ZERO_TAIL_MIN_BYTES
    )


# -------------------------------------------------------------------- model


@dataclass(frozen=True)
class ScanOptions:
    """Knobs for one dedup scan. Defaults are the safe production settings."""

    ignore_case: bool = True
    min_size: int = 0
    include_zero: bool = False
    exclude_cache: bool = False
    full_hash: bool = True
    algorithm: str = DEFAULT_ALGORITHM
    sample_bytes: int = DEFAULT_SAMPLE_BYTES
    chunk_bytes: int = DEFAULT_CHUNK_BYTES
    max_groups: int | None = None
    max_files: int | None = None
    workers: int = 0

    def __post_init__(self) -> None:
        if self.algorithm not in HASH_ALGORITHMS:
            raise DedupError(
                f"未対応のハッシュ方式です: {self.algorithm} "
                f"（{' / '.join(HASH_ALGORITHMS)}）"
            )
        if self.min_size < 0:
            raise DedupError("min_size は 0 以上にしてください。")
        if self.sample_bytes < 4096:
            raise DedupError("sample_bytes は 4096 以上にしてください。")
        if self.chunk_bytes < 4096:
            raise DedupError("chunk_bytes は 4096 以上にしてください。")
        if self.max_groups is not None and self.max_groups < 1:
            raise DedupError("max_groups は 1 以上にしてください。")
        if self.max_files is not None and self.max_files < 1:
            raise DedupError("max_files は 1 以上にしてください。")
        if self.workers < 0:
            raise DedupError("workers は 0 以上にしてください。")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ignore_case": self.ignore_case,
            "min_size": self.min_size,
            "include_zero": self.include_zero,
            "exclude_cache": self.exclude_cache,
            "full_hash": self.full_hash,
            "algorithm": self.algorithm,
            "sample_bytes": self.sample_bytes,
            "chunk_bytes": self.chunk_bytes,
            "max_groups": self.max_groups,
            "max_files": self.max_files,
            "workers": self.workers,
            "follow_symlinks": False,
        }


@dataclass(frozen=True)
class FileEntry:
    path: str
    name: str
    size: int
    mtime_ns: int
    depth: int
    kind: str
    root: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "size": self.size,
            "mtime": _iso_ns(self.mtime_ns),
            "depth": self.depth,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class HashResult:
    digest: str
    hashed_bytes: int
    trailing_zero_bytes: int
    error: str | None = None


@dataclass
class _Member:
    entry: FileEntry
    sample: str | None = None
    sample_full: bool = False
    digest: str | None = None
    trailing_zero_bytes: int = 0
    tail_exact: bool = False
    error: str | None = None
    risk: list[str] = field(default_factory=list)
    review_required: bool = False
    role: str = "distinct"

    def to_dict(self) -> dict[str, Any]:
        data = self.entry.to_dict()
        data.update(
            {
                "role": self.role,
                "sample_hash": self.sample,
                "hash": self.digest,
                "hashed": self.digest is not None,
                "risk": list(self.risk),
                "zero_tail_bytes": self.trailing_zero_bytes,
                "zero_tail_exact": self.tail_exact,
            }
        )
        return data


# ------------------------------------------------------------- root / scan


def normalize_roots(
    roots: Iterable[str | os.PathLike[str]],
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> list[Path]:
    """Validate scan roots: existing folders, never C:/S:, nested roots merged."""
    banned = {str(x).strip().rstrip(":\\/").upper() for x in excluded_drives}
    banned |= set(HARD_EXCLUDED_DRIVES)

    normalized: list[Path] = []
    for raw in roots:
        text = os.path.expandvars(str(raw)).strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1]
        if not text:
            raise DedupError("走査対象が空です。")
        path = Path(os.path.abspath(os.path.expanduser(text)))
        drive = path.drive
        if len(drive) != 2 or drive[1] != ":":
            raise DedupError(f"ドライブを判定できません: {path}")
        if drive[0].upper() in banned:
            raise DedupError(
                f"対象外のドライブです（C: / S: は常に対象外）: {path}"
            )
        if not path.exists() or not path.is_dir():
            raise DedupError(f"対象フォルダがありません: {path}")
        normalized.append(Path(os.path.normpath(str(path))))

    if not normalized:
        raise DedupError("走査対象が指定されていません。")

    kept: list[Path] = []
    for path in sorted({p for p in normalized}, key=lambda p: (len(str(p)), str(p).casefold())):
        if any(_is_within(path, parent) for parent in kept):
            continue
        kept.append(path)
    return kept


def scan_tree(
    roots: Iterable[Path],
    options: ScanOptions,
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> tuple[list[FileEntry], dict[str, int], list[str]]:
    """Collect regular-file metadata under `roots` without following links.

    The iterative ``os.scandir`` walk consumes the cached ``DirEntry.stat``
    result, avoiding a second metadata syscall per file on Windows.  Directory
    reparse points are counted and skipped just like ``os.walk(followlinks=False)``.
    """
    entries: list[FileEntry] = []
    skipped: dict[str, int] = {
        "excluded_dir": 0,
        "system_file": 0,
        "zero_byte": 0,
        "small": 0,
        "symlink": 0,
        "stat_error": 0,
        "not_regular": 0,
        "unreadable_dir": 0,
    }
    warnings: list[str] = []
    truncated = False
    scanned = 0

    for root in roots:
        _check_cancel(cancel)
        root_text = str(root)
        stack: list[tuple[str, tuple[str, ...], int]] = [(root_text, (), 0)]
        while stack:
            _check_cancel(cancel)
            current, relative_dirs, depth = stack.pop()
            try:
                iterator = os.scandir(current)
            except OSError:
                skipped["unreadable_dir"] += 1
                continue
            child_dirs: list[tuple[str, tuple[str, ...], int]] = []
            with iterator:
                for entry in iterator:
                    _check_cancel(cancel)
                    scanned += 1
                    filename = entry.name
                    lowered = filename.casefold()
                    if progress is not None and scanned % 2000 == 0:
                        progress("scan", len(entries), 0)
                    _check_cancel(cancel)
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        skipped["stat_error"] += 1
                        continue
                    if _reparse_point(st):
                        skipped["symlink"] += 1
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if lowered in EXCLUDED_DIR_NAMES:
                            skipped["excluded_dir"] += 1
                            continue
                        if options.exclude_cache and lowered in CACHE_DIR_NAMES:
                            skipped["excluded_dir"] += 1
                            continue
                        child_dirs.append(
                            (
                                entry.path,
                                relative_dirs + (filename,),
                                depth + 1,
                            )
                        )
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        skipped["not_regular"] += 1
                        continue
                    if is_system_metadata(filename):
                        skipped["system_file"] += 1
                        continue
                    if st.st_size == 0 and not options.include_zero:
                        skipped["zero_byte"] += 1
                        continue
                    if st.st_size < options.min_size:
                        skipped["small"] += 1
                        continue
                    kind = classify_path(entry.path, relative_dirs)
                    if options.exclude_cache and kind == "cache":
                        skipped["excluded_dir"] += 1
                        continue
                    entries.append(
                        FileEntry(
                            path=entry.path,
                            name=filename,
                            size=int(st.st_size),
                            mtime_ns=int(st.st_mtime_ns),
                            depth=depth,
                            kind=kind,
                            root=root_text,
                        )
                    )
                    if (
                        options.max_files is not None
                        and len(entries) >= options.max_files
                    ):
                        truncated = True
                        break
            if truncated:
                break
            stack.extend(reversed(child_dirs))
        if progress is not None:
            progress("scan", len(entries), 0)
        _check_cancel(cancel)
        if truncated:
            warnings.append(
                f"max_files={options.max_files} に達したため走査を打ち切りました。"
                "結果は部分的なものです。"
            )
            break

    return entries, skipped, warnings


# ---------------------------------------------------------------- hashing


def hash_file(
    path: str | os.PathLike[str],
    algorithm: str = DEFAULT_ALGORITHM,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> HashResult:
    """Full-file digest; also returns the exact run of trailing zero bytes."""
    digest = _hasher(algorithm)
    total = 0
    trailing = 0
    buffer = bytearray(chunk_bytes)
    view = memoryview(buffer)
    try:
        with open(path, "rb") as handle:
            while True:
                count = handle.readinto(buffer)
                if not count:
                    break
                block = view[:count]
                digest.update(block)
                total += count
                zeros = _trailing_zero_run(block)
                trailing = trailing + zeros if zeros == count else zeros
    except OSError as exc:
        return HashResult(digest="", hashed_bytes=total, trailing_zero_bytes=trailing, error=str(exc))
    return HashResult(
        digest=f"{algorithm}:{digest.hexdigest()}",
        hashed_bytes=total,
        trailing_zero_bytes=trailing,
    )


def sample_hash(
    path: str | os.PathLike[str],
    size: int,
    algorithm: str = DEFAULT_ALGORITHM,
    sample_bytes: int = DEFAULT_SAMPLE_BYTES,
) -> HashResult:
    """Digest of head/middle/tail samples (read-only, cheap).

    For files larger than three sample blocks a middle sample is included, so
    differences far from both ends cannot hide behind an identical sample.
    """
    digest = _hasher(algorithm)
    digest.update(f"n{size};".encode("ascii"))
    block = max(1, int(sample_bytes))
    head = b""
    middle = b""
    tail = b""
    total = 0
    trailing = 0
    try:
        with open(path, "rb") as handle:
            head = handle.read(min(size, block))
            if size > len(head):
                if size > block * 3:
                    mid_offset = (size - block) // 2
                    handle.seek(mid_offset)
                    middle = handle.read(block)
                offset = max(len(head), size - block)
                handle.seek(offset)
                tail = handle.read(size - offset)
        digest.update(head)
        if middle:
            digest.update(middle)
        digest.update(tail)
        total = len(head) + len(middle) + len(tail)
        trailing = _trailing_zero_run(tail) if tail else 0
    except OSError as exc:
        return HashResult(digest="", hashed_bytes=total, trailing_zero_bytes=trailing, error=str(exc))
    return HashResult(
        digest=f"{algorithm}-sample:{digest.hexdigest()}",
        hashed_bytes=total,
        trailing_zero_bytes=trailing,
    )


# ---------------------------------------------------------------- grouping


def group_entries(
    entries: Iterable[FileEntry], ignore_case: bool = True
) -> list[list[FileEntry]]:
    """Same name (+ same size) buckets with at least two copies."""
    buckets: dict[tuple[str, int], list[FileEntry]] = {}
    for entry in entries:
        key = (entry.name.casefold() if ignore_case else entry.name, entry.size)
        buckets.setdefault(key, []).append(entry)
    groups = [
        sorted(members, key=lambda item: (item.depth, item.path.casefold()))
        for members in buckets.values()
        if len(members) >= 2
    ]
    groups.sort(
        key=lambda members: (
            -(members[0].size * (len(members) - 1)),
            -members[0].size,
            members[0].name.casefold(),
        )
    )
    return groups


def _keeper_sort_key(member: _Member) -> tuple:
    """Skill-compatible score plus a hard zero-tail penalty (see scoring.py)."""
    return keeper_sort_key(member.entry.path, member.entry.mtime_ns, member.risk)


def _keeper_reason(member: _Member) -> str:
    parts = [KIND_JA.get(member.entry.kind, member.entry.kind)]
    if "zero_filled_tail" not in member.risk:
        parts.append("末尾ゼロなし")
    parts.append(f"深さ{member.entry.depth}")
    parts.append(f"score {keeper_score(member.entry.path):.1f}")
    return " / ".join(parts)


@dataclass
class _GroupWork:
    group_id: str
    members: list[FileEntry]
    states: list[_Member]


def _preview_group(work: _GroupWork) -> dict[str, Any]:
    """Metadata-only group view: no file contents are read."""
    for state in work.states:
        state.role = "unverified"
    return {
        "id": work.group_id,
        "name": work.members[0].name,
        "size": work.members[0].size,
        "copies": len(work.members),
        "kind": _dominant_kind(work.states),
        "status": "unverified",
        "review_required": True,
        "hash_mismatch": None,
        "keeper": None,
        "keepers": [],
        "candidates": [],
        "reclaim_bytes": 0,
        "subgroups": [],
        "members": sorted(
            (state.to_dict() for state in work.states),
            key=lambda item: item["path"].casefold(),
        ),
    }


def _phase1_hash(
    state: _Member,
    options: ScanOptions,
    cancel: threading.Event | None,
) -> HashResult:
    _check_cancel(cancel)
    entry = state.entry
    if entry.size <= options.sample_bytes:
        return hash_file(entry.path, options.algorithm, options.chunk_bytes)
    return sample_hash(
        entry.path, entry.size, options.algorithm, options.sample_bytes
    )


def _apply_phase1(
    state: _Member,
    result: HashResult,
    options: ScanOptions,
    stats: dict[str, int],
) -> None:
    entry = state.entry
    if entry.size <= options.sample_bytes:
        if result.error:
            state.error = result.error
            state.risk.append("hash_error")
            state.review_required = True
            return
        state.sample = result.digest
        state.sample_full = True
        state.digest = result.digest
        state.trailing_zero_bytes = result.trailing_zero_bytes
        state.tail_exact = True
        stats["hashed_files"] += 1
        stats["hashed_bytes"] += result.hashed_bytes
        if result.hashed_bytes != entry.size:
            state.risk.append("size_changed")
            state.review_required = True
    else:
        if result.error:
            state.error = result.error
            state.risk.append("hash_error")
            state.review_required = True
            return
        state.sample = result.digest
        state.trailing_zero_bytes = result.trailing_zero_bytes
        stats["sampled_files"] += 1
        stats["sampled_bytes"] += result.hashed_bytes
    if _zero_tail_flag(state.trailing_zero_bytes, options.sample_bytes):
        state.risk.append("zero_filled_tail")
        state.review_required = True


def _phase2_candidates(works: Iterable[_GroupWork]) -> list[_Member]:
    """Full-hash only the members whose samples still collide."""
    tasks: list[_Member] = []
    for work in works:
        buckets: dict[str, list[_Member]] = {}
        for state in work.states:
            if state.sample:
                buckets.setdefault(state.sample, []).append(state)
        for bucket in buckets.values():
            if len(bucket) < 2:
                continue
            for state in bucket:
                if not state.sample_full and not state.error:
                    tasks.append(state)
    return tasks


def _phase2_hash(
    state: _Member,
    options: ScanOptions,
    cancel: threading.Event | None,
) -> HashResult:
    _check_cancel(cancel)
    return hash_file(state.entry.path, options.algorithm, options.chunk_bytes)


def _apply_phase2(
    state: _Member,
    result: HashResult,
    stats: dict[str, int],
) -> None:
    stats["hashed_files"] += 1
    stats["hashed_bytes"] += result.hashed_bytes
    if result.error:
        state.error = result.error
        state.risk.append("hash_error")
        state.review_required = True
        return
    state.digest = result.digest
    state.trailing_zero_bytes = result.trailing_zero_bytes
    state.tail_exact = True
    if result.hashed_bytes != state.entry.size:
        state.risk.append("size_changed")
        state.review_required = True
    if "zero_filled_tail" in state.risk and result.trailing_zero_bytes == 0:
        state.risk.remove("zero_filled_tail")


def _finish_group(work: _GroupWork) -> dict[str, Any]:
    states = work.states
    members = work.members
    content: dict[str, list[_Member]] = {}
    for state in states:
        if state.digest:
            content.setdefault(state.digest, []).append(state)
        elif state.sample and "hash_error" not in state.risk:
            # A unique sample cannot be byte-identical to any other copy.
            state.role = "distinct"
        else:
            state.role = "unverified"

    subgroups: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    keepers: list[dict[str, Any]] = []
    for digest, bucket in sorted(
        content.items(), key=lambda item: (-sum(s.entry.size for s in item[1]), item[0])
    ):
        if len(bucket) < 2:
            bucket[0].role = "distinct"
            continue
        bucket.sort(key=_keeper_sort_key)
        keeper = bucket[0]
        keeper.role = "keeper"
        keeper_dict = keeper.to_dict()
        keeper_dict["reason"] = _keeper_reason(keeper)
        keepers.append(keeper_dict)
        subgroup_candidates = []
        for state in bucket[1:]:
            state.role = "candidate"
            subgroup_candidates.append(state.to_dict())
        candidates.extend(subgroup_candidates)
        subgroups.append(
            {
                "hash": digest,
                "copies": len(bucket),
                "keeper": keeper.entry.path,
                "candidates": [item["path"] for item in subgroup_candidates],
                "reclaim_bytes": sum(item.entry.size for item in bucket[1:]),
            }
        )

    all_hashed = all(state.digest for state in states)
    distinct_hashes = {state.digest for state in states if state.digest}
    errored = any(state.error for state in states)
    if all_hashed and len(distinct_hashes) == 1:
        status = "verified"
    elif subgroups:
        status = "split"
    elif all_hashed:
        # Every copy was full-hashed and all digests differ.
        status = "mismatch"
    elif (
        not errored
        and all(state.sample for state in states)
        and len({state.sample for state in states if state.sample}) == len(states)
    ):
        # Distinct samples prove that no two copies can be byte-identical.
        status = "mismatch"
    else:
        status = "unverified"

    review_required = any(
        state.review_required or "zero_filled_tail" in state.risk
        for state in states
    )
    reclaim = sum(item["size"] for item in candidates)
    return {
        "id": work.group_id,
        "name": members[0].name,
        "size": members[0].size,
        "copies": len(members),
        "kind": _dominant_kind(states),
        "status": status,
        "review_required": review_required,
        "hash_mismatch": None if status == "unverified" else status != "verified",
        "keeper": keepers[0] if keepers else None,
        "keepers": keepers,
        "candidates": sorted(candidates, key=lambda item: item["path"].casefold()),
        "reclaim_bytes": reclaim,
        "subgroups": subgroups,
        "members": sorted(
            (state.to_dict() for state in states),
            key=lambda item: (item["role"] != "keeper", item["path"].casefold()),
        ),
    }


def _dominant_kind(states: list[_Member]) -> str:
    """Kind of the most redundant copy (highest penalty), for the UI column."""
    return max(
        (state.entry.kind for state in states),
        key=lambda kind: (KIND_PENALTY.get(kind, 25), kind),
    )


# ------------------------------------------------------------------ public


def _run_hash_jobs(
    tasks: list[_Member],
    worker: Callable[[_Member], HashResult],
    executor: ThreadPoolExecutor | None,
    cancel: threading.Event | None,
    progress: Progress | None,
) -> list[HashResult]:
    if not tasks:
        return []
    _check_cancel(cancel)
    iterator = (
        executor.map(worker, tasks)
        if executor is not None and len(tasks) > 1
        else map(worker, tasks)
    )
    results: list[HashResult] = []
    for index, result in enumerate(iterator, 1):
        results.append(result)
        if progress is not None and (index == len(tasks) or index % 200 == 0):
            progress("hash", index, len(tasks))
        _check_cancel(cancel)
    _check_cancel(cancel)
    return results


def plan_dedup(
    roots: Iterable[str | os.PathLike[str]],
    options: ScanOptions | None = None,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Run the read-only detection pipeline and return a JSON-ready plan."""
    options = options or ScanOptions()
    started = time.monotonic()
    normalized = normalize_roots(roots, excluded_drives)
    entries, skipped, scan_warnings = scan_tree(
        normalized, options, progress, cancel=cancel
    )

    _check_cancel(cancel)
    metadata_groups = group_entries(entries, options.ignore_case)
    selected = (
        metadata_groups
        if options.max_groups is None
        else metadata_groups[: options.max_groups]
    )
    truncated = len(selected) < len(metadata_groups)

    stats: dict[str, int] = {
        "sampled_files": 0,
        "sampled_bytes": 0,
        "hashed_files": 0,
        "hashed_bytes": 0,
    }
    works = [
        _GroupWork(
            group_id=f"dup-{index + 1:06d}",
            members=members,
            states=[_Member(entry) for entry in members],
        )
        for index, members in enumerate(selected)
    ]

    groups: list[dict[str, Any]]
    if not options.full_hash:
        groups = [_preview_group(work) for work in works]
    else:
        effective_workers = _effective_workers(options.workers)
        phase1 = [state for work in works for state in work.states]
        executor = (
            ThreadPoolExecutor(max_workers=effective_workers)
            if effective_workers > 1 and len(phase1) > 1
            else None
        )
        try:
            phase1_results = _run_hash_jobs(
                phase1,
                lambda state: _phase1_hash(state, options, cancel),
                executor,
                cancel,
                progress,
            )
            for state, result in zip(phase1, phase1_results):
                _apply_phase1(state, result, options, stats)

            phase2 = _phase2_candidates(works)
            phase2_results = _run_hash_jobs(
                phase2,
                lambda state: _phase2_hash(state, options, cancel),
                executor,
                cancel,
                progress,
            )
            for state, result in zip(phase2, phase2_results):
                _apply_phase2(state, result, stats)
        finally:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
        groups = [_finish_group(work) for work in works]

    groups.sort(key=lambda group: (-group["reclaim_bytes"], -group["size"], group["name"].casefold()))
    for index, group in enumerate(groups):
        group["id"] = f"dup-{index + 1:06d}"

    candidate_files = sum(len(group["candidates"]) for group in groups)
    candidate_bytes = sum(group["reclaim_bytes"] for group in groups)
    duplicate_files = sum(
        sum(sub["copies"] for sub in group["subgroups"]) for group in groups
    )
    status_counts: dict[str, int] = {}
    for group in groups:
        status_counts[group["status"]] = status_counts.get(group["status"], 0) + 1

    summary = {
        "files_seen": len(entries),
        "files_skipped": skipped,
        "groups_metadata": len(metadata_groups),
        "groups": len(groups),
        "groups_truncated": truncated,
        "groups_by_status": status_counts,
        "review_required_groups": sum(
            1 for group in groups if group["review_required"]
        ),
        "duplicate_files": duplicate_files,
        "candidate_files": candidate_files,
        "candidate_bytes": candidate_bytes,
        "keeper_files": sum(len(group["keepers"]) for group in groups),
        "hashed_files": stats["hashed_files"],
        "hashed_bytes": stats["hashed_bytes"],
        "sampled_files": stats["sampled_files"],
        "sampled_bytes": stats["sampled_bytes"],
        "elapsed_sec": round(time.monotonic() - started, 3),
    }

    warnings: list[str] = list(scan_warnings)
    warnings.append(
        "同名・同サイズは内容同一の保証ではありません。削除候補はフルハッシュ一致だけから作っています。"
    )
    warnings.append(
        "このコマンドは削除しません。削除は `dedup delete`（承認ファイル必須・フルハッシュ再検証）だけが行います。"
    )
    warnings.append("C: と S: は常に対象外です。シンボリックリンク / ジャンクションは追跡しません。")
    if options.exclude_cache:
        warnings.append(
            "キャッシュ系フォルダ（Cache / Proxy / Gallery 等）は走査から除外しました。"
        )
    if not options.full_hash:
        warnings.append(
            "フルハッシュ照合を行っていません（--no-full-hash）。この結果は削除判断に使えません。"
        )
    if truncated:
        warnings.append(
            f"max_groups={options.max_groups} のため上位 {len(selected)} グループのみ解析しました。"
        )
    if summary["review_required_groups"]:
        warnings.append(
            "末尾ゼロ埋め（未完コピーの疑い）などの理由で手動確認が必要なグループがあります。"
        )

    return {
        "ok": True,
        "command": "dedup",
        "mode": "scan",
        "schema": SCHEMA,
        "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "dry_run": True,
        "roots": [str(path) for path in normalized],
        "options": options.to_dict(),
        "excluded_drives": sorted(
            {str(x).upper().rstrip(":\\/") for x in excluded_drives}
            | set(HARD_EXCLUDED_DRIVES)
        ),
        "hash": {
            "algorithm": options.algorithm,
            "full_hash": options.full_hash,
            "sample_bytes_per_end": options.sample_bytes,
            "sample_covers_whole_file_below": options.sample_bytes,
        },
        "summary": summary,
        "groups": groups,
        "safety": {
            "delete_implemented": True,
            "delete_command": "backupctl dedup delete",
            "delete_enabled": False,
            "dry_run_only": True,
            "requires_full_hash": True,
            "requires_owner_approval": True,
            "write_operations": [],
            "policy_doc": "docs/dedup-safety.md",
            "excluded_drives": sorted(
                {str(x).upper().rstrip(":\\/") for x in excluded_drives}
                | set(HARD_EXCLUDED_DRIVES)
            ),
            "system_file_rules": sorted(SYSTEM_FILE_NAMES),
            "excluded_dir_names": sorted(EXCLUDED_DIR_NAMES),
        },
        "warnings": warnings,
    }
