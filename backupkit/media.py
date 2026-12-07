"""Metadata-based sorting plan (read-only).

Reads capture date / camera hints from a file and proposes a destination folder
structure. **Nothing is moved, renamed, or copied**; the output is a plan.

Sources of truth, in order:

1. Exif for JPEG (APP1) and TIFF-based raw (ARW / CR2 / DNG / NEF / RW2 ...):
   Make, Model, DateTimeOriginal / CreateDate.
2. MP4 / MOV `moov/mvhd` creation time (UTC, seconds since 1904-01-01).
3. File-name patterns (`20260503_160524`, `20260311_120610_*`, `A012_0424...`).
4. File mtime (low confidence; 1980-01-02 archive timestamps are flagged).

The camera name prefers Exif, then known name markers (BMCC6K / S9 / iPhone /
FX3 / GoPro), then the extension family. No third-party dependency is used.
"""

from __future__ import annotations

import os
import re
import struct
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import APP_NAME, IDENTITY, __version__
from . import dedup

SCHEMA = "backupkit.media-sort/v1"
DATE_REASONS = ("exif", "container", "filename", "mtime", "unknown")

IMAGE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".tif", ".tiff", ".arw", ".cr2", ".cr3", ".nef", ".raf",
     ".rw2", ".dng", ".orf", ".pef", ".srw", ".heic", ".heif"}
)
CONTAINER_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".3gp", ".mts", ".m2ts"})
VIDEO_EXTENSIONS = frozenset(
    {".braw", ".mlv", ".r3d", ".mxf", ".avi", ".mkv", ".webm", ".mpg", ".mpeg"}
)

_DATE8 = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(?!\d)")
_DATE8_TIME = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})[_-](\d{6})(?!\d)")
_A_CASE = re.compile(r"^A\d{3}[_-](\d{2})(\d{2})(\d{4})")
_CAMERA_MARKERS = (
    (re.compile(r"BMCC6K|BMPCC|BLACKMAGIC", re.IGNORECASE), "BMCC6K"),
    (re.compile(r"(?<![A-Za-z0-9])S9(?![A-Za-z0-9])|_S9", re.IGNORECASE), "S9"),
    (re.compile(r"iPhone", re.IGNORECASE), "iPhone"),
    (re.compile(r"(?<![A-Za-z0-9])FX3(?![A-Za-z0-9])", re.IGNORECASE), "FX3"),
    (re.compile(r"GOPRO|(?<![A-Za-z0-9])GH0\d|GX0\d|GP0\d", re.IGNORECASE), "GoPro"),
)
_EXTENSION_CAMERA = {
    ".braw": "BMCC6K",
    ".mlv": "MagicLantern",
    ".r3d": "RED",
    ".rw2": "Lumix",
    ".arw": "Sony",
    ".cr2": "Canon",
    ".cr3": "Canon",
    ".nef": "Nikon",
    ".raf": "Fujifilm",
    ".dng": "DNG",
    ".orf": "Olympus",
    ".mts": "AVCHD",
    ".mxf": "MXF",
}
_INVALID_FOLDER = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

Progress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class SortOptions:
    by: str = "both"  # both | date | camera
    read_metadata: bool = True
    undated_label: str = "_undated"
    unknown_camera_label: str = "unknown"
    max_files: int | None = None
    sample_per_group: int = 5

    def __post_init__(self) -> None:
        if self.by not in ("both", "date", "camera"):
            raise ValueError("by は both / date / camera のいずれかです。")
        if self.sample_per_group < 0:
            raise ValueError("sample_per_group は 0 以上にしてください。")

    def to_dict(self) -> dict[str, Any]:
        return {
            "by": self.by,
            "read_metadata": self.read_metadata,
            "undated_label": self.undated_label,
            "unknown_camera_label": self.unknown_camera_label,
            "max_files": self.max_files,
        }


# ------------------------------------------------------------------- EXIF


def _read_ifd(data: bytes, offset: int, endian: str) -> dict[int, tuple[int, bytes]]:
    result: dict[int, tuple[int, bytes]] = {}
    if offset < 0 or offset + 2 > len(data):
        return result
    count = struct.unpack(endian + "H", data[offset : offset + 2])[0]
    sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8, 11: 4, 12: 8}
    for index in range(min(count, 512)):
        base = offset + 2 + index * 12
        if base + 12 > len(data):
            break
        tag, kind, amount = struct.unpack(endian + "HHI", data[base : base + 8])
        size = sizes.get(kind, 1) * amount
        raw = data[base + 8 : base + 12]
        if size <= 4:
            value = raw[:size]
        else:
            value_offset = struct.unpack(endian + "I", raw)[0]
            value = data[value_offset : value_offset + size]
        result[tag] = (kind, value)
    return result


def parse_tiff_exif(data: bytes) -> dict[str, str]:
    """Parse a TIFF/Exif block into the few fields we need."""
    if len(data) < 8:
        return {}
    if data[:2] == b"II":
        endian = "<"
    elif data[:2] == b"MM":
        endian = ">"
    else:
        return {}
    if struct.unpack(endian + "H", data[2:4])[0] != 42:
        return {}
    ifd0_offset = struct.unpack(endian + "I", data[4:8])[0]
    tags = _read_ifd(data, ifd0_offset, endian)

    def ascii_value(tag_map: dict[int, tuple[int, bytes]], tag: int) -> str:
        item = tag_map.get(tag)
        if not item:
            return ""
        return item[1].split(b"\x00")[0].decode("ascii", "replace").strip()

    exif_tags: dict[int, tuple[int, bytes]] = {}
    pointer = tags.get(0x8769)
    if pointer and pointer[0] in (3, 4) and len(pointer[1]) >= 4:
        exif_offset = struct.unpack(endian + "I", pointer[1][:4])[0]
        exif_tags = _read_ifd(data, exif_offset, endian)
    return {
        "make": ascii_value(tags, 0x010F),
        "model": ascii_value(tags, 0x0110),
        "datetime": ascii_value(tags, 0x0132),
        "datetime_original": ascii_value(exif_tags, 0x9003),
        "create_date": ascii_value(exif_tags, 0x9004),
    }


def read_exif(path: str | os.PathLike[str], max_header: int = 4 * 1024 * 1024) -> dict[str, str]:
    """Extract Exif from JPEG (APP1) or TIFF-based raw. Returns {} on failure."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(2)
            if head in (b"II", b"MM"):
                handle.seek(0)
                data = handle.read(max_header)
                return parse_tiff_exif(data)
            if head != b"\xff\xd8":
                return {}
            position = 2
            while position < max_header:
                handle.seek(position)
                marker = handle.read(2)
                if len(marker) < 2 or marker[0] != 0xFF:
                    return {}
                code = marker[1]
                if code in (0xDA, 0xD9):  # start of scan / end of image
                    return {}
                if code == 0x01 or 0xD0 <= code <= 0xD8:
                    position += 2
                    continue
                length_raw = handle.read(2)
                if len(length_raw) < 2:
                    return {}
                length = int.from_bytes(length_raw, "big")
                if length < 2:
                    return {}
                if code == 0xE1:
                    segment = handle.read(length - 2)
                    if segment.startswith(b"Exif\x00\x00"):
                        return parse_tiff_exif(segment[6:])
                position += 2 + length
    except OSError:
        return {}
    return {}


# --------------------------------------------------------------- container


def _mvhd_datetime(moov: bytes) -> datetime | None:
    position = 0
    while position + 8 <= len(moov):
        size = int.from_bytes(moov[position : position + 4], "big")
        box_type = moov[position + 4 : position + 8]
        if size < 8:
            return None
        if box_type == b"mvhd":
            body = moov[position + 8 : position + size]
            if len(body) < 12:
                return None
            version = body[0]
            creation = (
                int.from_bytes(body[4:12], "big")
                if version == 1 and len(body) >= 20
                else int.from_bytes(body[4:8], "big")
            )
            if not creation:
                return None
            try:
                return datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=creation)
            except OverflowError:
                return None
        position += size
    return None


def read_container_time(path: str | os.PathLike[str], max_moov: int = 64 * 1024 * 1024) -> datetime | None:
    """Read MP4 / MOV creation time from moov/mvhd (read-only, bounded)."""
    try:
        with open(path, "rb") as handle:
            total = os.fstat(handle.fileno()).st_size
            position = 0
            for _ in range(64):
                if position + 8 > total:
                    return None
                handle.seek(position)
                header = handle.read(8)
                if len(header) < 8:
                    return None
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_len = 8
                if box_size == 1:
                    extended = handle.read(8)
                    if len(extended) < 8:
                        return None
                    box_size = int.from_bytes(extended, "big")
                    header_len = 16
                elif box_size == 0:
                    box_size = total - position
                if box_size < header_len:
                    return None
                if box_type == b"moov":
                    if box_size > max_moov:
                        return None
                    handle.seek(position + header_len)
                    return _mvhd_datetime(handle.read(box_size - header_len))
                position += box_size
    except OSError:
        return None
    return None


# ---------------------------------------------------------------- metadata


@dataclass(frozen=True)
class MediaInfo:
    path: str
    size: int
    taken_at: str
    date: str
    camera: str
    source: str
    confidence: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "taken_at": self.taken_at,
            "date": self.date,
            "camera": self.camera,
            "source": self.source,
            "confidence": self.confidence,
            **({"detail": self.detail} if self.detail else {}),
        }


def _parse_exif_datetime(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(raw, fmt)
            return parsed.isoformat(timespec="seconds")
        except ValueError:
            continue
    return ""


def _date_from_filename(name: str, mtime_year: int) -> tuple[str, str]:
    """Return (date YYYY-MM-DD, note) from a file name; empty when unknown."""
    with_time = _DATE8_TIME.search(name)
    if with_time:
        year, month, day = with_time.group(1), with_time.group(2), with_time.group(3)
        if _valid_ymd(year, month, day):
            return f"{year}-{month}-{day}", with_time.group(0)
    plain = _DATE8.search(name)
    if plain:
        year, month, day = plain.group(1), plain.group(2), plain.group(3)
        if _valid_ymd(year, month, day):
            return f"{year}-{month}-{day}", plain.group(0)
    a_case = _A_CASE.match(name)
    if a_case and 1990 <= mtime_year <= 2100:
        month, day = a_case.group(1), a_case.group(2)
        if _valid_ymd(str(mtime_year), month, day):
            return f"{mtime_year}-{month}-{day}", a_case.group(0) + " (年は mtime)"
    return "", ""


def _valid_ymd(year: str, month: str, day: str) -> bool:
    try:
        datetime(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def _camera_from_text(*values: str) -> str:
    text = " ".join(str(value) for value in values if value)
    for pattern, label in _CAMERA_MARKERS:
        if pattern.search(text):
            return label
    return ""


def _camera_from_exif(make: str, model: str) -> str:
    make = re.sub(r"\s*(Corporation|Inc\.?|Co\.,?\s*Ltd\.?)\s*", " ", make, flags=re.IGNORECASE)
    make = " ".join(make.split())
    model = " ".join(model.split())
    if not model:
        return make
    if not make:
        return model
    if model.lower().startswith(make.lower()):
        return model
    return f"{make} {model}"


def read_metadata(path: str | os.PathLike[str], size: int, mtime_ns: int, read: bool = True) -> MediaInfo:
    """Best-effort capture date and camera for one file (never raises)."""
    text = str(path)
    name = Path(text).name
    extension = Path(text).suffix.casefold()
    mtime = datetime.fromtimestamp((mtime_ns or 0) / 1_000_000_000) if mtime_ns else None
    mtime_year = mtime.year if mtime else 0
    mtime_suspicious = bool(mtime and (mtime.year < 1990 or mtime.year > 2100))

    taken_at = ""
    source = "unknown"
    detail: dict[str, Any] = {}

    if read and extension in IMAGE_EXTENSIONS:
        exif = read_exif(text)
        if exif:
            raw_date = (
                exif.get("datetime_original")
                or exif.get("create_date")
                or exif.get("datetime")
                or ""
            )
            taken_at = _parse_exif_datetime(raw_date)
            camera = _camera_from_exif(exif.get("make", ""), exif.get("model", ""))
            if taken_at:
                source = "exif"
            if camera:
                detail["camera_source"] = "exif"
                detail["camera"] = camera
    if not taken_at and read and extension in CONTAINER_EXTENSIONS:
        created = read_container_time(text)
        if created:
            taken_at = created.replace(tzinfo=None).isoformat(timespec="seconds")
            source = "container"

    filename_date, filename_note = _date_from_filename(name, mtime_year)
    if not taken_at and filename_date:
        taken_at = f"{filename_date}T00:00:00"
        source = "filename"
        detail["filename_hint"] = filename_note
    if not taken_at:
        if mtime and not mtime_suspicious:
            taken_at = mtime.replace(tzinfo=None).isoformat(timespec="seconds")
            source = "mtime"
            detail["mtime_used"] = True
        elif mtime_suspicious:
            detail["mtime_suspicious"] = mtime.isoformat(timespec="seconds")

    date = taken_at[:10] if taken_at else ""
    camera = str(detail.get("camera") or "")
    if not camera:
        camera = _camera_from_text(name, os.path.dirname(text))
    if not camera:
        camera = _EXTENSION_CAMERA.get(extension, "")
    confidence = {
        "exif": "high",
        "container": "high",
        "filename": "medium",
        "mtime": "low",
        "unknown": "none",
    }.get(source, "none")
    return MediaInfo(
        path=text,
        size=size,
        taken_at=taken_at,
        date=date,
        camera=camera or "",
        source=source,
        confidence=confidence,
        detail=detail,
    )


# --------------------------------------------------------------- sort plan


def _safe_part(value: str, fallback: str) -> str:
    cleaned = _INVALID_FOLDER.sub("_", value or "").strip(" .")
    return cleaned[:64] or fallback


def target_folder(date: str, camera: str, options: SortOptions) -> str:
    """Relative destination folder (no file name)."""
    if not date:
        folder = options.undated_label
        if options.by in ("both", "camera"):
            folder += "/" + _safe_part(camera, options.unknown_camera_label)
        return folder
    year = date[:4]
    if options.by == "date":
        return f"{year}/{date}"
    if options.by == "camera":
        return _safe_part(camera, options.unknown_camera_label)
    return f"{year}/{date}/{_safe_part(camera, options.unknown_camera_label)}"


def build_sort_plan(
    roots: Iterable[str | os.PathLike[str]],
    options: SortOptions | None = None,
    excluded_drives: Iterable[str] = ("C", "S"),
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Read metadata and propose a folder layout. Nothing is moved."""
    options = options or SortOptions()
    started = time.monotonic()
    normalized = dedup.normalize_roots(roots, excluded_drives)
    scan_options = dedup.ScanOptions(
        min_size=0,
        include_zero=True,
        full_hash=False,
        max_files=options.max_files,
    )
    entries, skipped, warnings = dedup.scan_tree(
        normalized, scan_options, progress, cancel=cancel
    )

    infos: list[MediaInfo] = []
    for index, entry in enumerate(entries):
        if cancel is not None and cancel.is_set():
            raise dedup.CancelledError("キャンセルされました。")
        info = read_metadata(
            entry.path, entry.size, entry.mtime_ns, read=options.read_metadata
        )
        infos.append(info)
        if progress is not None and index % 500 == 0:
            progress("metadata", index + 1, len(entries))

    buckets: dict[str, dict[str, Any]] = {}
    for info in infos:
        folder = target_folder(info.date, info.camera, options)
        bucket = buckets.setdefault(
            folder,
            {
                "folder": folder,
                "files": 0,
                "bytes": 0,
                "cameras": {},
                "sources": {},
                "samples": [],
            },
        )
        bucket["files"] += 1
        bucket["bytes"] += info.size
        bucket["cameras"][info.camera or "(unknown)"] = (
            bucket["cameras"].get(info.camera or "(unknown)", 0) + 1
        )
        bucket["sources"][info.source] = bucket["sources"].get(info.source, 0) + 1
        if len(bucket["samples"]) < options.sample_per_group:
            bucket["samples"].append(info.path)

    groups = sorted(buckets.values(), key=lambda item: (-item["bytes"], item["folder"]))
    cameras: dict[str, int] = {}
    sources: dict[str, int] = {}
    dates = 0
    for info in infos:
        cameras[info.camera or "(unknown)"] = cameras.get(info.camera or "(unknown)", 0) + 1
        sources[info.source] = sources.get(info.source, 0) + 1
        if info.date:
            dates += 1

    return {
        "ok": True,
        "command": "sort",
        "mode": "plan",
        "schema": SCHEMA,
        "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "dry_run": True,
        "roots": [str(path) for path in normalized],
        "options": options.to_dict(),
        "summary": {
            "files": len(infos),
            "dated": dates,
            "undated": len(infos) - dates,
            "bytes": sum(info.size for info in infos),
            "folders": len(groups),
            "cameras": dict(sorted(cameras.items(), key=lambda item: (-item[1], item[0]))),
            "date_sources": dict(sorted(sources.items(), key=lambda item: (-item[1], item[0]))),
            "files_skipped": skipped,
        },
        "groups": groups,
        "files": [info.to_dict() for info in infos],
        "safety": {
            "move_implemented": False,
            "rename_implemented": False,
            "dry_run_only": True,
            "write_operations": [],
            "note": "振り分け案のみ。移動・リネーム・コピーは実装していません。",
        },
        "warnings": list(warnings)
        + [
            "振り分け先は提案です。移動・リネーム・コピーは実行していません。",
            "Exif が無いファイルはファイル名 → mtime の順で推定しています（confidence 参照）。",
        ],
        "elapsed_sec": round(time.monotonic() - started, 3),
    }


def plan_sort(
    roots: Iterable[str | os.PathLike[str]],
    by: str = "date-camera",
    read_metadata: bool = True,
    excluded_drives: Iterable[str] = ("C", "S"),
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Convenience wrapper for the read-only sort preview.

    The desktop UI uses ``date-camera`` as its combined-axis label; the
    planner's canonical name for that axis is ``both``.  Nothing is moved,
    renamed, or copied here.
    """
    canonical = {"date-camera": "both", "both": "both", "date": "date", "camera": "camera"}
    if by not in canonical:
        raise ValueError("by は date-camera / date / camera のいずれかです。")
    options = SortOptions(by=canonical[by], read_metadata=read_metadata)
    return build_sort_plan(
        roots,
        options,
        excluded_drives=excluded_drives,
        progress=progress,
        cancel=cancel,
    )
