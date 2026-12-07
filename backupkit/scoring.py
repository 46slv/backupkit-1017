"""Keeper scoring ported from the j-drive-dedup skill (40-proposals.ps1).

Lower score = better keeper. Weights are intentional and documented in
`docs/dedup-safety.md`; they never decide a deletion by themselves, because a
deletion needs a full SHA-256 match of every copy (see `dedup.py`).

    +200  \\$RECYCLE.BIN\\      (never a keeper)
    +100  drive-root date snapshot (J:\\20260311_120610_BMCC6K\\)
     +90  \\Cache\\
     +80  \\Cam_Backup\\
     +75  \\Camera_BU\\
     +70  \\MediaFiles\\
 +0.1 x path depth
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "KEEPER_WEIGHTS",
    "keeper_score",
    "keeper_sort_key",
    "top_root_label",
]

KEEPER_WEIGHTS = {
    "recycle_bin": 200.0,
    "date_snapshot": 100.0,
    "cache": 90.0,
    "cam_backup": 80.0,
    "camera_bu": 75.0,
    "mediafiles": 70.0,
    "depth": 0.1,
}

_SNAPSHOT_AT_DRIVE_ROOT = re.compile(r"^[A-Za-z]:\\\d{8}_\d{6}_")
_CACHE = re.compile(r"\\Cache\\", re.IGNORECASE)
_CAM_BACKUP = re.compile(r"\\Cam_Backup\\", re.IGNORECASE)
_CAMERA_BU = re.compile(r"\\Camera_BU\\", re.IGNORECASE)
_MEDIAFILES = re.compile(r"\\MediaFiles\\", re.IGNORECASE)
_RECYCLE = re.compile(r"\\\$RECYCLE\.BIN\\", re.IGNORECASE)


def keeper_score(path: str) -> float:
    """Score a candidate keeper; smaller is better (skill-compatible)."""
    text = str(path)
    score = 0.0
    if _SNAPSHOT_AT_DRIVE_ROOT.match(text):
        score += KEEPER_WEIGHTS["date_snapshot"]
    if _CACHE.search(text):
        score += KEEPER_WEIGHTS["cache"]
    if _CAM_BACKUP.search(text):
        score += KEEPER_WEIGHTS["cam_backup"]
    if _CAMERA_BU.search(text):
        score += KEEPER_WEIGHTS["camera_bu"]
    if _MEDIAFILES.search(text):
        score += KEEPER_WEIGHTS["mediafiles"]
    if _RECYCLE.search(text):
        score += KEEPER_WEIGHTS["recycle_bin"]
    score += len(text.split("\\")) * KEEPER_WEIGHTS["depth"]
    return round(score, 4)


def keeper_sort_key(path: str, mtime_ns: int, risk: Any = None) -> tuple:
    """Deterministic keeper order: score, no zero-tail risk, old mtime, path."""
    zero_tail = 1000.0 if risk and "zero_filled_tail" in risk else 0.0
    return (
        zero_tail + keeper_score(path),
        int(mtime_ns or 0),
        len(str(path)),
        str(path).casefold(),
    )


def top_root_label(path: str) -> str:
    """Top-level folder a path belongs to (J:\\0802-0807\\a.braw -> 0802-0807)."""
    parts = str(path).split("\\")
    if len(parts) <= 2:
        return "(ルート直下のファイル)"
    return parts[1] or "(ルート直下のファイル)"
