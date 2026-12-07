"""Source fingerprints and manifest keys.

A fingerprint is the compact identity of a source volume + scope:
volume serial, volume label, volume total bytes, file count and newest mtime.
It is deliberately cheap (metadata only): no file contents are read and no
hashes are calculated. This is enough to answer "did this card change?" while
remaining usable on multi-terabyte camera disks.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from .drives import EXCLUDED_DIR_NAMES, Volume


class FingerprintError(RuntimeError):
    """Raised when a source cannot be fingerprinted safely."""


class CancelledError(FingerprintError):
    """Raised when a caller cancels a fingerprint walk."""


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CancelledError("キャンセルされました。")


def _is_reparse_point(st: os.stat_result) -> bool:
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & mask) or stat.S_ISLNK(st.st_mode)


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    child_n = _norm(child)
    parent_n = _norm(parent)
    try:
        return os.path.commonpath([child_n, parent_n]) == parent_n
    except ValueError:
        return False


def _iso_ns(ns: int) -> str:
    if not ns:
        return ""
    base = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(microseconds=ns // 1000)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def normalize_sources(volume: Volume, sources: Iterable[str | os.PathLike[str]]) -> list[Path]:
    """Validate sources, keep them on one volume, and drop nested duplicates."""
    root_drive = Path(volume.root).drive.upper()
    normalized: list[Path] = []
    for raw in sources:
        path = Path(os.path.abspath(os.path.expanduser(str(raw))))
        if path.drive.upper() != root_drive:
            raise FingerprintError(
                f"ソースがボリューム {volume.letter}: の外にあります: {path}"
            )
        if not path.exists() or not path.is_dir():
            raise FingerprintError(f"ソースフォルダがありません: {path}")
        if path.name.casefold() in EXCLUDED_DIR_NAMES:
            raise FingerprintError(f"除外フォルダはソースにできません: {path}")
        normalized.append(path)

    if not normalized:
        raise FingerprintError("ソースフォルダが指定されていません。")

    unique = sorted(
        {Path(os.path.normpath(str(p))) for p in normalized},
        key=lambda p: (len(str(p)), str(p).casefold()),
    )
    kept: list[Path] = []
    for path in unique:
        if any(_is_within(path, parent) for parent in kept):
            continue
        kept.append(path)
    return kept


@dataclass(frozen=True)
class ScopeStat:
    path: str
    file_count: int
    bytes: int
    latest_mtime: str

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "file_count": self.file_count,
            "bytes": self.bytes,
            "latest_mtime": self.latest_mtime,
        }


@dataclass(frozen=True)
class Fingerprint:
    volume_serial: str
    volume_label: str
    total_bytes: int
    file_count: int
    latest_mtime: str
    key: str
    source_bytes: int = 0
    sources: tuple[str, ...] = ()
    scopes: tuple[ScopeStat, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {
            "volume_serial": self.volume_serial,
            "volume_label": self.volume_label,
            "total_bytes": self.total_bytes,
            "file_count": self.file_count,
            "latest_mtime": self.latest_mtime,
            "source_bytes": self.source_bytes,
            "sources": list(self.sources),
            "scopes": [s.to_dict() for s in self.scopes],
            "key": self.key,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Fingerprint":
        if not isinstance(data, dict):
            raise FingerprintError("fingerprint がオブジェクトではありません。")
        scopes = tuple(
            ScopeStat(
                path=str(s.get("path", "")),
                file_count=int(s.get("file_count", 0)),
                bytes=int(s.get("bytes", 0)),
                latest_mtime=str(s.get("latest_mtime", "")),
            )
            for s in data.get("scopes", [])
            if isinstance(s, dict)
        )
        core = {
            "volume_serial": str(data.get("volume_serial", "")),
            "volume_label": str(data.get("volume_label", "")),
            "total_bytes": int(data.get("total_bytes", 0)),
            "file_count": int(data.get("file_count", 0)),
            "latest_mtime": str(data.get("latest_mtime", "")),
        }
        key = str(data.get("key") or fingerprint_key(**core))
        return cls(
            **core,
            key=key,
            source_bytes=int(data.get("source_bytes", 0)),
            sources=tuple(str(s) for s in data.get("sources", [])),
            scopes=scopes,
        )


def fingerprint_key(
    volume_serial: str,
    volume_label: str,
    total_bytes: int,
    file_count: int,
    latest_mtime: str,
) -> str:
    payload = {
        "volume_serial": volume_serial,
        "volume_label": volume_label,
        "total_bytes": int(total_bytes),
        "file_count": int(file_count),
        "latest_mtime": latest_mtime,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


Progress = Callable[[int, int], None]


def compute_fingerprint(
    volume: Volume,
    sources: Iterable[str | os.PathLike[str]],
    excluded_dirs: Iterable[str] = EXCLUDED_DIR_NAMES,
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> Fingerprint:
    """Walk the source metadata and build the five-field fingerprint.

    The walk is iterative and uses ``os.scandir`` entries directly.  On Windows
    ``DirEntry.stat(follow_symlinks=False)`` is normally satisfied by the
    metadata returned with the directory enumeration, so no separate ``stat``
    syscall is needed per file.  Reparse points (junctions/symlinks) are never
    followed.
    """
    source_paths = normalize_sources(volume, sources)
    excluded = {str(x).casefold() for x in excluded_dirs}
    total_files = 0
    total_source_bytes = 0
    max_mtime_ns = 0
    scopes: list[ScopeStat] = []
    skipped = 0

    for source in source_paths:
        _check_cancel(cancel)
        scope_files = 0
        scope_bytes = 0
        scope_max_ns = 0
        stack = [str(source)]

        while stack:
            _check_cancel(cancel)
            current = stack.pop()
            child_dirs: list[str] = []
            try:
                with os.scandir(current) as iterator:
                    for entry in iterator:
                        _check_cancel(cancel)
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            skipped += 1
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            if _is_reparse_point(st):
                                continue
                            if entry.name.casefold() in excluded:
                                continue
                            child_dirs.append(entry.path)
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        scope_files += 1
                        scope_bytes += st.st_size
                        if st.st_mtime_ns > scope_max_ns:
                            scope_max_ns = st.st_mtime_ns
                        processed = total_files + scope_files
                        if progress is not None and processed % 2000 == 0:
                            progress(processed, total_source_bytes + scope_bytes)
                stack.extend(reversed(child_dirs))
            except OSError:
                skipped += 1

        scope_latest = _iso_ns(scope_max_ns)
        scopes.append(
            ScopeStat(
                path=str(source),
                file_count=scope_files,
                bytes=scope_bytes,
                latest_mtime=scope_latest,
            )
        )
        total_files += scope_files
        total_source_bytes += scope_bytes
        if scope_max_ns > max_mtime_ns:
            max_mtime_ns = scope_max_ns
        if progress is not None:
            progress(total_files, total_source_bytes)
        _check_cancel(cancel)

    latest_mtime = _iso_ns(max_mtime_ns)
    key = fingerprint_key(
        volume.serial,
        volume.label,
        volume.total_bytes,
        total_files,
        latest_mtime,
    )
    return Fingerprint(
        volume_serial=volume.serial,
        volume_label=volume.label,
        total_bytes=volume.total_bytes,
        file_count=total_files,
        latest_mtime=latest_mtime,
        key=key,
        source_bytes=total_source_bytes,
        sources=tuple(str(p) for p in source_paths),
        scopes=tuple(scopes),
    )
