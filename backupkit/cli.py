"""backupctl command-line interface.

Exit codes are intentionally simple and documented in --help:
    0 = 既に済み / 成功
    2 = 未バックアップ / 差分あり（plan・dry-run の正常な「作業あり」）
    1 = エラー（設定・パス・robocopy など）
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import IDENTITY, __version__
from .config import Config, ConfigError, load_config
from .dedup import (
    DEFAULT_SAMPLE_BYTES,
    KIND_JA,
    STATUS_JA,
    DedupError,
    ScanOptions,
)
from . import jdrive
from . import history, inventory, media
from . import mirror as mirror_mod
from . import delete as delete_mod
from .delete import DeleteError
from .history import HistoryError
from .inventory import InventoryError, TRIGGERS as INVENTORY_TRIGGERS
from .fingerprint import FingerprintError
from .manifest import ManifestError
from .mirror import MirrorError
from . import mirror_apply as mirror_apply_mod
from .mirror_apply import MirrorApplyError
from .planner import BackupError
from . import service

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DIFF = 2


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


def _emit_json(data: dict[str, Any]) -> None:
    """Write machine-readable JSON as UTF-8 regardless of the console codepage."""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        print(text, end="")


def _status_text(backup: dict[str, Any]) -> str:
    verdict = backup.get("verdict") or "?"
    reason = backup.get("reason") or ""
    return f"{verdict} ({reason})" if reason else verdict


def _print_scan(data: dict[str, Any]) -> None:
    dest = data.get("destination") or {}
    print(f"backupkit {__version__} / 1017")
    print(f"設定: {data['config']['path']}")
    print(f"保存先: {dest.get('root')}  {'接続OK' if dest.get('available') else '利用不可'}")
    if dest.get("error"):
        print(f"  注意: {dest['error']}")
    print("")
    print("接続ボリューム (C: と S: は常に除外)")
    print(f"{'':2} {'ラベル':<18} {'種別':<10} {'BUS':<6} {'合計':>10} {'空き':>10}  カメラ / 判定")
    for row in data.get("volumes", []):
        camera = row.get("camera") or {}
        backup = row.get("backup") or {}
        flags = []
        if row.get("is_usb"):
            flags.append("USB")
        if camera.get("is_camera"):
            flags.append("カメラ")
        flag_text = "/".join(flags) if flags else "-"
        label = (row.get("label") or "(no label)")[:18]
        print(
            f"{row['letter']}: {label:<18} {row['drive_type_name']:<10} "
            f"{row['bus_type_name']:<6} {row['total_gb']:>8.1f}GB {row['free_gb']:>8.1f}GB  "
            f"{flag_text} / {_status_text(backup)}"
        )
        if camera.get("folders"):
            print(f"    カメラ範囲: {', '.join(camera['folders'])}")
        print(f"    保存先候補: {backup.get('backup_dir', '-')}")
    selected = data.get("selected")
    if selected:
        print("")
        print(f"選択: {selected['volume']['letter']}: ({selected['reason']})")
        for folder in selected.get("folders", []):
            print(f"  - {folder}")
    if data.get("warnings"):
        print("")
        for warning in data["warnings"]:
            print(f"注意: {warning}")


def _print_plan(data: dict[str, Any]) -> None:
    source = data["source"]
    volume = source["volume"]
    print(f"backupkit {__version__} / 1017")
    print(f"ソース: {volume['letter']}: {volume.get('label') or '(no label)'} "
          f"[{volume['bus_type_name']}] serial={volume['serial']}")
    for folder in source.get("folders", []):
        print(f"  - {folder}")
    fp = data["fingerprint"]
    print(
        f"指紋: files={fp['file_count']:,} / source={_size(fp['source_bytes'])} / "
        f"latest={fp['latest_mtime'] or '-'}"
    )
    print(f"保存先: {data['destination']['backup_dir']}")
    print(f"判定: {_status_text(data['destination'])}")
    print(f"動作: {data['action_ja']}")
    print("")
    for item in data.get("items", []):
        print(f"  {item['source']}  ->  {item['target']}")
        print(f"    files={item['file_count']:,} bytes={_size(item['bytes'])}")
    print("")
    for warning in data.get("warnings", []):
        print(f"注意: {warning}")
    print(f"終了コード予定: {data.get('exit_code')} (0=済/成功, 2=未/差分あり)")


def _print_run(data: dict[str, Any], dry_run: bool) -> None:
    if dry_run:
        print("ドライラン: コピーは実行していません。")
        print(f"動作: {data.get('action_ja')}")
        for command in data.get("commands", []):
            print("  " + " ".join(_quote(part) for part in command))
        print(f"終了コード: {data.get('exit_code')}")
        return
    if data.get("skipped"):
        print("既に完了済みのためコピーしませんでした。")
        return
    if data.get("ok"):
        print("バックアップ成功。")
        print(f"マニフェスト: {data.get('manifest_path')}")
        print(f"所要: {data.get('duration_sec')} 秒")
    else:
        print(f"バックアップ失敗: {data.get('error')}", file=sys.stderr)
        for run in data.get("runs", []):
            print(
                f"  {run.get('source')} -> {run.get('target')} "
                f"exit={run.get('exit_code')}",
                file=sys.stderr,
            )


def _quote(value: str) -> str:
    return f'"{value}"' if " " in value else value


def _print_dedup(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    hash_info = data.get("hash") or {}
    print(
        f"backupkit {__version__} / {IDENTITY} - 重複検出（dry-run のみ / 削除は別コマンド）"
    )
    print(f"対象: {', '.join(data.get('roots') or [])}")
    print(
        f"走査: files={summary.get('files_seen', 0):,} / "
        f"同名同サイズ組={summary.get('groups_metadata', 0):,} / "
        f"解析={summary.get('groups', 0):,}"
    )
    print(
        f"照合: {hash_info.get('algorithm')} / フル={hash_info.get('full_hash')} / "
        f"hash files={summary.get('hashed_files', 0):,} "
        f"({_size(summary.get('hashed_bytes'))})"
    )
    print(
        f"削除候補: {summary.get('candidate_files', 0):,} ファイル / "
        f"{_size(summary.get('candidate_bytes'))} を余分に保持"
    )
    if summary.get("review_required_groups"):
        print(f"要確認グループ: {summary['review_required_groups']:,}（末尾ゼロ埋め等）")
    if summary.get("groups_truncated"):
        print("注意: max_groups により一部のみ解析しました。")
    print("")
    for group in (data.get("groups") or [])[:40]:
        kind = KIND_JA.get(group.get("kind"), group.get("kind"))
        status = STATUS_JA.get(group.get("status"), group.get("status"))
        flag = " / 要確認" if group.get("review_required") else ""
        print(
            f"[{group['id']}] {group['name']}  {_size(group['size'])} × "
            f"{group['copies']}  {kind} / {status}{flag}  "
            f"余分 {_size(group['reclaim_bytes'])}"
        )
        keeper = group.get("keeper")
        if keeper:
            print(f"    保持: {keeper['path']}")
        for candidate in (group.get("candidates") or [])[:8]:
            risk = ",".join(candidate.get("risk") or [])
            suffix = f" [{risk}]" if risk else ""
            print(f"    候補: {candidate['path']}{suffix}")
        hidden = len(group.get("candidates") or []) - 8
        if hidden > 0:
            print(f"    ... 他 {hidden:,} 件（--json で全件）")
    remaining = len(data.get("groups") or []) - 40
    if remaining > 0:
        print(f"... 他 {remaining:,} グループ（--json で全件）")
    print("")
    for warning in data.get("warnings") or []:
        print(f"注意: {warning}")
    print("")
    print("このコマンドは削除しません。削除は dedup delete（承認ファイル必須）のみです。")
    print("終了コード: 2（削除候補あり）/ 0（候補なし）")


def _print_proposals(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    verification = data.get("verification") or {}
    print(
        f"backupkit {__version__} / {IDENTITY} - 重複提案（read-only / 提案のみ / 削除は delete）"
    )
    print(f"対象: {', '.join(data.get('roots') or [])}")
    print(
        f"走査: files={data.get('scan', {}).get('files', 0):,} / "
        f"ファイルグループ={summary.get('file_groups', 0):,} / "
        f"フォルダグループ={len(data.get('dir_groups') or []):,}"
    )
    print(
        f"提案: KEEP={summary.get('keep', 0):,} / "
        f"DELETE_CANDIDATE={summary.get('delete_candidates', 0):,} 本 / "
        f"余分 {_size(summary.get('dup_bytes'))}（同名同サイズ基準の上限）"
    )
    if verification.get("executed"):
        print(
            f"ハッシュ検証: SAFE_TO_DELETE={summary.get('safe_to_delete', 0):,} 本 "
            f"({_size(summary.get('safe_to_delete_bytes'))}) / "
            f"内容不一致={summary.get('hash_mismatch', 0):,} / "
            f"失敗={summary.get('hash_error', 0):,}"
        )
    else:
        print("ハッシュ検証: 未実行（--verify でフル SHA-256 照合。照合なしでは削除不可）")
    print("")
    top = len(data.get("groups") or [])
    for group in (data.get("groups") or [])[:40]:
        print(
            f"[{group['group_id']}] {group['name']}  {_size(group['size'])} × "
            f"{group['copies']}本  余分 {_size(group['dup_bytes'])}  "
            f"(score {group['keeper_score']:.1f})"
        )
        print(f"    KEEP: {group['keeper']}")
        for candidate in group["candidates"][:8]:
            print(f"    候補: {candidate}")
        hidden = len(group["candidates"]) - 8
        if hidden > 0:
            print(f"    ... 他 {hidden:,} 件（--json / --out で全件）")
    if top > 40:
        print(f"... 他 {top - 40:,} グループ（--json / --out で全件）")
    print("")
    for warning in data.get("warnings") or []:
        print(f"注意: {warning}")
    for path in (data.get("outputs") or {}).values():
        print(f"出力: {path}")
    print("")
    print("このコマンドは削除・移動・リネームを実行しません。削除は dedup delete（承認ファイル必須）のみです。")


def _print_sort(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    print(f"backupkit {__version__} / {IDENTITY} - 撮影日・カメラ別の振り分け案（移動しません）")
    print(f"対象: {', '.join(data.get('roots') or [])}")
    print(
        f"走査: files={summary.get('files', 0):,} / 日付あり={summary.get('dated', 0):,} / "
        f"日付なし={summary.get('undated', 0):,} / 合計 {_size(summary.get('bytes'))}"
    )
    cameras = summary.get("cameras") or {}
    if cameras:
        top = ", ".join(
            f"{name}={count:,}" for name, count in list(cameras.items())[:8]
        )
        print(f"カメラ: {top}")
    sources = summary.get("date_sources") or {}
    if sources:
        print("日付の出所: " + ", ".join(f"{k}={v:,}" for k, v in sources.items()))
    print("")
    print("振り分け案（上位 30 フォルダ）")
    for group in (data.get("groups") or [])[:30]:
        print(
            f"  {group['folder']}  files={group['files']:,}  {_size(group['bytes'])}"
        )
        for sample in group["samples"][:3]:
            print(f"    - {sample}")
    hidden = len(data.get("groups") or []) - 30
    if hidden > 0:
        print(f"  ... 他 {hidden:,} フォルダ（--json で全件）")
    print("")
    for warning in data.get("warnings") or []:
        print(f"注意: {warning}")
    print("移動・リネーム・コピーは実行していません。")


def _print_inventory_update(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    print(f"backupkit {__version__} / {IDENTITY} - 常駐用インベントリ更新")
    print(f"状態: {data.get('state_dir')}")
    print(
        f"トリガー: {data.get('trigger')} / roots={summary.get('roots', 0)} / "
        f"files={summary.get('files', 0):,} / changed_roots={summary.get('changed_roots', 0)}"
    )
    for item in data.get("roots") or []:
        fingerprint = item.get("fingerprint") or {}
        duplicates = item.get("duplicates") or {}
        delta = item.get("delta") or {}
        print(
            f"  {item['root']}  files={fingerprint.get('file_count', 0):,}  "
            f"{_size(fingerprint.get('bytes'))}  "
            f"重複候補={duplicates.get('candidate_files', 0):,}"
            f"（{_size(duplicates.get('candidate_bytes'))}）  "
            f"差分 +{delta.get('added', 0)}/-{delta.get('removed', 0)}"
            f"~{delta.get('changed', 0)}"
        )
    print("対象フォルダは読み取りのみ。記録と履歴だけを状態ディレクトリへ書きました。")


def _print_inventory_show(data: dict[str, Any]) -> None:
    print(f"backupkit {__version__} / {IDENTITY} - 常駐用インベントリ（読み取り）")
    print(f"状態: {data.get('state_dir')} / 記録 {data.get('count', 0)} 件")
    for item in data.get("records") or []:
        fingerprint = item.get("fingerprint") or {}
        duplicates = item.get("duplicates") or {}
        print(
            f"  {item['root']}\n"
            f"    記録: {item.get('generated_at')} ({item.get('trigger')})\n"
            f"    files={fingerprint.get('file_count', 0):,}  {_size(fingerprint.get('bytes'))}  "
            f"tree={str(fingerprint.get('tree_digest') or '')[:23]}\n"
            f"    重複候補: {duplicates.get('candidate_files', 0):,} 本 / "
            f"{_size(duplicates.get('candidate_bytes'))}（内容未確認）"
        )
        for file_row in item.get("files") or []:
            print(f"    - {file_row['path']}  {_size(file_row['size'])}")
    print("削除・移動は行いません。記録を読んだだけです。")


def _print_inventory_status(data: dict[str, Any]) -> None:
    print(f"backupkit {__version__} / {IDENTITY} - 常駐用インベントリの状態")
    print(f"状態: {data.get('state_dir')} / 更新期限 {data.get('interval_hours')} 時間")
    records = data.get("records") or []
    if not records:
        print("記録がありません（inventory update を実行してください）。")
    for item in records:
        age = item.get("age_hours")
        age_text = "—" if age is None else f"{age:.2f}h"
        print(
            f"  {item['root']}  age={age_text}  "
            f"{'要更新' if item.get('stale') else '新しい'}  "
            f"files={item.get('files')}  重複候補="
            f"{(item.get('duplicates') or {}).get('candidate_files', 0):,}"
        )
    history_summary = data.get("history") or {}
    print(
        f"履歴: {history_summary.get('path')}  "
        f"{history_summary.get('bytes', 0):,} バイト / "
        f"{history_summary.get('records', 0):,} 記録"
    )
    if data.get("due"):
        print("要更新: " + ", ".join(str(root) for root in data["due"]))


def _print_history(data: dict[str, Any], mode: str) -> None:
    if mode == "state":
        print(f"backupkit {__version__} / {IDENTITY} - 変更履歴の現在状態")
        for root, item in (data.get("roots") or {}).items():
            print(
                f"  {root}\n"
                f"    更新: {item.get('updated_at')}  files={item.get('files')}  "
                f"bytes={item.get('bytes')}  records={item.get('records')}"
            )
        if not data.get("roots"):
            print("記録がありません。")
        return
    print(f"backupkit {__version__} / {IDENTITY} - 変更履歴（軽量 JSONL）")
    print(f"履歴: {data.get('path')} / 表示 {len(data.get('changes') or [])} 件")
    for record in data.get("changes") or []:
        print(
            f"  {record.get('ts')}  {record.get('trigger')}  {record.get('root')}\n"
            f"    +{record.get('added', 0)} / -{record.get('removed', 0)} / "
            f"~{record.get('changed', 0)}  files={record.get('files')}  {record.get('id')}"
        )
    if not data.get("changes"):
        print("履歴がありません。")


def _print_delete(data: dict[str, Any]) -> None:
    print(f"backupkit {__version__} / {IDENTITY} - 重複削除（直接削除 / 承認必須）")
    print(f"承認者: {data.get('approver')}")
    if data.get("dry_run"):
        print("モード: プレビュー（--dry-run）。何も削除していません。")
        print(f"対象: {data.get('plan_path')}")
        print(f"承認: {data.get('approval_path')}")
        print(
            f"削除予定: {data.get('verified_count', 0):,} ファイル / "
            f"{_size(data.get('would_free_bytes'))}"
        )
        for record in data.get("records") or []:
            print(f"  削除予定: {record['path']}  {_size(record.get('size'))}")
            print(f"    hash: {record.get('hash')}  keeper: {record.get('keeper_path')}")
        for record in data.get("skipped") or []:
            print(f"  見送り: {record.get('path')}  {record.get('reason')}")
        print(f"KEEP（残す）: {', '.join(data.get('keepers') or []) or '—'}")
        print("実行するには --execute --confirm DELETE-APPROVED を指定してください。")
        return
    print(f"モード: 実行（run {data.get('run_id')}）")
    summary = data.get("summary") or {}
    print(
        f"削除: {summary.get('deleted', 0):,} / 承認 {summary.get('approved', 0):,} / "
        f"見送り {summary.get('skipped', 0):,} / 失敗 {summary.get('failed', 0):,}"
    )
    print(f"削除バイト: {_size(summary.get('bytes_deleted'))}")
    free_before = data.get("free_bytes_before")
    free_after = data.get("free_bytes_after")
    if free_before is not None and free_after is not None:
        print(f"空き容量: {_size(free_before)} -> {_size(free_after)}")
    for path in data.get("deleted") or []:
        print(f"  削除: {path}")
    for record in data.get("skipped") or []:
        print(f"  見送り: {record.get('path')}  {record.get('reason')}")
    for record in data.get("failed") or []:
        print(f"  失敗: {record.get('path')}  {record.get('reason')}")
    print(f"削除ログ: {data.get('log_path')}")
    print(f"サマリ: {data.get('summary_path')}")


def _print_mirror_index(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    scan = data.get("scan") or {}
    hash_info = data.get("hash") or {}
    print(
        f"backupkit {__version__} / {IDENTITY} - ミラー照合 index（読み取り専用 / 削除しません）"
    )
    print(f"D側 (src): {data.get('src')}")
    print(f"G側 (dst): {data.get('dst')}")
    print(f"DB: {data.get('db')}")
    if data.get("progress_path"):
        print(f"進捗 JSONL: {data.get('progress_path')}")
    src_scan = scan.get("src") or {}
    dst_scan = scan.get("dst") or {}
    print(
        f"走査: D files={src_scan.get('files', 0):,} / dirs={src_scan.get('dirs', 0):,} / "
        f"{_size(src_scan.get('bytes'))}  "
        f"G files={dst_scan.get('files', 0):,} / dirs={dst_scan.get('dirs', 0):,} / "
        f"{_size(dst_scan.get('bytes'))}"
    )
    print(
        f"照合: {hash_info.get('algorithm')} / 並列={hash_info.get('workers')} / "
        f"ハッシュ済み={hash_info.get('pairs_hashed', 0):,} 組 / "
        f"再利用={hash_info.get('pairs_reused', 0):,} 組 / "
        f"読んだ量={_size(hash_info.get('bytes_read'))}"
    )
    by_status = summary.get("by_status") or {}
    parts = [
        f"{status}={values.get('files', 0):,} ({_size(values.get('bytes'))})"
        for status, values in by_status.items()
        if status != "dir"
    ]
    print("判定: " + (" / ".join(parts) if parts else "-"))
    print(
        f"削除候補: {summary.get('deletable_files', 0):,} ファイル / "
        f"{_size(summary.get('deletable_bytes'))}"
    )
    print(
        f"状態: {'完了' if data.get('completed') else '途中（同じ --db に --resume で再開）'} / "
        f"所要 {data.get('elapsed_sec')} 秒"
    )
    if not data.get("completed"):
        print("未照合の組は pending のまま残っています（削除候補にはなりません）。")
    print("D/G 側は読み取りのみ。削除・移動・改名・属性変更は行いません。")


def _print_mirror_report(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    run = data.get("run") or {}
    by_status = summary.get("by_status") or {}
    print(
        f"backupkit {__version__} / {IDENTITY} - ミラー照合レポート（削除はしていません）"
    )
    print(f"D側: {data.get('src')}")
    print(f"G側: {data.get('dst')}")
    print(
        f"実行: run {run.get('run_id')} / {run.get('status')} / "
        f"所要 {run.get('elapsed_sec')} 秒 / 照合 {run.get('hashed_pairs', 0):,} 組 / "
        f"再利用 {run.get('reused_pairs', 0):,} 組"
    )
    print(
        f"対象: {summary.get('files', 0):,} ファイル / "
        f"{_size(summary.get('bytes'))} / フォルダ {summary.get('dirs', 0):,}"
    )
    print(
        f"削除候補（内容一致）: {summary.get('deletable_files', 0):,} ファイル / "
        f"{_size(summary.get('deletable_bytes'))}"
    )
    print(
        f"keep: {summary.get('keep_files', 0):,} ファイル / "
        f"{_size(summary.get('keep_bytes'))}"
    )
    for status in (
        "missing",
        "size_diff",
        "hash_diff",
        "kind_mismatch",
        "reparse",
        "error",
        "pending",
    ):
        values = by_status.get(status)
        if values:
            print(
                f"  {status}: {values.get('files', 0):,} ファイル / "
                f"{_size(values.get('bytes'))}"
            )
    print(
        f"内容不一致の独立一覧: {len(data.get('hash_diff') or []):,} 件 / "
        f"エラー一覧: {len(data.get('errors') or []):,} 件"
    )
    for label, path in (data.get("outputs") or {}).items():
        print(f"出力 {label}: {path}")
    print(
        f"終了コード予定: {2 if summary.get('deletable_files') else 0} "
        "(2=削除候補あり, 0=候補なし)"
    )


def _print_mirror_plan(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    folders = summary.get("folders") or []
    print(
        f"backupkit {__version__} / {IDENTITY} - mirror 削除計画（このコマンドは削除しません）"
    )
    print(f"D側 (src): {data.get('src')}")
    print(f"G側 (dst): {data.get('dst')}")
    print(f"DB: {data.get('db')}")
    print(
        f"対象候補（equal）: {summary.get('available_files', 0):,} ファイル / "
        f"{_size(summary.get('available_bytes'))}"
    )
    print(
        f"計画: {summary.get('files', 0):,} ファイル / "
        f"{_size(summary.get('bytes'))}"
    )
    for bucket in folders[:15]:
        print(
            f"  {bucket['folder']}: {bucket['files']:,} ファイル / "
            f"{_size(bucket['bytes'])}"
        )
    if len(folders) > 15:
        print(f"  ... 他 {len(folders) - 15:,} フォルダ")
    print(f"承認 CSV: {data.get('approval_csv')}")
    print(f"Markdown: {data.get('plan_md')}")
    print(f"JSON: {data.get('plan_json')}")
    print("")
    print("何も削除していません。承認後に mirror apply で実行します。")


def _print_mirror_apply(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    dry_run = bool(data.get("dry_run"))
    print(
        f"backupkit {__version__} / {IDENTITY} - mirror apply"
        f"（{'ドライラン / 削除しません' if dry_run else '実行'}）"
    )
    print(f"D側 (src): {data.get('src')}")
    print(f"G側 (dst): {data.get('dst')}")
    print(f"承認 CSV: {data.get('approval')}")
    print(
        f"対象候補: {summary.get('eligible_files', 0):,} ファイル / "
        f"{_size(summary.get('eligible_bytes'))}"
    )
    if dry_run:
        print(
            f"削除予定: {summary.get('planned', 0):,} ファイル / "
            f"{_size(summary.get('planned_bytes'))}"
        )
    else:
        print(
            f"削除: {summary.get('deleted', 0):,} ファイル / "
            f"{_size(summary.get('deleted_bytes'))}"
        )
    print(
        f"skip: {summary.get('skipped', 0):,} / "
        f"次回に残す候補: {summary.get('remaining', 0):,}"
    )
    reasons = summary.get("skip_reasons") or {}
    if reasons:
        print("skip 理由: " + ", ".join(f"{k}={v:,}" for k, v in reasons.items()))
    if summary.get("pruned_dirs"):
        print(f"空ディレクトリ削除: {summary['pruned_dirs']:,}")
    if not dry_run:
        print(
            f"D: 空き容量: {_size(summary.get('free_bytes_before'))} -> "
            f"{_size(summary.get('free_bytes_after'))}"
        )
    print(f"所要: {summary.get('elapsed_sec')} 秒")
    if data.get("log"):
        print(f"JSONL ログ: {data.get('log')}")
    if data.get("summary_md"):
        print(f"サマリ: {data.get('summary_md')}")
    print("終了コード予定: " + str(data.get("exit_code")))


def _print_mirror_restore(data: dict[str, Any]) -> None:
    summary = data.get("summary") or {}
    print(
        f"backupkit {__version__} / {IDENTITY} - mirror 復元計画（削除はしません）"
    )
    print(f"D側 (src): {data.get('src')}")
    print(f"G側 (dst): {data.get('dst')}")
    print(f"削除ログ: {data.get('log')}")
    print(
        f"削除済み: {summary.get('files', 0):,} ファイル / "
        f"{_size(summary.get('bytes'))}"
    )
    if summary.get("malformed_log_lines"):
        print(f"注意: 壊れたログ行 {summary['malformed_log_lines']:,}")
    if summary.get("outside_src"):
        print(f"注意: 対象外のパス {summary['outside_src']:,} 行を除外")
    commands = data.get("commands") or []
    print(f"復元コマンド: {len(commands):,} 行")
    for command in commands[:5]:
        print("  " + command)
    if len(commands) > 5:
        print(f"  ... 他 {len(commands) - 5:,} 行")
    for label, path in (data.get("outputs") or {}).items():
        print(f"出力 {label}: {path}")


def _handle_error(args: argparse.Namespace, message: str) -> int:
    if getattr(args, "json", False):
        _emit_json({"ok": False, "command": getattr(args, "command", None), "error": message})
    print(f"エラー: {message}", file=sys.stderr)
    return EXIT_ERROR


def _confirmation(args: argparse.Namespace, destination: str) -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise BackupError(
            "実コピーには --yes を付けてください（非対話実行の安全装置）。"
        )
    answer = input(f"{destination} へ実コピーします。よろしいですか? [y/N] ")
    return answer.strip().lower() in ("y", "yes")


def build_parser() -> argparse.ArgumentParser:
    epilog = (
        "終了コード:\n"
        "  0 = 既に済み / 成功 / 重複候補なし\n"
        "  2 = 未バックアップ / 差分あり（plan と --dry-run の正常な作業あり）\n"
        "      重複検出（dedup scan/propose --dry-run）で削除候補あり\n"
        "      inventory status で更新期限を過ぎた記録あり\n"
        "  1 = エラー\n\n"
        "削除・移動について:\n"
        "  backupkit は移動・リネームを実行しません。削除は `dedup delete` のみで、\n"
        "  承認ファイル（パス明示列挙）と実行直前の再ハッシュが必要です。\n"
        "  sort plan は移動しません。\n\n"
        "設定の探索順:\n"
        "  --config PATH > BACKUPKIT_CONFIG > %APPDATA%\\backupkit\\config.json\n"
        "  > ツール同梱の config.json（読むだけで自動作成はしません）\n"
    )
    parser = argparse.ArgumentParser(
        prog="backupctl",
        description=f"backupkit {__version__} / {IDENTITY} - カメラ素材の指紋バックアップ",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"backupkit {__version__} ({IDENTITY})")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
        p.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
        p.add_argument("--dest", metavar="PATH", help="保存先ルート（既定: 設定の J:\\）")
        p.add_argument("--drive", metavar="LETTER", help="ソースドライブ（例: I）")
        p.add_argument("--source", metavar="PATH", action="append", help="ソースフォルダ（複数可）")

    p_scan = sub.add_parser("scan", help="接続ボリュームとカメラ候補を一覧")
    common(p_scan)
    p_scan.add_argument(
        "--fingerprint",
        action="store_true",
        help="選択ソースの指紋と保存先判定を計算（時間がかかる）",
    )

    p_plan = sub.add_parser("plan", help="差分プランを表示（コピーしない）")
    common(p_plan)

    p_run = sub.add_parser("run", help="robocopy でバックアップ（--dry-run でプレビュー）")
    common(p_run)
    p_run.add_argument("--dry-run", action="store_true", help="コマンド表示のみ。書込みなし")
    p_run.add_argument("--yes", action="store_true", help="実コピーの確認をスキップ")

    p_ui = sub.add_parser("ui", help="ローカル デスクトップ UI（Tkinter）を起動")
    p_ui.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")

    p_dedup = sub.add_parser(
        "dedup",
        help="重複検出（同名+同サイズ → フルハッシュ → 候補提示）",
        description=(
            "重複ファイルの検出のみを行います。削除・移動・リネームは実装していません。\n"
            "scan は --dry-run が必須で、対象フォルダを読み取り専用で開きます。\n"
            "C: と S: は常に対象外です。"
        ),
    )
    dedup_sub = p_dedup.add_subparsers(dest="dedup_mode", required=True)
    p_dedup_scan = dedup_sub.add_parser(
        "scan",
        help="同名+同サイズで束ね、SHA-256 で照合し、1 本残しの候補を表示",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "終了コード:\n"
            "  0 = 削除候補なし\n"
            "  2 = 削除候補あり（dry-run の正常系。削除は実行しません）\n"
            "  1 = エラー\n"
        ),
    )
    p_dedup_scan.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_dedup_scan.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_dedup_scan.add_argument(
        "--root",
        metavar="PATH",
        action="append",
        required=True,
        help="走査対象フォルダ（複数可。C:/S: は拒否）",
    )
    p_dedup_scan.add_argument(
        "--dry-run",
        action="store_true",
        help="必須。検出のみ行い、対象へは書き込まない",
    )
    p_dedup_scan.add_argument(
        "--min-size", type=int, default=0, metavar="BYTES", help="対象にする最小サイズ（既定 0）"
    )
    p_dedup_scan.add_argument(
        "--include-zero", action="store_true", help="0 バイトファイルも対象にする（既定は除外）"
    )
    p_dedup_scan.add_argument(
        "--exclude-cache",
        action="store_true",
        help="Cache / Proxy / Gallery などのキャッシュ系フォルダを走査しない",
    )
    p_dedup_scan.add_argument(
        "--no-full-hash",
        action="store_true",
        help="メタデータのみの下見（内容を読まない）。削除判断には使えません",
    )
    p_dedup_scan.add_argument(
        "--algorithm",
        choices=("sha256", "sha1", "md5", "blake2b"),
        default="sha256",
        help="ハッシュ方式（既定 sha256）",
    )
    p_dedup_scan.add_argument(
        "--sample-bytes",
        type=int,
        default=None,
        metavar="BYTES",
        help="高速判定で先頭・中間・末尾から読むバイト数（既定 65536）",
    )
    p_dedup_scan.add_argument(
        "--max-groups", type=int, default=None, metavar="N", help="解析するグループ数の上限"
    )
    p_dedup_scan.add_argument(
        "--max-files", type=int, default=None, metavar="N", help="走査するファイル数の上限"
    )
    p_dedup_scan.add_argument(
        "--workers",
        type=int,
        default=0,
        metavar="N",
        help="ハッシュ並列数（0=自動、1=直列。既定 0）",
    )

    p_dedup_propose = dedup_sub.add_parser(
        "propose",
        help="j-drive-dedup 形式の KEEP / DELETE_CANDIDATE 提案を作る",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "j-drive-dedup スキルの 20-group / 40-proposals を移植した提案モードです。\n"
            "同名＋同サイズの 2 パス グループ化、フォルダは (名前, 累計サイズ) で束ね、\n"
            "「残す1本」スコアで KEEP を 1 本だけ決め、残りを DELETE_CANDIDATE にします。\n"
            "KEEP が 1 本でない・KEEP が候補に混ざる場合は全体を中止します。\n"
            "--verify を付けたときだけフル SHA-256 照合を行い、SAFE_TO_DELETE を付けます。\n\n"
            "終了コード:\n"
            "  0 = 削除候補なし\n"
            "  2 = 削除候補あり（提案のみ。削除は実行しません）\n"
            "  1 = エラー\n"
        ),
    )
    p_dedup_propose.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_dedup_propose.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_dedup_propose.add_argument(
        "--root",
        metavar="PATH",
        action="append",
        required=True,
        help="走査対象フォルダ（複数可。C:/S: は拒否）",
    )
    p_dedup_propose.add_argument(
        "--dry-run", action="store_true", help="必須。提案のみで、対象へは書き込まない"
    )
    p_dedup_propose.add_argument(
        "--out",
        metavar="DIR",
        default=None,
        help="提案ファイルの出力先（proposals.md / CSV / TSV）。走査対象の中と C:/S: は拒否",
    )
    p_dedup_propose.add_argument(
        "--min-copies", type=int, default=2, metavar="N", help="重複とみなす最小コピー数（既定 2）"
    )
    p_dedup_propose.add_argument(
        "--top", type=int, default=50, metavar="N", help="Markdown に載せる上位グループ数（既定 50）"
    )
    p_dedup_propose.add_argument(
        "--verify",
        action="store_true",
        help="候補と KEEP をフル SHA-256 で照合し、SAFE_TO_DELETE を付ける（読み取りのみ）",
    )
    p_dedup_propose.add_argument(
        "--no-dirs", action="store_true", help="フォルダ単位の重複は調べない"
    )
    p_dedup_propose.add_argument(
        "--include-empty-dirs", action="store_true", help="空フォルダもフォルダ重複の対象にする"
    )
    p_dedup_propose.add_argument(
        "--exclude-cache", action="store_true", help="Cache / Proxy / Gallery 等を走査しない"
    )
    p_dedup_propose.add_argument(
        "--algorithm",
        choices=("sha256", "sha1", "md5", "blake2b"),
        default="sha256",
        help="--verify のハッシュ方式（既定 sha256）",
    )
    p_dedup_propose.add_argument(
        "--max-groups", type=int, default=None, metavar="N", help="解析するファイルグループ数の上限"
    )
    p_dedup_propose.add_argument(
        "--max-files", type=int, default=None, metavar="N", help="走査するファイル数の上限"
    )
    p_dedup_propose.add_argument(
        "--workers",
        type=int,
        default=0,
        metavar="N",
        help="検証ハッシュの並列数（0=自動、1=直列。既定 0）",
    )

    p_sort = sub.add_parser(
        "sort",
        help="メタデータ（Exif/コンテナ/ファイル名）から撮影日・カメラ別の振り分け案を作る",
        description=(
            "ファイルを撮影日・カメラ別に振り分ける「案」を作ります。\n"
            "移動・リネーム・コピーは実装していません（読み取り専用）。"
        ),
    )
    sort_sub = p_sort.add_subparsers(dest="sort_mode", required=True)
    p_sort_plan = sort_sub.add_parser(
        "plan",
        help="振り分け案を表示（移動しない）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="終了コード: 0 = 成功 / 1 = エラー\n",
    )
    p_sort_plan.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_sort_plan.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_sort_plan.add_argument(
        "--root", metavar="PATH", action="append", required=True,
        help="対象フォルダ（複数可。C:/S: は拒否）",
    )
    p_sort_plan.add_argument(
        "--dry-run", action="store_true", help="書込みなし（常に読み取りのみ）",
    )
    p_sort_plan.add_argument(
        "--by", choices=("both", "date", "camera"), default="both",
        help="振り分け軸（既定 both = 年/日付/カメラ）",
    )
    p_sort_plan.add_argument(
        "--no-metadata", action="store_true",
        help="Exif/コンテナを読まず、ファイル名と mtime だけで推定する（高速）",
    )
    p_sort_plan.add_argument(
        "--max-files", type=int, default=None, metavar="N", help="処理するファイル数の上限",
    )

    p_inventory = sub.add_parser(
        "inventory",
        help="常駐プロセス用の事前記録（スキャン結果の記録・表示・鮮度確認）",
        description=(
            "フォルダのスキャン結果を状態ディレクトリに記録し、CLI/UI は記録を読むだけにします。\n"
            "対象フォルダは読み取りのみ。状態（既定 <repo>/.state）へだけ書きます。"
        ),
    )
    inventory_sub = p_inventory.add_subparsers(dest="inventory_mode", required=True)
    p_inv_update = inventory_sub.add_parser("update", help="メタデータを走査して記録と履歴を更新")
    p_inv_update.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_inv_update.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_inv_update.add_argument(
        "--root", metavar="PATH", action="append", required=True,
        help="記録するフォルダ（複数可。C:/S: は拒否）",
    )
    p_inv_update.add_argument(
        "--state-dir", metavar="PATH", default=None,
        help="状態ディレクトリ（既定 <repo>/.state、環境変数 BACKUPKIT_STATE）",
    )
    p_inv_update.add_argument(
        "--trigger", choices=INVENTORY_TRIGGERS, default="manual",
        help="更新トリガー（manual / startup / interval / scheduled / fs-change）",
    )
    p_inv_update.add_argument(
        "--max-files", type=int, default=None, metavar="N", help="走査するファイル数の上限",
    )

    p_inv_show = inventory_sub.add_parser("show", help="記録を読む（再スキャンしない）")
    p_inv_show.add_argument("--state-dir", metavar="PATH", default=None)
    p_inv_show.add_argument("--root", metavar="PATH", default=None, help="特定の記録だけ表示")
    p_inv_show.add_argument("--files", action="store_true", help="ファイル一覧も表示（最大 1000）")
    p_inv_show.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")

    p_inv_status = inventory_sub.add_parser("status", help="記録の鮮度（要更新か）を表示")
    p_inv_status.add_argument("--state-dir", metavar="PATH", default=None)
    p_inv_status.add_argument(
        "--interval-hours", type=float, default=24.0, metavar="H",
        help="この時間を超えた記録を「要更新」とする（既定 24）",
    )
    p_inv_status.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")

    p_inv_candidates = inventory_sub.add_parser(
        "candidates", help="記録から重複候補を下見（メタデータのみ）"
    )
    p_inv_candidates.add_argument("--state-dir", metavar="PATH", default=None)
    p_inv_candidates.add_argument("--root", metavar="PATH", default=None)
    p_inv_candidates.add_argument("--limit", type=int, default=50, metavar="N")
    p_inv_candidates.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")

    p_history = sub.add_parser(
        "history",
        help="軽量な変更履歴（追記 JSONL + 現在状態インデックス）",
    )
    history_sub = p_history.add_subparsers(dest="history_mode", required=True)
    p_hist_show = history_sub.add_parser("show", help="変更履歴を新しい順に表示")
    p_hist_show.add_argument("--state-dir", metavar="PATH", default=None)
    p_hist_show.add_argument("--limit", type=int, default=20, metavar="N")
    p_hist_show.add_argument("--root", metavar="PATH", default=None)
    p_hist_show.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_hist_state = history_sub.add_parser("state", help="現在状態（O(1) インデックス）を表示")
    p_hist_state.add_argument("--state-dir", metavar="PATH", default=None)
    p_hist_state.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")

    p_dedup_delete = dedup_sub.add_parser(
        "delete",
        help="承認ファイルに列挙された候補を直接削除（--dry-run でプレビュー）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "所有者が承認したパスだけを直接削除します（ごみ箱は使いません）。\n"
            "承認ファイル（backupkit.dedup-approval/v1）にパスを明示列挙してください。\n"
            "実行直前に対象と KEEP を再ハッシュし、一致しないものは削除しません。\n"
            "C:/S:・システムファイル・KEEP・plan 外のパスは拒否します。"
        ),
        epilog=(
            "終了コード:\n"
            "  0 = 削除なし / すべて削除成功\n"
            "  2 = --dry-run で削除予定あり（何も削除していません）\n"
            "  1 = エラー / 見送りまたは失敗あり\n"
        ),
    )
    p_dedup_delete.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_dedup_delete.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_dedup_delete.add_argument(
        "--plan", metavar="PATH", required=True,
        help="dedup scan /dedup propose --verify の JSON 出力（フルハッシュ付き）",
    )
    p_dedup_delete.add_argument(
        "--approval", metavar="PATH", required=True,
        help="承認ファイル JSON（paths に削除対象を明示列挙）",
    )
    delete_mode = p_dedup_delete.add_mutually_exclusive_group(required=True)
    delete_mode.add_argument(
        "--dry-run", action="store_true",
        help="プレビュー。再ハッシュして対象・確保量・証拠を表示するが削除しない",
    )
    delete_mode.add_argument(
        "--execute", action="store_true", help="実際に削除する（--confirm が必要）",
    )
    p_dedup_delete.add_argument(
        "--confirm", metavar="WORD", default="",
        help="実行時の安全装置。DELETE-APPROVED を指定",
    )
    p_dedup_delete.add_argument(
        "--log-dir", metavar="DIR", default=None,
        help="削除ログの出力先（既定 <repo>/.state/delete-logs）",
    )
    p_dedup_delete.add_argument(
        "--max-files", type=int, default=delete_mod.DEFAULT_MAX_FILES, metavar="N",
        help=f"1回に削除する上限ファイル数（既定 {delete_mod.DEFAULT_MAX_FILES}）",
    )
    p_dedup_delete.add_argument(
        "--max-bytes", type=int, default=delete_mod.DEFAULT_MAX_BYTES, metavar="BYTES",
        help=f"1回に削除する上限バイト数（既定 {delete_mod.DEFAULT_MAX_BYTES}）",
    )

    p_mirror = sub.add_parser(
        "mirror",
        help="D/G の同一内容コピーを SHA-256 で検証（読み取り専用 / 削除しない）",
        description=(
            "2 つのツリーを相対パス（大小文字無視）で対応付け、サイズ一致の組だけを\n"
            "両側フル SHA-256 で照合します。内容一致だけを削除候補として記録します。\n"
            "D/G 側は読み取りのみ。DB・進捗・レポートは走査対象の外側にだけ書きます。\n"
            "削除機能は実装していません（第2フェーズで別途）。"
        ),
        epilog=(
            "終了コード:\n"
            "  index : 0 = 完了 / 2 = 途中（--resume で再開） / 1 = エラー\n"
            "  report: 0 = 削除候補なし / 2 = 削除候補あり / 1 = エラー\n"
        ),
    )
    mirror_sub = p_mirror.add_subparsers(dest="mirror_mode", required=True)
    p_mirror_index = mirror_sub.add_parser(
        "index",
        help="両ツリーを走査・ハッシュ照合し SQLite に記録（中断再開可）",
    )
    p_mirror_index.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_mirror_index.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_mirror_index.add_argument(
        "--src", metavar="DIR", required=True, help="D 側（削除候補を探す側）"
    )
    p_mirror_index.add_argument(
        "--dst", metavar="DIR", required=True, help="G 側（コピーが存在するはずの側）"
    )
    p_mirror_index.add_argument(
        "--db", metavar="PATH", required=True,
        help="SQLite の保存先（--src / --dst の外側。例: E:\\...\\mirror.sqlite3）",
    )
    p_mirror_index.add_argument(
        "--workers", type=int, default=mirror_mod.DEFAULT_WORKERS, metavar="N",
        help=f"ハッシュ並列数（既定 {mirror_mod.DEFAULT_WORKERS}）",
    )
    p_mirror_index.add_argument(
        "--resume", action="store_true",
        help="既存 DB のハッシュ済み組を再利用して再開（src/dst が同じ DB であること）",
    )
    p_mirror_index.add_argument(
        "--progress", metavar="PATH", default=None,
        help="進捗 JSONL の追記先（--src / --dst の外側）",
    )
    p_mirror_index.add_argument(
        "--max-seconds", type=float, default=None, metavar="N",
        help="この秒数で打ち切る（未処理は pending のまま。--resume で再開）",
    )

    p_mirror_report = mirror_sub.add_parser(
        "report",
        help="index の DB から Markdown / CSV / JSON を生成（削除しない）",
    )
    p_mirror_report.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_mirror_report.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_mirror_report.add_argument(
        "--db", metavar="PATH", required=True, help="mirror index が作った SQLite"
    )
    p_mirror_report.add_argument(
        "--out", metavar="DIR", required=True,
        help="レポートの出力先（--src / --dst の外側）",
    )
    p_mirror_report.add_argument(
        "--top", type=int, default=15, metavar="N",
        help="Markdown に載せる上位フォルダ数（既定 15）",
    )

    p_mirror_plan = mirror_sub.add_parser(
        "plan",
        help="equal ファイルから削除計画（承認 CSV）を作る（削除しない）",
        epilog=(
            "終了コード:\n"
            "  0 = 計画 0 件\n"
            "  2 = 計画あり（削除はまだ実行していません）\n"
            "  1 = エラー\n"
        ),
    )
    p_mirror_plan.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_mirror_plan.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_mirror_plan.add_argument(
        "--db", metavar="PATH", required=True, help="mirror index が作った SQLite"
    )
    p_mirror_plan.add_argument(
        "--out", metavar="DIR", required=True,
        help="計画の出力先（approval.csv / plan.md / plan.json。--src / --dst の外側）",
    )
    p_mirror_plan.add_argument(
        "--top", metavar="NAME", default=None,
        help="直下フォルダ名で絞る（例: 'kanazawa Vlog'。直下ファイルは '(root)'）",
    )
    p_mirror_plan.add_argument(
        "--limit-files", type=int, default=None, metavar="N",
        help="計画に載せる最大ファイル数",
    )
    p_mirror_plan.add_argument(
        "--limit-bytes", type=int, default=None, metavar="BYTES",
        help="計画に載せる最大バイト数",
    )

    p_mirror_apply = mirror_sub.add_parser(
        "apply",
        help="承認 CSV の equal ファイルを直前再検証して削除（既定はドライラン）",
        description=(
            "承認 CSV に列挙されたパスだけを対象に、削除直前に size / mtime / "
            "D側 SHA-256 / G側の存在を再確認します。\n"
            "1 つでも崩れていればそのファイルは削除せず skip し、理由を JSONL に残します。\n"
            "G: / J: へは書き込みません。--apply が無ければ 1 件も削除しません。"
        ),
        epilog=(
            "終了コード:\n"
            "  0 = 削除なし / すべて削除成功\n"
            "  2 = ドライランで削除予定あり（何も削除していません）\n"
            "  1 = skip または失敗あり / エラー\n"
        ),
    )
    p_mirror_apply.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_mirror_apply.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_mirror_apply.add_argument(
        "--db", metavar="PATH", required=True, help="mirror index が作った SQLite"
    )
    p_mirror_apply.add_argument(
        "--approval", metavar="CSV", required=True,
        help="承認 CSV（mirror plan の approval.csv をそのまま使える）",
    )
    p_mirror_apply.add_argument(
        "--apply", action="store_true",
        help="実際に削除する。無ければドライラン（件数・容量だけ）",
    )
    p_mirror_apply.add_argument(
        "--max-files", type=int, default=mirror_apply_mod.DEFAULT_MAX_FILES, metavar="N",
        help=f"1回に削除する上限ファイル数（既定 {mirror_apply_mod.DEFAULT_MAX_FILES}）",
    )
    p_mirror_apply.add_argument(
        "--max-bytes", type=int, default=mirror_apply_mod.DEFAULT_MAX_BYTES, metavar="BYTES",
        help=f"1回に削除する上限バイト数（既定 {mirror_apply_mod.DEFAULT_MAX_BYTES}）",
    )
    p_mirror_apply.add_argument(
        "--prune-empty", action="store_true",
        help="削除後に空ディレクトリを下から消す（D 直下の第1階層は残す）",
    )
    p_mirror_apply.add_argument(
        "--log", metavar="PATH", default=None,
        help="JSONL ログの追記先（既定 <db と同じフォルダ>/mirror-apply-<時刻>.jsonl）",
    )
    p_mirror_apply.add_argument(
        "--rehash-dst", action="store_true",
        help="G 側も SHA-256 を再計算して照合する（既定は size 一致のみ）",
    )

    p_mirror_restore = mirror_sub.add_parser(
        "restore-plan",
        help="削除ログから復元一覧と robocopy 例を作る（削除はしない）",
    )
    p_mirror_restore.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_mirror_restore.add_argument("--json", action="store_true", help="JSON のみを stdout に出力")
    p_mirror_restore.add_argument(
        "--db", metavar="PATH", required=True, help="mirror index が作った SQLite"
    )
    p_mirror_restore.add_argument(
        "--log", metavar="PATH", required=True, help="mirror apply が書いた JSONL"
    )
    p_mirror_restore.add_argument(
        "--out", metavar="PATH", required=True,
        help=".md / .csv のファイル、または出力ディレクトリ",
    )

    p_webui = sub.add_parser("webui", help="従来のローカル Web UI（127.0.0.1 のみ）を起動")
    p_webui.add_argument("--config", metavar="PATH", help="設定 JSON の絶対パス")
    p_webui.add_argument("--host", default=None, help="127.0.0.1 / localhost / ::1 のみ")
    p_webui.add_argument("--port", type=int, default=None, help="ポート（既定 8765）")
    p_webui.add_argument("--no-browser", action="store_true", help="ブラウザを自動で開かない")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config: Config = load_config(getattr(args, "config", None))
        if args.command == "scan":
            data = service.scan(
                config,
                dest=args.dest,
                fingerprint=args.fingerprint,
                drive=args.drive,
                sources=args.source,
            )
            if args.json:
                _emit_json(data)
            else:
                _print_scan(data)
            if args.fingerprint and data.get("selected"):
                selected = data["selected"]
                row = next(
                    (r for r in data["volumes"] if r["letter"] == selected["volume"]["letter"]),
                    None,
                )
                if row and row["backup"].get("status") != "complete":
                    return EXIT_DIFF
            return EXIT_OK

        if args.command == "plan":
            plan = service.make_plan(
                config, dest=args.dest, drive=args.drive, sources=args.source
            )
            data = plan.to_dict(config)
            if args.json:
                _emit_json(data)
            else:
                _print_plan(data)
            return plan.exit_code

        if args.command == "run":
            confirmed = False
            if not args.dry_run:
                confirmed = _confirmation(args, args.dest or config.default_destination)
            result = service.run(
                config,
                dest=args.dest,
                drive=args.drive,
                sources=args.source,
                dry_run=args.dry_run,
                confirm=confirmed,
            )
            if args.json:
                _emit_json(result)
            else:
                _print_run(result, args.dry_run)
            return int(result.get("exit_code", EXIT_ERROR))

        if args.command == "sort":
            if args.sort_mode != "plan":
                parser.error(f"unknown sort mode: {args.sort_mode}")
            data = media.build_sort_plan(
                args.root,
                media.SortOptions(
                    by=args.by,
                    read_metadata=not args.no_metadata,
                    max_files=args.max_files,
                ),
                excluded_drives=config.excluded_drives,
            )
            if args.json:
                _emit_json(data)
            else:
                _print_sort(data)
            return EXIT_OK

        if args.command == "inventory":
            if args.inventory_mode == "update":
                data = inventory.update(
                    args.root,
                    state_dir=args.state_dir,
                    trigger=args.trigger,
                    max_files=args.max_files,
                    excluded_drives=config.excluded_drives,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_inventory_update(data)
                return EXIT_OK
            if args.inventory_mode == "show":
                data = inventory.show(
                    state_dir=args.state_dir,
                    root=args.root,
                    include_files=args.files,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_inventory_show(data)
                return EXIT_OK
            if args.inventory_mode == "status":
                data = inventory.status(
                    state_dir=args.state_dir, interval_hours=args.interval_hours
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_inventory_status(data)
                return EXIT_DIFF if data["due"] else EXIT_OK
            if args.inventory_mode == "candidates":
                data = inventory.candidate_preview(
                    state_dir=args.state_dir, root=args.root, limit=args.limit
                )
                if args.json:
                    _emit_json(data)
                else:
                    print(
                        f"backupkit {__version__} / {IDENTITY} - 記録からの重複候補（下見）"
                    )
                    for row in data["candidates"]:
                        print(
                            f"  {row['name']}  {_size(row['size'])} × {row['copies']}  "
                            f"余分 {_size(row['reclaim_bytes'])}"
                        )
                        print(f"    KEEP: {row['keeper']}")
                        for path in row["candidates"][:5]:
                            print(f"    候補: {path}")
                    print(f"  ... 全 {data['count']:,} グループ")
                    print(data["note"])
                return EXIT_OK
            parser.error(f"unknown inventory mode: {args.inventory_mode}")

        if args.command == "history":
            if args.history_mode == "show":
                data = history.read_changes(
                    args.state_dir or inventory.default_state_dir(),
                    limit=args.limit,
                    root=args.root,
                )
                payload = {
                    "ok": True,
                    "path": str(
                        history.changes_path(
                            args.state_dir or inventory.default_state_dir()
                        )
                    ),
                    "changes": data,
                }
                if args.json:
                    _emit_json(payload)
                else:
                    _print_history(payload, "show")
                return EXIT_OK
            if args.history_mode == "state":
                state_dir = args.state_dir or inventory.default_state_dir()
                payload = {**history.read_state(state_dir), "ok": True}
                if args.json:
                    _emit_json(payload)
                else:
                    _print_history(payload, "state")
                return EXIT_OK
            parser.error(f"unknown history mode: {args.history_mode}")

        if args.command == "dedup":
            if args.dedup_mode not in ("scan", "propose", "delete"):
                parser.error(f"unknown dedup mode: {args.dedup_mode}")
            if args.dedup_mode == "delete":
                result = delete_mod.run_delete(
                    args.plan,
                    args.approval,
                    dry_run=args.dry_run,
                    execute=args.execute,
                    confirm=args.confirm,
                    log_dir=args.log_dir,
                    excluded_drives=config.excluded_drives,
                    max_files=args.max_files,
                    max_bytes=args.max_bytes,
                )
                if args.json:
                    _emit_json(result)
                else:
                    _print_delete(result)
                return int(result.get("exit_code", EXIT_ERROR))
            if not args.dry_run:
                raise DedupError(
                    "削除の実行は実装していません。`dedup scan|propose --dry-run` で検出のみ行ってください。"
                )
            if args.dedup_mode == "propose":
                options = jdrive.ProposalOptions(
                    min_copies=args.min_copies,
                    include_empty_dirs=args.include_empty_dirs,
                    include_dirs=not args.no_dirs,
                    exclude_cache=args.exclude_cache,
                    max_files=args.max_files,
                    max_groups=args.max_groups,
                    top=args.top,
                    verify=args.verify,
                    algorithm=args.algorithm,
                    workers=args.workers,
                )
                data = jdrive.plan_proposals(
                    args.root, options, excluded_drives=config.excluded_drives
                )
                if args.out:
                    out_dir = jdrive.validate_output_dir(
                        args.out, data["roots"], config.excluded_drives
                    )
                    data["outputs"] = jdrive.write_outputs(out_dir, data, top=args.top)
                if args.json:
                    _emit_json(data)
                else:
                    _print_proposals(data)
                return (
                    EXIT_DIFF
                    if data["summary"]["delete_candidates"]
                    else EXIT_OK
                )

            options = ScanOptions(
                min_size=args.min_size,
                include_zero=args.include_zero,
                exclude_cache=args.exclude_cache,
                full_hash=not args.no_full_hash,
                algorithm=args.algorithm,
                sample_bytes=(
                    args.sample_bytes
                    if args.sample_bytes is not None
                    else DEFAULT_SAMPLE_BYTES
                ),
                max_groups=args.max_groups,
                max_files=args.max_files,
                workers=args.workers,
            )
            data = service.dedup_scan(config, args.root, options=options)
            if args.json:
                _emit_json(data)
            else:
                _print_dedup(data)
            return EXIT_DIFF if data["summary"]["candidate_files"] else EXIT_OK

        if args.command == "mirror":
            if args.mirror_mode == "index":
                options = mirror_mod.MirrorOptions(
                    workers=args.workers,
                    resume=args.resume,
                    max_seconds=args.max_seconds,
                    progress_path=args.progress,
                )
                data = mirror_mod.index_mirror(
                    args.src,
                    args.dst,
                    args.db,
                    options=options,
                    excluded_drives=config.excluded_drives,
                    echo=None if args.json else print,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_mirror_index(data)
                return EXIT_OK if data["completed"] else EXIT_DIFF
            if args.mirror_mode == "report":
                data = mirror_mod.report_mirror(
                    args.db,
                    args.out,
                    top=args.top,
                    excluded_drives=config.excluded_drives,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_mirror_report(data)
                return EXIT_DIFF if data["summary"]["deletable_files"] else EXIT_OK
            if args.mirror_mode == "plan":
                data = mirror_apply_mod.plan_mirror(
                    args.db,
                    args.out,
                    top=args.top,
                    limit_files=args.limit_files,
                    limit_bytes=args.limit_bytes,
                    excluded_drives=config.excluded_drives,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_mirror_plan(data)
                return EXIT_DIFF if data["summary"]["files"] else EXIT_OK
            if args.mirror_mode == "apply":
                data = mirror_apply_mod.apply_mirror(
                    args.db,
                    args.approval,
                    apply=args.apply,
                    max_files=args.max_files,
                    max_bytes=args.max_bytes,
                    prune_empty=args.prune_empty,
                    log_path=args.log,
                    rehash_dst=args.rehash_dst,
                    excluded_drives=config.excluded_drives,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_mirror_apply(data)
                return int(data.get("exit_code", EXIT_ERROR))
            if args.mirror_mode == "restore-plan":
                data = mirror_apply_mod.restore_plan(
                    args.db,
                    args.log,
                    args.out,
                    excluded_drives=config.excluded_drives,
                )
                if args.json:
                    _emit_json(data)
                else:
                    _print_mirror_restore(data)
                return EXIT_OK
            parser.error(f"unknown mirror mode: {args.mirror_mode}")

        if args.command == "ui":
            from .desktop_ui import launch

            return launch(config)

        if args.command == "webui":
            from .ui import serve

            serve(
                config,
                host=args.host,
                port=args.port,
                open_browser=not args.no_browser,
            )
            return EXIT_OK

        parser.error(f"unknown command: {args.command}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("\n中断しました。", file=sys.stderr)
        return 130
    except (
        ConfigError,
        BackupError,
        FingerprintError,
        ManifestError,
        DedupError,
        jdrive.ProposalError,
        DeleteError,
        InventoryError,
        HistoryError,
        MirrorError,
        MirrorApplyError,
        ValueError,
    ) as exc:
        return _handle_error(args, str(exc))
    except Exception as exc:  # noqa: BLE001 - last-resort CLI guard
        return _handle_error(args, f"予期しないエラー: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
