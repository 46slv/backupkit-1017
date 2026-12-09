r"""Tests for the approval-gated `mirror apply` workflow (phase 2).

Every fixture is created under the OS TEMP directory and left behind on
purpose. Only scratch data is deleted; the real D:/G:/J: trees are never
touched by these tests.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from backupkit import cli, mirror, mirror_apply

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-mirror-apply-tests-"))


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


def index_tree(case: Path) -> tuple[Path, Path, Path]:
    src, dst, db = case / "src", case / "dst", case / "m.sqlite3"
    mirror.index_mirror(str(src), str(dst), str(db))
    return src, dst, db


def write_approval(path: Path, files: list[Path]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["path", "size", "sha256_d", "sha256_g", "dst_path"])
        for file in files:
            writer.writerow([str(file), 0, "", "", ""])
    return path


def read_log(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def snapshot(root: Path) -> list[tuple[str, int]]:
    items: list[tuple[str, int]] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in sorted(dirs):
            items.append((str((base / name).relative_to(root)).casefold(), -1))
        for name in sorted(files):
            path = base / name
            items.append(
                (str(path.relative_to(root)).casefold(), path.stat().st_size)
            )
    return items


class ExclusiveLock:
    """Hold a Windows file with share mode 0 so another open must fail."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None
        self.kernel32 = None

    def __enter__(self) -> "ExclusiveLock":
        if os.name != "nt":
            raise unittest.SkipTest("exclusive file lock requires Windows")
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        close = kernel32.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        handle = create(
            str(self.path), 0x80000000, 0, None, 3, 0x80, None
        )
        invalid = ctypes.c_void_p(-1).value
        if handle is None or handle == invalid:
            raise unittest.SkipTest("CreateFileW failed")
        self.handle = handle
        self.kernel32 = kernel32
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.handle is not None and self.kernel32 is not None:
            self.kernel32.CloseHandle(self.handle)
        self.handle = None


class ApplyVerificationTests(unittest.TestCase):
    def test_only_equal_files_are_deleted(self) -> None:
        case = make_case("equal-only")
        src, dst = case / "src", case / "dst"
        equal = write(src / "eq.bin", blob(1_000))
        write(dst / "eq.bin", blob(1_000))
        missing = write(src / "missing.bin", blob(200, seed=2))
        diff = write(src / "diff.bin", blob(300, seed=3))
        changed = bytearray(blob(300, seed=3))
        changed[-1] = (changed[-1] + 1) % 251 or 1
        write(dst / "diff.bin", bytes(changed))
        sized = write(src / "sized.bin", blob(100, seed=4))
        write(dst / "sized.bin", blob(400, seed=5))
        broken = write(src / "err.bin", blob(500, seed=6))
        write(dst / "err.bin", blob(500, seed=6))
        with ExclusiveLock(broken):
            index_tree(case)
        db = case / "m.sqlite3"
        approval = write_approval(
            case / "approval.csv", [equal, missing, diff, sized, broken]
        )

        payload = mirror_apply.apply_mirror(
            str(db), str(approval), apply=True, log_path=str(case / "log.jsonl")
        )

        self.assertEqual(payload["summary"]["deleted"], 1)
        self.assertFalse(equal.exists())
        for path in (missing, diff, sized, broken):
            self.assertTrue(path.exists(), path)
        record = {row["src"]: row for row in payload["skipped"]}
        self.assertIn("not_equal:missing", record[str(missing)]["reason"])
        self.assertIn("not_equal:hash_diff", record[str(diff)]["reason"])
        self.assertIn("not_equal:size_diff", record[str(sized)]["reason"])
        self.assertIn("not_equal:error", record[str(broken)]["reason"])
        self.assertEqual(payload["summary"]["skip_reasons"].get("not_equal"), 4)
        self.assertEqual(payload["exit_code"], 1)

    def test_paths_missing_from_the_approval_csv_are_kept(self) -> None:
        case = make_case("not-approved")
        src, dst = case / "src", case / "dst"
        approved = write(src / "a.bin", blob(700))
        write(dst / "a.bin", blob(700))
        unapproved = write(src / "b.bin", blob(800, seed=2))
        write(dst / "b.bin", blob(800, seed=2))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [approved])

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True
        )

        self.assertEqual(payload["summary"]["deleted"], 1)
        self.assertFalse(approved.exists())
        self.assertTrue(unapproved.exists())
        self.assertEqual(payload["exit_code"], 0)

    def test_content_change_after_index_is_skipped(self) -> None:
        case = make_case("changed-content")
        src, dst = case / "src", case / "dst"
        target = write(src / "c.bin", blob(1_500))
        write(dst / "c.bin", blob(1_500))
        index_tree(case)
        st = target.stat()
        changed = bytearray(target.read_bytes())
        changed[len(changed) // 2] = (changed[len(changed) // 2] + 1) % 251 or 1
        target.write_bytes(bytes(changed))
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        approval = write_approval(case / "approval.csv", [target])

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True
        )

        self.assertEqual(payload["summary"]["deleted"], 0)
        self.assertTrue(target.exists())
        self.assertEqual(payload["skipped"][0]["result"], "skipped")
        self.assertTrue(payload["skipped"][0]["reason"].startswith("hash_changed"))

    def test_mtime_change_after_index_is_skipped(self) -> None:
        case = make_case("changed-mtime")
        src, dst = case / "src", case / "dst"
        target = write(src / "m.bin", blob(1_200))
        write(dst / "m.bin", blob(1_200))
        index_tree(case)
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))
        approval = write_approval(case / "approval.csv", [target])

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True
        )

        self.assertEqual(payload["summary"]["deleted"], 0)
        self.assertTrue(target.exists())
        self.assertTrue(payload["skipped"][0]["reason"].startswith("mtime_changed"))

    def test_missing_dst_copy_is_skipped(self) -> None:
        case = make_case("dst-gone")
        src, dst = case / "src", case / "dst"
        target = write(src / "d.bin", blob(900))
        dst_copy = write(dst / "d.bin", blob(900))
        index_tree(case)
        dst_copy.unlink()
        approval = write_approval(case / "approval.csv", [target])

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True
        )

        self.assertEqual(payload["summary"]["deleted"], 0)
        self.assertTrue(target.exists())
        self.assertTrue(payload["skipped"][0]["reason"].startswith("dst_missing"))

    def test_rehash_dst_is_optional(self) -> None:
        for rehash, expected_deleted in ((False, 1), (True, 0)):
            with self.subTest(rehash=rehash):
                case = make_case(f"dst-hash-{rehash}")
                src, dst = case / "src", case / "dst"
                target = write(src / "h.bin", blob(1_000, seed=7))
                dst_copy = write(dst / "h.bin", blob(1_000, seed=7))
                index_tree(case)
                changed = bytearray(dst_copy.read_bytes())
                changed[0] = (changed[0] + 1) % 251 or 1
                dst_copy.write_bytes(bytes(changed))
                approval = write_approval(case / "approval.csv", [target])

                payload = mirror_apply.apply_mirror(
                    str(case / "m.sqlite3"),
                    str(approval),
                    apply=True,
                    rehash_dst=rehash,
                )

                self.assertEqual(payload["summary"]["deleted"], expected_deleted)
                self.assertEqual(target.exists(), expected_deleted == 0)

    def test_path_outside_src_is_never_deleted(self) -> None:
        case = make_case("outside")
        src, dst = case / "src", case / "dst"
        target = write(src / "ok.bin", blob(300))
        write(dst / "ok.bin", blob(300))
        outside = write(case / "outside.bin", blob(100))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [target, outside])

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True
        )

        self.assertEqual(payload["summary"]["deleted"], 1)
        self.assertTrue(outside.exists())
        record = next(row for row in payload["skipped"] if row["src"] == str(outside))
        self.assertEqual(record["reason"], "outside_src")


class DryRunAndLimitTests(unittest.TestCase):
    def test_without_apply_nothing_is_deleted(self) -> None:
        case = make_case("dry-run")
        src, dst = case / "src", case / "dst"
        first = write(src / "a.bin", blob(100))
        second = write(src / "b.bin", blob(200, seed=2))
        write(dst / "a.bin", blob(100))
        write(dst / "b.bin", blob(200, seed=2))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [first, second])
        before = snapshot(src)

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=False
        )

        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["summary"]["planned"], 2)
        self.assertEqual(payload["summary"]["planned_bytes"], 300)
        self.assertEqual(payload["summary"]["deleted"], 0)
        self.assertIsNone(payload["log"])
        self.assertEqual(before, snapshot(src))
        self.assertEqual(payload["exit_code"], 2)

    def test_max_files_stops_the_run(self) -> None:
        case = make_case("max-files")
        src, dst = case / "src", case / "dst"
        files = []
        for name in ("a.bin", "b.bin", "c.bin"):
            files.append(write(src / name, blob(100)))
            write(dst / name, blob(100))
        index_tree(case)
        approval = write_approval(case / "approval.csv", files)

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"),
            str(approval),
            apply=True,
            max_files=2,
            log_path=str(case / "log.jsonl"),
        )

        self.assertEqual(payload["summary"]["deleted"], 2)
        self.assertEqual(payload["summary"]["remaining"], 1)
        remaining = [path for path in files if path.exists()]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(len(read_log(case / "log.jsonl")), 2)

    def test_max_bytes_stops_the_run(self) -> None:
        case = make_case("max-bytes")
        src, dst = case / "src", case / "dst"
        files = []
        for name in ("a.bin", "b.bin", "c.bin"):
            data = blob(100)
            files.append(write(src / name, data))
            write(dst / name, data)
        index_tree(case)
        approval = write_approval(case / "approval.csv", files)

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"),
            str(approval),
            apply=True,
            max_bytes=150,
        )

        self.assertEqual(payload["summary"]["deleted"], 1)
        self.assertEqual(payload["summary"]["remaining"], 2)
        self.assertEqual(sum(1 for path in files if path.exists()), 2)

    def test_max_bytes_processes_a_prefix_only(self) -> None:
        case = make_case("max-bytes-prefix")
        src, dst = case / "src", case / "dst"
        files = []
        for name, length in (("a.bin", 100), ("b.bin", 60), ("c.bin", 30)):
            data = blob(length, seed=length)
            files.append(write(src / name, data))
            write(dst / name, data)
        index_tree(case)
        approval = write_approval(case / "approval.csv", files)

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"),
            str(approval),
            apply=True,
            max_bytes=150,
        )

        # The run stops at the first file that would exceed the cap; it does not
        # skip ahead to smaller files.
        self.assertEqual(payload["summary"]["deleted"], 1)
        self.assertEqual(payload["summary"]["remaining"], 2)
        self.assertTrue(files[0].exists() is False)
        self.assertTrue(files[1].exists())
        self.assertTrue(files[2].exists())

    def test_log_lines_and_results(self) -> None:
        case = make_case("log-lines")
        src, dst = case / "src", case / "dst"
        good = write(src / "good.bin", blob(400))
        changed = write(src / "changed.bin", blob(500, seed=2))
        write(dst / "good.bin", blob(400))
        write(dst / "changed.bin", blob(500, seed=2))
        index_tree(case)
        st = changed.stat()
        data = bytearray(changed.read_bytes())
        data[0] = (data[0] + 1) % 251 or 1
        changed.write_bytes(bytes(data))
        os.utime(changed, ns=(st.st_atime_ns, st.st_mtime_ns))
        approval = write_approval(case / "approval.csv", [good, changed])
        log_path = case / "log.jsonl"

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True, log_path=str(log_path)
        )

        records = read_log(log_path)
        self.assertEqual(len(records), 2)
        self.assertEqual(
            [record["result"] for record in records], ["deleted", "skipped"]
        )
        for record in records:
            for key in ("ts", "src", "dst", "size", "sha256", "result", "reason"):
                self.assertIn(key, record)
        self.assertTrue(Path(payload["summary_md"]).is_file())
        markdown = Path(payload["summary_md"]).read_text(encoding="utf-8")
        self.assertIn("skip 理由の内訳", markdown)


class PruneEmptyTests(unittest.TestCase):
    def test_prune_removes_empty_dirs_but_keeps_first_level(self) -> None:
        case = make_case("prune")
        src, dst = case / "src", case / "dst"
        first = write(src / "proj1" / "sub" / "f.bin", blob(100))
        second = write(src / "proj2" / "deep" / "nest" / "g.bin", blob(200, seed=2))
        write(src / "proj3" / "keep.bin", blob(300, seed=3))  # missing on dst
        write(dst / "proj1" / "sub" / "f.bin", blob(100))
        write(dst / "proj2" / "deep" / "nest" / "g.bin", blob(200, seed=2))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [first, second])

        payload = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"),
            str(approval),
            apply=True,
            prune_empty=True,
        )

        self.assertEqual(payload["summary"]["deleted"], 2)
        self.assertGreaterEqual(payload["summary"]["pruned_dirs"], 2)
        self.assertTrue((src / "proj1").is_dir())
        self.assertTrue((src / "proj2").is_dir())
        self.assertFalse((src / "proj1" / "sub").exists())
        self.assertFalse((src / "proj2" / "deep").exists())
        self.assertTrue((src / "proj3" / "keep.bin").is_file())
        self.assertTrue(src.is_dir())

    def test_without_prune_empty_dirs_remain(self) -> None:
        case = make_case("no-prune")
        src, dst = case / "src", case / "dst"
        target = write(src / "proj" / "sub" / "f.bin", blob(100))
        write(dst / "proj" / "sub" / "f.bin", blob(100))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [target])

        mirror_apply.apply_mirror(str(case / "m.sqlite3"), str(approval), apply=True)

        self.assertFalse(target.exists())
        self.assertTrue((src / "proj" / "sub").is_dir())


class RestorePlanTests(unittest.TestCase):
    def test_restore_plan_lists_every_deleted_file(self) -> None:
        case = make_case("restore")
        src, dst = case / "src", case / "dst"
        files = []
        for offset, name in enumerate(("a.bin", "b.bin", "c.bin")):
            data = blob(250, seed=offset + 1)
            files.append(write(src / "proj" / name, data))
            write(dst / "proj" / name, data)
        index_tree(case)
        approval = write_approval(case / "approval.csv", files)
        log_path = case / "log.jsonl"
        applied = mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True, log_path=str(log_path)
        )
        self.assertEqual(applied["summary"]["deleted"], 3)

        out_dir = case / "restore"
        payload = mirror_apply.restore_plan(
            str(case / "m.sqlite3"), str(log_path), str(out_dir)
        )

        self.assertEqual(payload["summary"]["files"], 3)
        self.assertEqual(len(payload["rows"]), 3)
        self.assertTrue(payload["commands"])
        self.assertIn("robocopy", payload["commands"][0])
        for row in payload["rows"]:
            self.assertTrue(row["dst_path"])
            self.assertTrue(row["restore_command"].startswith("robocopy"))
        csv_path = Path(payload["outputs"]["restore_csv"])
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 3)
        markdown = Path(payload["outputs"]["restore_md"]).read_text(encoding="utf-8")
        self.assertIn("復元コマンド", markdown)
        self.assertIn("a.bin", markdown)

    def test_restore_plan_accepts_a_csv_target(self) -> None:
        case = make_case("restore-csv")
        src, dst = case / "src", case / "dst"
        target = write(src / "x" / "one.bin", blob(120))
        write(dst / "x" / "one.bin", blob(120))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [target])
        log_path = case / "log.jsonl"
        mirror_apply.apply_mirror(
            str(case / "m.sqlite3"), str(approval), apply=True, log_path=str(log_path)
        )

        payload = mirror_apply.restore_plan(
            str(case / "m.sqlite3"), str(log_path), str(case / "restore.csv")
        )

        self.assertEqual(payload["summary"]["files"], 1)
        self.assertEqual(list(payload["outputs"]), ["restore_csv"])


class PlanTests(unittest.TestCase):
    def test_plan_writes_approval_csv_and_folder_totals(self) -> None:
        case = make_case("plan")
        src, dst = case / "src", case / "dst"
        write(src / "alpha" / "a.bin", blob(100))
        write(dst / "alpha" / "a.bin", blob(100))
        write(src / "beta" / "b.bin", blob(200, seed=2))
        write(dst / "beta" / "b.bin", blob(200, seed=2))
        write(src / "skip.bin", blob(50, seed=3))
        index_tree(case)

        payload = mirror_apply.plan_mirror(
            str(case / "m.sqlite3"), str(case / "plan")
        )

        self.assertEqual(payload["summary"]["files"], 2)
        self.assertEqual(payload["summary"]["bytes"], 300)
        self.assertEqual(payload["summary"]["available_files"], 2)
        folders = {row["folder"]: row for row in payload["summary"]["folders"]}
        self.assertEqual(folders["alpha"]["files"], 1)
        self.assertEqual(folders["beta"]["bytes"], 200)
        with Path(payload["approval_csv"]).open(
            "r", encoding="utf-8-sig", newline=""
        ) as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 2)
        for row in rows:
            for key in ("path", "size", "sha256_d", "sha256_g", "dst_path"):
                self.assertIn(key, row)
            self.assertTrue(Path(row["path"]).is_absolute())
        markdown = Path(payload["plan_md"]).read_text(encoding="utf-8")
        self.assertIn("フォルダ別", markdown)
        self.assertIn("alpha", markdown)

    def test_plan_top_filter_and_limits(self) -> None:
        case = make_case("plan-filter")
        src, dst = case / "src", case / "dst"
        for name in ("a.bin", "b.bin"):
            write(src / "alpha" / name, blob(100))
            write(dst / "alpha" / name, blob(100))
        write(src / "beta" / "c.bin", blob(300, seed=3))
        write(dst / "beta" / "c.bin", blob(300, seed=3))
        index_tree(case)

        filtered = mirror_apply.plan_mirror(
            str(case / "m.sqlite3"), str(case / "plan-top"), top="alpha"
        )
        self.assertEqual(filtered["summary"]["files"], 2)
        self.assertEqual(
            {row["folder"] for row in filtered["summary"]["folders"]}, {"alpha"}
        )

        limited = mirror_apply.plan_mirror(
            str(case / "m.sqlite3"),
            str(case / "plan-limit"),
            limit_files=1,
            limit_bytes=10_000,
        )
        self.assertEqual(limited["summary"]["files"], 1)
        self.assertEqual(limited["summary"]["available_files"], 3)

    def test_plan_output_inside_target_is_refused(self) -> None:
        case = make_case("plan-guard")
        src, dst = case / "src", case / "dst"
        write(src / "a.bin", b"a")
        write(dst / "a.bin", b"a")
        index_tree(case)
        with self.assertRaises(mirror.MirrorError):
            mirror_apply.plan_mirror(str(case / "m.sqlite3"), str(src / "plan"))


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_plan_apply_restore_exit_codes(self) -> None:
        case = make_case("cli")
        src, dst = case / "src", case / "dst"
        target = write(src / "a" / "one.bin", blob(300))
        write(dst / "a" / "one.bin", blob(300))
        index_tree(case)
        db = case / "m.sqlite3"

        code, out, err = self._run(
            ["mirror", "plan", "--db", str(db), "--out", str(case / "plan"), "--json"]
        )
        self.assertEqual(code, 2, err)
        plan = json.loads(out)
        self.assertEqual(plan["mode"], "plan")
        self.assertEqual(plan["summary"]["files"], 1)

        approval = plan["approval_csv"]
        code, out, err = self._run(
            ["mirror", "apply", "--db", str(db), "--approval", approval, "--json"]
        )
        self.assertEqual(code, 2, err)
        dry = json.loads(out)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["summary"]["planned"], 1)
        self.assertTrue(target.exists())

        log = case / "log.jsonl"
        code, out, err = self._run(
            [
                "mirror", "apply", "--db", str(db), "--approval", approval,
                "--apply", "--log", str(log), "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["summary"]["deleted"], 1)
        self.assertFalse(target.exists())

        code, out, err = self._run(
            [
                "mirror", "restore-plan", "--db", str(db), "--log", str(log),
                "--out", str(case / "restore"), "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        restore = json.loads(out)
        self.assertEqual(restore["summary"]["files"], 1)

    def test_apply_requires_approval(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(
            err
        ), self.assertRaises(SystemExit):
            cli.main(["mirror", "apply", "--db", "x.sqlite3"])
        self.assertIn("--approval", err.getvalue())

    def test_help_lists_phase_two_options(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["mirror", "apply", "--help"])
        text = out.getvalue()
        for option in ("--approval", "--apply", "--max-files", "--max-bytes",
                       "--prune-empty", "--log", "--rehash-dst"):
            self.assertIn(option, text)


class SafetyGuardTests(unittest.TestCase):
    def test_deletion_is_confined_to_the_apply_module(self) -> None:
        read_only = Path(mirror.__file__).read_text(encoding="utf-8")
        for token in ("os.remove(", "os.rmdir(", "shutil.rmtree"):
            self.assertNotIn(token, read_only)
        apply_source = Path(mirror_apply.__file__).read_text(encoding="utf-8")
        self.assertIn("os.remove(", apply_source)
        for token in ("shutil.rmtree", "shutil.move(", "os.rename(", "os.replace(",
                      "send2trash"):
            self.assertNotIn(token, apply_source)

    def test_apply_log_inside_target_is_refused(self) -> None:
        case = make_case("log-guard")
        src, dst = case / "src", case / "dst"
        target = write(src / "a.bin", blob(200))
        write(dst / "a.bin", blob(200))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [target])

        with self.assertRaises(mirror.MirrorError):
            mirror_apply.apply_mirror(
                str(case / "m.sqlite3"),
                str(approval),
                apply=True,
                log_path=str(src / "log.jsonl"),
            )
        self.assertTrue(target.exists())

    def test_dst_tree_is_not_modified(self) -> None:
        case = make_case("dst-unchanged")
        src, dst = case / "src", case / "dst"
        target = write(src / "a.bin", blob(300))
        write(dst / "a.bin", blob(300))
        index_tree(case)
        approval = write_approval(case / "approval.csv", [target])
        before = snapshot(dst)

        mirror_apply.apply_mirror(
            str(case / "m.sqlite3"),
            str(approval),
            apply=True,
            log_path=str(case / "log.jsonl"),
        )

        self.assertEqual(before, snapshot(dst))


if __name__ == "__main__":
    unittest.main(verbosity=2)
