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
from .fingerprint import FingerprintError
from .manifest import ManifestError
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
        f"backupkit {__version__} / {IDENTITY} - 重複検出（dry-run のみ / 削除は未実装）"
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
    print("削除は実行していません（削除機能は未実装。設計は docs/dedup-safety.md）。")
    print("終了コード: 2（削除候補あり）/ 0（候補なし）")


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
        "      重複検出（dedup scan --dry-run）で削除候補あり\n"
        "  1 = エラー\n\n"
        "削除について:\n"
        "  backupkit は削除・移動・リネームを実行しません。dedup は検出のみで、\n"
        "  削除機能は未実装です（設計: docs/dedup-safety.md）。\n\n"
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
        help="重複検出（同名+同サイズ → フルハッシュ → 削除候補。削除は未実装）",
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
        help="高速判定で各端から読むバイト数（既定 65536）",
    )
    p_dedup_scan.add_argument(
        "--max-groups", type=int, default=None, metavar="N", help="解析するグループ数の上限"
    )
    p_dedup_scan.add_argument(
        "--max-files", type=int, default=None, metavar="N", help="走査するファイル数の上限"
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
        config: Config = load_config(args.config)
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

        if args.command == "dedup":
            if args.dedup_mode != "scan":
                parser.error(f"unknown dedup mode: {args.dedup_mode}")
            if not args.dry_run:
                raise DedupError(
                    "削除の実行は実装していません。`dedup scan --dry-run` で検出のみ行ってください。"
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
            )
            data = service.dedup_scan(config, args.root, options=options)
            if args.json:
                _emit_json(data)
            else:
                _print_dedup(data)
            return EXIT_DIFF if data["summary"]["candidate_files"] else EXIT_OK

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
    except (ConfigError, BackupError, FingerprintError, ManifestError, DedupError) as exc:
        return _handle_error(args, str(exc))
    except Exception as exc:  # noqa: BLE001 - last-resort CLI guard
        return _handle_error(args, f"予期しないエラー: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
