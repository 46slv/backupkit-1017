r"""Tests for the read-only `mirror` verification subcommand.

Every fixture lives under the OS TEMP directory (E:\CodexCache\Temp on this
machine) and is left behind on purpose: the feature must not delete anything,
including its own test data.  Only a few kilobytes are written per test.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from backupkit import cli, mirror

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-mirror-tests-"))


def make_case(name: str) -> Path:
    path = TEMP_ROOT / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def blob(length: int, seed: int = 1) -> bytes:
    """Deterministic non-zero bytes (no accidental long zero runs)."""
    return bytes(((index * 37 + seed * 11) % 250) + 1 for index in range(length))


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def run_index(src: Path, dst: Path, db: Path, **kwargs) -> dict:
    return mirror.index_mirror(
        str(src), str(dst), str(db), mirror.MirrorOptions(**kwargs)
    )


def run_report(db: Path, out: Path, **kwargs) -> dict:
    return mirror.report_mirror(str(db), str(out), **kwargs)


def statuses(db: Path) -> dict[str, tuple[str, int]]:
    conn = sqlite3.connect(str(db))
    try:
        return {
            str(rel_path).replace("\\", "/").casefold(): (str(status), int(size))
            for rel_path, status, size in conn.execute(
                "SELECT rel_path, status, size FROM files"
            )
        }
    finally:
        conn.close()


def snapshot(root: Path) -> list[tuple[str, str, int, int]]:
    """Every entry under root with kind, size, and mtime (symlinks not followed)."""
    items: list[tuple[str, str, int, int]] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in sorted(dirs):
            path = base / name
            st = path.lstat()
            items.append(
                (str(path.relative_to(root)).casefold(), "dir", st.st_size, st.st_mtime_ns)
            )
        for name in sorted(files):
            path = base / name
            st = path.lstat()
            items.append(
                (str(path.relative_to(root)).casefold(), "file", st.st_size, st.st_mtime_ns)
            )
    return items


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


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
            str(self.path),
            0x80000000,  # GENERIC_READ
            0,  # share mode 0: no other open allowed
            None,
            3,  # OPEN_EXISTING
            0x80,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle is None or handle == invalid:
            raise unittest.SkipTest(
                f"CreateFileW failed (error {ctypes.get_last_error()})"
            )
        self.handle = handle
        self.kernel32 = kernel32
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.handle is not None and self.kernel32 is not None:
            self.kernel32.CloseHandle(self.handle)
        self.handle = None


class IndexClassificationTests(unittest.TestCase):
    def test_identical_copy_is_equal_and_deletable(self) -> None:
        case = make_case("identical")
        src, dst = case / "src", case / "dst"
        data = blob(200_000)
        write(src / "clips" / "A001.MP4", data)
        write(dst / "clips" / "A001.MP4", data)
        write(src / "clips" / "empty.txt", b"")
        write(dst / "clips" / "empty.txt", b"")

        result = run_index(src, dst, case / "m.sqlite3")
        self.assertTrue(result["completed"])
        self.assertEqual(result["summary"]["deletable_files"], 2)
        self.assertEqual(result["summary"]["deletable_bytes"], len(data))
        rows = statuses(case / "m.sqlite3")
        self.assertEqual(rows["clips/a001.mp4"][0], mirror.STATUS_EQUAL)
        self.assertEqual(rows["clips/empty.txt"][0], mirror.STATUS_EQUAL)

    def test_hardlink_source_is_flagged(self) -> None:
        case = make_case("hardlink")
        src, dst = case / "src", case / "dst"
        data = blob(5_000)
        first = write(src / "a" / "H1.bin", data)
        second = src / "b" / "H2.bin"
        second.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(first, second)
        except OSError as exc:  # pragma: no cover - filesystem without hardlinks
            self.skipTest(f"hardlink not supported: {exc}")
        write(dst / "a" / "H1.bin", data)
        write(dst / "b" / "H2.bin", data)

        result = run_index(src, dst, case / "m.sqlite3")
        self.assertEqual(result["summary"]["deletable_files"], 2)
        self.assertEqual(result["summary"]["hardlink_deletable_files"], 2)

    def test_size_difference_is_kept_without_hashing(self) -> None:
        case = make_case("size-diff")
        src, dst = case / "src", case / "dst"
        write(src / "x.bin", blob(500))
        write(dst / "x.bin", blob(900))

        result = run_index(src, dst, case / "m.sqlite3")
        rows = statuses(case / "m.sqlite3")
        self.assertEqual(rows["x.bin"][0], mirror.STATUS_SIZE_DIFF)
        self.assertEqual(result["summary"]["deletable_files"], 0)
        self.assertEqual(result["hash"]["pairs_hashed"], 0)
        self.assertIn(mirror.STATUS_SIZE_DIFF, result["summary"]["by_status"])

    def test_one_byte_difference_is_hash_diff(self) -> None:
        case = make_case("one-byte")
        src, dst = case / "src", case / "dst"
        data = blob(100_000)
        changed = bytearray(data)
        changed[-1] = (changed[-1] + 1) % 251 or 1
        write(src / "y.bin", data)
        write(dst / "y.bin", bytes(changed))

        run_index(src, dst, case / "m.sqlite3")
        conn = sqlite3.connect(str(case / "m.sqlite3"))
        try:
            row = conn.execute(
                "SELECT status, src_hash, dst_hash FROM files WHERE rel_path = 'y.bin'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], mirror.STATUS_HASH_DIFF)
        self.assertTrue(row[1].startswith("sha256:"))
        self.assertTrue(row[2].startswith("sha256:"))
        self.assertNotEqual(row[1], row[2])

    def test_zero_filled_unfinished_copy_is_hash_diff(self) -> None:
        case = make_case("zero-filled")
        src, dst = case / "src", case / "dst"
        data = blob(300_000)
        broken = bytearray(data)
        broken[-150_000:] = b"\x00" * 150_000
        write(src / "z.bin", data)
        write(dst / "z.bin", bytes(broken))

        result = run_index(src, dst, case / "m.sqlite3")
        self.assertEqual(statuses(case / "m.sqlite3")["z.bin"][0], mirror.STATUS_HASH_DIFF)
        self.assertEqual(result["summary"]["deletable_files"], 0)

    def test_missing_on_dst_is_keep(self) -> None:
        case = make_case("missing")
        src, dst = case / "src", case / "dst"
        write(src / "only-here" / "m.bin", blob(700))
        dst.mkdir(parents=True, exist_ok=True)

        result = run_index(src, dst, case / "m.sqlite3")
        self.assertEqual(statuses(case / "m.sqlite3")["only-here/m.bin"][0], mirror.STATUS_MISSING)
        self.assertEqual(result["summary"]["deletable_files"], 0)
        self.assertEqual(result["summary"]["by_status"][mirror.STATUS_MISSING]["bytes"], 700)

    def test_case_difference_in_relative_path_matches(self) -> None:
        case = make_case("case-diff")
        src, dst = case / "src", case / "dst"
        data = blob(1_100)
        write(src / "Folder" / "Sub" / "Clip.BIN", data)
        write(dst / "folder" / "sub" / "clip.bin", data)

        result = run_index(src, dst, case / "m.sqlite3")
        rows = statuses(case / "m.sqlite3")
        self.assertEqual(rows["folder/sub/clip.bin"][0], mirror.STATUS_EQUAL)
        self.assertEqual(result["summary"]["deletable_files"], 1)

    def test_unreadable_file_is_error_and_never_deletable(self) -> None:
        case = make_case("unreadable")
        src, dst = case / "src", case / "dst"
        data = blob(900)
        locked = write(src / "u.bin", data)
        write(dst / "u.bin", data)

        with ExclusiveLock(locked):
            result = run_index(src, dst, case / "m.sqlite3")

        self.assertEqual(statuses(case / "m.sqlite3")["u.bin"][0], mirror.STATUS_ERROR)
        self.assertEqual(result["summary"]["deletable_files"], 0)
        self.assertEqual(result["summary"]["by_status"][mirror.STATUS_ERROR]["files"], 1)

    def test_kind_mismatch_is_keep(self) -> None:
        case = make_case("kind")
        src, dst = case / "src", case / "dst"
        write(src / "thing", blob(100))
        write(dst / "thing" / "inside.bin", blob(10))
        (src / "other").mkdir(parents=True, exist_ok=True)
        write(dst / "other", blob(50))

        result = run_index(src, dst, case / "m.sqlite3")
        rows = statuses(case / "m.sqlite3")
        self.assertEqual(rows["thing"][0], mirror.STATUS_KIND_MISMATCH)
        self.assertEqual(rows["other"][0], mirror.STATUS_KIND_MISMATCH)
        self.assertEqual(result["summary"]["deletable_files"], 0)

    def test_reparse_point_is_recorded_not_followed(self) -> None:
        if os.name != "nt":
            self.skipTest("reparse point test targets Windows")
        case = make_case("reparse")
        src, dst = case / "src", case / "dst"
        target = case / "outside"
        write(target / "inner.bin", blob(100))
        src.mkdir(parents=True, exist_ok=True)
        dst.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(str(target), str(src / "linkdir"), target_is_directory=True)
        except OSError:
            # Developer mode is off, but a junction needs no privilege.
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(src / "linkdir"), str(target)],
                capture_output=True,
                text=True,
            )
            if made.returncode != 0:
                self.skipTest(f"symlink/junction not permitted: {made.stderr.strip()}")

        result = run_index(src, dst, case / "m.sqlite3")
        rows = statuses(case / "m.sqlite3")
        self.assertEqual(rows["linkdir"][0], mirror.STATUS_REPARSE)
        self.assertNotIn("linkdir/inner.bin", rows)
        self.assertEqual(result["summary"]["deletable_files"], 0)

    def test_index_does_not_modify_either_tree(self) -> None:
        case = make_case("read-only")
        src, dst = case / "src", case / "dst"
        write(src / "same.bin", blob(4_000))
        write(dst / "same.bin", blob(4_000))
        write(src / "diff.bin", blob(2_000))
        write(dst / "diff.bin", blob(2_001))
        before_src, before_dst = snapshot(src), snapshot(dst)

        run_index(src, dst, case / "m.sqlite3", workers=2)

        self.assertEqual(before_src, snapshot(src))
        self.assertEqual(before_dst, snapshot(dst))

    def test_db_inside_target_is_refused(self) -> None:
        case = make_case("db-inside")
        src, dst = case / "src", case / "dst"
        write(src / "a.bin", b"a")
        write(dst / "a.bin", b"a")
        with self.assertRaises(mirror.MirrorError):
            run_index(src, dst, src / "m.sqlite3")
        with self.assertRaises(mirror.MirrorError):
            run_index(src, dst, dst / "m.sqlite3")

    def test_same_or_nested_roots_are_refused(self) -> None:
        case = make_case("nested")
        src = case / "src"
        write(src / "a.bin", b"a")
        with self.assertRaises(mirror.MirrorError):
            run_index(src, src, case / "m.sqlite3")
        with self.assertRaises(mirror.MirrorError):
            run_index(src, src / "sub", case / "m.sqlite3")


class ResumeTests(unittest.TestCase):
    def _fixture(self, case: Path) -> tuple[Path, Path]:
        src, dst = case / "src", case / "dst"
        for index in range(20):
            folder = f"f{index % 4}"
            data = blob(20_000 + index, seed=index + 1)
            write(src / folder / f"file{index:02d}.bin", data)
            write(dst / folder / f"file{index:02d}.bin", data)
        return src, dst

    def test_interrupted_run_resumes_to_the_same_result(self) -> None:
        case = make_case("resume")
        src, dst = self._fixture(case)
        db = case / "m.sqlite3"

        first = run_index(src, dst, db, max_seconds=0)
        self.assertFalse(first["completed"])
        self.assertEqual(first["summary"]["by_status"][mirror.STATUS_PENDING]["files"], 20)

        resumed = run_index(src, dst, db, resume=True)
        self.assertTrue(resumed["completed"])
        self.assertEqual(resumed["summary"]["deletable_files"], 20)
        self.assertEqual(
            resumed["summary"]["by_status"].get(mirror.STATUS_PENDING, {}).get("files", 0),
            0,
        )

        fresh_db = case / "fresh.sqlite3"
        fresh = run_index(src, dst, fresh_db)
        self.assertEqual(
            {path: value[0] for path, value in statuses(db).items()},
            {path: value[0] for path, value in statuses(fresh_db).items()},
        )
        self.assertEqual(
            resumed["summary"]["by_status"], fresh["summary"]["by_status"]
        )

    def test_resume_reuses_previously_hashed_pairs(self) -> None:
        case = make_case("resume-reuse")
        src, dst = self._fixture(case)
        db = case / "m.sqlite3"
        run_index(src, dst, db)

        again = run_index(src, dst, db, resume=True)
        self.assertTrue(again["completed"])
        self.assertEqual(again["hash"]["pairs_reused"], 20)
        self.assertEqual(again["hash"]["pairs_hashed"], 0)
        self.assertEqual(again["summary"]["deletable_files"], 20)

    def test_resume_rehashes_when_the_source_changed(self) -> None:
        case = make_case("resume-changed")
        src, dst = self._fixture(case)
        db = case / "m.sqlite3"
        run_index(src, dst, db)

        target = src / "f0" / "file00.bin"
        data = bytearray(target.read_bytes())
        data[0] = (data[0] + 1) % 251 or 1
        target.write_bytes(bytes(data))
        os.utime(target, None)

        again = run_index(src, dst, db, resume=True)
        self.assertEqual(again["hash"]["pairs_hashed"], 1)
        self.assertEqual(again["hash"]["pairs_reused"], 19)
        self.assertEqual(statuses(db)["f0/file00.bin"][0], mirror.STATUS_HASH_DIFF)


class ReportTests(unittest.TestCase):
    def _fixture(self) -> tuple[Path, Path, Path, Path]:
        case = make_case("report")
        src, dst = case / "src", case / "dst"
        write(src / "equal" / "one.bin", blob(1_000, seed=1))
        write(dst / "equal" / "one.bin", blob(1_000, seed=1))
        write(src / "equal" / "two.bin", blob(2_000, seed=2))
        write(dst / "equal" / "two.bin", blob(2_000, seed=2))
        write(src / "upper" / "Folder" / "Clip.BIN", blob(1_100, seed=3))
        write(dst / "upper" / "folder" / "clip.bin", blob(1_100, seed=3))
        write(src / "sized" / "x.bin", blob(500, seed=4))
        write(dst / "sized" / "x.bin", blob(600, seed=5))
        diff = bytearray(blob(1_500, seed=6))
        diff[-1] = (diff[-1] + 1) % 251 or 1
        write(src / "diff" / "y.bin", blob(1_500, seed=6))
        write(dst / "diff" / "y.bin", bytes(diff))
        zero = bytearray(blob(2_500, seed=7))
        zero[-1_000:] = b"\x00" * 1_000
        write(src / "zero" / "z.bin", blob(2_500, seed=7))
        write(dst / "zero" / "z.bin", bytes(zero))
        write(src / "miss" / "m.bin", blob(700, seed=8))
        locked = write(src / "err" / "u.bin", blob(900, seed=9))
        write(dst / "err" / "u.bin", blob(900, seed=9))
        db = case / "m.sqlite3"
        with ExclusiveLock(locked):
            run_index(src, dst, db)
        return case, src, dst, db

    def test_report_aggregates_match_hand_calculation(self) -> None:
        case, _src, _dst, db = self._fixture()
        payload = run_report(db, case / "out")

        summary = payload["summary"]
        self.assertEqual(summary["files"], 8)
        self.assertEqual(summary["bytes"], 10_200)
        self.assertEqual(summary["deletable_files"], 3)
        self.assertEqual(summary["deletable_bytes"], 4_100)
        self.assertEqual(summary["keep_files"], 5)
        self.assertEqual(summary["keep_bytes"], 6_100)
        self.assertEqual(summary["dirs"], 8)

        by_status = summary["by_status"]
        self.assertEqual(by_status[mirror.STATUS_EQUAL], {"files": 3, "bytes": 4_100})
        self.assertEqual(by_status[mirror.STATUS_HASH_DIFF], {"files": 2, "bytes": 4_000})
        self.assertEqual(by_status[mirror.STATUS_SIZE_DIFF], {"files": 1, "bytes": 500})
        self.assertEqual(by_status[mirror.STATUS_MISSING], {"files": 1, "bytes": 700})
        self.assertEqual(by_status[mirror.STATUS_ERROR], {"files": 1, "bytes": 900})

        folders = {row["folder"]: row for row in payload["top_folders"]}
        self.assertEqual(folders["equal"]["deletable_bytes"], 3_000)
        self.assertEqual(folders["equal"]["deletable_files"], 2)
        self.assertEqual(folders["upper"]["deletable_bytes"], 1_100)
        self.assertEqual(folders["zero"]["deletable_bytes"], 0)
        self.assertEqual(folders["zero"]["keep_bytes"][mirror.STATUS_HASH_DIFF], 2_500)
        self.assertEqual(folders["diff"]["keep_bytes"][mirror.STATUS_HASH_DIFF], 1_500)
        self.assertEqual(folders["sized"]["keep_bytes"][mirror.STATUS_SIZE_DIFF], 500)
        self.assertEqual(folders["miss"]["keep_bytes"][mirror.STATUS_MISSING], 700)
        self.assertEqual(folders["err"]["keep_bytes"][mirror.STATUS_ERROR], 900)
        self.assertEqual(payload["top_folders"][0]["folder"], "equal")

        files_csv = read_csv(Path(payload["outputs"]["files_csv"]))
        self.assertEqual(len(files_csv), 8)
        self.assertEqual(
            {row["relative_path"].replace("\\", "/") for row in files_csv},
            {
                "equal/one.bin",
                "equal/two.bin",
                "upper/Folder/Clip.BIN",
                "sized/x.bin",
                "diff/y.bin",
                "zero/z.bin",
                "miss/m.bin",
                "err/u.bin",
            },
        )
        deletable_csv = read_csv(Path(payload["outputs"]["deletable_csv"]))
        self.assertEqual(len(deletable_csv), 3)
        self.assertEqual(
            sum(int(row["size"]) for row in deletable_csv), 4_100
        )

        markdown = Path(payload["outputs"]["report_md"]).read_text(encoding="utf-8")
        self.assertIn("削除候補（内容一致）", markdown)
        self.assertIn("4.0 KB", markdown)
        plan = json.loads(Path(payload["outputs"]["plan_json"]).read_text(encoding="utf-8"))
        self.assertEqual(plan["summary"]["deletable_bytes"], 4_100)
        self.assertFalse(plan["safety"]["delete_implemented"])

    def test_hash_diff_and_error_are_listed_independently(self) -> None:
        case, _src, _dst, db = self._fixture()
        payload = run_report(db, case / "out2")

        self.assertEqual(len(payload["hash_diff"]), 2)
        self.assertEqual(
            {row["relative_path"].replace("\\", "/") for row in payload["hash_diff"]},
            {"diff/y.bin", "zero/z.bin"},
        )
        for row in payload["hash_diff"]:
            self.assertNotEqual(row["src_hash"], row["dst_hash"])
            self.assertEqual(row["status"], mirror.STATUS_HASH_DIFF)
        self.assertEqual(len(payload["errors"]), 1)
        self.assertEqual(
            payload["errors"][0]["relative_path"].replace("\\", "/"), "err/u.bin"
        )
        self.assertTrue(payload["errors"][0]["reason"])

        diff_csv = read_csv(Path(payload["outputs"]["hash_diff_csv"]))
        error_csv = read_csv(Path(payload["outputs"]["error_csv"]))
        self.assertEqual(len(diff_csv), 2)
        self.assertEqual(len(error_csv), 1)
        markdown = Path(payload["outputs"]["report_md"]).read_text(encoding="utf-8")
        self.assertIn("## 3. 内容不一致（hash_diff）", markdown)
        self.assertIn("## 4. エラー", markdown)
        self.assertIn(str(Path("err") / "u.bin"), markdown)

    def test_report_does_not_modify_targets_or_db(self) -> None:
        case, src, dst, db = self._fixture()
        src_before, dst_before = snapshot(src), snapshot(dst)
        digest = hashlib.sha256(db.read_bytes()).hexdigest()

        run_report(db, case / "out3")

        self.assertEqual(src_before, snapshot(src))
        self.assertEqual(dst_before, snapshot(dst))
        self.assertEqual(digest, hashlib.sha256(db.read_bytes()).hexdigest())

    def test_report_out_inside_target_is_refused(self) -> None:
        case, src, _dst, db = self._fixture()
        with self.assertRaises(mirror.MirrorError):
            run_report(db, src / "reports")
        with self.assertRaises(mirror.MirrorError):
            run_report(db, Path("C:/backupkit-mirror-test-out"))


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_index_and_report_json_exit_codes(self) -> None:
        case = make_case("cli")
        src, dst = case / "src", case / "dst"
        data = blob(3_000)
        write(src / "a" / "same.bin", data)
        write(dst / "a" / "same.bin", data)
        write(src / "a" / "only.bin", blob(10))
        db = case / "m.sqlite3"

        code, out, err = self._run(
            [
                "mirror",
                "index",
                "--src",
                str(src),
                "--dst",
                str(dst),
                "--db",
                str(db),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "index")
        self.assertEqual(payload["summary"]["deletable_files"], 1)
        self.assertFalse(payload["safety"]["delete_implemented"])

        code, out, err = self._run(
            [
                "mirror",
                "report",
                "--db",
                str(db),
                "--out",
                str(case / "out"),
                "--json",
            ]
        )
        self.assertEqual(code, 2, err)
        report = json.loads(out)
        self.assertEqual(report["mode"], "report")
        self.assertEqual(report["summary"]["deletable_bytes"], len(data))
        for path in report["outputs"].values():
            self.assertTrue(Path(path).is_file(), path)

    def test_report_exit_0_without_candidates(self) -> None:
        case = make_case("cli-none")
        src, dst = case / "src", case / "dst"
        write(src / "a" / "only.bin", blob(10))
        dst.mkdir(parents=True, exist_ok=True)
        db = case / "m.sqlite3"
        code, _out, err = self._run(
            [
                "mirror",
                "index",
                "--src",
                str(src),
                "--dst",
                str(dst),
                "--db",
                str(db),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        code, _out, err = self._run(
            [
                "mirror",
                "report",
                "--db",
                str(db),
                "--out",
                str(case / "out"),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)

    def test_bad_db_location_is_an_error_exit(self) -> None:
        case = make_case("cli-bad")
        src, dst = case / "src", case / "dst"
        write(src / "a.bin", b"a")
        write(dst / "a.bin", b"a")
        code, out, err = self._run(
            [
                "mirror",
                "index",
                "--src",
                str(src),
                "--dst",
                str(dst),
                "--db",
                str(src / "m.sqlite3"),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(err.strip())

    def test_help_lists_the_options(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["mirror", "index", "--help"])
        text = out.getvalue()
        for option in ("--src", "--dst", "--db", "--workers", "--resume", "--progress"):
            self.assertIn(option, text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["mirror", "report", "--help"])
        text = out.getvalue()
        for option in ("--db", "--out", "--top"):
            self.assertIn(option, text)


class SafetyGuardTests(unittest.TestCase):
    def test_mirror_module_has_no_destructive_calls(self) -> None:
        source = Path(mirror.__file__).read_text(encoding="utf-8")
        forbidden = re.compile(
            r"os\.remove\(|\.unlink\(|os\.rmdir\(|shutil\.rmtree\(|os\.rename\(|"
            r"os\.replace\(|send2trash|subprocess\.|os\.chmod\(|os\.utime\("
        )
        self.assertEqual(forbidden.findall(source), [])
        for pattern in ("def delete", "def remove", "def purge", "delete_files"):
            self.assertNotIn(pattern, source)
        self.assertIn('"delete_implemented": False', source)

    def test_cli_has_no_delete_execution_path(self) -> None:
        source = Path(cli.__file__).read_text(encoding="utf-8")
        for token in ("shutil.", "os.remove", "send2trash", "delete_files"):
            self.assertNotIn(token, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
