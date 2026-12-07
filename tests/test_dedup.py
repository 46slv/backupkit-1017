"""Duplicate-detection tests (read-only; scratch data under the OS TEMP dir).

These tests never touch J: / E: / C: user data. Every fixture is created inside
`tempfile.mkdtemp()` (the OS TEMP directory) and left behind on purpose: the
dedup feature must not delete anything, including its own test data.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from backupkit import cli, dedup

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-dedup-tests-"))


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


def run_plan(roots: list[Path], **kwargs) -> dict:
    return dedup.plan_dedup([str(root) for root in roots], dedup.ScanOptions(**kwargs))


class GroupingAndKeeperTests(unittest.TestCase):
    def test_identical_copies_keep_one_and_propose_the_rest(self) -> None:
        case = make_case("identical")
        data = blob(200_000)
        shallow = write(case / "bmpcc" / "CLIP.MP4", data)
        deep = write(case / "Cam_Backup" / "bmpcc" / "2024" / "CLIP.MP4", data)
        other = write(case / "bmpcc" / "2024-2" / "CLIP.MP4", data)

        plan = run_plan([case])
        self.assertEqual(plan["command"], "dedup")
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["safety"]["delete_implemented"])
        self.assertFalse(plan["safety"]["delete_enabled"])
        self.assertEqual(plan["summary"]["candidate_files"], 2)
        self.assertEqual(plan["summary"]["candidate_bytes"], 2 * len(data))

        group = plan["groups"][0]
        self.assertEqual(group["status"], "verified")
        self.assertEqual(group["copies"], 3)
        # Keeper rule: shallower, non-mirror path wins over Cam_Backup.
        self.assertEqual(group["keeper"]["path"], str(shallow))
        candidate_paths = {item["path"] for item in group["candidates"]}
        self.assertEqual(candidate_paths, {str(deep), str(other)})
        self.assertEqual(group["reclaim_bytes"], len(data) * 2)

    def test_same_name_and_size_but_different_middle_is_not_a_candidate(self) -> None:
        case = make_case("middle-diff")
        base = blob(300_000)
        variant = bytearray(base)
        variant[150_000:150_100] = blob(100, seed=9)  # caught by the middle sample

        first = write(case / "a" / "TAKE01.braw", base)
        second = write(case / "b" / "TAKE01.braw", bytes(variant))

        plan = run_plan([case])
        group = plan["groups"][0]
        self.assertEqual(group["status"], "mismatch")
        self.assertTrue(group["hash_mismatch"])
        self.assertEqual(group["candidates"], [])
        self.assertEqual(plan["summary"]["candidate_files"], 0)
        # The middle sample now proves the difference, so no full hash is needed.
        self.assertEqual(plan["summary"]["hashed_files"], 0)
        self.assertEqual(plan["summary"]["sampled_files"], 2)
        hashes = {member["hash"] for member in group["members"]}
        self.assertEqual(hashes, {None})
        hashed = {member["sample_hash"] for member in group["members"]}
        self.assertEqual(len(hashed), 2)
        self.assertEqual({first.name, second.name}, {"TAKE01.braw"})

    def test_zero_filled_tail_is_flagged_and_never_a_deletion_candidate(self) -> None:
        case = make_case("zero-tail")
        data = blob(300_000)
        healthy_a = write(case / "wtskrp" / "A222_05251548_C030.braw", data)
        healthy_b = write(case / "bmpcc" / "A222_05251548_C030.braw", data)
        broken = bytearray(data)
        broken[-200_000:] = b"\x00" * 200_000
        broken_path = write(case / "snapshot" / "A222_05251548_C030.braw", bytes(broken))

        plan = run_plan([case])
        group = plan["groups"][0]
        self.assertEqual(group["status"], "split")
        self.assertTrue(group["review_required"])
        self.assertIn(group["keeper"]["path"], {str(healthy_a), str(healthy_b)})
        kept = group["keeper"]["path"]
        expected_candidates = sorted(
            {str(healthy_a), str(healthy_b)} - {kept}
        )
        self.assertEqual(
            [item["path"] for item in group["candidates"]], expected_candidates
        )
        broken_member = next(
            member for member in group["members"] if member["path"] == str(broken_path)
        )
        self.assertIn("zero_filled_tail", broken_member["risk"])
        self.assertEqual(broken_member["role"], "distinct")
        self.assertNotIn(
            str(broken_path), [item["path"] for item in group["candidates"]]
        )

    def test_metadata_only_mode_reads_nothing_and_proposes_nothing(self) -> None:
        case = make_case("metadata-only")
        data = blob(10_000)
        write(case / "a" / "X.JPG", data)
        write(case / "b" / "X.JPG", data)
        plan = run_plan([case], full_hash=False)
        group = plan["groups"][0]
        self.assertEqual(group["status"], "unverified")
        self.assertEqual(group["candidates"], [])
        self.assertEqual(plan["summary"]["hashed_files"], 0)
        self.assertEqual(plan["summary"]["sampled_files"], 0)
        self.assertFalse(plan["hash"]["full_hash"])


class ScanFilterTests(unittest.TestCase):
    def test_zero_byte_and_system_files_are_skipped(self) -> None:
        case = make_case("filters")
        write(case / "a" / "empty.bin", b"")
        write(case / "b" / "empty.bin", b"")
        write(case / "a" / "desktop.ini", b"[.ShellClassInfo]\r\n")
        write(case / "b" / "desktop.ini", b"[.ShellClassInfo]\r\n")
        write(case / "a" / "Thumbs.db", b"thumb" * 10)
        write(case / "b" / "Thumbs.db", b"thumb" * 10)
        write(case / "a" / "._resource", b"apple" * 3)
        write(case / "b" / "._resource", b"apple" * 3)

        plan = run_plan([case])
        self.assertEqual(plan["summary"]["groups"], 0)
        skipped = plan["summary"]["files_skipped"]
        self.assertEqual(skipped["system_file"], 6)
        self.assertEqual(skipped["zero_byte"], 2)

        with_zero = run_plan([case], include_zero=True)
        names = [group["name"] for group in with_zero["groups"]]
        self.assertEqual(names, ["empty.bin"])
        # System metadata stays out even when 0-byte files are included.
        self.assertEqual(with_zero["summary"]["files_skipped"]["system_file"], 6)

    def test_cache_kind_is_ranked_after_a_real_source_copy(self) -> None:
        case = make_case("cache")
        data = blob(50_000)
        source_copy = write(case / "0802-0807" / "0000000000.dvcc", data)
        cache_copy = write(case / "mona_imboid.dra" / "Cache" / "0000000000.dvcc", data)

        plan = run_plan([case])
        group = plan["groups"][0]
        self.assertEqual(group["kind"], "cache")
        self.assertEqual(group["keeper"]["path"], str(source_copy))

        excluded = run_plan([case], exclude_cache=True)
        self.assertEqual(excluded["summary"]["groups"], 0)
        self.assertEqual(excluded["summary"]["files_seen"], 1)
        self.assertNotEqual(str(cache_copy), str(source_copy))

    def test_classify_path_covers_the_j_patterns(self) -> None:
        self.assertEqual(
            dedup.classify_path(
                r"J:\Cam_Backup\bmpcc\a.braw", ["Cam_Backup", "bmpcc"]
            ),
            "backup_mirror",
        )
        self.assertEqual(
            dedup.classify_path(
                r"J:\20260311_120610_BMCC6K\x\a.braw",
                ["20260311_120610_BMCC6K", "x"],
            ),
            "snapshot",
        )
        self.assertEqual(
            dedup.classify_path(
                r"J:\mona_imboid_251121\mona_imboid.dra\MediaFiles\Jdisk\a.braw",
                ["mona_imboid_251121", "mona_imboid.dra", "MediaFiles", "Jdisk"],
            ),
            "project_media",
        )
        self.assertEqual(
            dedup.classify_path(
                r"J:\mona_imboid_251121\mona_imboid.dra\Cache\0000000000.dvcc",
                ["mona_imboid_251121", "mona_imboid.dra", "Cache"],
            ),
            "cache",
        )
        self.assertEqual(dedup.classify_path(r"J:\Gopro kanazawa.zip", []), "archive")
        self.assertEqual(
            dedup.classify_path(r"J:\BMCC\A012_04241758_C190.braw", ["BMCC"]),
            "camera_dump",
        )
        self.assertEqual(
            dedup.classify_path(r"J:\x\desktop.ini", ["x"]), "system_metadata"
        )
        self.assertEqual(dedup.classify_path(r"J:\x\notes.txt", ["x"]), "other")

    def test_c_and_s_are_rejected_before_any_filesystem_access(self) -> None:
        with self.assertRaises(dedup.DedupError):
            dedup.normalize_roots([r"C:\Users"])
        with self.assertRaises(dedup.DedupError):
            dedup.normalize_roots([r"S:\System Volume Information"])
        with self.assertRaises(dedup.DedupError):
            dedup.plan_dedup([r"C:\Users"], dedup.ScanOptions())


class HashingTests(unittest.TestCase):
    def test_full_hash_matches_hashlib_and_tracks_the_zero_tail(self) -> None:
        case = make_case("hash")
        data = blob(8_192) + b"\x00" * 3_000
        path = write(case / "f.bin", data)
        result = dedup.hash_file(path)
        self.assertIsNone(result.error)
        self.assertEqual(result.digest, "sha256:" + hashlib.sha256(data).hexdigest())
        self.assertEqual(result.hashed_bytes, len(data))
        self.assertEqual(result.trailing_zero_bytes, 3_000)

    def test_sample_hash_catches_middle_and_tail_changes(self) -> None:
        case = make_case("sample")
        base = blob(300_000)
        middle = bytearray(base)
        middle[150_000:150_050] = blob(50, seed=5)
        tail = bytearray(base)
        tail[-1] = 0 if base[-1] else 1
        a = write(case / "a.bin", base)
        b = write(case / "b.bin", bytes(middle))
        c = write(case / "c.bin", bytes(tail))

        a_sample = dedup.sample_hash(a, len(base))
        b_sample = dedup.sample_hash(b, len(base))
        c_sample = dedup.sample_hash(c, len(base))
        self.assertNotEqual(a_sample.digest, b_sample.digest)
        self.assertNotEqual(a_sample.digest, c_sample.digest)
        self.assertEqual(
            a_sample.hashed_bytes,
            3 * dedup.DEFAULT_SAMPLE_BYTES,
        )

    def test_trailing_zero_run_fast_paths_and_edge_cases(self) -> None:
        self.assertEqual(dedup._trailing_zero_run(b""), 0)
        self.assertEqual(dedup._trailing_zero_run(b"abc"), 0)
        self.assertEqual(dedup._trailing_zero_run(b"abc\x00\x00"), 2)
        self.assertEqual(dedup._trailing_zero_run(b"\x00\x00\x00"), 3)
        self.assertEqual(dedup._trailing_zero_run(b"\x00" * 8192), 8192)
        self.assertEqual(dedup._trailing_zero_run(bytearray(b"x\x00")), 1)
        self.assertEqual(dedup._trailing_zero_run(memoryview(b"x\x00\x00")), 2)

    def test_roots_are_deduplicated_and_nested_paths_are_dropped(self) -> None:
        case = make_case("roots")
        child = case / "child"
        child.mkdir()
        roots = dedup.normalize_roots([str(case), str(child), str(case)])
        self.assertEqual([str(path) for path in roots], [str(case)])


class ScanWalkerTests(unittest.TestCase):
    def test_scandir_walker_handles_nested_excluded_zero_and_links(self) -> None:
        case = make_case("scandir")
        outside = make_case("scandir-outside")
        keep = write(case / "a" / "nested" / "keep.bin", b"keep")
        zero = write(case / "a" / "empty.bin", b"")
        excluded_dir = case / "System Volume Information"
        excluded_dir.mkdir(parents=True)
        excluded = write(excluded_dir / "junk.bin", b"junk")
        outside_file = write(outside / "secret.bin", b"secret")

        link_dir = case / "outside-link"
        link_file = case / "a" / "outside-file-link"
        links = 0
        try:
            os.symlink(outside, link_dir, target_is_directory=True)
            links += 1
        except (OSError, NotImplementedError):
            pass
        try:
            os.symlink(outside_file, link_file)
            links += 1
        except (OSError, NotImplementedError):
            pass

        entries, skipped, warnings = dedup.scan_tree(
            [case], dedup.ScanOptions()
        )
        paths = [entry.path for entry in entries]
        self.assertIn(str(keep), paths)
        self.assertNotIn(str(zero), paths)
        self.assertNotIn(str(excluded), paths)
        self.assertNotIn(str(outside_file), paths)
        self.assertEqual(warnings, [])
        self.assertEqual(skipped["zero_byte"], 1)
        self.assertGreaterEqual(skipped["excluded_dir"], 1)
        if links:
            self.assertGreaterEqual(skipped["symlink"], links)

        with_zero, with_zero_skipped, _ = dedup.scan_tree(
            [case], dedup.ScanOptions(include_zero=True)
        )
        self.assertIn(str(zero), [entry.path for entry in with_zero])
        self.assertEqual(with_zero_skipped["zero_byte"], 0)


class ParallelAndCancellationTests(unittest.TestCase):
    def test_workers_one_and_four_produce_identical_plans(self) -> None:
        case = make_case("parallel")
        large = blob(220_000, seed=3)
        small = blob(5_000, seed=8)
        for folder in ("a", "b", "c"):
            write(case / folder / "same-name" / "LARGE.BIN", large)
        for folder in ("a", "b"):
            write(case / folder / "SMALL.BIN", small)
        write(case / "c" / "UNIQUE.BIN", blob(9_000, seed=2))

        serial = dedup.plan_dedup(
            [str(case)], dedup.ScanOptions(workers=1)
        )
        parallel = dedup.plan_dedup(
            [str(case)], dedup.ScanOptions(workers=4)
        )

        self.assertEqual(serial["groups"], parallel["groups"])
        for key in (
            "sampled_files",
            "sampled_bytes",
            "hashed_files",
            "hashed_bytes",
            "candidate_files",
            "candidate_bytes",
        ):
            self.assertEqual(serial["summary"][key], parallel["summary"][key])
        self.assertEqual(serial["safety"]["write_operations"], [])
        self.assertEqual(parallel["safety"]["write_operations"], [])

    def test_plan_dedup_observes_cancel_event(self) -> None:
        case = make_case("cancel-plan")
        write(case / "a" / "X.BIN", blob(4_000))
        write(case / "b" / "X.BIN", blob(4_000))
        cancel = threading.Event()

        def progress(stage: str, current: int, total: int) -> None:
            if stage == "scan":
                cancel.set()

        with self.assertRaises(dedup.DedupError):
            dedup.plan_dedup(
                [str(case)],
                dedup.ScanOptions(workers=2),
                progress=progress,
                cancel=cancel,
            )

    def test_workers_validation_and_serialization(self) -> None:
        self.assertEqual(dedup.ScanOptions().workers, 0)
        self.assertEqual(dedup.ScanOptions(workers=4).to_dict()["workers"], 4)
        with self.assertRaises(dedup.DedupError):
            dedup.ScanOptions(workers=-1)


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_is_required_and_reports_json_error(self) -> None:
        case = make_case("cli-no-dry-run")
        write(case / "a" / "x.bin", b"x" * 100)
        write(case / "b" / "x.bin", b"x" * 100)
        code, out, err = self._run(
            ["dedup", "scan", "--root", str(case), "--json"]
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("削除", payload["error"])
        self.assertTrue(err.strip())

    def test_dry_run_json_exit_2_when_candidates_exist_and_writes_nothing(self) -> None:
        case = make_case("cli-dedup")
        data = blob(12_345)
        write(case / "a" / "CLIP.MP4", data)
        write(case / "b" / "CLIP.MP4", data)
        before = sorted(
            (str(path.relative_to(case)), path.stat().st_size)
            for path in case.rglob("*")
            if path.is_file()
        )

        code, out, err = self._run(
            [
                "dedup",
                "scan",
                "--root",
                str(case),
                "--dry-run",
                "--json",
                "--algorithm",
                "sha256",
            ]
        )
        self.assertEqual(code, 2, err)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["summary"]["candidate_files"], 1)
        self.assertTrue(payload["safety"]["delete_implemented"])
        self.assertEqual(payload["safety"]["write_operations"], [])
        self.assertEqual(payload["hash"]["algorithm"], "sha256")

        after = sorted(
            (str(path.relative_to(case)), path.stat().st_size)
            for path in case.rglob("*")
            if path.is_file()
        )
        self.assertEqual(before, after, "dedup scan must not modify the target")

    def test_dry_run_json_exit_0_when_no_duplicates(self) -> None:
        case = make_case("cli-none")
        write(case / "a" / "x.bin", b"one" * 10)
        write(case / "b" / "y.bin", b"two" * 10)
        code, out, _err = self._run(
            ["dedup", "scan", "--root", str(case), "--dry-run", "--json"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["summary"]["groups"], 0)

    def test_help_lists_the_dry_run_option(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["dedup", "scan", "--help"])
        self.assertIn("--dry-run", out.getvalue())
        self.assertIn("--root", out.getvalue())


class NoDeletionPathTests(unittest.TestCase):
    """Static guards: no execution path for deletion may exist in the sources."""

    def test_dedup_module_has_no_destructive_calls(self) -> None:
        source = Path(dedup.__file__).read_text(encoding="utf-8")
        forbidden = re.compile(
            r"os\.remove\(|\.unlink\(|os\.rmdir\(|shutil\.rmtree\(|os\.rename\(|"
            r"os\.replace\(|send2trash|subprocess\.|robocopy|\.write_text\(|\.write_bytes\("
        )
        for pattern in ("def delete", "def remove", "def purge", "delete_files"):
            self.assertNotIn(pattern, source)
        self.assertEqual(forbidden.findall(source), [])
        self.assertIn('"delete_enabled": False', source)

    def test_cli_has_no_delete_execution_path(self) -> None:
        source = Path(cli.__file__).read_text(encoding="utf-8")
        for token in ("shutil.", "os.remove", "send2trash", "delete_files"):
            self.assertNotIn(token, source)
        self.assertIn("削除の実行は実装していません", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
