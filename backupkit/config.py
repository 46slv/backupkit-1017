"""Configuration loading and path resolution for backupkit.

Configuration is intentionally boring and explicit:
- every path is resolved to an absolute Windows path;
- the tool never creates a config file on its own;
- C: and S: are hard-excluded from sources and destinations.
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import APP_NAME

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOOL_CONFIG_PATH = PROJECT_ROOT / "config.json"

# These are safety invariants, not user preferences. Even if a config tries to
# remove them, backupkit keeps C: (OS) and S: out of every operation.
HARD_EXCLUDED_DRIVES = ("C", "S")

DEFAULT_CONFIG: dict[str, Any] = {
    "schema": "backupkit.config/v1",
    "default_destination": "J:\\",
    "secondary_destinations": ["E:\\Ex-Cam"],
    "destination_subdir": "backupkit",
    "excluded_drives": ["C", "S"],
    "camera_presets": ["FX3", "BMCC6K", "S9", "iPhone17promax"],
    "camera_markers": ["DCIM", "M4ROOT", "PRIVATE", "AVCHD", "XDROOT", "MP_ROOT"],
    "camera_extensions": [
        ".braw", ".r3d", ".mov", ".mp4", ".mxf", ".mts",
        ".arw", ".cr2", ".cr3", ".nef", ".raf", ".dng",
        ".jpg", ".jpeg", ".heic", ".crm", ".rmv",
    ],
    "robocopy_args": ["/E", "/Z", "/R:2", "/W:1", "/NP", "/NFL", "/NDL", "/MT:8"],
    "ui": {"host": "127.0.0.1", "port": 8765},
}

_SAFE_ROBOCOPY = re.compile(
    r"^/(?:E|Z|NP|NFL|NDL|XO|XX|"
    r"R:[0-9]+|W:[0-9]+|MT:[0-9]+|"
    r"COPY:[DATSOU]+|DCOPY:[DAT]+)$",
    re.IGNORECASE,
)
_FORBIDDEN_ROBOCOPY = re.compile(
    r"^/(?:MIR|PURGE|MOV|MOVE|DEL|CREATE|L)$", re.IGNORECASE
)


class ConfigError(RuntimeError):
    """Raised when configuration cannot be read or is unsafe."""


def _absolute(value: str | os.PathLike[str], base: Path) -> str:
    """Expand environment variables and return a canonical absolute path."""
    text = os.path.expandvars(str(value)).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text:
        raise ConfigError("設定に空のパスがあります。")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = base / path
    return str(Path(os.path.abspath(str(path))))


def _drive_letter(value: str) -> str:
    letter = str(value).strip().rstrip(":\\/").upper()
    if len(letter) != 1 or not ("A" <= letter <= "Z"):
        raise ConfigError(f"ドライブ文字が不正です: {value!r}")
    return letter


def _as_str_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{name} は文字列の配列で指定してください。")
    return [v for v in value if v.strip()]


def _safe_robocopy_args(value: Any) -> list[str]:
    args = _as_str_list(value, "robocopy_args")
    if not args:
        raise ConfigError("robocopy_args が空です。")
    for arg in args:
        if _FORBIDDEN_ROBOCOPY.match(arg):
            raise ConfigError(
                f"削除・移動を伴う robocopy オプションは禁止です: {arg}"
            )
        if not _SAFE_ROBOCOPY.match(arg):
            raise ConfigError(
                f"未対応の robocopy オプションです: {arg} "
                "(許可: /E /Z /R:n /W:n /NP /NFL /NDL /MT:n /COPY /DCOPY /XO /XX)"
            )
    if not any(a.upper() == "/E" for a in args):
        args.insert(0, "/E")
    return args


def _candidate_path(explicit: str | None) -> Path | None:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if not path.exists():
            raise ConfigError(f"指定された設定ファイルがありません: {path}")
        return path

    env_path = os.environ.get("BACKUPKIT_CONFIG")
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if not path.exists():
            raise ConfigError(
                f"BACKUPKIT_CONFIG の設定ファイルがありません: {path}"
            )
        return path

    appdata = os.environ.get("APPDATA")
    if appdata:
        roaming = Path(appdata) / APP_NAME / "config.json"
        if roaming.exists():
            return roaming.resolve()

    if TOOL_CONFIG_PATH.exists():
        return TOOL_CONFIG_PATH.resolve()
    return None


@dataclass(frozen=True)
class Config:
    path: str
    default_destination: str
    secondary_destinations: tuple[str, ...]
    destination_subdir: str
    excluded_drives: tuple[str, ...]
    camera_presets: tuple[str, ...]
    camera_markers: tuple[str, ...]
    camera_extensions: tuple[str, ...]
    robocopy_args: tuple[str, ...]
    ui_host: str
    ui_port: int
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def destination_roots(self) -> tuple[str, ...]:
        return (self.default_destination, *self.secondary_destinations)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "default_destination": self.default_destination,
            "secondary_destinations": list(self.secondary_destinations),
            "destination_subdir": self.destination_subdir,
            "excluded_drives": list(self.excluded_drives),
            "camera_presets": list(self.camera_presets),
            "camera_markers": list(self.camera_markers),
            "camera_extensions": list(self.camera_extensions),
            "robocopy_args": list(self.robocopy_args),
            "ui": {"host": self.ui_host, "port": self.ui_port},
        }


def load_config(explicit: str | None = None) -> Config:
    """Load config from an explicit path, env var, APPDATA, or the repo.

    The APPDATA location is read only; backupkit never writes there. This is
    deliberate: the owner asked for no writes to C: while this tool is being
    built and validated. Create the file manually if roaming config is wanted.
    """
    path = _candidate_path(explicit)
    data = copy.deepcopy(DEFAULT_CONFIG)
    if path is not None and path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise ConfigError(f"設定を読めません: {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ConfigError(f"設定 JSON が不正です: {path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError("設定のルートは JSON オブジェクトにしてください。")
        for key, value in loaded.items():
            if key == "ui" and isinstance(value, dict):
                data["ui"].update(value)
            else:
                data[key] = value

    base = path.parent if path is not None else PROJECT_ROOT
    default_destination = _absolute(data.get("default_destination", "J:\\"), base)

    secondary_raw = data.get("secondary_destinations", [])
    secondary = tuple(_absolute(v, base) for v in _as_str_list(
        secondary_raw, "secondary_destinations"
    ))

    subdir = str(data.get("destination_subdir", "backupkit")).strip()
    if (not subdir or subdir in (".", "..") or
            any(ch in subdir for ch in '<>:"/\\|?*')):
        raise ConfigError(
            "destination_subdir は単純なフォルダ名にしてください: "
            f"{subdir!r}"
        )

    excluded = {
        _drive_letter(v) for v in _as_str_list(
            data.get("excluded_drives", []), "excluded_drives"
        )
    }
    excluded.update(HARD_EXCLUDED_DRIVES)

    presets = tuple(dict.fromkeys(
        v.strip() for v in _as_str_list(
            data.get("camera_presets", []), "camera_presets"
        ) if v.strip()
    ))
    markers = tuple(dict.fromkeys(
        v.strip().casefold() for v in _as_str_list(
            data.get("camera_markers", []), "camera_markers"
        ) if v.strip()
    ))
    extensions = []
    for value in _as_str_list(data.get("camera_extensions", []), "camera_extensions"):
        ext = value.strip().lower()
        if not ext:
            continue
        extensions.append(ext if ext.startswith(".") else f".{ext}")
    if not extensions:
        raise ConfigError("camera_extensions が空です。")

    robocopy_args = _safe_robocopy_args(data.get("robocopy_args", []))

    ui = data.get("ui") or {}
    if not isinstance(ui, dict):
        raise ConfigError("ui 設定はオブジェクトにしてください。")
    host = str(ui.get("host", "127.0.0.1")).strip()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ConfigError("UI はローカルホストにのみバインドできます。")
    try:
        port = int(ui.get("port", 8765))
    except (TypeError, ValueError) as exc:
        raise ConfigError("ui.port は整数にしてください。") from exc
    if not 1 <= port <= 65535:
        raise ConfigError("ui.port は 1-65535 にしてください。")

    return Config(
        path=str(path) if path is not None else "(defaults)",
        default_destination=default_destination,
        secondary_destinations=secondary,
        destination_subdir=subdir,
        excluded_drives=tuple(sorted(excluded)),
        camera_presets=presets,
        camera_markers=markers,
        camera_extensions=tuple(extensions),
        robocopy_args=tuple(robocopy_args),
        ui_host=host,
        ui_port=port,
        raw=copy.deepcopy(data),
    )
