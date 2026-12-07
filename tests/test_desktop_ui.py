"""Desktop UI helper tests (formatting, wording, row mapping).

These are display-free: only the formatting and translation helpers are
exercised, so they run in headless test environments too.
"""

from __future__ import annotations

import unittest
from pathlib import Path

try:  # tkinter is a stdlib module on Windows/macOS, but absent in some Linux builds
    import tkinter  # noqa: F401

    from backupkit.desktop_ui import (
        REASON_JA,
        BackupkitApp,
        dedup_group_columns,
        dedup_member_columns,
        dedup_scope_text,
        dedup_summary_text,
        fmt_bytes,
        fmt_count,
        fmt_date,
        fmt_gb,
        mask_serial,
        plan_summary,
        quote_command,
        safe_status,
        translate_reason,
        volume_columns,
    )

    TK_AVAILABLE = True
except Exception:  # noqa: BLE001 - skip only when tkinter is missing
    TK_AVAILABLE = False


@unittest.skipUnless(TK_AVAILABLE, "tkinter が利用できない環境ではスキップ")
class FormatTests(unittest.TestCase):
    def test_fmt_bytes_units_and_unknown(self) -> None:
        self.assertEqual(fmt_bytes(0), "0 B")
        self.assertEqual(fmt_bytes(1536), "1.5 KB")
        self.assertEqual(fmt_bytes(600295596658), "559.1 GB")
        self.assertEqual(fmt_bytes(None), "—")
        self.assertEqual(fmt_bytes("x"), "—")
        self.assertEqual(fmt_bytes(-1), "—")

    def test_fmt_count_and_gb(self) -> None:
        self.assertEqual(fmt_count(21521), "21,521")
        self.assertEqual(fmt_count(None), "—")
        self.assertEqual(fmt_gb(1863.0), "1,863.0 GB")
        self.assertEqual(fmt_gb(None), "— GB")

    def test_fmt_date(self) -> None:
        self.assertEqual(fmt_date(None), "—")
        self.assertEqual(fmt_date("2026-08-14T08:16:08Z"), "2026/08/14 17:16")
        self.assertEqual(fmt_date("not-a-date"), "not-a-date")

    def test_mask_serial(self) -> None:
        self.assertEqual(mask_serial("32B517F2"), "32B5••••")
        self.assertEqual(mask_serial("ABCD"), "ABCD")
        self.assertEqual(mask_serial(None), "—")


@unittest.skipUnless(TK_AVAILABLE, "tkinter が利用できない環境ではスキップ")
class StatusAndReasonTests(unittest.TestCase):
    def test_safe_status_falls_back_to_unknown(self) -> None:
        self.assertEqual(safe_status("complete"), "complete")
        self.assertEqual(safe_status("bogus"), "unknown")
        self.assertEqual(safe_status(None), "unknown")

    def test_reason_map_covers_service_codes(self) -> None:
        for code in (
            "backup_dir_missing",
            "backup_dir_empty",
            "destination_unreadable",
            "fingerprint_match",
            "fingerprint_changed",
            "manifest_missing",
            "manifest_invalid_json",
            "manifest_schema_mismatch",
            "manifest_not_complete",
            "payload_missing",
            "state_in_progress",
            "state_failed",
            "current_fingerprint_not_computed",
            "destination_unavailable",
        ):
            self.assertIn(code, REASON_JA)

    def test_translate_reason(self) -> None:
        self.assertEqual(translate_reason("fingerprint_match"), "前回の指紋と一致")
        self.assertEqual(
            translate_reason("manifest_schema_mismatch: backupkit.manifest/v1"),
            "マニフェスト形式が不明（backupkit.manifest/v1）",
        )
        self.assertEqual(translate_reason("state_weird"), "状態ファイルが未完了")
        self.assertEqual(translate_reason(""), "")
        self.assertEqual(translate_reason("unknown_code"), "unknown_code")


@unittest.skipUnless(TK_AVAILABLE, "tkinter が利用できない環境ではスキップ")
class ViewModelTests(unittest.TestCase):
    def test_volume_columns(self) -> None:
        volume = {
            "letter": "I",
            "label": "A314",
            "is_usb": True,
            "bus_type_name": "USB",
            "total_gb": 1863.0,
            "free_gb": 1255.7,
            "camera": {"is_camera": True},
            "backup": {"status": "missing", "verdict": "未"},
        }
        self.assertEqual(
            volume_columns(volume),
            ("I:", "A314", "USB", "カメラ", "1,863.0 GB", "1,255.7 GB", "未"),
        )
        plain = {"letter": "D", "bus_type_name": "", "backup": {}}
        self.assertEqual(volume_columns(plain)[2:4], ("—", ""))
        self.assertEqual(volume_columns(plain)[6], "不明")

    def test_plan_summary_empty_state_matches_web_wording(self) -> None:
        summary = plan_summary(None)
        self.assertEqual(summary["reason"], "プラン未作成")
        self.assertEqual(summary["folders"], "0 フォルダ")
        self.assertEqual(summary["action_sub"], "plan で確認")
        self.assertEqual(summary["latest"], "最新 mtime: —")

    def test_plan_summary_values(self) -> None:
        plan = {
            "action": "copy",
            "action_ja": "新規バックアップ",
            "exit_code": 2,
            "destination": {"verdict": "未", "reason": "backup_dir_missing"},
            "totals": {"file_count": 21521, "bytes": 600295596658},
            "items": [{"source": "I:\\", "target": "files\\root_I"}],
            "fingerprint": {"key": "sha256:abc", "latest_mtime": "2026-08-14T08:16:08Z"},
            "warnings": [],
        }
        summary = plan_summary(plan)
        self.assertEqual(summary["verdict"], "未")
        self.assertEqual(summary["reason"], "保存先がまだありません")
        self.assertEqual(summary["action"], "新規バックアップ")
        self.assertEqual(summary["action_sub"], "plan 終了コード 2")
        self.assertEqual(summary["files"], "21,521")
        self.assertEqual(summary["folders"], "1 フォルダ")
        self.assertEqual(summary["bytes"], "559.1 GB")

    def test_quote_command_quotes_paths_with_spaces(self) -> None:
        self.assertEqual(
            quote_command(["robocopy", "I:\\", "J:\\backup kit\\files"]),
            'robocopy I:\\ "J:\\backup kit\\files"',
        )


@unittest.skipUnless(TK_AVAILABLE, "tkinter が利用できない環境ではスキップ")
class DedupViewTests(unittest.TestCase):
    def test_group_columns(self) -> None:
        group = {
            "id": "dup-000001",
            "kind": "cache",
            "name": "0000000000.dvcc",
            "size": 1536,
            "copies": 3,
            "reclaim_bytes": 3072,
            "status": "verified",
            "review_required": True,
        }
        self.assertEqual(
            dedup_group_columns(group),
            ("dup-000001", "キャッシュ", "0000000000.dvcc", "1.5 KB", "3", "3.0 KB", "内容一致・要確認"),
        )
        group.update(kind="unknown-kind", status="weird", review_required=False)
        self.assertEqual(dedup_group_columns(group)[1], "unknown-kind")
        self.assertEqual(dedup_group_columns(group)[6], "未照合")

    def test_member_columns(self) -> None:
        member = {
            "path": "J:\\wtskrp\\A222.braw",
            "size": 2048,
            "role": "candidate",
            "risk": ["zero_filled_tail"],
            "hash": "sha256:ab",
        }
        self.assertEqual(
            dedup_member_columns(member),
            ("削除候補", "J:\\wtskrp\\A222.braw", "2.0 KB", "末尾ゼロ埋め", "sha256:ab"),
        )
        keeper = {"path": "J:\\a.bin", "role": "keeper", "risk": [], "hash": None}
        self.assertEqual(dedup_member_columns(keeper)[0], "保持")
        self.assertEqual(dedup_member_columns(keeper)[3], "—")
        self.assertEqual(dedup_member_columns(keeper)[4], "—")

    def test_summary_and_scope_text(self) -> None:
        empty = dedup_summary_text(None)
        self.assertIn("未実行", empty)
        self.assertIn("削除は行いません", empty)
        payload = {
            "summary": {
                "groups": 2,
                "candidate_files": 3,
                "candidate_bytes": 1536,
                "hashed_files": 7,
                "hashed_bytes": 4096,
                "review_required_groups": 1,
            }
        }
        text = dedup_summary_text(payload)
        self.assertIn("グループ 2", text)
        self.assertIn("削除候補 3 ファイル", text)
        self.assertIn("1.5 KB", text)
        self.assertIn("要確認 1 グループ", text)
        self.assertEqual(dedup_scope_text(None), "対象: ドライブ未選択")
        self.assertEqual(dedup_scope_text(["I:\\DCIM"]), "対象: I:\\DCIM")

    def test_dedup_ui_has_no_delete_affordance(self) -> None:
        names = [
            name
            for name in dir(BackupkitApp)
            if "delete" in name.lower() or "remove" in name.lower() or "purge" in name.lower()
        ]
        self.assertEqual(names, [])
        import backupkit.desktop_ui as desktop_ui

        source = Path(desktop_ui.__file__).read_text(encoding="utf-8")
        self.assertIn("重複を検出（表示のみ）", source)
        self.assertIn("このタブは一覧表示だけで、ファイルを変更しません", source)
        self.assertNotRegex(source, r"Button\([^)]*削除")
