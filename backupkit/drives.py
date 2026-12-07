"""Windows volume enumeration and camera detection.

Everything in this module uses ctypes (no third-party packages and no shell).
The storage bus type is read with IOCTL_STORAGE_QUERY_PROPERTY because
GetDriveTypeW reports many USB SSDs/card readers as DRIVE_FIXED. This is the
reason the original tool could not tell an external camera disk from an
internal disk.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import string
from collections import Counter
from dataclasses import dataclass
from typing import Iterable

DRIVE_TYPE_NAMES = {
    0: "不明",
    1: "未接続",
    2: "リムーバブル",
    3: "固定",
    4: "ネットワーク",
    5: "CD-ROM",
    6: "RAM",
}
BUS_TYPE_NAMES = {
    0: "不明",
    1: "SCSI",
    2: "ATAPI",
    3: "ATA",
    4: "IEEE1394",
    5: "SSA",
    6: "Fibre",
    7: "USB",
    8: "RAID",
    9: "iSCSI",
    10: "SAS",
    11: "SATA",
    12: "SD",
    13: "MMC",
    14: "仮想",
    15: "ファイル仮想",
    16: "Storage Spaces",
    17: "NVMe",
    18: "SCM",
    19: "UFS",
}
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6

EXCLUDED_DIR_NAMES = frozenset({"$recycle.bin", "system volume information"})

_IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

if os.name == "nt":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE
    ]
    _k32.CreateFileW.restype = wt.HANDLE
    _k32.DeviceIoControl.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD,
        wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID,
    ]
    _k32.DeviceIoControl.restype = wt.BOOL
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.GetLogicalDrives.restype = wt.DWORD
    _k32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
    _k32.GetDriveTypeW.restype = wt.UINT
    _k32.GetVolumeInformationW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.POINTER(wt.DWORD),
        ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), wt.LPWSTR, wt.DWORD,
    ]
    _k32.GetVolumeInformationW.restype = wt.BOOL
    _k32.GetDiskFreeSpaceExW.argtypes = [
        wt.LPCWSTR, ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong),
    ]
    _k32.GetDiskFreeSpaceExW.restype = wt.BOOL
else:  # pragma: no cover - backupkit is a Windows tool, but keep imports safe.
    _k32 = None


def _bus_type_name(bus_type: int | None) -> str:
    if bus_type is None:
        return "取得不可"
    return BUS_TYPE_NAMES.get(bus_type, f"BusType {bus_type}")


def _read_bus_type(letter: str) -> int | None:
    """Return STORAGE_BUS_TYPE for a volume, or None when unavailable."""
    if _k32 is None:
        return None
    handle = _k32.CreateFileW(
        f"\\\\.\\{letter}:",
        0,  # no read/write access needed for the property query
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        return None
    try:
        query = (ctypes.c_ubyte * 12)()  # StorageDeviceProperty / StandardQuery
        output = (ctypes.c_ubyte * 4096)()
        returned = wt.DWORD(0)
        ok = _k32.DeviceIoControl(
            handle,
            _IOCTL_STORAGE_QUERY_PROPERTY,
            query,
            len(query),
            output,
            len(output),
            ctypes.byref(returned),
            None,
        )
        if not ok or returned.value < 32:
            return None
        # STORAGE_DEVICE_DESCRIPTOR.BusType is at offset 28.
        return int.from_bytes(bytes(output[28:32]), "little")
    except OSError:
        return None
    finally:
        _k32.CloseHandle(handle)


@dataclass(frozen=True)
class Volume:
    letter: str
    root: str
    drive_type: int
    drive_type_name: str
    bus_type: int | None
    bus_type_name: str
    is_usb: bool
    label: str
    serial: str
    filesystem: str
    total_bytes: int
    free_bytes: int

    @property
    def total_gb(self) -> float:
        return round(self.total_bytes / (1024 ** 3), 1)

    @property
    def free_gb(self) -> float:
        return round(self.free_bytes / (1024 ** 3), 1)

    @property
    def used_gb(self) -> float:
        return round(max(0, self.total_bytes - self.free_bytes) / (1024 ** 3), 1)

    def to_dict(self) -> dict:
        return {
            "letter": self.letter,
            "root": self.root,
            "drive_type": self.drive_type,
            "drive_type_name": self.drive_type_name,
            "bus_type": self.bus_type,
            "bus_type_name": self.bus_type_name,
            "is_usb": self.is_usb,
            "label": self.label,
            "serial": self.serial,
            "filesystem": self.filesystem,
            "total_bytes": self.total_bytes,
            "free_bytes": self.free_bytes,
            "total_gb": self.total_gb,
            "free_gb": self.free_gb,
            "used_gb": self.used_gb,
        }


def enumerate_volumes(
    excluded: Iterable[str] = ("C", "S"),
    include_network: bool = True,
) -> list[Volume]:
    """Enumerate mounted volumes with ctypes, excluding C:, S:, etc."""
    if _k32 is None:
        return []
    excluded_set = {str(x).upper().rstrip(":\\/") for x in excluded}
    bitmap = _k32.GetLogicalDrives()
    volumes: list[Volume] = []
    for index, char in enumerate(string.ascii_uppercase):
        if not (bitmap >> index) & 1:
            continue
        if char in excluded_set:
            continue
        root = f"{char}:\\"
        drive_type = int(_k32.GetDriveTypeW(root))
        if drive_type in (0, 1, DRIVE_CDROM, DRIVE_RAMDISK):
            continue
        if drive_type == DRIVE_REMOTE and not include_network:
            continue

        label_buf = ctypes.create_unicode_buffer(261)
        fs_buf = ctypes.create_unicode_buffer(261)
        serial = wt.DWORD(0)
        max_component = wt.DWORD(0)
        flags = wt.DWORD(0)
        info_ok = _k32.GetVolumeInformationW(
            root,
            label_buf,
            len(label_buf),
            ctypes.byref(serial),
            ctypes.byref(max_component),
            ctypes.byref(flags),
            fs_buf,
            len(fs_buf),
        )
        free_available = ctypes.c_ulonglong(0)
        total = ctypes.c_ulonglong(0)
        total_free = ctypes.c_ulonglong(0)
        space_ok = _k32.GetDiskFreeSpaceExW(
            root,
            ctypes.byref(free_available),
            ctypes.byref(total),
            ctypes.byref(total_free),
        )
        bus_type = _read_bus_type(char)
        is_usb = drive_type == DRIVE_REMOVABLE or bus_type == 7
        volumes.append(
            Volume(
                letter=char,
                root=root,
                drive_type=drive_type,
                drive_type_name=DRIVE_TYPE_NAMES.get(drive_type, f"種別 {drive_type}"),
                bus_type=bus_type,
                bus_type_name=_bus_type_name(bus_type),
                is_usb=is_usb,
                label=label_buf.value if info_ok else "",
                serial=f"{serial.value:08X}" if info_ok else "00000000",
                filesystem=fs_buf.value if info_ok else "",
                total_bytes=int(total.value) if space_ok else 0,
                free_bytes=int(free_available.value) if space_ok else 0,
            )
        )
    return volumes


@dataclass(frozen=True)
class CameraInfo:
    is_camera: bool
    folders: tuple[str, ...]
    reasons: tuple[str, ...]
    markers_found: tuple[str, ...]
    extension_hits: dict[str, int]
    sampled_files: int

    def to_dict(self) -> dict:
        return {
            "is_camera": self.is_camera,
            "folders": list(self.folders),
            "reasons": list(self.reasons),
            "markers_found": list(self.markers_found),
            "extension_hits": dict(self.extension_hits),
            "sampled_files": self.sampled_files,
        }


def _list_entries(path: str, max_entries: int = 4000) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return (directories, files) as (name, absolute path) without raising."""
    directories: list[tuple[str, str]] = []
    files: list[tuple[str, str]] = []
    try:
        with os.scandir(path) as scan:
            for count, entry in enumerate(scan):
                if count >= max_entries:
                    break
                try:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append((entry.name, entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        files.append((entry.name, entry.path))
                except OSError:
                    continue
    except OSError:
        return [], []
    return directories, files


def _count_extensions(
    files: Iterable[tuple[str, str]],
    extensions: frozenset[str],
    limit: int,
) -> tuple[Counter[str], int]:
    hits: Counter[str] = Counter()
    sampled = 0
    for name, _path in files:
        if sampled >= limit:
            break
        sampled += 1
        ext = os.path.splitext(name)[1].lower()
        if ext in extensions:
            hits[ext] += 1
    return hits, sampled


def detect_camera(
    volume: Volume,
    presets: Iterable[str],
    markers: Iterable[str],
    extensions: Iterable[str],
    sample_limit: int = 400,
) -> CameraInfo:
    """Detect camera cards/folders without walking the whole volume.

    Rules, in priority order:
    1. DCIM / M4ROOT / PRIVATE / AVCHD / XDROOT / MP_ROOT at the root or one
       level below it -> the marker folder (or its parent) is the scope.
    2. A top-level folder whose name contains a camera preset (FX3, S9, ...).
    3. A high ratio of camera extensions among root files -> the root itself.

    Only root and one level below are inspected, so scanning a 7 TB archive
    stays fast.
    """
    root = volume.root
    marker_set = {str(m).strip().casefold() for m in markers if str(m).strip()}
    preset_list = [str(p).strip().casefold() for p in presets if str(p).strip()]
    ext_set = frozenset(
        (e if str(e).startswith(".") else f".{e}").lower() for e in extensions
    )

    root_dirs, root_files = _list_entries(root)
    root_hits, sampled = _count_extensions(root_files, ext_set, sample_limit)

    candidates: list[str] = []
    reasons: list[str] = []
    markers_found: list[str] = []

    # Marker directories directly under the volume root.
    for name, path in root_dirs:
        if name.casefold() in marker_set:
            candidates.append(path)
            markers_found.append(name)
            reasons.append(f"マーカー {name}")

    # One level below the root: J:\CARD\DCIM style layouts and preset names.
    for name, path in root_dirs:
        name_cf = name.casefold()
        preset_hit = any(p and p in name_cf for p in preset_list)
        if preset_hit:
            candidates.append(path)
            reasons.append(f"プリセット名 {name}")
        child_dirs, _child_files = _list_entries(path, max_entries=2500)
        for child_name, _child_path in child_dirs:
            if child_name.casefold() in marker_set:
                candidates.append(path)
                markers_found.append(f"{name}\\{child_name}")
                reasons.append(f"マーカー {name}\\{child_name}")
                break

    # Root-level loose media (a card whose files sit at the card root).
    root_media = sum(root_hits.values())
    root_ratio = root_media / sampled if sampled else 0.0
    if root_media >= 3 and root_ratio >= 0.5:
        reasons.append(
            f"ルート直下のカメラ拡張子 {root_media}/{sampled}"
        )

    # If markers/presets exist, use those folders; otherwise root loose media
    # means the whole volume is the card.
    folders: list[str] = []
    for path in candidates:
        if path not in folders:
            folders.append(path)
    if not folders and root_media >= 3 and root_ratio >= 0.5:
        folders.append(root)

    # Extension details for marker folders (still bounded).
    ext_hits: Counter[str] = Counter(root_hits)
    for folder in folders:
        if os.path.normcase(folder) == os.path.normcase(root):
            continue
        _dirs, files = _list_entries(folder, max_entries=1200)
        hits, _ = _count_extensions(files, ext_set, 200)
        ext_hits.update(hits)

    folders.sort(key=str.casefold)
    return CameraInfo(
        is_camera=bool(folders),
        folders=tuple(folders),
        reasons=tuple(dict.fromkeys(reasons)),
        markers_found=tuple(dict.fromkeys(markers_found)),
        extension_hits=dict(sorted(ext_hits.items())),
        sampled_files=sampled,
    )
