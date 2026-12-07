"""j-drive-dedup port tests (TEMP fixtures only; never J:)."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import re
import tempfile
import unittest
import uuid
from pathlib import Path

from backupkit import cli, jdrive, scoring

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-jdrive-tests-"))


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


def run_plan(roots: list[Path], **kwargs) -> dict:
    return jdrive.plan_proposals(
        [str(root) for root in roots], jdrive.ProposalOptions(**kwargs)
    )


class KeeperScoreTests(unittest.TestCase):
    def _weight(self, path: str) -> float:
        return round(scoring.keeper_score(path) - len(path.split("\\")) * 0.1, 4)

    def test_weights_match_the_skill(self) -> None:
        self.assertEqual(self._weight(r"J:\bmpcc\a.braw"), 0.0)
        self.assertEqual(
            self._weight(r"J:\20260311_120610_BMCC6K\a.braw"), 100.0
        )
        self.assertEqual(self._weight(r"J:\mona.dra\Cache\a.dvcc"), 90.0)
        self.assertEqual(self._weight(r"J:\Cam_Backup\a.braw"), 80.0)
        self.assertEqual(self._weight(r"J:\Camera_BU\a.braw"), 75.0)
        self.assertEqual(self._weight(r"J:\p.dra\MediaFiles\a.braw"), 70.0)
        self.assertEqual(self._weight(r"J:\$RECYCLE.BIN\a.braw"), 200.0)

    def test_top_root_label(self) -> None:
        self.assertEqual(scoring.top_root_label(r"J:\0802-0807\a.braw"), "0802-0807")
        self.assertEqual(
            scoring.top_root_label(r"J:\a.braw"), "(ルート直下のファイル)"
        )


class GroupingTests(unittest.TestCase):
    def test_two_pass_grouping_and_proposals(self) -> None:
        case = make_case("proposal")
        data = blob(2_000)
        keeper = write(case / "bmpcc" / "2024" / "CLIP.MP4", data)
        mirror = write(case / "Cam_Backup" / "bmpcc" / "CLIP.MP4", data)
        media = write(case / "mona.dra" / "MediaFiles" / "CLIP.MP4", data)
        cache = write(case / "mona.dra" / "Cache" / "CLIP.MP4", data)

        plan = run_plan([case])
        group = plan["groups"][0]
        self.assertEqual(group["copies"], 4)
        self.assertEqual(group["keeper"], str(keeper))
        self.assertEqual(
            set(group["candidates"]), {str(mirror), str(media), str(cache)}
        )
        rows = [row for row in plan["proposals"] if row["group_id"] == 1]
        self.assertEqual(sum(1 for row in rows if row["action"] == "KEEP"), 1)
        self.assertEqual(
            sum(1 for row in rows if row["action"] == "DELETE_CANDIDATE"), 3
        )
        self.assertEqual(plan["summary"]["dup_bytes"], 3 * 2_000)
        self.assertTrue(plan["safety"]["delete_implemented"])
        self.assertFalse(plan["safety"]["delete_enabled"])
        self.assertEqual(plan["safety"]["write_operations"], [])

    def test_folder_grouping_uses_cumulative_size(self) -> None:
        case = make_case("dirs")
        (case / "a" / "S1").mkdir(parents=True)
        (case / "b" / "S1").mkdir(parents=True)
        (case / "a" / "S1" / "x.bin").write_bytes(b"x" * 10)
        (case / "b" / "S1" / "y.bin").write_bytes(b"y" * 10)
        plan = run_plan([case], include_dirs=True)
        self.assertEqual(len(plan["dir_groups"]), 1)
        group = plan["dir_groups"][0]
        self.assertEqual(group["items"], 1)
        self.assertEqual(group["size"], 10)
        self.assertEqual(len(group["candidates"]), 1)

    def test_keep_overlap_aborts(self) -> None:
        rows = [
            {"action": "KEEP", "path": r"J:\a.braw", "group_id": 1},
            {"action": "DELETE_CANDIDATE", "path": r"J:\b.braw", "group_id": 1},
        ]
        groups = [
            {
                "keeper": r"J:\a.braw",
                "candidates": [r"J:\a.braw", r"J:\b.braw"],
            }
        ]
        with self.assertRaises(jdrive.ProposalError):
            jdrive.validate_keep_delete(rows, groups)

        # Missing KEEP for one group is also fatal.
        with self.assertRaises(jdrive.ProposalError):
            jdrive.validate_keep_delete(
                [{"action": "KEEP", "path": r"J:\a.braw", "group_id": 1}],
                [
                    {"keeper": r"J:\a.braw", "candidates": []},
                    {"keeper": r"J:\c.braw", "candidates": [r"J:\d.braw"]},
                ],
            )


class VerificationTests(unittest.TestCase):
    def test_verify_marks_only_hash_matches_as_safe(self) -> None:
        case = make_case("verify")
        base = blob(80_000)
        variant = bytearray(base)
        variant[40_000:40_050] = blob(50, seed=9)
        keeper = write(case / "a" / "TAKE.braw", base)
        same = write(case / "b" / "TAKE.braw", base)
        different = write(case / "c" / "TAKE.braw", bytes(variant))

        plan = run_plan([case], verify=True)
        summary = plan["summary"]
        self.assertEqual(summary["safe_to_delete"], 1)
        self.assertEqual(summary["safe_to_delete_bytes"], len(base))
        self.assertEqual(summary["hash_mismatch"], 1)
        actions = {row["path"]: row["action"] for row in plan["proposals"]}
        self.assertEqual(actions[str(keeper)], "KEEP")
        self.assertEqual(actions[str(same)], "SAFE_TO_DELETE")
        self.assertEqual(actions[str(different)], "KEEP_HASH_MISMATCH")
        self.assertTrue(plan["verification"]["executed"])
        self.assertEqual(len(plan["verification"]["evidence"]), 2)


class OutputTests(unittest.TestCase):
    def test_output_files_follow_the_skill_format(self) -> None:
        case = make_case("outputs")
        out = TEMP_ROOT / f"out-{uuid.uuid4().hex[:8]}"
        data = blob(1_000)
        write(case / "bmpcc" / "A.MP4", data)
        write(case / "Cam_Backup" / "A.MP4", data)

        plan = run_plan([case], verify=True)
        paths = jdrive.write_outputs(out, plan, top=10)
        self.assertTrue(Path(paths["proposals_csv"]).exists())
        self.assertTrue(Path(paths["file_groups_tsv"]).exists())
        self.assertTrue(Path(paths["dir_groups_tsv"]).exists())
        self.assertTrue(Path(paths["proposals_md"]).exists())
        self.assertTrue(Path(paths["report_md"]).exists())
        self.assertTrue(Path(paths["verification_csv"]).exists())

        with Path(paths["proposals_csv"]).open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual({row["Action"] for row in rows}, {"KEEP", "SAFE_TO_DELETE"})
        self.assertEqual(len(rows), 2)

        tsv = Path(paths["file_groups_tsv"]).read_text(encoding="utf-8")
        lines = tsv.splitlines()
        self.assertTrue(lines[0].startswith("G\t"))
        self.assertTrue(all(line.startswith("M\t") for line in lines[1:4]))

        proposals = Path(paths["proposals_md"]).read_text(encoding="utf-8")
        self.assertIn("実行はしていません", proposals)
        self.assertIn("承認の書式", proposals)
        self.assertIn("SAFE_TO_DELETE", proposals)
        report = Path(paths["report_md"]).read_text(encoding="utf-8")
        self.assertIn("同名＋同サイズは内容一致の保証ではない", report)

    def test_output_dir_guards(self) -> None:
        case = make_case("guard")
        with self.assertRaises(jdrive.ProposalError):
            jdrive.validate_output_dir(case / "out", [str(case)])
        with self.assertRaises(jdrive.ProposalError):
            jdrive.validate_output_dir(r"C:\temp\out", [str(case)])
        safe = TEMP_ROOT / f"safe-{uuid.uuid4().hex[:8]}"
        self.assertEqual(
            jdrive.validate_output_dir(safe, [str(case)]), safe
        )


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_propose_json_requires_dry_run(self) -> None:
        case = make_case("cli")
        write(case / "a" / "X.JPG", b"x" * 100)
        write(case / "b" / "X.JPG", b"x" * 100)
        code, out, _err = self._run(
            ["dedup", "propose", "--root", str(case), "--json"]
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("削除", payload["error"])

    def test_propose_json_and_exit_codes(self) -> None:
        case = make_case("cli-ok")
        write(case / "a" / "X.JPG", b"x" * 100)
        write(case / "b" / "X.JPG", b"x" * 100)
        code, out, err = self._run(
            [
                "dedup",
                "propose",
                "--root",
                str(case),
                "--dry-run",
                "--json",
                "--verify",
                "--no-dirs",
            ]
        )
        self.assertEqual(code, 2, err)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "propose")
        self.assertEqual(payload["summary"]["file_groups"], 1)
        self.assertEqual(payload["summary"]["safe_to_delete"], 1)
        self.assertTrue(payload["safety"]["delete_implemented"])
        self.assertFalse(payload["safety"]["delete_enabled"])

    def test_propose_writes_only_with_out(self) -> None:
        case = make_case("cli-out")
        out_dir = TEMP_ROOT / f"cli-out-{uuid.uuid4().hex[:8]}"
        write(case / "a" / "X.JPG", b"x" * 100)
        write(case / "b" / "X.JPG", b"x" * 100)
        before = sorted(str(path) for path in case.rglob("*") if path.is_file())
        code, _out, _err = self._run(
            [
                "dedup",
                "propose",
                "--root",
                str(case),
                "--dry-run",
                "--out",
                str(out_dir),
                "--json",
            ]
        )
        self.assertEqual(code, 2)
        after = sorted(str(path) for path in case.rglob("*") if path.is_file())
        self.assertEqual(before, after)
        self.assertTrue((out_dir / "keep_delete_proposals.csv").exists())


class NoDeletionPathTests(unittest.TestCase):
    def test_jdrive_module_has_no_destructive_calls(self) -> None:
        source = Path(jdrive.__file__).read_text(encoding="utf-8")
        forbidden = re.compile(
            r"os\.remove\(|\.unlink\(|os\.rmdir\(|shutil\.rmtree\(|os\.rename\(|"
            r"shutil\.move\(|send2trash|subprocess\.|robocopy|\.write_bytes\("
        )
        self.assertEqual(forbidden.findall(source), [])
        for pattern in ("def delete", "def remove", "def purge"):
            self.assertNotIn(pattern, source)
        self.assertIn('"delete_implemented": True', source)
        self.assertIn('"delete_enabled": False', source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
