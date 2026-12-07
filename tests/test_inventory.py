"""Resident inventory + lightweight history tests (TEMP state and fixtures)."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
import uuid
from pathlib import Path

from backupkit import cli, history, inventory

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-inventory-tests-"))


def make_case(name: str) -> Path:
    path = TEMP_ROOT / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def state_dir(case: Path) -> Path:
    return case / "state"


class InventoryTests(unittest.TestCase):
    def test_update_show_and_status_roundtrip(self) -> None:
        case = make_case("roundtrip")
        root = case / "root"
        write(root / "a" / "CLIP.MP4", b"x" * 100)
        write(root / "b" / "CLIP.MP4", b"x" * 100)
        state = state_dir(case)

        result = inventory.update([str(root)], state_dir=state, trigger="manual")
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["roots"], 1)
        record = result["roots"][0]
        self.assertEqual(record["fingerprint"]["file_count"], 2)
        self.assertEqual(record["duplicates"]["groups"], 1)
        self.assertEqual(record["duplicates"]["candidate_files"], 1)
        self.assertEqual(record["duplicates"]["candidate_bytes"], 100)
        self.assertTrue(record["delta"]["added"] >= 2)

        shown = inventory.show(state, root=str(root))
        self.assertEqual(shown["count"], 1)
        self.assertEqual(shown["records"][0]["fingerprint"]["file_count"], 2)
        self.assertEqual(shown["records"][0]["entries"], 2)

        status = inventory.status(state)
        self.assertEqual(len(status["records"]), 1)
        self.assertFalse(status["records"][0]["stale"])
        self.assertEqual(status["due"], [])

        # Editing the recorded root must not change the record until update runs.
        write(root / "c" / "NEW.MP4", b"y" * 50)
        shown_again = inventory.show(state, root=str(root))
        self.assertEqual(shown_again["records"][0]["fingerprint"]["file_count"], 2)

    def test_stale_detection(self) -> None:
        case = make_case("stale")
        root = case / "root"
        write(root / "a.bin", b"a")
        state = state_dir(case)
        inventory.update([str(root)], state_dir=state)
        status = inventory.status(state, interval_hours=-1.0)
        self.assertEqual(len(status["due"]), 1)

    def test_candidate_preview_uses_recorded_entries(self) -> None:
        case = make_case("candidates")
        root = case / "root"
        write(root / "keep" / "A.MP4", b"z" * 64)
        write(root / "Cam_Backup" / "A.MP4", b"z" * 64)
        state = state_dir(case)
        inventory.update([str(root)], state_dir=state)
        preview = inventory.candidate_preview(state, root=str(root))
        self.assertEqual(preview["count"], 1)
        row = preview["candidates"][0]
        self.assertEqual(row["copies"], 2)
        self.assertEqual(row["size"], 64)
        self.assertEqual(row["reclaim_bytes"], 64)
        self.assertTrue(row["keeper"].endswith("A.MP4"))
        self.assertIn("ハッシュ", preview["note"])

    def test_triggers_are_validated(self) -> None:
        case = make_case("triggers")
        root = case / "root"
        write(root / "a.bin", b"a")
        state = state_dir(case)
        for trigger in ("manual", "startup", "interval", "scheduled", "fs-change"):
            result = inventory.update([str(root)], state_dir=state, trigger=trigger)
            self.assertEqual(result["trigger"], trigger)
        with self.assertRaises(inventory.InventoryError):
            inventory.update([str(root)], state_dir=state, trigger="bogus")

    def test_state_dir_guards(self) -> None:
        case = make_case("guards")
        root = case / "root"
        write(root / "a.bin", b"a")
        with self.assertRaises(inventory.InventoryError):
            inventory.resolve_state_dir(r"C:\state", [root])
        with self.assertRaises(inventory.InventoryError):
            inventory.resolve_state_dir(root / "state", [root])
        with self.assertRaises(inventory.InventoryError):
            inventory.resolve_state_dir(r"S:\state", [root])
        allowed = inventory.resolve_state_dir(case / "ok-state", [root])
        self.assertTrue(allowed.is_dir())

    def test_default_state_dir_is_not_c_or_s(self) -> None:
        default = inventory.default_state_dir()
        self.assertNotIn(default.drive[0].upper(), ("C", "S"))

    def test_scanned_root_is_not_written(self) -> None:
        case = make_case("nowrite")
        root = case / "root"
        write(root / "a" / "X.JPG", b"x" * 10)
        write(root / "b" / "X.JPG", b"x" * 10)
        before = sorted(
            (str(path.relative_to(root)), path.stat().st_size)
            for path in root.rglob("*")
            if path.is_file()
        )
        inventory.update([str(root)], state_dir=state_dir(case))
        after = sorted(
            (str(path.relative_to(root)), path.stat().st_size)
            for path in root.rglob("*")
            if path.is_file()
        )
        self.assertEqual(before, after)


class HistoryTests(unittest.TestCase):
    def test_append_diff_and_constant_state_read(self) -> None:
        case = make_case("history")
        root = case / "root"
        write(root / "a.bin", b"a" * 10)
        state = state_dir(case)

        first = inventory.update([str(root)], state_dir=state)
        self.assertEqual(first["roots"][0]["delta"]["added"], 1)

        write(root / "b.bin", b"b" * 20)
        (root / "a.bin").write_bytes(b"a" * 11)
        second = inventory.update([str(root)], state_dir=state)
        delta = second["roots"][0]["delta"]
        self.assertEqual(delta["added"], 1)
        self.assertEqual(delta["changed"], 1)

        changes = history.read_changes(state, limit=10)
        self.assertEqual(len(changes), 2)
        self.assertEqual(changes[0]["added"], 1)
        self.assertEqual(changes[0]["changed"], 1)
        self.assertEqual(changes[0]["trigger"], "manual")

        current = history.read_state(state)
        self.assertEqual(len(current["roots"]), 1)
        entry = next(iter(current["roots"].values()))
        self.assertEqual(entry["records"], 2)
        self.assertGreaterEqual(entry["changed_runs"], 2)
        self.assertTrue(entry["fingerprint"].startswith("sha256:"))

        summary = history.history_summary(state)
        self.assertGreater(summary["bytes"], 0)
        self.assertEqual(summary["records"], 2)

    def test_history_is_append_only_and_bounded(self) -> None:
        case = make_case("append-only")
        root = case / "root"
        write(root / "a.bin", b"a")
        state = state_dir(case)
        inventory.update([str(root)], state_dir=state)
        path = history.changes_path(state)
        size_before = path.stat().st_size
        inventory.update([str(root)], state_dir=state)
        self.assertGreater(path.stat().st_size, size_before)
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        for line in lines:
            record = json.loads(line)
            self.assertNotIn("entries", record, "履歴に全ファイル一覧を入れない")

    def test_diff_entries(self) -> None:
        diff = history.diff_entries(
            {"a": (1, 10), "b": (2, 20)},
            {"a": (1, 11), "c": (3, 30)},
            sample_limit=5,
        )
        self.assertEqual((diff["added"], diff["removed"], diff["changed"]), (1, 1, 1))
        self.assertEqual(diff["sample_added"], ["c"])
        self.assertEqual(diff["sample_removed"], ["b"])
        self.assertEqual(diff["sample_changed"], ["a"])


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_inventory_and_history_cli(self) -> None:
        case = make_case("cli")
        root = case / "root"
        write(root / "a" / "X.JPG", b"x" * 100)
        write(root / "b" / "X.JPG", b"x" * 100)
        state = state_dir(case)

        code, out, err = self._run(
            [
                "inventory", "update", "--root", str(root),
                "--state-dir", str(state), "--trigger", "interval", "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["trigger"], "interval")
        self.assertEqual(payload["roots"][0]["duplicates"]["candidate_files"], 1)

        code, out, _err = self._run(
            ["inventory", "show", "--state-dir", str(state), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["count"], 1)

        code, out, _err = self._run(
            ["inventory", "status", "--state-dir", str(state), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["records"][0]["files"], 2)

        code, out, _err = self._run(
            ["inventory", "candidates", "--state-dir", str(state), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["count"], 1)

        code, out, _err = self._run(
            ["history", "show", "--state-dir", str(state), "--json"]
        )
        self.assertEqual(code, 0)
        changes = json.loads(out)["changes"]
        self.assertEqual(len(changes), 1)

        code, out, _err = self._run(
            ["history", "state", "--state-dir", str(state), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["roots"]), 1)

    def test_status_exit_2_when_stale(self) -> None:
        case = make_case("cli-stale")
        root = case / "root"
        write(root / "a.bin", b"a")
        state = state_dir(case)
        self._run(
            ["inventory", "update", "--root", str(root), "--state-dir", str(state), "--json"]
        )
        code, _out, _err = self._run(
            [
                "inventory", "status", "--state-dir", str(state),
                "--interval-hours", "-1", "--json",
            ]
        )
        self.assertEqual(code, 2)


class NoDestructivePathTests(unittest.TestCase):
    def test_inventory_and_history_modules_do_not_touch_targets(self) -> None:
        pattern = re.compile(
            r"os\.remove\(|(?<!temp)\.unlink\(|os\.rmdir\(|shutil\.rmtree\(|"
            r"os\.rename\(|shutil\.move\(|send2trash|subprocess\.|robocopy"
        )
        for module in (inventory, history):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertEqual(pattern.findall(source), [], module.__name__)
            for name in ("def delete", "def remove", "def move_files"):
                self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
