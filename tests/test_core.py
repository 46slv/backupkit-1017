from __future__ import annotations

import os
import tempfile
import threading
import unittest
import uuid
from dataclasses import replace
from pathlib import Path

from backupkit.config import ConfigError, load_config
from backupkit.drives import Volume
from backupkit.fingerprint import (
    FingerprintError,
    compute_fingerprint,
    fingerprint_key,
)
from backupkit.manifest import (
    backup_dir,
    build_manifest,
    judge_status,
    write_manifest,
    write_state,
)
from backupkit.planner import (
    UnsafePathError,
    build_plan,
    resolve_destination,
    resolve_sources,
    run_plan,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_CONFIG = PROJECT_ROOT / "config.json"
TEST_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-core-tests-"))


def make_dir(name: str) -> Path:
    path = TEST_ROOT / f"{name}-{uuid.uuid4().hex[:10]}"
    path.mkdir(parents=True, exist_ok=False)
    return path


def fake_volume(source: Path) -> Volume:
    drive = source.drive[0]
    return Volume(
        letter=drive,
        root=f"{drive}:\\",
        drive_type=3,
        drive_type_name="固定",
        bus_type=17,
        bus_type_name="NVMe",
        is_usb=False,
        label="TESTLABEL",
        serial="TEST1234",
        filesystem="NTFS",
        total_bytes=123_456_789,
        free_bytes=50_000_000,
    )


class FingerprintTests(unittest.TestCase):
    def test_count_exclusions_and_key_stability(self) -> None:
        base = make_dir("fingerprint")
        (base / "a.jpg").write_bytes(b"a" * 10)
        (base / "sub").mkdir()
        (base / "sub" / "b.mov").write_bytes(b"b" * 20)
        for excluded in ("$RECYCLE.BIN", "System Volume Information"):
            (base / excluded).mkdir()
            (base / excluded / "junk.bin").write_bytes(b"x" * 999)
        os.utime(base / "a.jpg", (1_700_000_000, 1_700_000_000))
        os.utime(base / "sub" / "b.mov", (1_700_000_100, 1_700_000_100))

        volume = fake_volume(base)
        first = compute_fingerprint(volume, [base])
        second = compute_fingerprint(volume, [base])
        self.assertEqual(first.file_count, 2)
        self.assertEqual(first.source_bytes, 30)
        self.assertTrue(first.latest_mtime.startswith("2023-11-14"))
        self.assertTrue(first.key.startswith("sha256:"))
        self.assertEqual(first.key, second.key)
        self.assertEqual(first.volume_serial, "TEST1234")
        self.assertEqual(first.volume_label, "TESTLABEL")
        self.assertEqual(first.total_bytes, 123_456_789)

        (base / "c.dng").write_bytes(b"c" * 5)
        third = compute_fingerprint(volume, [base])
        self.assertEqual(third.file_count, 3)
        self.assertNotEqual(third.key, first.key)

    def test_nested_sources_are_deduplicated(self) -> None:
        base = make_dir("fingerprint-nested")
        child = base / "DCIM"
        child.mkdir()
        (child / "x.jpg").write_bytes(b"x")
        fp = compute_fingerprint(fake_volume(base), [base, child])
        self.assertEqual(fp.file_count, 1)
        self.assertEqual(len(fp.scopes), 1)


class FingerprintWalkerTests(unittest.TestCase):
    def test_scandir_walker_handles_nested_excluded_zero_and_links(self) -> None:
        base = make_dir("fingerprint-walk")
        outside = make_dir("fingerprint-walk-outside")
        (base / "a" / "nested").mkdir(parents=True)
        (base / "a" / "nested" / "keep.bin").write_bytes(b"x" * 10)
        (base / "a" / "empty.bin").write_bytes(b"")
        excluded_dir = base / "System Volume Information"
        excluded_dir.mkdir()
        (excluded_dir / "junk.bin").write_bytes(b"junk")
        secret = outside / "secret.bin"
        secret.write_bytes(b"secret")

        try:
            os.symlink(outside, base / "outside-link", target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        try:
            os.symlink(secret, base / "a" / "outside-file-link")
        except (OSError, NotImplementedError):
            pass

        fp = compute_fingerprint(fake_volume(base), [base])
        self.assertEqual(fp.file_count, 2)  # keep.bin + empty.bin
        self.assertEqual(fp.source_bytes, 10)
        self.assertEqual(fp.scopes[0].file_count, 2)

    def test_compute_fingerprint_observes_cancel_event(self) -> None:
        base = make_dir("fingerprint-cancel")
        (base / "x.bin").write_bytes(b"x")
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(FingerprintError):
            compute_fingerprint(
                fake_volume(base), [base], cancel=cancel
            )


class ManifestTests(unittest.TestCase):
    def test_missing_partial_complete_transitions(self) -> None:
        base = make_dir("manifest")
        source = base / "source"
        source.mkdir()
        (source / "a.jpg").write_bytes(b"a" * 12)
        volume = fake_volume(source)
        fp = compute_fingerprint(volume, [source])
        dest_root = base / "dest"
        dest = backup_dir(dest_root, volume, "backupkit")

        missing = judge_status(dest)
        self.assertEqual(missing["status"], "missing")
        self.assertEqual(missing["verdict"], "未")

        (dest / "files").mkdir(parents=True)
        (dest / "files" / "a.jpg").write_bytes(b"a" * 12)
        partial = judge_status(dest)
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["reason"], "manifest_missing")

        manifest = build_manifest(volume, fp, dest_root, dest, stats={"test": True})
        write_manifest(dest, manifest)
        write_state(dest, "in_progress", message="test")
        in_progress = judge_status(dest, fp)
        self.assertEqual(in_progress["status"], "partial")
        self.assertEqual(in_progress["reason"], "state_in_progress")

        write_state(dest, "complete", message="test")
        complete = judge_status(dest, fp)
        self.assertEqual(complete["status"], "complete")
        self.assertEqual(complete["verdict"], "済")

        changed = replace(
            fp,
            file_count=fp.file_count + 1,
            key=fingerprint_key(
                fp.volume_serial,
                fp.volume_label,
                fp.total_bytes,
                fp.file_count + 1,
                fp.latest_mtime,
            ),
        )
        different = judge_status(dest, changed)
        self.assertEqual(different["status"], "partial")
        self.assertEqual(different["reason"], "fingerprint_changed")

    def test_safe_label_and_backup_dir(self) -> None:
        volume = Volume(
            letter="I", root="I:\\", drive_type=3, drive_type_name="固定",
            bus_type=7, bus_type_name="USB", is_usb=True, label="A/B:C",
            serial="32B517F2", filesystem="exFAT", total_bytes=1, free_bytes=0,
        )
        path = backup_dir(Path("J:\\"), volume, "backupkit")
        self.assertEqual(path.name, "32B517F2_A_B_C")


class ConfigSafetyTests(unittest.TestCase):
    def test_config_paths_absolute_and_hard_exclusions(self) -> None:
        base = make_dir("config")
        cfg_path = base / "config.json"
        cfg_path.write_text(
            '{"default_destination": "J:\\\\", '
            '"secondary_destinations": ["Ex-Cam"], '
            '"excluded_drives": ["D"], '
            '"robocopy_args": ["/E", "/Z"]}',
            encoding="utf-8",
        )
        config = load_config(str(cfg_path))
        self.assertEqual(config.path, str(cfg_path.resolve()))
        self.assertTrue(Path(config.secondary_destinations[0]).is_absolute())
        self.assertEqual(
            Path(config.secondary_destinations[0]),
            (base / "Ex-Cam").resolve(),
        )
        self.assertIn("C", config.excluded_drives)
        self.assertIn("S", config.excluded_drives)
        self.assertIn("D", config.excluded_drives)

    def test_destructive_robocopy_option_is_rejected(self) -> None:
        base = make_dir("config-bad")
        cfg_path = base / "config.json"
        cfg_path.write_text(
            '{"default_destination": "J:\\\\", "robocopy_args": ["/MIR"]}',
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(str(cfg_path))

    def test_cannot_use_c_or_s_as_destination(self) -> None:
        config = load_config(str(PROJECT_CONFIG))
        with self.assertRaises(UnsafePathError):
            resolve_destination(config, "C:\\backupkit-test")
        with self.assertRaises(UnsafePathError):
            resolve_destination(config, "S:\\backupkit-test")


class EndToEndTests(unittest.TestCase):
    def test_plan_dry_run_and_actual_copy_in_temp(self) -> None:
        base = make_dir("e2e")
        source = base / "src"
        (source / "DCIM" / "100CANON").mkdir(parents=True)
        (source / "DCIM" / "100CANON" / "IMG_0001.JPG").write_bytes(b"jpeg" * 100)
        (source / "DCIM" / "100CANON" / "CLIP.MP4").write_bytes(b"mp4" * 200)
        dest_root = base / "dest"
        volume = fake_volume(source)
        config = load_config(str(PROJECT_CONFIG))

        selection = resolve_sources([volume], config, sources=[str(source)])
        plan = build_plan(selection, dest_root, config)
        self.assertEqual(plan.action, "create")
        self.assertEqual(plan.exit_code, 2)
        self.assertFalse(plan.dest_dir.exists(), "plan must not create the destination")
        self.assertEqual(plan.fingerprint.file_count, 2)
        self.assertEqual(len(plan.items), 1)
        self.assertTrue(plan.items[0].target.endswith(str(Path("files") / "src")) or
                        Path(plan.items[0].target).name == "src")

        dry = run_plan(plan, config, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["commands"])
        self.assertFalse(plan.dest_dir.exists(), "dry-run must not create the destination")

        result = run_plan(plan, config, dry_run=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["status_after"]["status"], "complete")
        manifest_path = Path(result["manifest_path"])
        self.assertTrue(manifest_path.exists())
        payload = Path(plan.items[0].target) / "DCIM" / "100CANON" / "IMG_0001.JPG"
        self.assertTrue(payload.exists(), payload)
        self.assertEqual(payload.read_bytes(), b"jpeg" * 100)

        selection2 = resolve_sources([volume], config, sources=[str(source)])
        plan2 = build_plan(selection2, dest_root, config)
        self.assertEqual(plan2.action, "skip")
        self.assertEqual(plan2.exit_code, 0)
        self.assertEqual(plan2.status["status"], "complete")
        self.assertEqual(judge_status(plan2.dest_dir, plan2.fingerprint)["verdict"], "済")


if __name__ == "__main__":
    unittest.main(verbosity=2)
