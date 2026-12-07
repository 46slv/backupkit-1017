"""Approval-gated deletion tests. TEMP fixtures only; J:/E: are never touched."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
import uuid
from pathlib import Path

from backupkit import cli, dedup, delete, jdrive

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-delete-tests-"))


def make_case(name: str) -> Path:
    path = TEMP_ROOT / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def blob(length: int, seed: int = 1) -> bytes:
    return bytes(((index * 37 + seed * 11) % 250) + 1 for index in range(length))


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def scan_plan(root: Path, **kwargs) -> dict:
    options = dedup.ScanOptions(**kwargs)
    return dedup.plan_dedup([str(root)], options)


def save_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def approval_file(
    path: Path,
    paths: list[str],
    approver: str = "test-owner",
    plan_sha256: str | None = None,
) -> Path:
    payload = {
        "schema": delete.APPROVAL_SCHEMA,
        "approver": approver,
        "created_at": "2026-12-07T00:00:00Z",
        "paths": paths,
        "note": "unittest",
    }
    if plan_sha256:
        payload["plan_sha256"] = plan_sha256
    return save_json(path, payload)


def three_copies(case: Path) -> tuple[Path, Path, Path]:
    data = blob(4_000)
    a = write(case / "root" / "a" / "X.BIN", data)
    b = write(case / "root" / "b" / "X.BIN", data)
    c = write(case / "root" / "c" / "X.BIN", data)
    return a, b, c


class PreviewTests(unittest.TestCase):
    def test_dry_run_reports_evidence_and_deletes_nothing(self) -> None:
        case = make_case("dry")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        approval = approval_file(case / "approval.json", [str(b)])
        result = delete.run_delete(
            plan, approval, dry_run=True, execute=False,
            log_dir=case / "logs",
        )
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["verified_count"], 1)
        self.assertEqual(result["would_delete"], [str(b)])
        self.assertEqual(result["would_free_bytes"], len(b.read_bytes()))
        self.assertEqual(result["exit_code"], 2)
        record = result["records"][0]
        self.assertTrue(record["hash"].startswith("sha256:"))
        self.assertEqual(record["current_hash"], record["hash"])
        self.assertEqual(record["keeper_path"], str(a))
        self.assertTrue(b.exists())
        self.assertTrue(a.exists())
        self.assertTrue(c.exists())
        self.assertFalse((case / "logs").exists())

    def test_no_approved_paths_means_no_work(self) -> None:
        case = make_case("empty")
        three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        with self.assertRaises(delete.DeleteError):
            approval_file(case / "approval.json", [])
            delete.load_approval(case / "approval.json")


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.case = make_case("validate")
        self.a, self.b, self.c = three_copies(self.case)
        self.plan_dict = scan_plan(self.case / "root")
        self.plan = save_json(self.case / "plan.json", self.plan_dict)

    def test_plan_outside_path_is_refused(self) -> None:
        stray = write(self.case / "root" / "stray.bin", b"stray")
        approval = approval_file(self.case / "approval.json", [str(self.b), str(stray)])
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(self.plan, approval, dry_run=True, execute=False)
        self.assertTrue(self.b.exists())

    def test_keeper_cannot_be_approved(self) -> None:
        approval = approval_file(self.case / "approval.json", [str(self.a)])
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(self.plan, approval, dry_run=True, execute=False)
        self.assertTrue(self.a.exists())

    def test_wildcard_is_refused(self) -> None:
        approval = approval_file(self.case / "approval.json", [str(self.case / "root" / "*")])
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(self.plan, approval, dry_run=True, execute=False)

    def test_approver_is_required(self) -> None:
        approval = approval_file(self.case / "approval.json", [str(self.b)], approver="")
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(self.plan, approval, dry_run=True, execute=False)

    def test_plan_sha256_binding(self) -> None:
        good = approval_file(
            self.case / "good.json",
            [str(self.b)],
            plan_sha256=delete._sha256_file(self.plan),
        )
        delete.run_delete(self.plan, good, dry_run=True, execute=False)
        bad = approval_file(
            self.case / "bad.json", [str(self.b)], plan_sha256="sha256:deadbeef"
        )
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(self.plan, bad, dry_run=True, execute=False)

    def test_metadata_only_plan_is_refused(self) -> None:
        plan = save_json(
            self.case / "plan-nohash.json",
            scan_plan(self.case / "root", full_hash=False),
        )
        approval = approval_file(self.case / "approval.json", [str(self.b)])
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(plan, approval, dry_run=True, execute=False)

    def test_proposal_plan_requires_verify(self) -> None:
        not_verified = jdrive.plan_proposals(
            [str(self.case / "root")], jdrive.ProposalOptions(verify=False, include_dirs=False)
        )
        plan = save_json(self.case / "propose-noverify.json", not_verified)
        approval = approval_file(self.case / "approval.json", [str(self.b)])
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(plan, approval, dry_run=True, execute=False)

        verified = jdrive.plan_proposals(
            [str(self.case / "root")], jdrive.ProposalOptions(verify=True, include_dirs=False)
        )
        plan_ok = save_json(self.case / "propose-verify.json", verified)
        self.assertEqual(verified["summary"]["safe_to_delete"], 2)
        result = delete.run_delete(plan_ok, approval, dry_run=True, execute=False)
        self.assertEqual(result["verified_count"], 1)
        self.assertEqual(result["would_delete"], [str(self.b)])

    def test_system_and_c_paths_are_refused(self) -> None:
        roots = [str(self.case / "root")]
        for path in (
            r"C:\Users\x.bin",
            r"S:\System Volume Information\x.bin",
            str(self.case / "root" / "a" / "desktop.ini"),
            str(self.case / "root" / "a" / "$RECYCLE.BIN" / "x.bin"),
        ):
            with self.assertRaises(delete.RefusedError):
                delete.guard_hard(path, roots)
        self.assertTrue(delete.is_system_path(str(self.case / "root" / "a" / "Thumbs.db")))

    def test_limits_abort_before_any_deletion(self) -> None:
        approval = approval_file(
            self.case / "approval.json", [str(self.b), str(self.c)]
        )
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(
                self.plan, approval, dry_run=True, execute=False, max_files=1
            )
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(
                self.plan, approval, dry_run=True, execute=False, max_bytes=1
            )
        self.assertTrue(self.b.exists())
        self.assertTrue(self.c.exists())

    def test_confirm_word_is_required(self) -> None:
        approval = approval_file(self.case / "approval.json", [str(self.b)])
        with self.assertRaises(delete.DeleteError):
            delete.run_delete(self.plan, approval, dry_run=False, execute=True)
        self.assertTrue(self.b.exists())

    def test_log_dir_guards(self) -> None:
        with self.assertRaises(delete.DeleteError):
            delete.resolve_log_dir(self.case / "root" / "logs", [str(self.case / "root")])
        with self.assertRaises(delete.DeleteError):
            delete.resolve_log_dir(r"C:\logs", [str(self.case / "root")])


class ExecuteTests(unittest.TestCase):
    def test_execute_deletes_only_approved_and_writes_log(self) -> None:
        case = make_case("execute")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        approval = approval_file(case / "approval.json", [str(b)], approver="owner-1017")
        result = delete.run_delete(
            plan, approval, dry_run=False, execute=True,
            confirm=delete.CONFIRM_WORD, log_dir=case / "logs",
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["deleted"], [str(b)])
        self.assertFalse(b.exists())
        self.assertTrue(a.exists())
        self.assertTrue(c.exists())
        log_path = Path(result["log_path"])
        self.assertTrue(log_path.exists())
        self.assertTrue(Path(result["summary_path"]).exists())
        log = json.loads(log_path.read_text(encoding="utf-8"))
        self.assertEqual(log["schema"], delete.LOG_SCHEMA)
        self.assertEqual(log["approver"], "owner-1017")
        self.assertEqual(log["summary"]["deleted"], 1)
        deleted = [row for row in log["records"] if row["action"] == "DELETED"]
        self.assertEqual(deleted[0]["path"], str(b))
        self.assertTrue(deleted[0]["hash"].startswith("sha256:"))
        self.assertEqual(deleted[0]["keeper_path"], str(a))
        self.assertIn("承認者: owner-1017", Path(result["summary_path"]).read_text(encoding="utf-8"))

    def test_both_candidates_can_be_deleted_keeper_survives(self) -> None:
        case = make_case("execute-two")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        approval = approval_file(case / "approval.json", [str(b), str(c)])
        result = delete.run_delete(
            plan, approval, dry_run=False, execute=True,
            confirm=delete.CONFIRM_WORD, log_dir=case / "logs",
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(a.exists())
        self.assertFalse(b.exists())
        self.assertFalse(c.exists())

    def test_changed_candidate_is_skipped_and_reported(self) -> None:
        case = make_case("changed")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        data = bytearray(b.read_bytes())
        data[100] = 0 if data[100] else 1
        b.write_bytes(bytes(data))
        approval = approval_file(case / "approval.json", [str(b)])
        result = delete.run_delete(
            plan, approval, dry_run=False, execute=True,
            confirm=delete.CONFIRM_WORD, log_dir=case / "logs",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(b.exists())
        self.assertEqual(result["skipped"][0]["reason"], "hash_changed_since_plan")

    def test_changed_keeper_blocks_deletion(self) -> None:
        case = make_case("keeper-changed")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        data = bytearray(a.read_bytes())
        data[200] = 0 if data[200] else 1
        a.write_bytes(bytes(data))
        approval = approval_file(case / "approval.json", [str(b)])
        result = delete.run_delete(
            plan, approval, dry_run=False, execute=True,
            confirm=delete.CONFIRM_WORD, log_dir=case / "logs",
        )
        self.assertFalse(result["ok"])
        self.assertTrue(b.exists())
        self.assertEqual(
            result["skipped"][0]["reason"], "keeper_hash_changed_since_plan"
        )

    def test_hardlink_is_skipped(self) -> None:
        case = make_case("hardlink")
        a = write(case / "root" / "a" / "X.BIN", blob(2_000))
        try:
            os.link(a, case / "root" / "b" / "X.BIN")
        except OSError:
            self.skipTest("hardlink creation is not permitted here")
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        candidates = [
            row["path"] for row in plan["groups"][0]["candidates"]
        ]
        approval = approval_file(case / "approval.json", candidates)
        result = delete.run_delete(
            plan, approval, dry_run=False, execute=True,
            confirm=delete.CONFIRM_WORD, log_dir=case / "logs",
        )
        self.assertFalse(result["ok"])
        self.assertTrue(a.exists())
        self.assertTrue(any(
            row["reason"] == "hardlink_to_keeper" for row in result["skipped"]
        ))

    def test_hardlink_branch_is_covered_without_os_support(self) -> None:
        case = make_case("hardlink-sim")
        write(case / "root" / "a" / "X.BIN", blob(2_000))
        write(case / "root" / "b" / "X.BIN", blob(2_000))
        plan_dict = scan_plan(case / "root")
        plan = save_json(case / "plan.json", plan_dict)
        approval = approval_file(
            case / "approval.json",
            [row["path"] for row in plan_dict["groups"][0]["candidates"]],
        )
        original = delete._stat_key
        delete._stat_key = lambda _path: (7, 4242)
        try:
            result = delete.run_delete(
                plan, approval, dry_run=False, execute=True,
                confirm=delete.CONFIRM_WORD, log_dir=case / "logs",
            )
        finally:
            delete._stat_key = original
        self.assertFalse(result["ok"])
        self.assertTrue(all(
            row["reason"] == "hardlink_to_keeper" for row in result["skipped"]
        ))
        self.assertEqual(result["summary"]["deleted"], 0)

    def test_scan_output_from_cli_can_be_deleted(self) -> None:
        case = make_case("cli")
        a, b, c = three_copies(case)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                ["dedup", "scan", "--root", str(case / "root"), "--dry-run", "--json"]
            )
        self.assertEqual(code, 2, err.getvalue())
        plan = save_json(case / "plan.json", json.loads(out.getvalue()))
        approval = approval_file(case / "approval.json", [str(c)])

        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            dry = cli.main(
                [
                    "dedup", "delete", "--plan", str(plan),
                    "--approval", str(approval), "--dry-run", "--json",
                ]
            )
        self.assertEqual(dry, 2, err2.getvalue())
        self.assertTrue(c.exists())

        out3, err3 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out3), contextlib.redirect_stderr(err3):
            run = cli.main(
                [
                    "dedup", "delete", "--plan", str(plan),
                    "--approval", str(approval), "--execute",
                    "--confirm", delete.CONFIRM_WORD, "--json",
                    "--log-dir", str(case / "logs"),
                ]
            )
        self.assertEqual(run, 0, err3.getvalue())
        self.assertFalse(c.exists())
        self.assertTrue(a.exists())

    def test_delete_without_mode_is_rejected_by_cli(self) -> None:
        case = make_case("cli-nomode")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        approval = approval_file(case / "approval.json", [str(b)])
        out, _err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(
                    [
                        "dedup", "delete", "--plan", str(plan),
                        "--approval", str(approval), "--json",
                    ]
                )


class ModuleSafetyTests(unittest.TestCase):
    def test_only_direct_remove_and_log_writes(self) -> None:
        source = Path(delete.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("os.remove("), 1)
        for forbidden in (
            "shutil.rmtree",
            "shutil.move",
            "os.rename",
            "send2trash",
            "subprocess.",
            "os.startfile",
        ):
            self.assertNotIn(forbidden, source)
        self.assertIn('CONFIRM_WORD = "DELETE-APPROVED"', source)
        self.assertIn('APPROVAL_SCHEMA = "backupkit.dedup-approval/v1"', source)

    def test_dry_run_never_calls_remove(self) -> None:
        case = make_case("no-remove")
        a, b, c = three_copies(case)
        plan = save_json(case / "plan.json", scan_plan(case / "root"))
        approval = approval_file(case / "approval.json", [str(b)])
        original = delete.os.remove
        calls: list[str] = []

        def spy(path):
            calls.append(str(path))
            raise AssertionError("dry-run must not delete")

        delete.os.remove = spy
        try:
            delete.run_delete(plan, approval, dry_run=True, execute=False)
        finally:
            delete.os.remove = original
        self.assertEqual(calls, [])
        self.assertTrue(b.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
