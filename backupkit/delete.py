"""Approval-gated duplicate deletion (direct delete, owner-approved).

Owner decision (confirmed): **direct delete**, **per-item confirmation** only.
This module is the only place in backupkit that removes a file. It is designed
so that nothing can be deleted without an explicit approval file that lists the
target paths, and every deletion is re-verified immediately before removal.

Required flow (enforced by `dedup delete`):

1. `dedup scan --dry-run --json > plan.json` (or
   `dedup propose --dry-run --verify --json > plan.json`) produced the evidence:
   content hash of the candidate, keeper hash, sizes.
2. The owner writes an approval JSON (`backupkit.dedup-approval/v1`) whose
   `paths` list enumerates the exact files. Wildcards are rejected.
3. `dedup delete --plan ... --approval ... --dry-run` previews what would be
   removed (re-hashing every candidate and keeper; nothing is deleted).
4. `dedup delete --plan ... --approval ... --execute --confirm DELETE-APPROVED`
   re-hashes, checks the keeper is healthy, deletes only verified candidates,
   and writes a delete log (time / path / hash / approver).

Hard refusals (the whole run aborts before any deletion):
C:/S:, system metadata, `$RECYCLE.BIN` / `System Volume Information`, paths
outside the plan roots, paths not present in the plan, a keeper listed as a
candidate, approval wildcards, plan/approval hash mismatch, and exceeding the
per-run limits.

Per-file refusals (file is kept, run exits non-zero): size/hash changed since
the plan, keeper missing or changed, hardlink to the keeper, unreadable, locked,
or a filesystem error.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import APP_NAME, IDENTITY, __version__
from . import dedup
from .config import HARD_EXCLUDED_DRIVES, PROJECT_ROOT
from .drives import EXCLUDED_DIR_NAMES

SCAN_SCHEMA = "backupkit.dedup/v1"
PROPOSAL_SCHEMA = "backupkit.jdrive-proposals/v1"
APPROVAL_SCHEMA = "backupkit.dedup-approval/v1"
LOG_SCHEMA = "backupkit.delete-log/v1"
CONFIRM_WORD = "DELETE-APPROVED"
DEFAULT_MAX_FILES = 1000
DEFAULT_MAX_BYTES = 100 * 1024 ** 3  # 100 GiB per run
SYSTEM_ROOT_DIRS = frozenset(
    {"$recycle.bin", "system volume information", "$extend", "recovery"}
)


class DeleteError(RuntimeError):
    """A deletion request is malformed, unapproved, or unsafe as a whole."""


class RefusedError(DeleteError):
    """A specific path is unsafe to delete (whole run aborts for hard cases)."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    try:
        return os.path.commonpath([_norm(child), _norm(parent)]) == _norm(parent)
    except ValueError:
        return False


def _absolute(path: str) -> str:
    text = os.path.expandvars(str(path)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return os.path.abspath(os.path.expanduser(text))


def _sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def _hash_algorithm(recorded: str) -> str:
    prefix = str(recorded).split(":", 1)[0]
    return prefix if prefix in dedup.HASH_ALGORITHMS else "sha256"


def _hash_with_recorded(path: str, recorded: str) -> dedup.HashResult:
    return dedup.hash_file(path, _hash_algorithm(recorded))


def _reparse_point(path: str) -> bool:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    mask = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & mask) or stat.S_ISLNK(st.st_mode)


def _banned_drive(path: str, excluded_drives: Iterable[str]) -> bool:
    drive = Path(path).drive
    if len(drive) != 2 or drive[1] != ":":
        return True
    banned = {str(x).strip().rstrip(":\\/").upper() for x in excluded_drives}
    banned |= set(HARD_EXCLUDED_DRIVES)
    return drive[0].upper() in banned


def is_system_path(path: str) -> bool:
    """True for OS metadata / filesystem-internal locations (never deleted)."""
    name = Path(path).name.casefold()
    if dedup.is_system_metadata(name):
        return True
    parts = [part.casefold() for part in Path(path).parts]
    return any(part in SYSTEM_ROOT_DIRS for part in parts)


@dataclass(frozen=True)
class CandidateEvidence:
    path: str
    size: int
    hash: str
    keeper_path: str
    keeper_hash: str
    keeper_size: int
    group_id: str


@dataclass(frozen=True)
class Approval:
    path: str
    approver: str
    paths: tuple[str, ...]
    note: str
    created_at: str
    plan_sha256: str
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "approver": self.approver,
            "paths": list(self.paths),
            "note": self.note,
            "created_at": self.created_at,
            "plan_sha256": self.plan_sha256,
            "sha256": self.sha256,
        }


# -------------------------------------------------------------------- input


def load_json(path: str | os.PathLike[str]) -> dict[str, Any]:
    target = Path(path)
    if not target.exists():
        raise DeleteError(f"ファイルがありません: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise DeleteError(f"読めません: {target}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise DeleteError(f"JSON が不正です: {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise DeleteError(f"JSON のルートがオブジェクトではありません: {target}")
    return data


def load_plan(path: str | os.PathLike[str]) -> dict[str, Any]:
    plan = load_json(path)
    schema = plan.get("schema")
    if schema not in (SCAN_SCHEMA, PROPOSAL_SCHEMA):
        raise DeleteError(
            f"削除に使える plan ではありません（schema={schema!r}）。"
            "dedup scan --dry-run --json か dedup propose --dry-run --verify --json の出力が必要です。"
        )
    return plan


def plan_roots(plan: dict[str, Any]) -> list[str]:
    roots = [_absolute(root) for root in (plan.get("roots") or []) if str(root).strip()]
    if not roots:
        raise DeleteError("plan に roots がありません（対象ドライブを特定できません）。")
    return roots


def extract_candidates(plan: dict[str, Any]) -> list[CandidateEvidence]:
    """Candidate deletion evidence with the full hashes required to act."""
    candidates: list[CandidateEvidence] = []
    schema = plan.get("schema")
    if schema == SCAN_SCHEMA:
        for group in plan.get("groups") or []:
            group_id = str(group.get("id") or "?")
            group_size = int(group.get("size") or 0)
            subgroups = group.get("subgroups") or []
            if subgroups:
                for subgroup in subgroups:
                    keeper_path = str(subgroup.get("keeper") or "")
                    keeper_hash = str(subgroup.get("hash") or "")
                    for path in subgroup.get("candidates") or []:
                        member = next(
                            (
                                item
                                for item in (group.get("members") or [])
                                if str(item.get("path")) == str(path)
                            ),
                            None,
                        )
                        if not member or not member.get("hash"):
                            continue
                        candidates.append(
                            CandidateEvidence(
                                path=str(path),
                                size=int(member.get("size") or group_size),
                                hash=str(member["hash"]),
                                keeper_path=keeper_path,
                                keeper_hash=keeper_hash,
                                keeper_size=group_size,
                                group_id=group_id,
                            )
                        )
            else:
                keeper = group.get("keeper") or {}
                keeper_path = str(keeper.get("path") or "")
                keeper_hash = str(keeper.get("hash") or "")
                for member in group.get("candidates") or []:
                    if not member.get("hash"):
                        continue
                    candidates.append(
                        CandidateEvidence(
                            path=str(member.get("path") or ""),
                            size=int(member.get("size") or group_size),
                            hash=str(member["hash"]),
                            keeper_path=keeper_path,
                            keeper_hash=keeper_hash,
                            keeper_size=group_size,
                            group_id=group_id,
                        )
                    )
        if not candidates and plan.get("summary", {}).get("candidate_files"):
            raise DeleteError(
                "plan にフルハッシュ付きの削除候補がありません。"
                "`dedup scan --dry-run --json`（--no-full-hash なし）で作り直してください。"
            )
    elif schema == PROPOSAL_SCHEMA:
        verification = plan.get("verification") or {}
        if not verification.get("executed") or not verification.get("full_hash"):
            raise DeleteError(
                "提案 plan にフルハッシュ検証がありません。"
                "`dedup propose --dry-run --verify --json` で作り直してください。"
            )
        evidence = {
            str(row.get("candidate_path")): row
            for row in (verification.get("evidence") or [])
            if isinstance(row, dict)
        }
        for row in plan.get("proposals") or []:
            if row.get("action") != "SAFE_TO_DELETE":
                continue
            proof = evidence.get(str(row.get("path")))
            if not proof or not proof.get("candidate_hash") or not proof.get("keeper_hash"):
                continue
            candidates.append(
                CandidateEvidence(
                    path=str(row["path"]),
                    size=int(row.get("size_bytes") or 0),
                    hash=str(proof["candidate_hash"]),
                    keeper_path=str(row.get("keeper_path") or ""),
                    keeper_hash=str(proof["keeper_hash"]),
                    keeper_size=int(row.get("size_bytes") or 0),
                    group_id=str(row.get("group_id") or "?"),
                )
            )
    else:  # pragma: no cover - load_plan already filters
        raise DeleteError(f"未対応の plan schema です: {schema!r}")

    unique: dict[str, CandidateEvidence] = {}
    for item in candidates:
        if not item.path or not item.keeper_path:
            raise DeleteError("plan の候補にパスまたは keeper が欠けています。")
        key = _norm(item.path)
        if key not in unique:
            unique[key] = item
    if not unique:
        raise DeleteError("plan に削除可能な候補がありません。")
    return list(unique.values())


def load_approval(
    path: str | os.PathLike[str],
    plan_path: str | os.PathLike[str] | None = None,
) -> Approval:
    data = load_json(path)
    if data.get("schema") != APPROVAL_SCHEMA:
        raise DeleteError(
            f"承認ファイルの schema が不正です（{data.get('schema')!r}）。"
            f"{APPROVAL_SCHEMA} が必要です。"
        )
    approver = str(data.get("approver") or "").strip()
    if not approver:
        raise DeleteError("承認ファイルに approver（承認者）が必要です。")
    raw_paths = data.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        raise DeleteError("承認ファイルの paths に削除対象パスを列挙してください。")
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip():
            raise DeleteError("承認ファイルの paths に空の要素があります。")
        text = raw.strip()
        if any(ch in text for ch in "*?"):
            raise DeleteError(f"ワイルドカードは承認に使えません: {text}")
        absolute = _absolute(text)
        key = _norm(absolute)
        if key in seen:
            raise DeleteError(f"承認ファイルに同じパスが重複しています: {absolute}")
        seen.add(key)
        resolved.append(absolute)
    plan_digest = str(data.get("plan_sha256") or "").strip()
    if plan_digest and plan_path is not None:
        actual = _sha256_file(plan_path)
        if actual != plan_digest:
            raise DeleteError(
                "承認ファイルの plan_sha256 が plan ファイルと一致しません"
                f"（承認 {plan_digest} / 実際 {actual}）。plan を作り直した場合は承認もやり直してください。"
            )
    return Approval(
        path=_absolute(path),
        approver=approver,
        paths=tuple(resolved),
        note=str(data.get("note") or ""),
        created_at=str(data.get("created_at") or ""),
        plan_sha256=plan_digest,
        sha256=_sha256_file(path),
    )


# ---------------------------------------------------------------- verification


def guard_hard(
    path: str,
    roots: list[str],
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> None:
    """Hard refusals: abort the whole run (nothing is deleted)."""
    if _banned_drive(path, excluded_drives):
        raise RefusedError(f"C: / S: などの対象外ドライブです: {path}")
    if is_system_path(path):
        raise RefusedError(f"システムファイル / システム領域は削除できません: {path}")
    if not any(_is_within(path, root) for root in roots):
        raise RefusedError(f"plan の対象フォルダの外を指しています: {path}")


@dataclass
class DeletionState:
    current: dict[str, int]  # normalized path -> before bytes (0 if missing)


def _stat_key(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return (int(getattr(st, "st_dev", 0)), int(getattr(st, "st_ino", 0)))


def plan_deletions(
    plan: dict[str, Any],
    approval: Approval,
    *,
    dry_run: bool,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    hash_cache: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify every approved path. Never deletes (safe for --dry-run)."""
    roots = plan_roots(plan)
    candidates = extract_candidates(plan)
    by_path = {_norm(item.path): item for item in candidates}
    keepers = {_norm(item.keeper_path) for item in candidates}

    unknown = [
        path for path in approval.paths if _norm(path) not in by_path
    ]
    if unknown:
        raise DeleteError(
            "承認ファイルのパスが plan の削除候補にありません（全体を中止しました）: "
            + ", ".join(unknown[:10])
            + (" ..." if len(unknown) > 10 else "")
        )
    overlap = [
        path for path in approval.paths if _norm(path) in keepers
    ]
    if overlap:
        raise DeleteError(
            "KEEP（残す側）が承認に含まれています（全体を中止しました）: "
            + ", ".join(overlap[:10])
        )

    records: list[dict[str, Any]] = []
    verified: list[CandidateEvidence] = []
    skipped: list[dict[str, Any]] = []
    total_bytes = 0
    keeper_hashes: dict[str, str] = dict(hash_cache or {})

    for path in approval.paths:
        candidate = by_path[_norm(path)]
        record: dict[str, Any] = {
            "path": candidate.path,
            "group_id": candidate.group_id,
            "size": candidate.size,
            "hash": candidate.hash,
            "keeper_path": candidate.keeper_path,
            "keeper_hash": candidate.keeper_hash,
        }
        try:
            guard_hard(candidate.path, roots, excluded_drives)
        except RefusedError:
            raise
        if _reparse_point(candidate.path):
            record.update(action="SKIP", reason="symlink_or_reparse_point")
            skipped.append(record)
            continue
        if not os.path.isfile(candidate.path):
            record.update(action="SKIP", reason="candidate_missing_or_not_file")
            skipped.append(record)
            continue
        if not os.path.isfile(candidate.keeper_path):
            record.update(action="SKIP", reason="keeper_missing")
            skipped.append(record)
            continue
        if _reparse_point(candidate.keeper_path):
            record.update(action="SKIP", reason="keeper_symlink")
            skipped.append(record)
            continue
        if _stat_key(candidate.path) == _stat_key(candidate.keeper_path):
            key_a = _stat_key(candidate.path)
            key_b = _stat_key(candidate.keeper_path)
            if key_a and key_b and key_a[1] != 0 and key_a == key_b:
                record.update(action="SKIP", reason="hardlink_to_keeper")
                skipped.append(record)
                continue

        current = _hash_with_recorded(candidate.path, candidate.hash)
        if current.error:
            record.update(action="SKIP", reason=f"hash_error: {current.error}")
            skipped.append(record)
            continue
        if current.hashed_bytes != candidate.size:
            record.update(
                action="SKIP",
                reason=f"size_changed: {candidate.size} -> {current.hashed_bytes}",
            )
            skipped.append(record)
            continue
        if current.digest != candidate.hash:
            record.update(
                action="SKIP",
                reason="hash_changed_since_plan",
                current_hash=current.digest,
            )
            skipped.append(record)
            continue

        keeper_key = _norm(candidate.keeper_path)
        if keeper_key not in keeper_hashes:
            keeper_result = _hash_with_recorded(
                candidate.keeper_path, candidate.keeper_hash
            )
            if keeper_result.error:
                record.update(
                    action="SKIP", reason=f"keeper_hash_error: {keeper_result.error}"
                )
                skipped.append(record)
                continue
            keeper_hashes[keeper_key] = keeper_result.digest
        if keeper_hashes[keeper_key] != candidate.keeper_hash:
            record.update(action="SKIP", reason="keeper_hash_changed_since_plan")
            skipped.append(record)
            continue
        if os.path.getsize(candidate.keeper_path) != candidate.keeper_size:
            record.update(action="SKIP", reason="keeper_size_changed_since_plan")
            skipped.append(record)
            continue

        record.update(
            action="WOULD_DELETE" if dry_run else "VERIFIED",
            current_hash=current.digest,
            keeper_current_hash=keeper_hashes[keeper_key],
        )
        verified.append(candidate)
        total_bytes += candidate.size
        records.append(record)

    if len(verified) > max_files:
        raise DeleteError(
            f"1回の削除上限（{max_files} ファイル）を超えています: {len(verified)} 件。"
            "承認を分けてください。何も削除していません。"
        )
    if total_bytes > max_bytes:
        raise DeleteError(
            f"1回の削除上限（{max_bytes:,} バイト）を超えています: {total_bytes:,} バイト。"
            "承認を分けてください。何も削除していません。"
        )

    return {
        "ok": True,
        "dry_run": dry_run,
        "approval": approval.to_dict(),
        "plan_roots": roots,
        "records": records,
        "skipped": skipped,
        "verified": verified,
        "verified_count": len(verified),
        "verified_bytes": total_bytes,
        "keepers": sorted({item.keeper_path for item in verified}),
        "groups": sorted({item.group_id for item in verified}),
        "hash_cache": keeper_hashes,
    }


# ------------------------------------------------------------------- execution


def resolve_log_dir(
    log_dir: str | os.PathLike[str] | None,
    roots: Iterable[str],
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
) -> Path:
    path = (
        Path(_absolute(str(log_dir)))
        if log_dir
        else PROJECT_ROOT / ".state" / "delete-logs"
    )
    if _banned_drive(str(path), excluded_drives):
        raise DeleteError(f"C: / S: に削除ログを書きません: {path}")
    for root in roots:
        if _is_within(path, root):
            raise DeleteError(
                f"削除ログが対象フォルダの中にあります（対象への書込み防止）: {path} in {root}"
            )
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DeleteError(f"削除ログのフォルダを作れません: {path}: {exc}") from exc
    return path


def _free_bytes(paths: Iterable[str]) -> int | None:
    for path in paths:
        probe = Path(path)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            return int(shutil.disk_usage(probe).free)
        except OSError:
            continue
    return None


def execute_deletions(
    plan: dict[str, Any],
    approval: Approval,
    *,
    log_dir: str | os.PathLike[str] | None = None,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    confirm: str = "",
) -> dict[str, Any]:
    """Delete only the verified candidates, then write the delete log."""
    if confirm != CONFIRM_WORD:
        raise DeleteError(
            f"実行には --confirm {CONFIRM_WORD} が必要です（安全装置）。何も削除していません。"
        )
    roots = plan_roots(plan)
    preview = plan_deletions(
        plan,
        approval,
        dry_run=False,
        excluded_drives=excluded_drives,
        max_files=max_files,
        max_bytes=max_bytes,
    )
    log_path_dir = resolve_log_dir(log_dir, roots, excluded_drives)
    run_id = f"del-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    started_at = utc_now()
    free_before = _free_bytes([str(Path(item.path).parent) for item in preview["verified"]])

    records: list[dict[str, Any]] = []
    deleted: list[str] = []
    failed: list[dict[str, Any]] = []
    for candidate in preview["verified"]:
        record = next(
            (row for row in preview["records"] if _norm(row["path"]) == _norm(candidate.path)),
            None,
        )
        entry = dict(record or {})
        entry.update(
            path=candidate.path,
            keeper_path=candidate.keeper_path,
            size=candidate.size,
            hash=candidate.hash,
            keeper_hash=candidate.keeper_hash,
        )
        try:
            if _reparse_point(candidate.path):
                raise OSError("reparse point appeared before delete")
            os.remove(candidate.path)
        except OSError as exc:
            entry.update(
                action="FAILED",
                reason=f"{type(exc).__name__}: {exc}",
                deleted_at=utc_now(),
            )
            failed.append(entry)
            records.append(entry)
            continue
        entry.update(action="DELETED", reason="", deleted_at=utc_now())
        deleted.append(candidate.path)
        records.append(entry)

    # Keeper health: every keeper we relied on must still exist.
    missing_keepers = sorted(
        {
            item.keeper_path
            for item in preview["verified"]
            if not os.path.isfile(item.keeper_path)
        }
    )
    free_after = _free_bytes([str(Path(item.path).parent) for item in preview["verified"]])
    finished_at = utc_now()
    summary = {
        "approved": len(approval.paths),
        "verified": preview["verified_count"],
        "deleted": len(deleted),
        "skipped": len(preview["skipped"]),
        "failed": len(failed),
        "bytes_deleted": sum(
            int(entry.get("size") or 0)
            for entry in records
            if entry.get("action") == "DELETED"
        ),
        "keepers_remaining": len(set(preview["keepers"])) - len(missing_keepers),
        "keepers_missing": missing_keepers,
    }
    log = {
        "schema": LOG_SCHEMA,
        "run_id": run_id,
        "tool": {"name": APP_NAME, "version": __version__, "identity": IDENTITY},
        "started_at": started_at,
        "finished_at": finished_at,
        "approver": approval.approver,
        "approval_path": approval.path,
        "approval_sha256": approval.sha256,
        "plan_sha256": approval.plan_sha256,
        "limits": {"max_files": max_files, "max_bytes": max_bytes},
        "free_bytes_before": free_before,
        "free_bytes_after": free_after,
        "summary": summary,
        "records": records,
        "skipped": preview["skipped"],
    }
    json_path = log_path_dir / f"delete-log-{run_id}.json"
    md_path = log_path_dir / f"delete-summary-{run_id}.md"
    _atomic_write(json_path, json.dumps(log, ensure_ascii=False, indent=1) + "\n")
    _atomic_write(md_path, _render_log_md(log))

    ok = not failed and not preview["skipped"] and not missing_keepers
    return {
        "ok": ok,
        "command": "dedup",
        "mode": "delete",
        "run_id": run_id,
        "dry_run": False,
        "approver": approval.approver,
        "deleted": deleted,
        "skipped": preview["skipped"],
        "failed": failed,
        "summary": summary,
        "log_path": str(json_path),
        "summary_path": str(md_path),
        "free_bytes_before": free_before,
        "free_bytes_after": free_after,
        "exit_code": 0 if ok else 1,
    }


def _atomic_write(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise DeleteError(f"削除ログを書けません: {path}: {exc}") from exc


def _render_log_md(log: dict[str, Any]) -> str:
    summary = log["summary"]
    lines = [
        "# 重複削除ログ（直接削除）",
        "",
        f"- run: `{log['run_id']}`",
        f"- 実行: {log['started_at']} 〜 {log['finished_at']}",
        f"- 承認者: {log['approver']}",
        f"- 承認ファイル: `{log['approval_path']}`",
        f"- 承認ファイル SHA-256: `{log['approval_sha256']}`",
        "",
        "| 項目 | 値 |",
        "|---|---|",
        f"| 承認パス数 | {summary['approved']} |",
        f"| 再検証合格 | {summary['verified']} |",
        f"| 削除 | {summary['deleted']} |",
        f"| 見送り | {summary['skipped']} |",
        f"| 失敗 | {summary['failed']} |",
        f"| 削除バイト | {summary['bytes_deleted']:,} |",
        f"| KEEP 消失 | {len(summary['keepers_missing'])} |",
        "",
        "## 削除したファイル",
        "",
    ]
    for record in log["records"]:
        if record.get("action") != "DELETED":
            continue
        lines.append(
            f"- `{record['path']}`  {int(record.get('size') or 0):,} バイト  "
            f"hash `{record.get('hash')}`  keeper `{record.get('keeper_path')}`"
        )
    if not any(record.get("action") == "DELETED" for record in log["records"]):
        lines.append("- （なし）")
    lines += ["", "## 見送り・失敗", ""]
    for record in list(log.get("skipped") or []) + [
        item for item in log["records"] if item.get("action") == "FAILED"
    ]:
        lines.append(
            f"- `{record.get('path')}`  {record.get('action')}  {record.get('reason', '')}"
        )
    if not log.get("skipped") and not any(
        item.get("action") == "FAILED" for item in log["records"]
    ):
        lines.append("- （なし）")
    lines += ["", "**このログは削除の監査記録です。復元は `docs/dedup-safety.md` §6 を参照。**"]
    return "\n".join(lines) + "\n"


def run_delete(
    plan_path: str | os.PathLike[str],
    approval_path: str | os.PathLike[str],
    *,
    dry_run: bool,
    execute: bool,
    confirm: str = "",
    log_dir: str | os.PathLike[str] | None = None,
    excluded_drives: Iterable[str] = HARD_EXCLUDED_DRIVES,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """CLI entry: preview or execute. One of dry_run/execute must be chosen."""
    if bool(dry_run) == bool(execute):
        raise DeleteError(
            "--dry-run（プレビュー）か --execute（実行）のどちらか一方を指定してください。"
        )
    if execute and confirm != CONFIRM_WORD:
        raise DeleteError(
            f"実行には --confirm {CONFIRM_WORD} が必要です（安全装置）。何も削除していません。"
        )
    plan = load_plan(plan_path)
    approval = load_approval(approval_path, plan_path=plan_path)
    if dry_run:
        preview = plan_deletions(
            plan,
            approval,
            dry_run=True,
            excluded_drives=excluded_drives,
            max_files=max_files,
            max_bytes=max_bytes,
        )
        verified = preview.pop("verified")
        preview.pop("hash_cache", None)
        preview.update(
            {
                "command": "dedup",
                "mode": "delete",
                "ok": True,
                "approver": approval.approver,
                "plan_path": str(_absolute(plan_path)),
                "approval_path": approval.path,
                "would_delete": [item.path for item in verified],
                "would_free_bytes": preview["verified_bytes"],
                "exit_code": 2 if preview["verified_count"] else 0,
            }
        )
        return preview
    return execute_deletions(
        plan,
        approval,
        log_dir=log_dir,
        excluded_drives=excluded_drives,
        max_files=max_files,
        max_bytes=max_bytes,
        confirm=confirm,
    )
