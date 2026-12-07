"""Metadata / sort-plan tests (TEMP fixtures only)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import struct
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backupkit import cli, media

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="backupkit-media-tests-"))


def make_case(name: str) -> Path:
    path = TEMP_ROOT / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------- fixtures


def _ifd(entries: list[tuple[int, bytes]], start: int, pointer: int | None = None) -> bytes:
    """Build one little-endian TIFF IFD with ASCII values (extra data inline)."""
    body = bytearray(struct.pack("<H", len(entries)))
    extra = bytearray()
    data_start = start + 2 + 12 * len(entries) + 4
    for tag, raw in entries:
        if tag == 0x8769 and pointer is not None:
            body += struct.pack("<HHII", tag, 4, 1, pointer)
            continue
        if len(raw) <= 4:
            body += struct.pack("<HHI", tag, 2, len(raw)) + raw.ljust(4, b"\x00")
        else:
            body += struct.pack("<HHII", tag, 2, len(raw), data_start + len(extra))
            extra += raw
    body += struct.pack("<I", 0)
    return bytes(body) + bytes(extra)


def build_tiff_exif(
    make: str = "SONY",
    model: str = "ILCE-7M3",
    taken: str = "2026:05:03 16:05:24",
) -> bytes:
    """A TIFF block with Make/Model/DateTime and an Exif IFD (DateTimeOriginal)."""
    ifd0_entries = [
        (0x010F, make.encode() + b"\x00"),
        (0x0110, model.encode() + b"\x00"),
        (0x0132, taken.encode() + b"\x00"),
        (0x8769, b""),
    ]
    ifd0_size = 2 + 12 * len(ifd0_entries) + 4
    ifd0_extra = sum(
        len(raw) for tag, raw in ifd0_entries if tag != 0x8769 and len(raw) > 4
    )
    exif_start = 8 + ifd0_size + ifd0_extra
    exif_entries = [(0x9003, taken.encode() + b"\x00")]
    header = b"II" + struct.pack("<H", 42) + struct.pack("<I", 8)
    return header + _ifd(ifd0_entries, 8, pointer=exif_start) + _ifd(exif_entries, exif_start)


def build_jpeg(exif_tiff: bytes) -> bytes:
    payload = b"Exif\x00\x00" + exif_tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    # SOI + APP1 + minimal scan data (parser stops before SOS anyway)
    return b"\xff\xd8" + app1 + b"\xff\xda" + b"\x00\x02" + b"\x00" * 16 + b"\xff\xd9"


def build_mp4(when_utc: datetime) -> bytes:
    epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
    creation = int((when_utc - epoch).total_seconds())
    mvhd_body = (
        b"\x00\x00\x00\x00"
        + struct.pack(">I", creation)
        + struct.pack(">I", 0)
        + struct.pack(">I", 1000)
        + struct.pack(">I", 0)
        + b"\x00" * 80
    )
    mvhd = struct.pack(">I", 8 + len(mvhd_body)) + b"mvhd" + mvhd_body
    moov = struct.pack(">I", 8 + len(mvhd)) + b"moov" + mvhd
    ftyp = struct.pack(">I", 16) + b"ftyp" + b"isom" + b"\x00\x00\x02\x00"
    return ftyp + moov


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def set_mtime(path: Path, iso: str) -> None:
    stamp = datetime.fromisoformat(iso).timestamp()
    os.utime(path, (stamp, stamp))


class ExifTests(unittest.TestCase):
    def test_jpeg_exif_date_and_camera(self) -> None:
        case = make_case("exif-jpeg")
        path = write(case / "IMG_0001.JPG", build_jpeg(build_tiff_exif()))
        info = media.read_metadata(path, path.stat().st_size, path.stat().st_mtime_ns)
        self.assertEqual(info.date, "2026-05-03")
        self.assertEqual(info.taken_at, "2026-05-03T16:05:24")
        self.assertEqual(info.camera, "SONY ILCE-7M3")
        self.assertEqual(info.source, "exif")
        self.assertEqual(info.confidence, "high")

    def test_tiff_raw_uses_same_parser(self) -> None:
        case = make_case("exif-dng")
        tiff = build_tiff_exif(make="Canon", model="Canon EOS R5", taken="2025:12:31 23:59:59")
        path = write(case / "SHOT.DNG", tiff)
        info = media.read_metadata(path, path.stat().st_size, path.stat().st_mtime_ns)
        self.assertEqual(info.date, "2025-12-31")
        self.assertEqual(info.camera, "Canon EOS R5")
        self.assertEqual(info.source, "exif")

    def test_mp4_container_creation_time(self) -> None:
        case = make_case("container")
        when = datetime(2026, 5, 3, 16, 5, 24, tzinfo=timezone.utc)
        path = write(case / "CLIP.MP4", build_mp4(when))
        info = media.read_metadata(path, path.stat().st_size, path.stat().st_mtime_ns)
        self.assertEqual(info.date, "2026-05-03")
        self.assertEqual(info.source, "container")
        self.assertEqual(info.confidence, "high")

    def test_filename_and_mtime_fallbacks(self) -> None:
        case = make_case("fallback")
        named = write(case / "20260503_160524_CLIP.MP4", b"\x00" * 32)
        info = media.read_metadata(named, 32, named.stat().st_mtime_ns)
        self.assertEqual(info.date, "2026-05-03")
        self.assertEqual(info.source, "filename")
        self.assertEqual(info.confidence, "medium")

        plain = write(case / "mystery.bin", b"x" * 10)
        set_mtime(plain, "2024-01-02T03:04:05")
        info = media.read_metadata(plain, 10, plain.stat().st_mtime_ns)
        self.assertEqual(info.date, "2024-01-02")
        self.assertEqual(info.source, "mtime")
        self.assertEqual(info.confidence, "low")

        sentinel = write(case / "old.bin", b"y" * 10)
        set_mtime(sentinel, "1980-01-02T09:00:00")
        info = media.read_metadata(sentinel, 10, sentinel.stat().st_mtime_ns)
        self.assertEqual(info.date, "")
        self.assertEqual(info.source, "unknown")
        self.assertIn("mtime_suspicious", info.detail)


class SortPlanTests(unittest.TestCase):
    def _fixture(self, case: Path) -> None:
        write(case / "bmpcc" / "A.JPG", build_jpeg(build_tiff_exif()))
        write(
            case / "bmpcc" / "B.JPG",
            build_jpeg(build_tiff_exif(make="Apple", model="iPhone 17 Pro Max",
                                       taken="2026:05:03 18:00:00")),
        )
        write(
            case / "gopro" / "GOPR0001.MP4",
            build_mp4(datetime(2026, 5, 4, 10, 0, 0, tzinfo=timezone.utc)),
        )
        notes = write(case / "misc" / "notes.txt", b"hello")
        set_mtime(notes, "1980-01-02T09:00:00")

    def test_plan_groups_by_date_and_camera(self) -> None:
        case = make_case("sort-both")
        self._fixture(case)
        plan = media.build_sort_plan([str(case)])
        folders = {group["folder"] for group in plan["groups"]}
        self.assertIn("2026/2026-05-03/SONY ILCE-7M3", folders)
        self.assertIn("2026/2026-05-03/Apple iPhone 17 Pro Max", folders)
        self.assertIn("2026/2026-05-04/GoPro", folders)
        self.assertIn("_undated/unknown", folders)
        self.assertFalse(plan["safety"]["move_implemented"])
        self.assertEqual(plan["safety"]["write_operations"], [])
        self.assertEqual(plan["summary"]["dated"], 3)
        self.assertEqual(plan["summary"]["undated"], 1)

    def test_plan_by_date_and_camera_axes(self) -> None:
        case = make_case("sort-axes")
        self._fixture(case)
        by_date = media.build_sort_plan([str(case)], media.SortOptions(by="date"))
        self.assertTrue(all(group["folder"].count("/") == 1 for group in by_date["groups"] if not group["folder"].startswith("_undated")))
        by_camera = media.build_sort_plan([str(case)], media.SortOptions(by="camera"))
        self.assertTrue(any(group["folder"] == "SONY ILCE-7M3" for group in by_camera["groups"]))

    def test_plan_reads_nothing_but_metadata_and_does_not_modify(self) -> None:
        case = make_case("sort-nowrite")
        self._fixture(case)
        before = sorted(
            (str(path.relative_to(case)), path.stat().st_size)
            for path in case.rglob("*")
            if path.is_file()
        )
        media.build_sort_plan([str(case)], media.SortOptions(read_metadata=False))
        after = sorted(
            (str(path.relative_to(case)), path.stat().st_size)
            for path in case.rglob("*")
            if path.is_file()
        )
        self.assertEqual(before, after)

    def test_target_folder_rules(self) -> None:
        options = media.SortOptions()
        self.assertEqual(
            media.target_folder("2026-05-03", "BMCC6K", options), "2026/2026-05-03/BMCC6K"
        )
        self.assertEqual(
            media.target_folder("", "iPhone", options), "_undated/iPhone"
        )
        self.assertEqual(
            media.target_folder("", "", media.SortOptions(by="date")), "_undated"
        )
        self.assertEqual(
            media.target_folder(
                "2026-05-03", "A/B:C", media.SortOptions(by="camera")
            ),
            "A_B_C",
        )


class CliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_sort_plan_json(self) -> None:
        case = make_case("cli-sort")
        write(case / "CLIP.JPG", build_jpeg(build_tiff_exif()))
        code, out, err = self._run(
            ["sort", "plan", "--root", str(case), "--json"]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "plan")
        self.assertEqual(payload["summary"]["files"], 1)
        self.assertEqual(payload["summary"]["dated"], 1)
        self.assertFalse(payload["safety"]["move_implemented"])

    def test_c_root_rejected(self) -> None:
        code, out, _err = self._run(["sort", "plan", "--root", r"C:\Users", "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
