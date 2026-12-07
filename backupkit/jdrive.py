"""Port of the j-drive-dedup skill engine (read-only, proposal only).

Ported from `C:\\Users\\shiro\\.orca\\bots\\orca\\skills\\j-drive-dedup\\scripts`
(20-group.ps1 / 40-proposals.ps1 / JGroup.cs), read-only:

- file grouping is a two-pass `(lower-case name, size)` hash grouping;
- folder grouping is `(lower-case folder name, cumulative size)` with the
  cumulative item count, computed by a post-order walk;
- the "keep one" score and its weights live in `backupkit/scoring.py`;
- exactly one KEEP per group is enforced, and a KEEP path appearing in the
  DELETE_CANDIDATE list aborts the whole plan (`ProposalError`).

Output formats follow the skill: `keep_delete_proposals.csv`, `proposals.md`,
`file_groups.tsv` / `dir_groups.tsv` (G/M rows), plus `report.md` and optional
`verification.csv`.

This module never deletes, moves, renames, or writes to the scanned roots.
Output files are written only to an explicit `--out` directory. Deletion is a
separate, approval-gated command (`backupctl dedup delete`).
"""

from __future__ import annotations

import csv
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import APP_NAME, IDENTITY, __version__
from . import dedup
from .drives import EXCLUDED_DIR_NAMES
from .scoring import KEEPER_WEIGHTS, keeper_score, keeper_sort_key, top_root_label

SCHEMA = "backupkit.jdrive-proposals/v1"
GROUP_FORMAT = "jdrive-groups/v1"

Progress = Callable[[str, int, int], None]


class ProposalError(RuntimeError):
    """Raised when a proposal cannot be produced safely (KEEP overlap, ...)."""


# ------------------------------------------------------------------ records


@dataclass(frozen=True)
class DirRecord:
    path: str
    size: int
    items: int
    mtime_ns: int
    depth: int
    name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "size": self.size,
            "items": self.items,
            "mtime": _iso_ns(self.mtime_ns),
            "depth": self.depth,
        }


@dataclass(frozen=True)
class ProposalOptions:
    min_copies: int = 2
    min_dir_items: int = 1
    include_empty_dirs: bool = False
    include_dirs: bool = True
    exclude_cache: bool = False
    max_files: int | None = None
    max_groups: int | None = None
    top: int = 50
    verify: bool = False
    algorithm: str = "sha256"
    workers: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_copies": self.min_copies,
            "min_dir_items": self.min_dir_items,
            "include_empty_dirs": self.include_empty_dirs,
            "include_dirs": self.include_dirs,
            "exclude_cache": self.exclude_cache,
            "max_files": self.max_files,
            "max_groups": self.max_groups,
            "top": self.top,
            "verify": self.verify,
            "algorithm": self.algorithm,
            "workers": self.workers,
        }


def _iso_ns(ns: int) -> str:
    if not ns:
        return ""
    base = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(microseconds=ns // 1000)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _local_text(ns: int) -> str:
    if not ns:
        return ""
    return datetime.fromtimestamp(ns / 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")


# -------------------------------------------------------------- scan folders


def scan_dirs(
    roots: Iterable[str | os.PathLike[str]],
    max_depth: int = 256,
) -> tuple[list[DirRecord], list[str]]:
    """Post-order folder walk with cumulative bytes and item counts (read-only)."""
    records: list[DirRecord] = []
    warnings: list[str] = []

    def walk(path: str, depth: int) -> tuple[int, int]:
        if depth > max_depth:
            warnings.append(f"深さ上限 {max_depth} を超えたため打ち切り: {path}")
            return 0, 0
        size = 0
        items = 0
        try:
            entries = list(os.scandir(path))
        except OSError as exc:
            warnings.append(f"フォルダを読めません: {path}: {exc}")
            entries = []
        try:
            mtime_ns = int(os.stat(path).st_mtime_ns)
        except OSError:
            mtime_ns = 0
        for entry in entries:
            name = entry.name
            if name.casefold() in EXCLUDED_DIR_NAMES:
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child_size, child_items = walk(entry.path, depth + 1)
                    size += child_size
                    items += child_items
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    size += int(st.st_size)
                    items += 1
            except OSError:
                continue
        records.append(
            DirRecord(
                path=path,
                size=size,
                items=items,
                mtime_ns=mtime_ns,
                depth=depth,
                name=os.path.basename(path.rstrip("\\/")) or path,
            )
        )
        return size, items

    for root in roots:
        walk(str(root), 0)
    return records, warnings


# --------------------------------------------------------------- grouping


def group_files_two_pass(
    entries: Iterable[dedup.FileEntry],
    min_copies: int = 2,
    ignore_case: bool = True,
) -> list[list[dedup.FileEntry]]:
    """Mirror JGroup.cs: pass 1 counts keys, pass 2 collects matching groups."""
    items = list(entries)
    counts: dict[tuple[str, int], int] = {}
    for entry in items:
        key = (entry.name.casefold() if ignore_case else entry.name, entry.size)
        counts[key] = counts.get(key, 0) + 1
    buckets: dict[tuple[str, int], list[dedup.FileEntry]] = {}
    for entry in items:
        key = (entry.name.casefold() if ignore_case else entry.name, entry.size)
        if counts.get(key, 0) < min_copies:
            continue
        buckets.setdefault(key, []).append(entry)
    groups = [
        sorted(members, key=lambda item: (item.depth, item.path.casefold()))
        for members in buckets.values()
    ]
    groups.sort(key=lambda group: (-group[0].size * (len(group) - 1), -group[0].size, group[0].name.casefold()))
    return groups


def group_dirs(
    records: Iterable[DirRecord],
    min_copies: int = 2,
    min_items: int = 1,
    include_empty: bool = False,
) -> list[list[DirRecord]]:
    """Group folders by (lower-case name, cumulative size), skill-compatible."""
    buckets: dict[tuple[str, int], list[DirRecord]] = {}
    for record in records:
        if not include_empty and record.items < 1:
            continue
        if record.items < min_items:
            continue
        buckets.setdefault((record.name.casefold(), record.size), []).append(record)
    groups = [
        sorted(members, key=lambda item: (item.depth, item.path.casefold()))
        for members in buckets.values()
        if len(members) >= min_copies
    ]
    groups.sort(key=lambda group: (-group[0].size * (len(group) - 1), -group[0].size, group[0].name.casefold()))
    return groups


# --------------------------------------------------------------- proposals


def _mtime_text(entry: Any) -> str:
    if hasattr(entry, "mtime_ns"):
        return _local_text(entry.mtime_ns)
    return _local_text(0)


def validate_keep_delete(
    rows: list[dict[str, Any]],
    groups: list[dict[str, Any]],
) -> None:
    """Abort unless exactly one KEEP exists per group and no KEEP is deleted."""
    keep_count = sum(1 for row in rows if row.get("action") in ("KEEP", "KEEP_UNIQUE"))
    if keep_count != len(groups):
        raise ProposalError(
            f"安全検査に失敗: KEEP={keep_count} だがグループ数={len(groups)}。"
            "1グループ1本を保証できないため中止します。"
        )
    for group in groups:
        if group["keeper"] in group["candidates"]:
            raise ProposalError(
                f"安全検査に失敗: 残すパスが削除候補に含まれています: {group['keeper']}"
            )
    for row in rows:
        if row.get("action") == "KEEP" and row.get("path") not in {
            group["keeper"] for group in groups
        }:
            raise ProposalError(
                f"安全検査に失敗: KEEP 行がグループの keeper と一致しません: {row.get('path')}"
            )


def build_proposals(
    file_groups: list[list[dedup.FileEntry]],
    dir_groups: list[list[DirRecord]] | None = None,
) -> dict[str, Any]:
    """KEEP / DELETE_CANDIDATE rows with the skill's exactly-one-KEEP check."""
    rows: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    keep_count = 0
    delete_count = 0
    total_dup = 0
    by_root: dict[str, int] = {}
    group_id = 0

    for members in file_groups:
        group_id += 1
        size = members[0].size
        copies = len(members)
        dup = size * (copies - 1)
        total_dup += dup
        keeper = min(
            members, key=lambda item: keeper_sort_key(item.path, item.mtime_ns)
        )
        keep_path = keeper.path
        delete_paths: list[str] = []
        for member in members:
            action = "KEEP" if member is keeper else "DELETE_CANDIDATE"
            if action == "KEEP":
                keep_count += 1
            else:
                delete_count += 1
                delete_paths.append(member.path)
                label = top_root_label(member.path)
                by_root[label] = by_root.get(label, 0) + size
            rows.append(
                {
                    "group_id": group_id,
                    "name": members[0].name,
                    "size_bytes": size,
                    "copies": copies,
                    "dup_bytes": dup,
                    "action": action,
                    "top_root": top_root_label(member.path),
                    "path": member.path,
                    "last_write": _mtime_text(member),
                    "keeper_path": keep_path,
                    "verified": False,
                }
            )
        groups.append(
            {
                "group_id": group_id,
                "name": members[0].name,
                "size": size,
                "copies": copies,
                "dup_bytes": dup,
                "keeper": keep_path,
                "keeper_score": keeper_score(keep_path),
                "candidates": delete_paths,
            }
        )

    # --- safety check: exactly one KEEP per group, and no KEEP in candidates.
    validate_keep_delete(rows, groups)

    return {
        "groups": groups,
        "rows": rows,
        "summary": {
            "file_groups": group_id,
            "keep": keep_count,
            "delete_candidates": delete_count,
            "dup_bytes": total_dup,
            "by_root": dict(
                sorted(by_root.items(), key=lambda item: (-item[1], item[0]))
            ),
        },
        "dir_groups": _dir_group_dicts(dir_groups or []),
    }


def _dir_group_dicts(dir_groups: list[list[DirRecord]]) -> list[dict[str, Any]]:
    result = []
    for index, members in enumerate(dir_groups, 1):
        keeper = min(
            members, key=lambda item: keeper_sort_key(item.path, item.mtime_ns)
        )
        result.append(
            {
                "group_id": index,
                "name": members[0].name,
                "size": members[0].size,
                "items": members[0].items,
                "copies": len(members),
                "keeper": keeper.path,
                "candidates": [m.path for m in members if m is not keeper],
                "dup_bytes": members[0].size * (len(members) - 1),
            }
        )
    return result


# -------------------------------------------------------------- verification


def verify_proposals(
    payload: dict[str, Any],
    algorithm: str = "sha256",
    chunk_bytes: int = dedup.DEFAULT_CHUNK_BYTES,
    workers: int = 0,
) -> dict[str, Any]:
    """Full-hash every DELETE_CANDIDATE against its keeper (read-only).

    The proposals are metadata-only by design; this step adds the mandatory
    content evidence. Copy candidates whose hash differs are demoted to
    KEEP_HASH_MISMATCH and never become deletion candidates. Hashing is
    parallelized, but rows and evidence keep their original deterministic order.
    """
    paths: list[str] = []
    seen: set[str] = set()
    for row in payload["rows"]:
        for path in (
            (row["path"],)
            if row["action"] == "KEEP"
            else (row["keeper_path"], row["path"])
        ):
            if path not in seen:
                seen.add(path)
                paths.append(path)

    effective_workers = (
        workers if workers > 0 else min(4, max(1, os.cpu_count() or 2))
    )
    if effective_workers > 1 and len(paths) > 1:
        with ThreadPoolExecutor(max_workers=effective_workers) as executor:
            results = list(
                executor.map(
                    lambda path: dedup.hash_file(path, algorithm, chunk_bytes),
                    paths,
                )
            )
    else:
        results = [
            dedup.hash_file(path, algorithm, chunk_bytes) for path in paths
        ]
    hashed = dict(zip(paths, results))

    keeper_hashes: dict[str, tuple[str, int]] = {}
    safe = 0
    safe_bytes = 0
    mismatched = 0
    errored = 0
    evidence: list[dict[str, Any]] = []
    for row in payload["rows"]:
        if row["action"] == "KEEP":
            cached = keeper_hashes.get(row["path"])
            if cached is None:
                result = hashed.get(row["path"])
                if result is None or result.error:
                    continue
                cached = (result.digest, int(result.hashed_bytes))
                keeper_hashes[row["path"]] = cached
            continue
        keeper_path = row["keeper_path"]
        if keeper_path not in keeper_hashes:
            result = hashed.get(keeper_path)
            if result is None:
                result = dedup.hash_file(keeper_path, algorithm, chunk_bytes)
            if result.error:
                row["action"] = "KEEP_ERROR"
                row["verified"] = False
                row["reason"] = f"keeper のハッシュ取得に失敗: {result.error}"
                errored += 1
                evidence.append(
                    {
                        "candidate_path": row["path"],
                        "keeper_path": keeper_path,
                        "candidate_hash": "",
                        "keeper_hash": "",
                        "action": "KEEP_ERROR",
                        "reason": result.error,
                    }
                )
                continue
            keeper_hashes[keeper_path] = (result.digest, int(result.hashed_bytes))
        candidate = hashed.get(row["path"])
        if candidate is None:
            candidate = dedup.hash_file(row["path"], algorithm, chunk_bytes)
        if candidate.error:
            row["action"] = "KEEP_ERROR"
            row["verified"] = False
            row["reason"] = f"候補のハッシュ取得に失敗: {candidate.error}"
            errored += 1
            evidence.append(
                {
                    "candidate_path": row["path"],
                    "keeper_path": keeper_path,
                    "candidate_hash": "",
                    "keeper_hash": keeper_hashes[keeper_path][0],
                    "action": "KEEP_ERROR",
                    "reason": candidate.error,
                }
            )
            continue
        keeper_hash, keep_size = keeper_hashes[keeper_path]
        if candidate.digest == keeper_hash and candidate.hashed_bytes == keep_size:
            row["action"] = "SAFE_TO_DELETE"
            row["verified"] = True
            row["reason"] = f"フル {algorithm.upper()} 一致"
            safe += 1
            safe_bytes += row["size_bytes"]
            action = "SAFE_TO_DELETE"
            reason = f"フル {algorithm.upper()} 一致"
        else:
            row["action"] = "KEEP_HASH_MISMATCH"
            row["verified"] = False
            row["reason"] = "同名同サイズだが内容が異なる（ゼロ埋め末尾など）"
            mismatched += 1
            action = "KEEP_HASH_MISMATCH"
            reason = row["reason"]
        evidence.append(
            {
                "candidate_path": row["path"],
                "keeper_path": keeper_path,
                "candidate_hash": candidate.digest,
                "keeper_hash": keeper_hash,
                "action": action,
                "reason": reason,
            }
        )

    payload["summary"].update(
        {
            "safe_to_delete": safe,
            "safe_to_delete_bytes": safe_bytes,
            "hash_mismatch": mismatched,
            "hash_error": errored,
        }
    )
    payload["verification"] = {
        "executed": True,
        "algorithm": algorithm,
        "full_hash": True,
        "evidence": evidence,
    }
    return payload


# ------------------------------------------------------------------ outputs


def write_outputs(
    out_dir: str | os.PathLike[str],
    payload: dict[str, Any],
    top: int = 50,
) -> dict[str, str]:
    """Write proposal / report / verification files. No scanned file is touched."""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    paths: dict[str, str] = {}

    csv_path = target / "keep_delete_proposals.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "GroupId",
                "Name",
                "SizeBytes",
                "Copies",
                "DupBytes",
                "Action",
                "TopRoot",
                "Path",
                "LastWrite",
                "KeeperPath",
                "Verified",
            ]
        )
        for row in payload.get("proposals") or payload.get("rows") or []:
            writer.writerow(
                [
                    row["group_id"],
                    row["name"],
                    row["size_bytes"],
                    row["copies"],
                    row["dup_bytes"],
                    row["action"],
                    row["top_root"],
                    row["path"],
                    row["last_write"],
                    row["keeper_path"],
                    "true" if row.get("verified") else "false",
                ]
            )
    paths["proposals_csv"] = str(csv_path)

    groups_tsv = target / "file_groups.tsv"
    with groups_tsv.open("w", encoding="utf-8", newline="") as handle:
        for group in payload["groups"]:
            handle.write(
                f"G\t{group['name'].casefold()}\t{group['name']}\t"
                f"{group['size']}\t{group['copies']}\n"
            )
            for path in [group["keeper"], *group["candidates"]]:
                handle.write(f"M\t{path}\t{group['size']}\t\n")
    paths["file_groups_tsv"] = str(groups_tsv)

    dir_groups_tsv = target / "dir_groups.tsv"
    with dir_groups_tsv.open("w", encoding="utf-8", newline="") as handle:
        for group in payload.get("dir_groups") or []:
            handle.write(
                f"G\t{group['name'].casefold()}\t{group['name']}\t"
                f"{group['size']}\t{group['copies']}\n"
            )
            for path in [group["keeper"], *group["candidates"]]:
                handle.write(f"M\t{path}\t{group['size']}\t{group['items']}\t\n")
    paths["dir_groups_tsv"] = str(dir_groups_tsv)

    proposals_md = target / "proposals.md"
    proposals_md.write_text(_render_proposals_md(payload, top), encoding="utf-8")
    paths["proposals_md"] = str(proposals_md)

    report_md = target / "report.md"
    report_md.write_text(_render_report_md(payload, top), encoding="utf-8")
    paths["report_md"] = str(report_md)

    verification = payload.get("verification") or {}
    if verification.get("executed"):
        verify_path = target / "verification.csv"
        with verify_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["CandidatePath", "KeeperPath", "CandidateHash", "KeeperHash", "Action", "Reason"]
            )
            for row in verification["evidence"]:
                writer.writerow(
                    [
                        row["candidate_path"],
                        row["keeper_path"],
                        row["candidate_hash"],
                        row["keeper_hash"],
                        row["action"],
                        row["reason"],
                    ]
                )
        paths["verification_csv"] = str(verify_path)
    return paths


def _render_proposals_md(payload: dict[str, Any], top: int) -> str:
    summary = payload["summary"]
    lines = [
        "# 重複整理の提案リスト（実行はしていません）",
        "",
        f"生成: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "> **これは提案です。削除・移動・リネーム・上書きは 1 件も実行していません。**",
        "> 実行するには、対象パスを明示した承認とフルハッシュ一致の確認が必要です。",
        "",
        "## 判定の考え方",
        "",
        "- 各グループで「残す 1 本」をスコアで決め、それ以外を `DELETE_CANDIDATE` とした。",
        "- 残す側に有利: 浅いパス / 元フォルダ。不利: 日付スナップショット直下、`Cache`、"
        "`Cam_Backup`、`Camera_BU`、`MediaFiles`、`$RECYCLE.BIN`。",
        f"- スコア重み: {', '.join(f'{k}={v}' for k, v in KEEPER_WEIGHTS.items())}。",
        "- **同名＋同サイズの判定であり、内容一致は未確認。** 削除前にフルハッシュ照合が必要。",
        "",
        "## 集計",
        "",
        "| 項目 | 値 |",
        "|---|---|",
        f"| ファイル重複グループ数 | {summary['file_groups']:,} |",
        f"| KEEP 本数 | {summary['keep']:,} |",
        f"| DELETE_CANDIDATE 本数 | {summary['delete_candidates']:,} |",
        f"| 余分容量（=上限） | {summary['dup_bytes']:,} バイト "
        f"({summary['dup_bytes'] / 1024 ** 3:,.1f} GiB) |",
        f"| フォルダ重複グループ数 | {len(payload.get('dir_groups') or []):,} |",
        "",
    ]
    if payload.get("verification", {}).get("executed"):
        summary = payload["summary"]
        lines += [
            "## フルハッシュ検証（実行済み）",
            "",
            "| 項目 | 値 |",
            "|---|---|",
            f"| SAFE_TO_DELETE | {summary.get('safe_to_delete', 0):,} 件 |",
            f"| 確保見込み | {summary.get('safe_to_delete_bytes', 0):,} バイト |",
            f"| 内容不一致（削除しない） | {summary.get('hash_mismatch', 0):,} 件 |",
            f"| ハッシュ失敗 | {summary.get('hash_error', 0):,} 件 |",
            "",
        ]
    else:
        lines += [
            "## フルハッシュ検証",
            "",
            "**未実行。** この提案だけで削除してはいけない（`--verify` で SHA-256 照合）。",
            "",
        ]
    by_root = summary.get("by_root") or {}
    if by_root:
        lines += ["## トップ階層別の削除候補容量", "", "| トップ階層 | 削除候補 (GiB) |", "|---|---:|"]
        for label, size in list(by_root.items())[:30]:
            lines.append(f"| {label} | {size / 1024 ** 3:,.1f} |")
        lines.append("")
    lines += [f"## 容量の大きい提案（上位 {top} グループ）", ""]
    for rank, group in enumerate(payload["groups"][:top], 1):
        lines.append(
            f"**#{rank}  {group['name']}** — {group['size']:,} バイト × "
            f"{group['copies']} 本 / 余分 {group['dup_bytes'] / 1024 ** 3:,.2f} GiB"
        )
        lines.append("")
        lines.append(f"- KEEP: `{group['keeper']}`")
        for path in group["candidates"]:
            lines.append(f"- 消せる候補: `{path}`")
        lines.append("")
    lines += [
        "## 承認の書式（実行前にこれを埋める）",
        "",
        "```text",
        "承認: 下記パスの DELETE_CANDIDATE を削除してよい",
        "  - <対象パスを1行ずつ明示>",
        "照合: フルハッシュ（SHA-256）一致を確認済み / 未確認",
        "残存確認: 各グループに KEEP が1本以上残ることを確認済み",
        "```",
        "",
        "全件の明細: `keep_delete_proposals.csv`（GroupId 単位で KEEP と DELETE_CANDIDATE が対）",
    ]
    return "\n".join(lines) + "\n"


def _render_report_md(payload: dict[str, Any], top: int) -> str:
    summary = payload["summary"]
    by_kind = payload.get("by_kind") or {}
    lines = [
        "# 重複調査レポート（read-only / 提案のみ）",
        "",
        f"生成: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "対象: " + ", ".join(payload.get("roots") or []),
        "",
        "## サマリ",
        "",
        "| 項目 | 値 |",
        "|---|---|",
        f"| 走査ファイル数 | {payload['scan']['files']:,} |",
        f"| 同名＋同サイズ 2 件以上のグループ | {summary['file_groups']:,} |",
        f"| グループ内ファイル実数 | {summary['keep'] + summary['delete_candidates']:,} |",
        f"| 余分容量（上限） | {summary['dup_bytes']:,} バイト "
        f"({summary['dup_bytes'] / 1024 ** 3:,.1f} GiB) |",
        f"| フォルダ単位一致グループ | {len(payload.get('dir_groups') or []):,} |",
        "",
        "## 区分別",
        "",
        "| 区分 | グループ数 |",
        "|---|---:|",
    ]
    for kind, count in sorted(by_kind.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"| {kind} | {count:,} |")
    lines += [
        "",
        "## 上位グループ",
        "",
        "| # | 名前 | サイズ | コピー | 余分 |",
        "|---:|---|---:|---:|---:|",
    ]
    for rank, group in enumerate(payload["groups"][:top], 1):
        lines.append(
            f"| {rank} | {group['name']} | {group['size']:,} | {group['copies']} | "
            f"{group['dup_bytes']:,} |"
        )
    lines += [
        "",
        "## 実行ガード",
        "",
        "- 本ツールは削除スクリプトを含まない。出力は提案 CSV / Markdown / 検証データのみ。",
        "- 実行には、対象パスを明示した承認が必要。ワイルドカード一括削除は行わない。",
        "- **同名＋同サイズは内容一致の保証ではない。** 実行前にフル SHA-256 照合が必要。",
        "- 削除は `dedup delete`（承認ファイル + 実行直前の再ハッシュ）のみが行う。",
    ]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------- public


def validate_output_dir(
    out_dir: str | os.PathLike[str],
    scan_roots: Iterable[str | os.PathLike[str]],
    excluded_drives: Iterable[str] = ("C", "S"),
) -> Path:
    """Refuse C:/S: and any folder inside a scanned root (no target writes)."""
    path = Path(os.path.abspath(os.path.expanduser(str(out_dir))))
    drive = path.drive
    if len(drive) != 2 or drive[1] != ":":
        raise ProposalError(f"出力先のドライブを判定できません: {path}")
    banned = {str(x).strip().rstrip(":\\/").upper() for x in excluded_drives}
    if drive[0].upper() in banned or drive[0].upper() in {"C", "S"}:
        raise ProposalError(f"C: / S: には出力できません: {path}")
    for root in scan_roots:
        if dedup._is_within(path, root):
            raise ProposalError(
                f"出力先が走査対象の中にあります（対象ドライブへの書込み防止）: {path} in {root}"
            )
    return path


def plan_proposals(
    roots: Iterable[str | os.PathLike[str]],
    options: ProposalOptions | None = None,
    excluded_drives: Iterable[str] = ("C", "S"),
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Run the read-only proposal pipeline and return a JSON-ready plan."""
    options = options or ProposalOptions()
    started = time.monotonic()
    normalized = dedup.normalize_roots(roots, excluded_drives)

    scan_options = dedup.ScanOptions(
        min_size=0,
        include_zero=False,
        exclude_cache=options.exclude_cache,
        full_hash=False,
        max_files=options.max_files,
    )
    entries, skipped, warnings = dedup.scan_tree(normalized, scan_options, progress)
    file_groups = group_files_two_pass(entries, options.min_copies)

    dir_groups: list[list[DirRecord]] = []
    if options.include_dirs:
        dir_records, dir_warnings = scan_dirs(normalized)
        warnings.extend(dir_warnings)
        dir_groups = group_dirs(
            dir_records,
            options.min_copies,
            options.min_dir_items,
            options.include_empty_dirs,
        )

    if options.max_groups is not None:
        file_groups = file_groups[: options.max_groups]

    proposal = build_proposals(file_groups, dir_groups)
    if options.verify:
        proposal = verify_proposals(
            proposal, options.algorithm, workers=options.workers
        )

    by_kind: dict[str, int] = {}
    for group in file_groups:
        by_kind[group[0].kind] = by_kind.get(group[0].kind, 0) + 1

    payload: dict[str, Any] = {
        "ok": True,
        "command": "dedup",
        "mode": "propose",
        "schema": SCHEMA,
        "group_format": GROUP_FORMAT,
        "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "dry_run": True,
        "roots": [str(path) for path in normalized],
        "options": options.to_dict(),
        "scan": {
            "files": len(entries),
            "files_skipped": skipped,
        },
        "summary": proposal["summary"],
        "by_kind": by_kind,
        "groups": proposal["groups"],
        "proposals": proposal["rows"],
        "dir_groups": proposal["dir_groups"],
        "verification": proposal.get("verification", {"executed": False}),
        "safety": {
            "delete_implemented": True,
            "delete_command": "backupctl dedup delete",
            "delete_enabled": False,
            "dry_run_only": True,
            "requires_full_hash": True,
            "requires_owner_approval": True,
            "write_operations": [],
            "output_writes": "explicit --out only (proposal files)",
            "policy_doc": "docs/dedup-safety.md",
        },
        "warnings": list(warnings)
        + [
            "同名＋同サイズは内容一致の保証ではありません。削除にはフルハッシュ一致と所有者の承認が必要です。",
            "このコマンドは削除しません。削除は `dedup delete`（承認ファイル必須）だけが行います。",
        ],
        "elapsed_sec": round(time.monotonic() - started, 3),
    }
    return payload
