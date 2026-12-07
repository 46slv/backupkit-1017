"""Local desktop UI (tkinter/ttk) for backupkit.

Purpose: see the connected volumes, pick the camera sources, and run the
backup (Operate). Structure stays stable: overview (接続ボリューム) on the
left, selection and plan summary on the right, detail (差分プラン / 重複検出 /
振り分け案 / アクティビティ) in the lower pane.

Native ttk widgets are used on purpose: focus, keyboard traversal, selection,
and screen-reader behaviour stay the platform default instead of being
re-implemented visually. No third-party dependency is required.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Any, Callable

from . import IDENTITY, __version__
from . import config as config_module
from . import dedup, media, service
from .config import Config
from .planner import BackupError

APP_TITLE = f"backupkit {IDENTITY} - カメラ素材の指紋バックアップ"

STATUS_TEXT = {
    "complete": "済",
    "partial": "部分",
    "missing": "未",
    "unknown": "不明",
}

# Same wording as the accepted Web UI (web/app.js) plus the reason codes that
# the manifest layer can also return.
REASON_JA = {
    "backup_dir_missing": "保存先がまだありません",
    "backup_dir_empty": "保存先が空です",
    "destination_unreadable": "保存先を読めません",
    "fingerprint_match": "前回の指紋と一致",
    "fingerprint_changed": "前回の指紋から差分あり",
    "manifest_missing": "マニフェストなし（中断/部分）",
    "manifest_unreadable": "マニフェストを読めません",
    "manifest_invalid_json": "マニフェスト JSON が不正",
    "manifest_not_object": "マニフェスト形式が不明",
    "manifest_schema_mismatch": "マニフェスト形式が不明",
    "manifest_not_complete": "マニフェストが未完了",
    "payload_missing": "files フォルダがありません",
    "state_in_progress": "コピー中（中断の可能性）",
    "state_failed": "前回のコピーが失敗",
    "stored_fingerprint_invalid": "保存済み指紋が不正",
    "current_fingerprint_not_computed": "指紋は未計算（再スキャンで判定）",
    "destination_unavailable": "保存先ドライブが未接続",
}


# ---------------------------------------------------------------- formatting


def safe_status(status: Any) -> str:
    text = str(status or "")
    return text if text in STATUS_TEXT else "unknown"


def fmt_bytes(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number != number or number < 0:  # NaN or negative
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while number >= 1024 and index < len(units) - 1:
        number /= 1024
        index += 1
    if index == 0:
        return f"{int(number):,} B"
    return f"{number:,.1f} {units[index]}"


def fmt_count(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


def fmt_gb(value: Any) -> str:
    try:
        return f"{float(value):,.1f} GB"
    except (TypeError, ValueError):
        return "— GB"


def fmt_date(iso: Any) -> str:
    if not iso:
        return "—"
    text = str(iso).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).astimezone().strftime("%Y/%m/%d %H:%M")
    except ValueError:
        return str(iso)


def mask_serial(serial: Any) -> str:
    text = str(serial or "")
    if not text:
        return "—"
    if len(text) <= 4:
        return text
    return text[:4] + "••••"


def translate_reason(reason: Any) -> str:
    if not reason:
        return ""
    text = str(reason)
    if text.startswith("state_"):
        return REASON_JA.get(text, "状態ファイルが未完了")
    base, _, detail = text.partition(": ")
    if base in REASON_JA:
        label = REASON_JA[base]
        return f"{label}（{detail}）" if detail else label
    return text


def quote_command(parts: list[Any]) -> str:
    return " ".join(f'"{part}"' if " " in str(part) else str(part) for part in parts)


def volume_columns(volume: dict[str, Any]) -> tuple[str, str, str, str, str, str, str]:
    """Treeview row: ドライブ / ラベル / BUS / カメラ / 合計 / 空き / 判定."""
    bus = "USB" if volume.get("is_usb") else (volume.get("bus_type_name") or "—")
    camera = "カメラ" if (volume.get("camera") or {}).get("is_camera") else ""
    verdict = (volume.get("backup") or {}).get("verdict") or STATUS_TEXT["unknown"]
    return (
        f"{volume.get('letter', '?')}:",
        volume.get("label") or "(no label)",
        bus,
        camera,
        fmt_gb(volume.get("total_gb")),
        fmt_gb(volume.get("free_gb")),
        verdict,
    )


def plan_summary(plan: dict[str, Any] | None) -> dict[str, str]:
    """Metric block text; empty state mirrors the accepted Web UI wording."""
    if not plan:
        return {
            "verdict": "—",
            "reason": "プラン未作成",
            "action": "—",
            "action_sub": "plan で確認",
            "files": "—",
            "folders": "0 フォルダ",
            "bytes": "—",
            "latest": "最新 mtime: —",
        }
    destination = plan.get("destination") or {}
    totals = plan.get("totals") or {}
    fingerprint = plan.get("fingerprint") or {}
    items = plan.get("items") or []
    action = plan.get("action")
    return {
        "verdict": destination.get("verdict") or STATUS_TEXT["unknown"],
        "reason": translate_reason(destination.get("reason")) or "—",
        "action": plan.get("action_ja") or action or "—",
        "action_sub": "コピー不要" if action == "skip" else f"plan 終了コード {plan.get('exit_code')}",
        "files": fmt_count(totals.get("file_count")),
        "folders": f"{len(items)} フォルダ",
        "bytes": fmt_bytes(totals.get("bytes")),
        "latest": f"最新 mtime: {fmt_date(fingerprint.get('latest_mtime'))}",
    }


DEDUP_KIND_JA = dedup.KIND_JA
DEDUP_STATUS_JA = dedup.STATUS_JA
DEDUP_ROLE_JA = dedup.ROLE_JA
DEDUP_RISK_JA = dedup.RISK_JA
DEDUP_UI_MAX_GROUPS = 200

DEDUP_STATUS_TAGS = {
    "verified": "verified",
    "split": "split",
    "mismatch": "mismatch",
    "unverified": "unverified",
}

DEDUP_STATUS_FILTERS = ("すべて", "内容一致", "一部のみ一致", "内容不一致", "要確認")
DEDUP_SEARCH_PLACEHOLDER = "名前で絞り込み…"
SORT_AXIS_JA = ("撮影日 + カメラ", "撮影日のみ", "カメラのみ")
SORT_AXIS_TO_MEDIA = {
    "撮影日 + カメラ": "date-camera",
    "撮影日のみ": "date",
    "カメラのみ": "camera",
}
CAPACITY_COLORS = {
    "normal": "#2da44e",
    "warning": "#bf8700",
    "danger": "#cf222e",
    "unknown": "#d0d7de",
}
HARD_EXCLUDED_UI_DRIVES = frozenset({"C", "S"})
UI_STATE_RELATIVE = Path(".state") / "ui-state.json"
UI_STATE_PATH = config_module.PROJECT_ROOT / UI_STATE_RELATIVE
_SORT_DATE_RE = re.compile(r"((?:19|20)\d{2}[-/]\d{2}[-/]\d{2})")


def capacity_metrics(total_gb: Any, free_gb: Any) -> tuple[float, str, str]:
    """Return (used ratio, percent label, level) for the capacity bar."""
    try:
        total = float(total_gb)
        free = float(free_gb)
    except (TypeError, ValueError):
        return 0.0, "—", "unknown"
    if total != total or free != free or total <= 0 or free < 0:
        return 0.0, "—", "unknown"
    used = max(0.0, min(1.0, 1.0 - (free / total)))
    text = f"{used * 100:.0f}%"
    if used < 0.75:
        level = "normal"
    elif used <= 0.90:
        level = "warning"
    else:
        level = "danger"
    return used, text, level


def filter_dedup_groups(
    groups: Any, status_filter: Any = "すべて", query: Any = ""
) -> list[dict[str, Any]]:
    """Filter dedup groups by display status and a case-insensitive name query."""
    if not isinstance(groups, list):
        return []
    selected = str(status_filter or "すべて").strip()
    wanted = ""
    review_only = False
    if selected in ("要確認", "review"):
        review_only = True
    elif selected in DEDUP_STATUS_JA.values():
        wanted = next(
            (key for key, value in DEDUP_STATUS_JA.items() if value == selected), ""
        )
    elif selected in DEDUP_STATUS_JA:
        wanted = selected
    needle = "" if str(query or "").strip() == DEDUP_SEARCH_PLACEHOLDER else str(query or "").strip().casefold()

    result: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if review_only and not group.get("review_required"):
            continue
        if wanted and str(group.get("status") or "") != wanted:
            continue
        if needle and needle not in str(group.get("name") or "").casefold():
            continue
        result.append(group)
    return result


def _sort_camera_text(value: Any) -> str:
    if isinstance(value, dict):
        names = [str(name) for name in value if str(name).strip()]
        return " / ".join(names)
    if isinstance(value, (list, tuple, set)):
        names = [str(name) for name in value if str(name).strip()]
        return " / ".join(names)
    return str(value or "").strip()


def _sort_date_from_folder(folder: str) -> str:
    match = _SORT_DATE_RE.search(folder.replace("\\", "/"))
    return match.group(1) if match else ""


def _sort_folder_for_file(item: dict[str, Any], by: str) -> str:
    folder = str(
        item.get("folder") or item.get("target_folder") or item.get("target") or ""
    ).strip()
    if folder:
        return folder
    date = str(item.get("date") or "").strip()
    camera = str(item.get("camera") or "").strip()
    media_by = {"date-camera": "both", "both": "both", "date": "date", "camera": "camera"}.get(
        by, "both"
    )
    return media.target_folder(date, camera, media.SortOptions(by=media_by))


def sort_group_rows(payload: dict[str, Any] | None) -> list[tuple[str, str, str, str, str]]:
    """Turn a sort-plan payload into display rows (folder, count, size, camera, date)."""
    if not isinstance(payload, dict):
        return []

    raw_groups = payload.get("groups")
    rows: list[tuple[str, str, str, str, str]] = []
    if isinstance(raw_groups, list) and raw_groups:
        for group in raw_groups:
            if not isinstance(group, dict):
                continue
            folder = str(
                group.get("folder") or group.get("target_folder") or group.get("target") or ""
            ).strip()
            count = group.get("files", group.get("file_count", group.get("count", 0)))
            if isinstance(count, (list, tuple, set)):
                count = len(count)
            size = group.get("bytes", group.get("size", 0))
            cameras = _sort_camera_text(group.get("cameras") or group.get("camera"))
            date = str(group.get("date") or _sort_date_from_folder(folder)).strip()
            rows.append(
                (
                    folder or "—",
                    fmt_count(count),
                    fmt_bytes(size),
                    cameras or "—",
                    date or "—",
                )
            )
        return rows

    files = payload.get("files")
    if not isinstance(files, list):
        return []
    options = payload.get("options") or {}
    by = str(options.get("by") or "date-camera")
    buckets: dict[str, dict[str, Any]] = {}
    for item in files:
        if not isinstance(item, dict):
            continue
        folder = _sort_folder_for_file(item, by)
        bucket = buckets.setdefault(
            folder, {"files": 0, "bytes": 0, "cameras": [], "date": ""}
        )
        bucket["files"] += 1
        try:
            bucket["bytes"] += int(item.get("size") or 0)
        except (TypeError, ValueError):
            pass
        camera = str(item.get("camera") or "(unknown)")
        if camera not in bucket["cameras"]:
            bucket["cameras"].append(camera)
        date = str(item.get("date") or _sort_date_from_folder(folder)).strip()
        if date and not bucket["date"]:
            bucket["date"] = date
    for folder, bucket in sorted(
        buckets.items(), key=lambda item: (-item[1]["bytes"], item[0])
    ):
        rows.append(
            (
                folder or "—",
                fmt_count(bucket["files"]),
                fmt_bytes(bucket["bytes"]),
                " / ".join(bucket["cameras"]) or "—",
                bucket["date"] or "—",
            )
        )
    return rows


def load_ui_state(path: Path) -> dict[str, Any]:
    """Read persisted UI state; a missing or corrupt file is an empty state."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_ui_state(path: Path, state: dict[str, Any]) -> None:
    """Write UI state as UTF-8 JSON, creating the state folder when needed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _path_drive_letter(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return text[0].upper()
    if text.startswith(("\\\\", "//")):
        match = re.search(r"[\\/]([A-Za-z]):", text)
        if match:
            return match.group(1).upper()
    return ""


def _path_key(value: Any) -> str:
    return os.path.normcase(os.path.normpath(str(value or "").strip()))


def _default_ui_state_path() -> Path | None:
    path = Path(config_module.PROJECT_ROOT) / UI_STATE_RELATIVE
    if _path_drive_letter(path) in HARD_EXCLUDED_UI_DRIVES:
        return None
    return path


def dedup_group_columns(group: dict[str, Any]) -> tuple[str, str, str, str, str, str, str]:
    """Group row: ID / 区分 / 名前 / 1個のサイズ / コピー / 余分 / 判定."""
    status = DEDUP_STATUS_JA.get(str(group.get("status") or ""), "未照合")
    if group.get("review_required"):
        status += "・要確認"
    return (
        str(group.get("id") or ""),
        DEDUP_KIND_JA.get(str(group.get("kind") or ""), str(group.get("kind") or "")),
        str(group.get("name") or ""),
        fmt_bytes(group.get("size")),
        fmt_count(group.get("copies")),
        fmt_bytes(group.get("reclaim_bytes")),
        status,
    )


def dedup_member_columns(member: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Member row: 役割 / パス / サイズ / リスク / ハッシュ."""
    role = DEDUP_ROLE_JA.get(str(member.get("role") or ""), "別内容")
    risk = " / ".join(
        DEDUP_RISK_JA.get(str(code), str(code)) for code in (member.get("risk") or [])
    )
    return (
        role,
        str(member.get("path") or ""),
        fmt_bytes(member.get("size")),
        risk or "—",
        str(member.get("hash") or "—"),
    )


def dedup_summary_text(payload: dict[str, Any] | None) -> str:
    """One-line summary; empty state makes the no-deletion rule explicit."""
    if not payload:
        return "未実行。対象は選択中のドライブ（チェック中のフォルダ）。削除は行いません。"
    summary = payload.get("summary") or {}
    return (
        f"グループ {fmt_count(summary.get('groups'))} / "
        f"削除候補 {fmt_count(summary.get('candidate_files'))} ファイル / "
        f"余分 {fmt_bytes(summary.get('candidate_bytes'))} / "
        f"フルハッシュ {fmt_count(summary.get('hashed_files'))} 件 "
        f"{fmt_bytes(summary.get('hashed_bytes'))} / "
        f"要確認 {fmt_count(summary.get('review_required_groups'))} グループ"
    )


def dedup_scope_text(roots: list[str] | tuple[str, ...] | None) -> str:
    items = [str(item) for item in (roots or []) if str(item).strip()]
    if not items:
        return "対象: ドライブ未選択"
    return "対象: " + " / ".join(items)


def enable_dpi_awareness() -> None:
    """Ask Windows for crisp text on scaled displays (no-op elsewhere)."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001 - older Windows or non-Windows
        pass


# ----------------------------------------------------------------------- app


class BackupkitApp:
    def __init__(self, root: tk.Tk, config: Config) -> None:
        self.root = root
        self.config = config
        self.dest = config.default_destination
        self.volumes: list[dict[str, Any]] = []
        self.selected_letter: str | None = None
        self.folders: list[str] = []
        self.folder_vars: dict[str, tk.BooleanVar] = {}
        self.plan: dict[str, Any] | None = None
        self.dedup: dict[str, Any] | None = None
        self.sort_plan: dict[str, Any] | None = None
        self.busy = False
        self._queue: queue.Queue[tuple[str, str, str, Any]] = queue.Queue()
        self._confirm_answer = False
        self._cancel_event = threading.Event()
        self._job_kind = ""
        self._job_label = ""
        self._selected_member_paths: dict[str, str] = {}
        self._capacity_ratio = 0.0
        self._capacity_level = "unknown"
        self._state_path = _default_ui_state_path()
        self._ui_state = load_ui_state(self._state_path) if self._state_path else {}

        self._setup_fonts()
        self._setup_window()
        self._build_menu()
        self._build_layout()
        self._bind_keys()
        self.root.after(80, self._place_sashes)
        self.root.after(80, self._poll_queue)
        self.root.after(60, self.scan)

    # -- appearance -----------------------------------------------------

    def _setup_fonts(self) -> None:
        families = {str(name).casefold(): str(name) for name in tkfont.families(self.root)}
        base = tkfont.nametofont("TkDefaultFont")
        fallback_ui = base.actual("family") or "TkDefaultFont"
        self.ui_font_family = next(
            (families[item.casefold()] for item in ("Yu Gothic UI", "Meiryo UI", "Segoe UI")
             if item.casefold() in families),
            fallback_ui,
        )
        base.configure(family=self.ui_font_family)

        fixed = tkfont.nametofont("TkFixedFont")
        fallback_mono = fixed.actual("family") or "TkFixedFont"
        self.mono_font_family = next(
            (families[item.casefold()] for item in ("Cascadia Mono", "Consolas")
             if item.casefold() in families),
            fallback_mono,
        )

        self.char_width = max(6, base.measure("0"))
        self.jp_width = max(9, base.measure("済"))
        self.line_height = max(12, base.metrics("linespace"))

        self.title_font = base.copy()
        self.title_font.configure(size=max(11, base.cget("size") + 3), weight="bold")
        self.section_font = base.copy()
        self.section_font.configure(size=max(10, base.cget("size") + 1), weight="bold")
        self.value_font = base.copy()
        self.value_font.configure(size=max(10, base.cget("size") + 1), weight="bold")
        self.muted_font = base.copy()
        self.heading_font = base.copy()
        self.heading_font.configure(weight="bold")
        self.mono_font = fixed.copy()
        self.mono_font.configure(
            family=self.mono_font_family, size=max(9, base.cget("size") - 1)
        )

    def _setup_window(self) -> None:
        self.root.title(APP_TITLE)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()

        def saved_int(key: str, fallback: int) -> int:
            try:
                return int(self._ui_state.get(key, fallback))
            except (TypeError, ValueError):
                return fallback

        default_width = min(self._px(184), int(screen_w * 0.92))
        default_height = min(self._px(118), int(screen_h * 0.86))
        min_width, min_height = self._px(120), self._px(86)
        width = max(min_width, min(saved_int("width", default_width), screen_w))
        height = max(min_height, min(saved_int("height", default_height), screen_h))
        self.root.minsize(min_width, min_height)
        left = min(max(0, saved_int("x", (screen_w - width) // 2)), max(0, screen_w - width))
        top = min(max(0, saved_int("y", (screen_h - height) // 4)), max(0, screen_h - height))
        self.root.geometry(f"{width}x{height}+{left}+{top}")
        self.root.report_callback_exception = self._report_exception
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _px(self, units: float) -> int:
        """Scale a half-width-character count with the active DPI."""
        return int(units * self.char_width)

    def _jpw(self, chars: float) -> int:
        """Scale a full-width (Japanese) character count with the active DPI."""
        return int(chars * self.jp_width + 4)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        self.style = style
        style.configure(
            "Treeview",
            rowheight=int(self.line_height * 1.85),
            background="#ffffff",
            fieldbackground="#ffffff",
            foreground="#24292f",
        )
        style.configure("Treeview.Heading", font=self.heading_font, foreground="#24292f")
        style.map(
            "Treeview",
            background=[("selected", "#0969da")],
            foreground=[("selected", "#ffffff")],
        )
        style.configure("Muted.TLabel", foreground="#57606a")
        style.configure("Danger.TLabel", foreground="#b42318")
        style.configure("Error.TLabel", foreground="#b42318")
        style.configure("Title.TLabel", font=self.title_font)
        style.configure("Section.TLabel", font=self.section_font)
        style.configure("Value.TLabel", font=self.value_font)

    def _configure_tree_stripes(self, tree: ttk.Treeview) -> None:
        """Calm, readable alternating rows shared by every data table."""
        tree.tag_configure("even", background="#ffffff")
        tree.tag_configure("odd", background="#f6f8fa")

    # -- menu -----------------------------------------------------------

    def _build_menu(self) -> None:
        menubar = tk.Menu(self.root)

        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="終了", command=self.on_close)
        menubar.add_cascade(label="ファイル", menu=file_menu)

        view_menu = tk.Menu(menubar, tearoff=False)
        view_menu.add_command(label="再スキャン", accelerator="F5", command=self.scan)
        menubar.add_cascade(label="表示", menu=view_menu)

        action_menu = tk.Menu(menubar, tearoff=False)
        action_menu.add_command(label="プラン作成", accelerator="Ctrl+P", command=self.make_plan)
        action_menu.add_command(label="ドライラン", accelerator="Ctrl+D", command=self.dry_run)
        action_menu.add_command(
            label="バックアップ実行", accelerator="Ctrl+Enter", command=self.open_confirm
        )
        action_menu.add_separator()
        action_menu.add_command(
            label="重複を検出（表示のみ）",
            accelerator="Ctrl+Shift+D",
            command=self.dedup_scan,
        )
        action_menu.add_command(label="保存先を既定に戻す", command=self.use_default_destination)
        menubar.add_cascade(label="操作", menu=action_menu)

        help_menu = tk.Menu(menubar, tearoff=False)
        help_menu.add_command(label="このアプリについて", command=self.show_about)
        menubar.add_cascade(label="ヘルプ", menu=help_menu)

        self.root.configure(menu=menubar)

    # -- layout ---------------------------------------------------------

    def _build_layout(self) -> None:
        self._setup_style()
        outer = ttk.Frame(self.root, padding=(self._gap(), self._gap(), self._gap(), 0))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)

        self.main_panes = ttk.PanedWindow(outer, orient="horizontal")
        self.main_panes.grid(row=0, column=0, sticky="nsew")

        left = ttk.Frame(self.main_panes, padding=(0, 0, self._gap(), 0))
        right = ttk.Frame(self.main_panes)
        self.main_panes.add(left, weight=2)
        self.main_panes.add(right, weight=3)

        self._build_volumes(left)
        self._build_right(right)
        self._build_statusbar(outer)
        self.render_metrics(None)
        self.render_source()
        self.render_dest_info()
        self.update_buttons()

    def _gap(self) -> int:
        return max(6, self._px(1))

    def _build_volumes(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)

        head = ttk.Frame(parent)
        head.grid(row=0, column=0, sticky="ew", pady=(0, self._px(1)))
        head.columnconfigure(0, weight=1)
        ttk.Label(head, text="接続ボリューム", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.scan_btn = ttk.Button(head, text="再スキャン", command=self.scan)
        self.scan_btn.grid(row=0, column=1, sticky="e")

        ttk.Label(
            parent,
            text="C: と S: は常に対象外。USB 判定は DriveType ではなく BusType を併用します。",
            style="Muted.TLabel",
            wraplength=self._px(52),
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, self._px(1)))

        tree_wrap = ttk.Frame(parent)
        tree_wrap.grid(row=2, column=0, sticky="nsew")
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        columns = ("drive", "label", "bus", "camera", "total", "free", "verdict")
        self.volume_tree = ttk.Treeview(
            tree_wrap, columns=columns, show="headings", selectmode="browse"
        )
        headings = {
            "drive": ("ドライブ", 3.8),
            "label": ("ラベル", 8.5),
            "bus": ("BUS", 5.2),
            "camera": ("カメラ", 4.0),
            "total": ("合計", 6.8),
            "free": ("空き", 6.8),
            "verdict": ("判定", 3.8),
        }
        for name, (title, width) in headings.items():
            self.volume_tree.heading(name, text=title)
            self.volume_tree.column(
                name,
                width=self._jpw(width),
                minwidth=self._jpw(width),
                stretch=name == "label",
                anchor="w" if name in ("drive", "label", "bus", "camera") else "e",
            )
        self.volume_tree.tag_configure("complete", foreground="#1a7f37")
        self.volume_tree.tag_configure("partial", foreground="#9a6700")
        self.volume_tree.tag_configure("missing", foreground="#57606a")
        self.volume_tree.tag_configure("unknown", foreground="#6e7781")
        self._configure_tree_stripes(self.volume_tree)
        self.volume_tree.grid(row=0, column=0, sticky="nsew")
        self.volume_tree.bind("<<TreeviewSelect>>", self._on_volume_select)
        self.volume_tree.bind("<Return>", lambda _event: self.make_plan())

        vbar = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.volume_tree.yview)
        hbar = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.volume_tree.xview)
        self.volume_vbar = vbar
        self.volume_hbar = hbar
        self.volume_tree.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")

        self.volume_message = ttk.Label(
            parent, text="", style="Muted.TLabel", wraplength=self._px(50), justify="left"
        )
        self.volume_message.grid(row=3, column=0, columnspan=2, sticky="w", pady=(self._px(1), 0))

    def _build_right(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        self.right_panes = ttk.PanedWindow(parent, orient="vertical")
        self.right_panes.grid(row=0, column=0, sticky="nsew")

        workspace = ttk.Frame(self.right_panes, padding=(0, 0, 0, self._gap()))
        detail = ttk.Frame(self.right_panes)
        self.right_panes.add(workspace, weight=3)
        self.right_panes.add(detail, weight=2)

        self._build_workspace(workspace)
        self._build_detail(detail)

    def _build_workspace(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)

        # 保存先
        self.dest_box = dest_box = ttk.Frame(parent)
        dest_box.grid(row=0, column=0, sticky="ew")
        dest_box.columnconfigure(1, weight=1)
        ttk.Label(dest_box, text="保存先", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, self._px(1))
        )
        self.dest_var = tk.StringVar(value=self.dest)
        self.dest_combo = ttk.Combobox(
            dest_box,
            textvariable=self.dest_var,
            values=list(self.config.destination_roots),
            state="normal",
        )
        self.dest_combo.grid(row=0, column=1, sticky="ew")
        self.dest_combo.bind("<Return>", lambda _event: self.apply_destination())
        self.browse_dest_btn = ttk.Button(
            dest_box, text="参照…", command=self.browse_destination
        )
        self.browse_dest_btn.grid(row=0, column=2, padx=(self._px(1), 0))
        self.open_dest_btn = ttk.Button(
            dest_box, text="開く", command=self.open_destination
        )
        self.open_dest_btn.grid(row=0, column=3, padx=(self._px(0.5), 0))
        self.apply_btn = ttk.Button(dest_box, text="適用", command=self.apply_destination)
        self.apply_btn.grid(row=0, column=4, padx=(self._px(1), 0))
        self.default_btn = ttk.Button(dest_box, text="既定 J:\\", command=self.use_default_destination)
        self.default_btn.grid(row=0, column=5, padx=(self._px(1), 0))

        row = ttk.Frame(dest_box)
        row.grid(row=1, column=0, columnspan=6, sticky="ew", pady=(self._px(1), 0))
        row.columnconfigure(0, weight=1)
        self.dest_state = ttk.Label(row, text="未スキャン", style="Muted.TLabel")
        self.dest_state.grid(row=0, column=0, sticky="w")
        self.dest_note = ttk.Label(
            row,
            text="同じ物理ディスクへの保存は耐障害性が下がります",
            style="Muted.TLabel",
            wraplength=self._px(40),
        )
        self.dest_note.grid(row=0, column=1, sticky="e")

        capacity_row = ttk.Frame(dest_box)
        capacity_row.grid(
            row=2, column=0, columnspan=6, sticky="ew", pady=(self._px(0.75), 0)
        )
        capacity_row.columnconfigure(0, weight=1)
        self.capacity_canvas = tk.Canvas(
            capacity_row,
            height=12,
            highlightthickness=0,
            borderwidth=0,
            background="#eaeef2",
        )
        self.capacity_canvas.grid(row=0, column=0, sticky="ew")
        self.capacity_canvas.bind("<Configure>", lambda _event: self._draw_capacity_bar())
        self.capacity_text = ttk.Label(
            capacity_row, text="容量 —", style="Muted.TLabel", anchor="e"
        )
        self.capacity_text.grid(row=0, column=1, sticky="e", padx=(self._px(1), 0))

        # バックアップ対象
        target = ttk.LabelFrame(parent, text="バックアップ対象", padding=(self._px(1), self._px(1)))
        target.grid(row=1, column=0, sticky="nsew", pady=(self._px(1), 0))
        target.columnconfigure(0, weight=1)

        tools = ttk.Frame(target)
        tools.grid(row=0, column=0, sticky="ew", pady=(0, self._px(0.5)))
        tools.columnconfigure(0, weight=1)
        ttk.Label(tools, text="対象フォルダ", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.add_folder_btn = ttk.Button(
            tools, text="フォルダ追加…", command=self.add_source_folder
        )
        self.add_folder_btn.grid(row=0, column=1, padx=(self._px(1), 0))
        self.select_all_btn = ttk.Button(
            tools, text="全選択", command=self.select_all_folders
        )
        self.select_all_btn.grid(row=0, column=2, padx=(self._px(0.5), 0))
        self.clear_folders_btn = ttk.Button(
            tools, text="解除", command=self.clear_folders
        )
        self.clear_folders_btn.grid(row=0, column=3, padx=(self._px(0.5), 0))

        self.source_title = ttk.Label(
            target, text="ドライブ未選択", style="Value.TLabel", wraplength=self._px(56), justify="left"
        )
        self.source_title.grid(row=1, column=0, sticky="w")
        self.source_meta = ttk.Label(
            target, text="", style="Muted.TLabel", wraplength=self._px(62), justify="left"
        )
        self.source_meta.grid(row=2, column=0, sticky="w", pady=(self._px(0.5), 0))

        folder_wrap = ttk.Frame(target)
        folder_wrap.grid(row=3, column=0, sticky="ew", pady=(self._px(1), 0))
        folder_wrap.columnconfigure(0, weight=1)
        self.folder_canvas = tk.Canvas(
            folder_wrap,
            height=self._px(9),
            highlightthickness=0,
            borderwidth=0,
            background=self.root.cget("background"),
        )
        self.folder_canvas.grid(row=0, column=0, sticky="ew")
        self.folder_scroll = ttk.Scrollbar(folder_wrap, orient="vertical", command=self.folder_canvas.yview)
        self.folder_scroll.grid(row=0, column=1, sticky="ns")
        self.folder_canvas.configure(yscrollcommand=self.folder_scroll.set)
        self.folder_inner = ttk.Frame(self.folder_canvas)
        self.folder_window = self.folder_canvas.create_window((0, 0), window=self.folder_inner, anchor="nw")
        self.folder_inner.bind(
            "<Configure>",
            lambda _event: self.folder_canvas.configure(scrollregion=self.folder_canvas.bbox("all")),
        )
        self.folder_canvas.bind(
            "<Configure>",
            lambda event: self.folder_canvas.itemconfigure(self.folder_window, width=event.width),
        )

        # プラン概要
        metrics = ttk.LabelFrame(parent, text="プラン概要", padding=(self._px(1), self._px(1)))
        metrics.grid(row=2, column=0, sticky="ew", pady=(self._px(1), 0))
        metrics.columnconfigure(1, weight=1)
        self.metric_labels: dict[str, ttk.Label] = {}
        metric_rows = (
            ("verdict", "判定"),
            ("action", "動作"),
            ("files", "対象ファイル"),
            ("bytes", "ソース容量"),
        )
        for index, (key, label) in enumerate(metric_rows):
            ttk.Label(metrics, text=label, style="Muted.TLabel").grid(
                row=index, column=0, sticky="w", padx=(0, self._px(2))
            )
            value = ttk.Label(metrics, text="—", wraplength=self._px(60), justify="left")
            value.grid(row=index, column=1, sticky="w")
            self.metric_labels[key] = value

        # アクション
        actions = ttk.Frame(parent)
        actions.grid(row=3, column=0, sticky="ew", pady=(self._px(1), 0))
        self.plan_btn = ttk.Button(actions, text="1. プラン作成", command=self.make_plan)
        self.plan_btn.grid(row=0, column=0)
        self.dry_btn = ttk.Button(actions, text="2. ドライラン", command=self.dry_run)
        self.dry_btn.grid(row=0, column=1, padx=(self._px(1), 0))
        self.run_btn = ttk.Button(actions, text="3. バックアップ実行", command=self.open_confirm)
        self.run_btn.grid(row=0, column=2, padx=(self._px(1), 0))
        self.cancel_btn = ttk.Button(actions, text="キャンセル", command=self.cancel_job, state="disabled")
        self.cancel_btn.grid(row=0, column=3, padx=(self._px(1), 0))
        actions.columnconfigure(4, weight=1)
        self.job_state = ttk.Label(actions, text="待機中", style="Muted.TLabel")
        self.job_state.grid(row=0, column=4, sticky="e")

    def _build_detail(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        self.notebook = ttk.Notebook(parent)
        self.notebook.grid(row=0, column=0, sticky="nsew")

        self.plan_tab = ttk.Frame(self.notebook, padding=(self._px(1), self._px(1)))
        self.dedup_tab = ttk.Frame(self.notebook, padding=(self._px(1), self._px(1)))
        self.sort_tab = ttk.Frame(self.notebook, padding=(self._px(1), self._px(1)))
        self.activity_tab = ttk.Frame(self.notebook, padding=(self._px(1), self._px(1)))
        self.notebook.add(self.plan_tab, text="差分プラン")
        self.notebook.add(self.dedup_tab, text="重複検出")
        self.notebook.add(self.sort_tab, text="振り分け案")
        self.notebook.add(self.activity_tab, text="アクティビティ")

        self._build_plan_tab(self.plan_tab)
        self._build_dedup_tab(self.dedup_tab)
        self._build_sort_tab(self.sort_tab)
        self._build_activity_tab(self.activity_tab)
        self.notebook.select(self.activity_tab)

    def _build_plan_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)

        self.plan_warnings = ttk.Label(
            parent, text="", style="Muted.TLabel", wraplength=self._px(70), justify="left"
        )
        self.plan_warnings.grid(row=0, column=0, sticky="w", pady=(0, self._px(0.5)))
        self.plan_warnings.grid_remove()

        tree_wrap = ttk.Frame(parent)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        columns = ("source", "target", "files", "bytes")
        self.plan_tree = ttk.Treeview(tree_wrap, columns=columns, show="headings", selectmode="none")
        for name, (title, width, anchor) in {
            "source": ("ソース", 12, "w"),
            "target": ("コピー先", 18, "w"),
            "files": ("ファイル", 7, "e"),
            "bytes": ("容量", 8, "e"),
        }.items():
            self.plan_tree.heading(name, text=title)
            self.plan_tree.column(
                name,
                width=self._jpw(width),
                minwidth=self._jpw(6),
                stretch=name in ("source", "target"),
                anchor=anchor,
            )
        self._configure_tree_stripes(self.plan_tree)
        self.plan_tree.grid(row=0, column=0, sticky="nsew")
        vbar = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.plan_tree.yview)
        hbar = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.plan_tree.xview)
        self.plan_tree.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")

        footer = ttk.Frame(parent)
        footer.grid(row=2, column=0, sticky="ew", pady=(self._px(0.5), 0))
        footer.columnconfigure(1, weight=1)
        ttk.Label(footer, text="fingerprint", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.fp_var = tk.StringVar(value="—")
        self.fp_entry = ttk.Entry(footer, textvariable=self.fp_var, state="readonly")
        self.fp_entry.grid(row=0, column=1, sticky="ew", padx=(self._px(1), self._px(1)))
        self.commands_btn = ttk.Button(footer, text="robocopy コマンドを表示", command=self.toggle_commands)
        self.commands_btn.grid(row=0, column=2, sticky="e")

        self.commands_text = tk.Text(
            parent, height=4, wrap="none", state="disabled", font=self.mono_font
        )
        self.commands_text.grid(row=3, column=0, sticky="ew", pady=(self._px(0.5), 0))
        self.commands_text.grid_remove()

    def _build_dedup_tab(self, parent: ttk.Frame) -> None:
        """Detection results only. There is deliberately no delete control."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(4, weight=1)

        head = ttk.Frame(parent)
        head.grid(row=0, column=0, sticky="ew")
        head.columnconfigure(2, weight=1)

        controls = ttk.Frame(head)
        controls.grid(row=0, column=0, sticky="w")
        self.dedup_btn = ttk.Button(
            controls, text="重複を検出（表示のみ）", command=self.dedup_scan
        )
        self.dedup_btn.pack(side="left")
        self.dedup_exclude_cache_var = tk.BooleanVar(value=False)
        self.dedup_no_hash_var = tk.BooleanVar(value=False)
        self.dedup_exclude_cache_check = ttk.Checkbutton(
            controls, text="キャッシュ除外", variable=self.dedup_exclude_cache_var
        )
        self.dedup_exclude_cache_check.pack(side="left", padx=(self._px(1), 0))
        self.dedup_no_hash_check = ttk.Checkbutton(
            controls, text="下見のみ（ハッシュなし）", variable=self.dedup_no_hash_var
        )
        self.dedup_no_hash_check.pack(side="left", padx=(self._px(1), 0))
        self.dedup_note = ttk.Label(
            head,
            text="削除は CLI の dedup delete（承認ファイル必須）のみ。このタブは一覧表示だけで、ファイルを変更しません。",
            style="Muted.TLabel",
            wraplength=self._px(48),
            justify="left",
        )
        self.dedup_note.grid(row=0, column=2, sticky="e")

        self.dedup_scope = ttk.Label(
            parent,
            text=dedup_scope_text(None),
            style="Muted.TLabel",
            wraplength=self._px(70),
            justify="left",
        )
        self.dedup_scope.grid(row=1, column=0, sticky="w", pady=(self._px(0.5), 0))

        self.dedup_summary = ttk.Label(
            parent,
            text=dedup_summary_text(None),
            wraplength=self._px(72),
            justify="left",
        )
        self.dedup_summary.grid(row=2, column=0, sticky="w", pady=(self._px(0.5), self._px(0.5)))

        filter_bar = ttk.Frame(parent)
        filter_bar.grid(row=3, column=0, sticky="ew", pady=(0, self._px(0.5)))
        filter_bar.columnconfigure(3, weight=1)
        ttk.Label(filter_bar, text="絞り込み", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.dedup_status_filter_var = tk.StringVar(value=DEDUP_STATUS_FILTERS[0])
        self.dedup_status_filter = ttk.Combobox(
            filter_bar,
            textvariable=self.dedup_status_filter_var,
            values=list(DEDUP_STATUS_FILTERS),
            state="readonly",
            width=13,
        )
        self.dedup_status_filter.grid(row=0, column=1, sticky="w", padx=(self._px(0.5), self._px(1)))
        self.dedup_status_filter.bind("<<ComboboxSelected>>", self._apply_dedup_filter)
        self.dedup_query_var = tk.StringVar(value=DEDUP_SEARCH_PLACEHOLDER)
        self.dedup_search_entry = ttk.Entry(
            filter_bar, textvariable=self.dedup_query_var, width=28
        )
        self.dedup_search_entry.grid(row=0, column=2, sticky="w")
        self.dedup_search_entry.bind("<FocusIn>", self._on_dedup_search_focus_in)
        self.dedup_search_entry.bind("<FocusOut>", self._on_dedup_search_focus_out)
        self.dedup_search_entry.bind("<KeyRelease>", self._apply_dedup_filter)
        self.dedup_count_label = ttk.Label(
            filter_bar, text="", style="Muted.TLabel"
        )
        self.dedup_count_label.grid(row=0, column=4, sticky="e")

        panes = ttk.PanedWindow(parent, orient="vertical")
        panes.grid(row=4, column=0, sticky="nsew")

        groups_wrap = ttk.Frame(panes)
        members_wrap = ttk.Frame(panes)
        panes.add(groups_wrap, weight=3)
        panes.add(members_wrap, weight=2)
        for wrap in (groups_wrap, members_wrap):
            wrap.columnconfigure(0, weight=1)
            wrap.rowconfigure(0, weight=1)
        self.dedup_panes = panes

        group_columns = ("id", "kind", "name", "size", "copies", "reclaim", "status")
        self.dedup_tree = ttk.Treeview(
            groups_wrap, columns=group_columns, show="headings", selectmode="browse"
        )
        for name, (title, width, anchor) in {
            "id": ("ID", 9, "w"),
            "kind": ("区分", 10, "w"),
            "name": ("名前", 24, "w"),
            "size": ("1個のサイズ", 9, "e"),
            "copies": ("コピー", 6, "e"),
            "reclaim": ("余分", 9, "e"),
            "status": ("判定", 11, "w"),
        }.items():
            self.dedup_tree.heading(name, text=title)
            self.dedup_tree.column(
                name,
                width=self._jpw(width),
                minwidth=self._jpw(5),
                stretch=name == "name",
                anchor=anchor,
            )
        self.dedup_tree.tag_configure("verified", foreground="#1a7f37")
        self.dedup_tree.tag_configure("split", foreground="#9a6700")
        self.dedup_tree.tag_configure("mismatch", foreground="#57606a")
        self.dedup_tree.tag_configure("unverified", foreground="#57606a")
        self.dedup_tree.tag_configure("review", foreground="#b42318")
        self._configure_tree_stripes(self.dedup_tree)
        self.dedup_tree.grid(row=0, column=0, sticky="nsew")
        self.dedup_tree.bind("<<TreeviewSelect>>", self._on_dedup_group_select)
        vbar = ttk.Scrollbar(groups_wrap, orient="vertical", command=self.dedup_tree.yview)
        hbar = ttk.Scrollbar(groups_wrap, orient="horizontal", command=self.dedup_tree.xview)
        self.dedup_tree.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")

        member_columns = ("role", "path", "size", "risk", "hash")
        self.dedup_member_tree = ttk.Treeview(
            members_wrap, columns=member_columns, show="headings", selectmode="browse"
        )
        for name, (title, width, anchor) in {
            "role": ("役割", 8, "w"),
            "path": ("パス", 46, "w"),
            "size": ("サイズ", 9, "e"),
            "risk": ("リスク", 12, "w"),
            "hash": ("フルハッシュ", 22, "w"),
        }.items():
            self.dedup_member_tree.heading(name, text=title)
            self.dedup_member_tree.column(
                name,
                width=self._jpw(width),
                minwidth=self._jpw(6),
                stretch=name == "path",
                anchor=anchor,
            )
        self.dedup_member_tree.tag_configure("keeper", foreground="#1a7f37")
        self.dedup_member_tree.tag_configure("candidate", foreground="#9a6700")
        self.dedup_member_tree.tag_configure("distinct", foreground="#57606a")
        self.dedup_member_tree.tag_configure("unverified", foreground="#57606a")
        self._configure_tree_stripes(self.dedup_member_tree)
        self.dedup_member_tree.grid(row=0, column=0, sticky="nsew")
        self.dedup_member_tree.bind("<<TreeviewSelect>>", self._on_dedup_member_select)
        mvbar = ttk.Scrollbar(members_wrap, orient="vertical", command=self.dedup_member_tree.yview)
        mhbar = ttk.Scrollbar(members_wrap, orient="horizontal", command=self.dedup_member_tree.xview)
        self.dedup_member_tree.configure(yscrollcommand=mvbar.set, xscrollcommand=mhbar.set)
        mvbar.grid(row=0, column=1, sticky="ns")
        mhbar.grid(row=1, column=0, sticky="ew")

        member_tools = ttk.Frame(members_wrap)
        member_tools.grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(self._px(0.5), 0)
        )
        member_tools.columnconfigure(0, weight=1)
        ttk.Label(
            member_tools, text="メンバー行を選ぶとパスを確認できます（変更は行いません）",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky="w")
        self.dedup_copy_btn = ttk.Button(
            member_tools,
            text="パスをコピー",
            command=self.copy_dedup_member_path,
            state="disabled",
        )
        self.dedup_copy_btn.grid(row=0, column=1, padx=(self._px(1), 0))
        self.dedup_open_btn = ttk.Button(
            member_tools,
            text="フォルダを開く",
            command=self.open_dedup_member_folder,
            state="disabled",
        )
        self.dedup_open_btn.grid(row=0, column=2, padx=(self._px(0.5), 0))
        self.dedup_save_btn = ttk.Button(
            member_tools,
            text="プラン JSON を保存…",
            command=self.save_dedup_plan,
            state="disabled",
        )
        self.dedup_save_btn.grid(row=0, column=3, padx=(self._px(0.5), 0))

        self.dedup_warning = ttk.Label(
            parent, text="", style="Muted.TLabel", wraplength=self._px(72), justify="left"
        )
        self.dedup_warning.grid(row=5, column=0, sticky="w", pady=(self._px(0.5), 0))
        self.dedup_warning.grid_remove()

    def _build_sort_tab(self, parent: ttk.Frame) -> None:
        """Read-only preview of the media sort plan; never moves files."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(3, weight=1)

        controls = ttk.Frame(parent)
        controls.grid(row=0, column=0, sticky="ew")
        controls.columnconfigure(6, weight=1)
        ttk.Label(controls, text="振り分け軸", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.sort_axis_var = tk.StringVar(value=SORT_AXIS_JA[0])
        self.sort_axis_combo = ttk.Combobox(
            controls,
            textvariable=self.sort_axis_var,
            values=list(SORT_AXIS_JA),
            state="readonly",
            width=18,
        )
        self.sort_axis_combo.grid(row=0, column=1, sticky="w", padx=(self._px(0.5), self._px(1)))
        self.sort_fast_var = tk.BooleanVar(value=False)
        self.sort_fast_check = ttk.Checkbutton(
            controls, text="高速下見（Exif読取なし）", variable=self.sort_fast_var
        )
        self.sort_fast_check.grid(row=0, column=2, sticky="w")
        self.sort_btn = ttk.Button(
            controls, text="振り分け案を作成（移動なし）", command=self.make_sort_plan
        )
        self.sort_btn.grid(row=0, column=3, padx=(self._px(1), 0))

        self.sort_note = ttk.Label(
            parent,
            text="移動・リネーム・コピーは行いません（プレビューのみ）",
            style="Muted.TLabel",
            wraplength=self._px(76),
            justify="left",
        )
        self.sort_note.grid(row=1, column=0, sticky="w", pady=(self._px(0.5), 0))

        self.sort_summary = ttk.Label(
            parent,
            text="未実行。対象フォルダを選び、振り分け案を作成してください。",
            wraplength=self._px(78),
            justify="left",
        )
        self.sort_summary.grid(row=2, column=0, sticky="w", pady=(self._px(0.5), self._px(0.5)))

        tree_wrap = ttk.Frame(parent)
        tree_wrap.grid(row=3, column=0, sticky="nsew")
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)
        sort_columns = ("folder", "files", "bytes", "cameras", "date")
        self.sort_tree = ttk.Treeview(
            tree_wrap, columns=sort_columns, show="headings", selectmode="browse"
        )
        for name, (title, width, anchor) in {
            "folder": ("振り分け先", 34, "w"),
            "files": ("件数", 7, "e"),
            "bytes": ("容量", 10, "e"),
            "cameras": ("カメラ", 18, "w"),
            "date": ("日付", 11, "w"),
        }.items():
            self.sort_tree.heading(name, text=title)
            self.sort_tree.column(
                name,
                width=self._jpw(width),
                minwidth=self._jpw(6),
                stretch=name in ("folder", "cameras"),
                anchor=anchor,
            )
        self._configure_tree_stripes(self.sort_tree)
        self.sort_tree.grid(row=0, column=0, sticky="nsew")
        vbar = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.sort_tree.yview)
        hbar = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.sort_tree.xview)
        self.sort_tree.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")

        self.sort_warning = ttk.Label(
            parent, text="", style="Muted.TLabel", wraplength=self._px(78), justify="left"
        )
        self.sort_warning.grid(row=4, column=0, sticky="w", pady=(self._px(0.5), 0))
        self.sort_warning.grid_remove()

    def _build_activity_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        wrap = ttk.Frame(parent)
        wrap.grid(row=0, column=0, sticky="nsew")
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        self.activity_text = tk.Text(
            wrap, height=6, wrap="word", state="disabled", font=self.mono_font
        )
        self.activity_text.grid(row=0, column=0, sticky="nsew")
        self.activity_text.tag_configure("time", foreground="#57606a")
        self.activity_text.tag_configure("ok", foreground="#1a7f37")
        self.activity_text.tag_configure("err", foreground="#b42318")
        self.activity_text.tag_configure("info", foreground="#24292f")
        bar = ttk.Scrollbar(wrap, orient="vertical", command=self.activity_text.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.activity_text.configure(yscrollcommand=bar.set)
        ttk.Button(parent, text="ログを消去", command=self.clear_activity).grid(
            row=1, column=0, sticky="e", pady=(self._px(0.5), 0)
        )

    def _build_statusbar(self, parent: ttk.Frame) -> None:
        bar = ttk.Frame(parent, padding=(self._gap(), self._px(0.5), self._gap(), self._px(0.5)))
        bar.grid(row=1, column=0, sticky="ew", pady=(self._px(0.5), 0))
        bar.columnconfigure(1, weight=1)
        ttk.Label(bar, text=f"backupkit {__version__} / {IDENTITY}", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.statusbar_mid = ttk.Label(bar, text="", style="Muted.TLabel")
        self.statusbar_mid.grid(row=0, column=1, sticky="e", padx=(0, self._px(2)))
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=self._px(12))
        self.progress.grid(row=0, column=2, sticky="e", padx=(self._px(1), self._px(1)))
        self.progress.grid_remove()
        ttk.Label(
            bar,
            text="robocopy /E /Z / 既存ファイルは削除しません",
            style="Muted.TLabel",
        ).grid(row=0, column=3, sticky="e")

    def _place_sashes(self, attempt: int = 0) -> None:
        """Split the panes once the window has a real size (sashpos clamps early)."""
        ready = (
            self.main_panes.winfo_width() > self._px(20)
            and self.right_panes.winfo_height() > self._px(20)
        )
        if not ready:
            if attempt < 40:
                self.root.after(40, lambda: self._place_sashes(attempt + 1))
            return
        saved = self._ui_state.get("sashes")
        if not isinstance(saved, dict):
            saved = {}

        def saved_pos(key: str) -> int | None:
            try:
                value = int(saved.get(key))
            except (TypeError, ValueError):
                return None
            return value

        try:
            width = self.main_panes.winfo_width()
            main_saved = saved_pos("main")
            if main_saved is None or main_saved <= 0:
                main_saved = min(max(self._px(80), int(width * 0.44)), width - self._px(20))
            self.main_panes.sashpos(0, min(max(0, main_saved), max(0, width - 1)))

            height = self.right_panes.winfo_height()
            workspace = self.root.nametowidget(self.right_panes.panes()[0])
            content = workspace.winfo_reqheight() + self._px(1)
            right_saved = saved_pos("right")
            if right_saved is None or right_saved <= 0:
                right_saved = max(content, int(height * 0.5))
            self.right_panes.sashpos(0, min(max(0, right_saved), max(0, height - 1)))

            dedup_saved = saved_pos("dedup")
            if (
                dedup_saved is not None
                and dedup_saved > 0
                and self.dedup_panes.winfo_height() > self._px(10)
            ):
                dedup_height = self.dedup_panes.winfo_height()
                self.dedup_panes.sashpos(
                    0, min(max(0, dedup_saved), max(0, dedup_height - 1))
                )
        except tk.TclError:
            if attempt < 40:
                self.root.after(40, lambda: self._place_sashes(attempt + 1))

    def _bind_keys(self) -> None:
        self.root.bind("<F5>", lambda _event: self.scan())
        self.root.bind("<Control-p>", lambda _event: self.make_plan())
        self.root.bind("<Control-d>", lambda _event: self.dry_run())
        self.root.bind("<Control-Shift-D>", lambda _event: self.dedup_scan())
        self.root.bind("<Control-Return>", lambda _event: self.open_confirm())

    # -- rendering ------------------------------------------------------

    def render_volumes(self) -> None:
        self.volume_tree.delete(*self.volume_tree.get_children())
        for index, volume in enumerate(self.volumes):
            status = safe_status((volume.get("backup") or {}).get("status"))
            stripe = "odd" if index % 2 else "even"
            self.volume_tree.insert(
                "",
                "end",
                iid=volume.get("letter"),
                values=volume_columns(volume),
                tags=(stripe, status),
            )
        if self.selected_letter:
            self.volume_tree.selection_set(self.selected_letter)

    def render_source(self) -> None:
        for child in self.folder_inner.winfo_children():
            child.destroy()
        self.folder_vars = {}

        volume = self.selected_volume()
        if volume is None:
            self.source_title.configure(text="ドライブ未選択")
            self.source_meta.configure(text="左の一覧からカメラボリュームを選択してください。")
            return

        title = f"{volume['letter']}: {volume.get('label') or '(no label)'}"
        extra = []
        if volume.get("is_usb"):
            extra.append("USB")
        if (volume.get("camera") or {}).get("is_camera"):
            extra.append("カメラ判定")
        if extra:
            title += "  " + " / ".join(extra)
        self.source_title.configure(text=title)

        camera = volume.get("camera") or {}
        verdict = (volume.get("backup") or {}).get("verdict") or STATUS_TEXT["unknown"]
        meta = (
            f"{fmt_gb(volume.get('total_gb'))} / 空き {fmt_gb(volume.get('free_gb'))} / 判定: {verdict}"
        )
        reasons = camera.get("reasons") or []
        if reasons:
            meta += " / 検出理由: " + " / ".join(str(reason) for reason in reasons)
        self.source_meta.configure(text=meta)

        folders = [str(path) for path in (camera.get("folders") or [])]
        selected_keys = {_path_key(path) for path in self.folders}
        folder_keys = {_path_key(path) for path in folders}
        for path in self.folders:
            if (
                _path_drive_letter(path) == self.selected_letter
                and _path_key(path) not in folder_keys
            ):
                folders.append(path)
                folder_keys.add(_path_key(path))
        if not camera.get("folders"):
            root_key = _path_key(volume["root"])
            self._add_folder_checkbox(
                volume["root"] + " （ドライブ全体）",
                volume["root"],
                selected=root_key in selected_keys,
            )
            folder_keys.add(root_key)
            self.source_meta.configure(
                text=meta + " / カメラフォルダ（DCIM 等）は未検出です。全体を対象にする場合のみチェックしてください。"
            )
        for path in folders:
            self._add_folder_checkbox(path, path, selected=_path_key(path) in selected_keys)

    def _add_folder_checkbox(self, label: str, value: str, selected: bool) -> None:
        var = tk.BooleanVar(value=selected)
        self.folder_vars[value] = var
        row = ttk.Frame(self.folder_inner)
        row.pack(anchor="w", fill="x")
        check = ttk.Checkbutton(
            row,
            variable=var,
            command=lambda path=value: self._on_folder_toggle(path),
        )
        check.pack(side="left", anchor="n")
        text = ttk.Label(row, text=label, wraplength=self._px(62), justify="left")
        text.pack(side="left", fill="x", expand=True)
        text.bind("<Button-1>", lambda _event, path=value: self._toggle_folder(path))

    def add_source_folder(self) -> None:
        if self.busy:
            return
        if not self.selected_letter:
            messagebox.showwarning(
                "フォルダ追加", "先にバックアップ元のボリュームを選択してください。", parent=self.root
            )
            return
        volume = self.selected_volume()
        initial = str(volume.get("root") or "") if volume else ""
        path = filedialog.askdirectory(
            parent=self.root,
            title="バックアップ対象フォルダを追加",
            initialdir=initial or None,
            mustexist=True,
        )
        if not path:
            return
        letter = _path_drive_letter(path)
        if letter in HARD_EXCLUDED_UI_DRIVES:
            messagebox.showwarning(
                "フォルダ追加",
                "C: と S: はバックアップ対象にできません。",
                parent=self.root,
            )
            return
        if letter != self.selected_letter:
            messagebox.showwarning(
                "フォルダ追加",
                f"選択中の {self.selected_letter}: と同じドライブのフォルダを選んでください。",
                parent=self.root,
            )
            return
        normalized = os.path.normpath(path)
        if _path_key(normalized) not in {_path_key(item) for item in self.folders}:
            self.folders.append(normalized)
        self.render_source()
        self.reset_plan()
        self.update_buttons()
        self.add_activity("対象フォルダ追加", normalized, "info")

    def select_all_folders(self) -> None:
        if self.busy:
            return
        for var in self.folder_vars.values():
            var.set(True)
        self.folders = list(self.folder_vars)
        self.reset_plan()
        self.update_buttons()

    def clear_folders(self) -> None:
        if self.busy:
            return
        for var in self.folder_vars.values():
            var.set(False)
        self.folders = []
        self.reset_plan()
        self.update_buttons()

    def render_metrics(self, plan: dict[str, Any] | None) -> None:
        summary = plan_summary(plan)
        values = {
            "verdict": f"{summary['verdict']}（{summary['reason']}）",
            "action": f"{summary['action']}（{summary['action_sub']}）",
            "files": f"{summary['files']}（{summary['folders']}）",
            "bytes": f"{summary['bytes']}（{summary['latest']}）",
        }
        for key, text in values.items():
            self.metric_labels[key].configure(text=text)

    def render_dest_info(self) -> None:
        letter = self.dest_letter()
        volume = next((v for v in self.volumes if v.get("letter") == letter), None) if letter else None
        if volume is not None:
            self.dest_state.configure(
                text=f"{letter}: 接続OK / 空き {fmt_gb(volume.get('free_gb'))} / {fmt_gb(volume.get('total_gb'))}"
            )
            ratio, pct, level = capacity_metrics(
                volume.get("total_gb"), volume.get("free_gb")
            )
            self.capacity_text.configure(
                text=f"使用 {pct} / 空き {fmt_gb(volume.get('free_gb'))}"
            )
        elif letter:
            self.dest_state.configure(text=f"{letter}: 未接続")
            ratio, pct, level = capacity_metrics(None, None)
            self.capacity_text.configure(text="容量不明（未接続）")
        else:
            self.dest_state.configure(text="未入力")
            ratio, pct, level = capacity_metrics(None, None)
            self.capacity_text.configure(text="容量 —")
        self._capacity_ratio = ratio
        self._capacity_level = level
        self._draw_capacity_bar()
        self.statusbar_mid.configure(text=f"保存先 {self.dest}")

    def _draw_capacity_bar(self) -> None:
        canvas = getattr(self, "capacity_canvas", None)
        if canvas is None:
            return
        try:
            width = max(1, int(canvas.winfo_width()))
            height = max(1, int(canvas.winfo_height()))
        except tk.TclError:
            return
        canvas.delete("all")
        color = CAPACITY_COLORS.get(self._capacity_level, CAPACITY_COLORS["unknown"])
        if self._capacity_level == "unknown":
            canvas.create_rectangle(0, 0, width, height, fill=color, outline="")
            return
        canvas.create_rectangle(0, 0, width, height, fill="#eaeef2", outline="")
        used_width = int(width * self._capacity_ratio)
        if used_width > 0:
            canvas.create_rectangle(0, 0, used_width, height, fill=color, outline="")

    def render_plan(self, plan: dict[str, Any]) -> None:
        self.plan = plan
        self.render_metrics(plan)
        self.plan_tree.delete(*self.plan_tree.get_children())
        for index, item in enumerate(plan.get("items") or []):
            stripe = "odd" if index % 2 else "even"
            self.plan_tree.insert(
                "",
                "end",
                values=(
                    item.get("source", ""),
                    item.get("target", ""),
                    fmt_count(item.get("file_count")),
                    fmt_bytes(item.get("bytes")),
                ),
                tags=(stripe,),
            )
        if not (plan.get("items") or []):
            self.plan_tree.insert(
                "", "end", values=("対象フォルダがありません。", "", "", ""), tags=("even",)
            )

        warnings = plan.get("warnings") or []
        if warnings:
            self.plan_warnings.configure(text="\n".join(str(w) for w in warnings), style="Danger.TLabel")
            self.plan_warnings.grid()
        else:
            self.plan_warnings.grid_remove()

        fingerprint = plan.get("fingerprint") or {}
        self.fp_var.set(fingerprint.get("key") or "—")
        commands = [quote_command(command) for command in (plan.get("commands") or [])]
        self._set_commands("\n".join(commands) or "—")
        self.update_buttons()
        self.notebook.select(self.plan_tab)

    def reset_plan(self) -> None:
        self.plan = None
        self.render_metrics(None)
        self.plan_tree.delete(*self.plan_tree.get_children())
        self.plan_warnings.grid_remove()
        self.fp_var.set("—")
        self._set_commands("—")
        self.update_buttons()

    # -- dedup tab (display only) ---------------------------------------

    def render_dedup(self, payload: dict[str, Any]) -> None:
        """Show detection results. No delete control is created on purpose."""
        self.dedup = payload
        self.dedup_summary.configure(text=dedup_summary_text(payload))
        self.dedup_scope.configure(text=dedup_scope_text(payload.get("roots")))
        self.dedup_save_btn.configure(state="normal")
        self.dedup_copy_btn.configure(state="disabled")
        self.dedup_open_btn.configure(state="disabled")
        warnings = list(payload.get("warnings") or [])
        if warnings:
            self.dedup_warning.configure(
                text="\n".join(str(item) for item in warnings), style="Danger.TLabel"
            )
            self.dedup_warning.grid()
        else:
            self.dedup_warning.grid_remove()
        self._apply_dedup_filter()
        self.update_buttons()
        self.notebook.select(self.dedup_tab)

    def _dedup_query_value(self) -> str:
        text = str(self.dedup_query_var.get()).strip()
        return "" if text == DEDUP_SEARCH_PLACEHOLDER else text

    def _on_dedup_search_focus_in(self, _event: tk.Event | None = None) -> None:
        if self.dedup_query_var.get() == DEDUP_SEARCH_PLACEHOLDER:
            self.dedup_query_var.set("")

    def _on_dedup_search_focus_out(self, _event: tk.Event | None = None) -> None:
        if not self.dedup_query_var.get().strip():
            self.dedup_query_var.set(DEDUP_SEARCH_PLACEHOLDER)

    def _apply_dedup_filter(self, _event: tk.Event | None = None) -> None:
        if not self.dedup:
            return
        all_groups = self.dedup.get("groups") or []
        groups = filter_dedup_groups(
            all_groups,
            self.dedup_status_filter_var.get(),
            self._dedup_query_value(),
        )
        self.dedup_count_label.configure(
            text=f"{fmt_count(len(groups))} / {fmt_count(len(all_groups))} グループ"
        )
        self._render_dedup_groups(groups)

    def _render_dedup_groups(self, groups: list[dict[str, Any]]) -> None:
        self.dedup_tree.delete(*self.dedup_tree.get_children())
        self.dedup_member_tree.delete(*self.dedup_member_tree.get_children())
        self._selected_member_paths = {}
        self._dedup_group_by_iid: dict[str, dict[str, Any]] = {}
        self.dedup_copy_btn.configure(state="disabled")
        self.dedup_open_btn.configure(state="disabled")
        for index, group in enumerate(groups):
            status = str(group.get("status") or "unverified")
            stripe = "odd" if index % 2 else "even"
            tags: tuple[str, ...] = (stripe, DEDUP_STATUS_TAGS.get(status, "unverified"))
            if group.get("review_required"):
                tags = (*tags, "review")
            base_iid = str(group.get("id") or f"group-{index + 1}")
            iid = base_iid
            suffix = 2
            while iid in self._dedup_group_by_iid:
                iid = f"{base_iid}-{suffix}"
                suffix += 1
            self._dedup_group_by_iid[iid] = group
            self.dedup_tree.insert(
                "",
                "end",
                iid=iid,
                values=dedup_group_columns(group),
                tags=tags,
            )
        if not groups:
            self.dedup_tree.insert(
                "",
                "end",
                iid="none",
                values=("—", "—", "条件に一致するグループはありません", "—", "—", "—", "—"),
                tags=("even", "mismatch"),
            )
            self.dedup_member_tree.insert(
                "",
                "end",
                values=("—", "条件に一致するメンバーはありません", "—", "—", "—"),
                tags=("even",),
            )
        children = self.dedup_tree.get_children()
        if children and children[0] != "none":
            self.dedup_tree.selection_set(children[0])
            self.dedup_tree.focus(children[0])
            self._on_dedup_group_select(None)

    def _on_dedup_group_select(self, _event: tk.Event | None) -> None:
        selection = self.dedup_tree.selection()
        self.dedup_member_tree.delete(*self.dedup_member_tree.get_children())
        self._selected_member_paths = {}
        self.dedup_copy_btn.configure(state="disabled")
        self.dedup_open_btn.configure(state="disabled")
        if not selection or not self.dedup:
            return
        group = getattr(self, "_dedup_group_by_iid", {}).get(selection[0])
        if group is None:
            group = next(
                (
                    item
                    for item in (self.dedup.get("groups") or [])
                    if str(item.get("id")) == selection[0]
                ),
                None,
            )
        if group is None:
            return
        members = group.get("members") or []
        for index, member in enumerate(members):
            role = str(member.get("role") or "distinct")
            tag = role if role in ("keeper", "candidate", "distinct", "unverified") else "unverified"
            stripe = "odd" if index % 2 else "even"
            iid = f"member-{index}"
            self._selected_member_paths[iid] = str(member.get("path") or "")
            self.dedup_member_tree.insert(
                "",
                "end",
                iid=iid,
                values=dedup_member_columns(member),
                tags=(stripe, tag),
            )
        if not members:
            self.dedup_member_tree.insert(
                "",
                "end",
                values=("—", "メンバー情報がありません", "—", "—", "—"),
                tags=("even",),
            )

    def _on_dedup_member_select(self, _event: tk.Event | None) -> None:
        selected = (
            not self.busy
            and bool(self.dedup_member_tree.selection())
            and bool(self._selected_member_path())
        )
        state = "normal" if selected else "disabled"
        self.dedup_copy_btn.configure(state=state)
        self.dedup_open_btn.configure(state=state)

    def _selected_member_path(self) -> str:
        selection = self.dedup_member_tree.selection()
        if not selection:
            return ""
        return self._selected_member_paths.get(selection[0], "")

    def copy_dedup_member_path(self) -> None:
        path = self._selected_member_path()
        if not path:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(path)
        self.add_activity("パスをコピー", path, "info")

    def open_dedup_member_folder(self) -> None:
        path = self._selected_member_path()
        if not path:
            return
        if not Path(path).exists():
            messagebox.showwarning(
                "フォルダを開く", f"パスが見つかりません:\n{path}", parent=self.root
            )
            return
        try:
            subprocess.Popen(["explorer", f"/select,{path}"], shell=False)
        except OSError as exc:
            messagebox.showwarning(
                "フォルダを開く", f"Explorer を起動できません: {exc}", parent=self.root
            )
            return
        self.add_activity("フォルダを開く", path, "info")

    def save_dedup_plan(self) -> None:
        if not self.dedup:
            messagebox.showwarning(
                "プラン JSON を保存", "先に重複検出を実行してください。", parent=self.root
            )
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="重複プラン JSON を保存",
            defaultextension=".json",
            initialdir=str(config_module.PROJECT_ROOT),
            initialfile="dedup-plan.json",
            filetypes=(("JSON", "*.json"), ("すべてのファイル", "*.*")),
        )
        if not path:
            return
        if _path_drive_letter(path) in HARD_EXCLUDED_UI_DRIVES:
            messagebox.showwarning(
                "プラン JSON を保存",
                "C: と S: には保存できません。別のドライブを選んでください。",
                parent=self.root,
            )
            return
        try:
            Path(path).write_text(
                json.dumps(self.dedup, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            messagebox.showwarning(
                "プラン JSON を保存", f"保存できません: {exc}", parent=self.root
            )
            return
        self.add_activity("プラン JSON を保存", path, "ok")

    def _sort_axis_value(self) -> str:
        return SORT_AXIS_TO_MEDIA.get(self.sort_axis_var.get(), "date-camera")

    def make_sort_plan(self) -> None:
        if self.busy:
            return
        if not self.selected_letter or not self.folders:
            messagebox.showwarning(
                "振り分け案",
                "先にボリュームと対象フォルダを選択してください。",
                parent=self.root,
            )
            return
        roots = [path for path in self.folders if _path_drive_letter(path) not in HARD_EXCLUDED_UI_DRIVES]
        if not roots:
            messagebox.showwarning(
                "振り分け案", "対象フォルダがありません。", parent=self.root
            )
            return
        axis = self._sort_axis_value()
        read_metadata = not self.sort_fast_var.get()
        self._start_job(
            "sort",
            "振り分け案作成",
            lambda: media.plan_sort(
                roots,
                by=axis,
                read_metadata=read_metadata,
                progress=self._progress_callback("sort", "振り分け案作成"),
                cancel=self._cancel_event,
            ),
        )

    def render_sort(self, payload: dict[str, Any]) -> None:
        self.sort_plan = payload
        summary = payload.get("summary") or {}
        self.sort_summary.configure(
            text=(
                f"対象 {fmt_count(summary.get('files'))} ファイル / "
                f"{fmt_bytes(summary.get('bytes'))} / "
                f"{fmt_count(summary.get('folders'))} フォルダ / "
                f"日付あり {fmt_count(summary.get('dated'))} / "
                f"日付なし {fmt_count(summary.get('undated'))}。"
                "移動・リネーム・コピーは行いません（プレビューのみ）。"
            )
        )
        self.sort_tree.delete(*self.sort_tree.get_children())
        rows = sort_group_rows(payload)
        for index, row in enumerate(rows):
            stripe = "odd" if index % 2 else "even"
            self.sort_tree.insert("", "end", values=row, tags=(stripe,))
        if not rows:
            self.sort_tree.insert(
                "",
                "end",
                values=("対象ファイルがありません。", "0", "0 B", "—", "—"),
                tags=("even",),
            )
        warnings = payload.get("warnings") or []
        if warnings:
            self.sort_warning.configure(text="\n".join(str(item) for item in warnings))
            self.sort_warning.grid()
        else:
            self.sort_warning.grid_remove()
        self.notebook.select(self.sort_tab)
        self.update_buttons()

    def _set_commands(self, text: str) -> None:
        self.commands_text.configure(state="normal")
        self.commands_text.delete("1.0", "end")
        self.commands_text.insert("1.0", text)
        self.commands_text.configure(state="disabled")

    def toggle_commands(self) -> None:
        if self.commands_text.winfo_ismapped():
            self.commands_text.grid_remove()
            self.commands_btn.configure(text="robocopy コマンドを表示")
        else:
            self.commands_text.grid()
            self.commands_btn.configure(text="robocopy コマンドを隠す")

    def add_activity(self, title: str, detail: str = "", kind: str = "info") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.activity_text.configure(state="normal")
        self.activity_text.insert("end", f"{stamp}  ", "time")
        self.activity_text.insert("end", title, kind)
        if detail:
            self.activity_text.insert("end", f"\n          {detail}", "time")
        self.activity_text.insert("end", "\n")
        # keep the log bounded the same way the Web UI did (40 entries)
        lines = self.activity_text.get("1.0", "end-1c").splitlines()
        if len(lines) > 80:
            self.activity_text.delete("1.0", f"{len(lines) - 80}.0")
        self.activity_text.see("end")
        self.activity_text.configure(state="disabled")

    def clear_activity(self) -> None:
        self.activity_text.configure(state="normal")
        self.activity_text.delete("1.0", "end")
        self.activity_text.configure(state="disabled")

    def update_buttons(self) -> None:
        idle = not self.busy
        has_source = bool(self.selected_letter) and bool(self.folders)
        state = "normal" if idle else "disabled"
        self.scan_btn.configure(state=state)
        self.browse_dest_btn.configure(state=state)
        self.open_dest_btn.configure(state=state)
        self.apply_btn.configure(state=state)
        self.default_btn.configure(state=state)
        self.dest_combo.configure(state="normal" if idle else "disabled")
        self.add_folder_btn.configure(state="normal" if idle and self.selected_letter else "disabled")
        self.select_all_btn.configure(state="normal" if idle and self.folder_vars else "disabled")
        self.clear_folders_btn.configure(state="normal" if idle and self.folders else "disabled")
        for widget, allowed in (
            (self.plan_btn, has_source),
            (self.dry_btn, has_source),
            (self.sort_btn, has_source),
            (self.dedup_btn, has_source),
        ):
            widget.configure(state="normal" if idle and allowed else "disabled")
        self.dedup_exclude_cache_check.configure(state=state)
        self.dedup_no_hash_check.configure(state=state)
        self.dedup_status_filter.configure(state="readonly" if idle else "disabled")
        self.sort_axis_combo.configure(state="readonly" if idle else "disabled")
        self.sort_fast_check.configure(state=state)
        can_run = idle and bool(self.plan) and (self.plan or {}).get("action") != "skip"
        self.run_btn.configure(state="normal" if can_run else "disabled")
        self.cancel_btn.configure(state="normal" if self.busy else "disabled")
        self.dedup_save_btn.configure(state="normal" if idle and self.dedup else "disabled")
        member_ready = idle and bool(self._selected_member_path())
        member_state = "normal" if member_ready else "disabled"
        self.dedup_copy_btn.configure(state=member_state)
        self.dedup_open_btn.configure(state=member_state)

    def set_job_state(self, text: str, busy: bool) -> None:
        self.job_state.configure(text=text)
        if busy:
            self.progress.configure(mode="indeterminate", maximum=100, value=0)
            self.progress.grid()
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.configure(mode="indeterminate", value=0)
            self.progress.grid_remove()

    def cancel_job(self) -> None:
        if not self.busy:
            return
        self._cancel_event.set()
        self.cancel_btn.configure(state="disabled")
        self.job_state.configure(text="キャンセルを要求しました…")
        self.add_activity("キャンセル", "処理に中断を要求しました", "info")

    def _progress_callback(
        self, kind: str, label: str
    ) -> Callable[..., None]:
        """Queue throttled progress messages for the Tk main loop."""
        last = [0.0]

        def report(*args: Any) -> None:
            if len(args) >= 3:
                phase, done, total = str(args[0]), args[1], args[2]
                detail = str(args[3]) if len(args) > 3 and args[3] is not None else ""
            elif len(args) == 2:
                phase, done, total, detail = "fingerprint", args[0], args[1], ""
            else:
                return
            try:
                done_value = int(done)
                total_value = int(total)
            except (TypeError, ValueError):
                done_value, total_value = 0, 0
            now = time.monotonic()
            final = total_value > 0 and done_value >= total_value
            if not final and now - last[0] < 0.1:
                return
            last[0] = now
            self._queue.put(
                ("progress", kind, label, (phase, done_value, total_value, detail))
            )

        return report

    def _progress_text(
        self, label: str, phase: str, done: int, total: int, detail: str
    ) -> str:
        if detail:
            return f"{label}中… {detail}"
        if phase == "scan":
            return f"{label}中… 走査 {fmt_count(done)} 件"
        if phase == "hash":
            return f"{label}中… 照合 {fmt_count(done)}/{fmt_count(total)}"
        if phase == "metadata":
            return f"{label}中… メタデータ {fmt_count(done)}/{fmt_count(total)}"
        if phase == "fingerprint":
            if total > 0:
                return f"プラン作成中… 指紋計算 {min(100, int(done * 100 / total))}%"
            return f"プラン作成中… 指紋計算 {fmt_count(done)}"
        if phase == "copy":
            return f"バックアップ実行中… {fmt_count(done)}/{fmt_count(total)} フォルダ"
        if total > 0:
            return f"{label}中… {fmt_count(done)}/{fmt_count(total)}"
        return f"{label}中… {fmt_count(done)} 件"

    def _handle_progress(self, kind: str, label: str, payload: Any) -> None:
        if not self.busy or (self._job_kind and kind != self._job_kind):
            return
        try:
            phase, raw_done, raw_total, detail = payload
            done = max(0, int(raw_done))
            total = max(0, int(raw_total))
        except (TypeError, ValueError):
            return
        self.job_state.configure(
            text=self._progress_text(label, str(phase), done, total, str(detail or ""))
        )
        if total > 0:
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=100)
            self.progress["value"] = min(100, int(done * 100 / total))
        else:
            if str(self.progress.cget("mode")) != "indeterminate":
                self.progress.stop()
                self.progress.configure(mode="indeterminate")
                self.progress.start(12)

    # -- state helpers --------------------------------------------------

    def selected_volume(self) -> dict[str, Any] | None:
        letter = self.selected_letter
        if not letter:
            return None
        return next((v for v in self.volumes if v.get("letter") == letter), None)

    def dest_letter(self) -> str | None:
        text = str(self.dest or "").strip()
        if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
            return text[0].upper()
        return None

    def is_destination_drive(self, letter: str) -> bool:
        return any(
            root.upper().startswith(f"{letter}:") for root in self.config.destination_roots
        )

    def selection_payload(self) -> dict[str, Any]:
        return {
            "dest": self.dest,
            "drive": self.selected_letter,
            "sources": list(self.folders),
        }

    # -- events ---------------------------------------------------------

    def _on_volume_select(self, _event: tk.Event) -> None:
        selection = self.volume_tree.selection()
        if not selection:
            return
        letter = selection[0]
        if letter == self.selected_letter:
            return
        self.select_volume(letter)

    def _toggle_folder(self, path: str) -> None:
        var = self.folder_vars[path]
        var.set(not bool(var.get()))
        self._on_folder_toggle(path)

    def _on_folder_toggle(self, path: str) -> None:
        checked = bool(self.folder_vars[path].get())
        key = _path_key(path)
        if checked:
            if key not in {_path_key(item) for item in self.folders}:
                self.folders.append(path)
        else:
            self.folders = [item for item in self.folders if _path_key(item) != key]
        self.reset_plan()
        self.update_buttons()

    def select_volume(self, letter: str) -> None:
        volume = next((v for v in self.volumes if v.get("letter") == letter), None)
        if volume is None:
            return
        self.selected_letter = letter
        folders = [str(path) for path in ((volume.get("camera") or {}).get("folders") or [])]
        self.folders = folders
        self.render_volumes()
        self.render_source()
        self.reset_plan()
        self.render_dest_info()
        self.update_buttons()

    # -- jobs -----------------------------------------------------------

    def _start_job(self, kind: str, label: str, work: Callable[[], Any]) -> None:
        if self.busy:
            return
        self._cancel_event = threading.Event()
        self._job_kind = kind
        self._job_label = label
        self.busy = True
        self.set_job_state(f"{label}中…", True)
        self.update_buttons()
        self.add_activity(label)

        def runner() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - surfaced in the UI
                self._queue.put(("error", kind, label, str(exc)))
            else:
                self._queue.put(("ok", kind, label, result))

        threading.Thread(target=runner, name=f"backupkit-{kind}", daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                try:
                    status, kind, label, payload = self._queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    if status == "progress":
                        self._handle_progress(kind, label, payload)
                        continue
                    if not self.busy or (self._job_kind and kind != self._job_kind):
                        continue
                    if status == "error":
                        self._handle_error(label, str(payload))
                    else:
                        self._handle_success(kind, label, payload)
                except Exception as exc:  # noqa: BLE001 - keep polling after UI errors
                    self.busy = False
                    self._job_kind = ""
                    self.set_job_state("待機中", False)
                    self.update_buttons()
                    self.add_activity("UI 失敗", f"{type(exc).__name__}: {exc}", "err")
        finally:
            self.root.after(80, self._poll_queue)

    def _finish_job(self) -> None:
        self.busy = False
        self._job_kind = ""
        self._job_label = ""
        self.set_job_state("待機中", False)
        self.update_buttons()

    def _handle_success(self, kind: str, label: str, payload: Any) -> None:
        if kind == "scan":
            self.volumes = list(payload.get("volumes") or [])
            self.render_volumes()
            self.volume_message.configure(
                text="" if self.volumes else
                "接続ドライブが見つかりません。USB/カメラを接続して再スキャンしてください。"
            )
            self._auto_select()
            self.render_dest_info()
            self.add_activity("スキャン完了", f"{len(self.volumes)} ボリュームを検出", "ok")
        elif kind == "plan":
            self.render_plan(payload)
            destination = payload.get("destination") or {}
            self.add_activity(
                "プラン", f"{payload.get('action_ja')} / {destination.get('verdict', '?')}", "info"
            )
        elif kind == "dry_run":
            result = payload or {}
            if result.get("plan"):
                self.render_plan(result["plan"])
            count = len(result.get("commands") or [])
            self.add_activity(
                "ドライラン", f"{count} コマンド / 書込みなし（コピーしていません）", "info"
            )
        elif kind == "dedup":
            result = payload or {}
            self.render_dedup(result)
            summary = result.get("summary") or {}
            self.add_activity(
                "重複検出",
                f"{fmt_count(summary.get('groups'))} グループ / "
                f"削除候補 {fmt_count(summary.get('candidate_files'))} ファイル / "
                f"余分 {fmt_bytes(summary.get('candidate_bytes'))}（表示のみ）",
                "info",
            )
        elif kind == "sort":
            result = payload or {}
            self.render_sort(result)
            summary = result.get("summary") or {}
            self.add_activity(
                "振り分け案",
                f"{fmt_count(summary.get('files'))} ファイル / "
                f"{fmt_count(summary.get('folders'))} フォルダ（プレビューのみ）",
                "info",
            )
        elif kind == "run":
            result = payload or {}
            error = str(result.get("error") or "")
            if not result.get("ok") and "キャンセル" in error:
                self.add_activity("キャンセルしました", "", "info")
                self._finish_job()
                return
            if result.get("ok"):
                self.add_activity("バックアップ成功", str(result.get("manifest_path") or ""), "ok")
                self.reset_plan()
                self._finish_job()
                messagebox.showinfo("バックアップ成功", "バックアップが完了しました。", parent=self.root)
                self.scan()
                return
            self.add_activity(
                "バックアップ失敗", error or "robocopy エラー", "err"
            )
            messagebox.showerror(
                "バックアップ失敗",
                f"{error or 'robocopy エラー'}\n\n"
                "保存先の空き容量と接続を確認し、再スキャンしてから実行し直してください。",
                parent=self.root,
            )
            self._finish_job()
            self.scan()
            return
        self._finish_job()

    def _handle_error(self, label: str, message: str) -> None:
        if "キャンセル" in message:
            self.add_activity("キャンセルしました", "", "info")
            self._finish_job()
            return
        self.add_activity(f"{label} 失敗", message, "err")
        self._finish_job()
        messagebox.showerror(
            f"{label} 失敗",
            f"{message}\n\n"
            "USB/カメラと保存先の接続、および設定の保存先パスを確認して再試行してください。",
            parent=self.root,
        )

    def _auto_select(self) -> None:
        letters = [volume.get("letter") for volume in self.volumes]
        if not self.volumes:
            self.selected_letter = None
            self.folders = []
            self.render_source()
            self.reset_plan()
            self.update_buttons()
            return
        if self.selected_letter in letters:
            self.select_volume(self.selected_letter)
            return
        candidates = [
            volume
            for volume in self.volumes
            if (volume.get("camera") or {}).get("is_camera")
            and volume.get("is_usb")
            and not self.is_destination_drive(volume.get("letter", ""))
        ]
        if not candidates:
            candidates = [
                volume for volume in self.volumes if (volume.get("camera") or {}).get("is_camera")
            ]
        if not candidates:
            candidates = [
                volume
                for volume in self.volumes
                if not self.is_destination_drive(volume.get("letter", ""))
            ]
        if not candidates:
            candidates = list(self.volumes)
        self.select_volume(candidates[0].get("letter"))

    # -- commands -------------------------------------------------------

    def scan(self) -> None:
        if self.busy:
            return
        self.volume_message.configure(text="ボリュームを検出しています…")
        self._start_job("scan", "スキャン", lambda: service.scan(self.config, dest=self.dest))

    def browse_destination(self) -> None:
        if self.busy:
            return
        initial = self.dest if Path(str(self.dest or "")).is_dir() else str(config_module.PROJECT_ROOT)
        path = filedialog.askdirectory(
            parent=self.root,
            title="保存先フォルダを選択",
            initialdir=initial,
            mustexist=True,
        )
        if not path:
            return
        if _path_drive_letter(path) in HARD_EXCLUDED_UI_DRIVES:
            messagebox.showwarning(
                "保存先",
                "C: と S: は保存先にできません。別のドライブを選んでください。",
                parent=self.root,
            )
            return
        self.dest_var.set(os.path.normpath(path))
        self.apply_destination()

    def open_destination(self) -> None:
        path = str(self.dest or "").strip()
        if not path or not Path(path).exists():
            messagebox.showwarning(
                "保存先を開く",
                f"保存先が見つかりません:\n{path or '(未入力)'}",
                parent=self.root,
            )
            return
        try:
            os.startfile(path)
        except (AttributeError, OSError) as exc:
            messagebox.showwarning(
                "保存先を開く", f"Explorer を起動できません: {exc}", parent=self.root
            )
            return
        self.add_activity("保存先を開く", path, "info")

    def apply_destination(self) -> None:
        if self.busy:
            return
        value = self.dest_var.get().strip()
        if not value:
            messagebox.showwarning("保存先", "保存先を入力してください。", parent=self.root)
            return
        if _path_drive_letter(value) in HARD_EXCLUDED_UI_DRIVES:
            messagebox.showwarning(
                "保存先",
                "C: と S: は保存先にできません。別のドライブを選んでください。",
                parent=self.root,
            )
            return
        self.dest = value
        self.reset_plan()
        self.render_dest_info()
        self.scan()

    def use_default_destination(self) -> None:
        self.dest = self.config.default_destination
        self.dest_var.set(self.dest)
        self.apply_destination()

    def make_plan(self) -> None:
        if self.busy:
            return
        if not self.selected_letter:
            messagebox.showwarning("プラン作成", "先にボリュームを選択してください。", parent=self.root)
            return
        if not self.folders:
            messagebox.showwarning(
                "プラン作成", "バックアップ対象フォルダを選択してください。", parent=self.root
            )
            return
        payload = self.selection_payload()

        def work() -> dict[str, Any]:
            plan = service.make_plan(
                self.config,
                dest=payload["dest"],
                drive=payload["drive"],
                sources=payload["sources"],
                cancel=self._cancel_event,
                progress=self._progress_callback("plan", "プラン作成"),
            )
            return plan.to_dict(self.config)

        self._start_job("plan", "プラン作成", work)

    def dry_run(self) -> None:
        if self.busy:
            return
        if not self.plan:
            messagebox.showwarning("ドライラン", "先にプランを作成してください。", parent=self.root)
            return
        payload = self.selection_payload()
        self._start_job(
            "dry_run",
            "ドライラン",
            lambda: service.run(
                self.config,
                dest=payload["dest"],
                drive=payload["drive"],
                sources=payload["sources"],
                dry_run=True,
                confirm=False,
                cancel=self._cancel_event,
                progress=self._progress_callback("dry_run", "ドライラン"),
            ),
        )

    def dedup_scan(self) -> None:
        """Detect duplicates for the checked source folders. Display only."""
        if self.busy:
            return
        if not self.selected_letter:
            messagebox.showwarning("重複検出", "先にボリュームを選択してください。", parent=self.root)
            return
        if not self.folders:
            messagebox.showwarning(
                "重複検出",
                "「バックアップ対象」で対象フォルダにチェックを入れてください。\n"
                "ドライブ全体を無条件に走査することはしません。",
                parent=self.root,
            )
            return
        roots = list(self.folders)
        self.dedup_scope.configure(text=dedup_scope_text(roots))
        options = dedup.ScanOptions(
            full_hash=not bool(self.dedup_no_hash_var.get()),
            exclude_cache=bool(self.dedup_exclude_cache_var.get()),
            max_groups=DEDUP_UI_MAX_GROUPS,
        )
        self._start_job(
            "dedup",
            "重複検出",
            lambda: service.dedup_scan(
                self.config,
                roots,
                options=options,
                progress=self._progress_callback("dedup", "重複検出"),
                cancel=self._cancel_event,
            ),
        )

    def open_confirm(self) -> None:
        if self.busy:
            return
        plan = self.plan
        if not plan or plan.get("action") == "skip":
            return
        if not self._ask_confirm(plan):
            return
        payload = self.selection_payload()
        self._start_job(
            "run",
            "バックアップ実行",
            lambda: service.run(
                self.config,
                dest=payload["dest"],
                drive=payload["drive"],
                sources=payload["sources"],
                dry_run=False,
                confirm=True,
                cancel=self._cancel_event,
                progress=self._progress_callback("run", "バックアップ実行"),
            ),
        )

    def _ask_confirm(self, plan: dict[str, Any]) -> bool:
        destination = plan.get("destination") or {}
        totals = plan.get("totals") or {}
        dialog = tk.Toplevel(self.root)
        dialog.title("実コピーを実行します")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.grab_set()
        self._confirm_answer = False

        frame = ttk.Frame(dialog, padding=self._px(2))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="実コピーを実行します", style="Title.TLabel").pack(anchor="w")
        detail = (
            f"保存先 {destination.get('backup_dir') or self.dest} へ "
            f"{fmt_count(totals.get('file_count'))} ファイル / {fmt_bytes(totals.get('bytes'))} をコピーします。\n"
            "既存ファイルは削除しません。"
        )
        ttk.Label(frame, text=detail, wraplength=self._px(58), justify="left").pack(
            anchor="w", pady=(self._px(1), self._px(1.5))
        )
        check_var = tk.BooleanVar(value=False)
        check = ttk.Checkbutton(
            frame, text="保存先・対象・空き容量を確認しました", variable=check_var
        )
        check.pack(anchor="w")

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(self._px(1.5), 0))
        run_button = ttk.Button(buttons, text="実行する", state="disabled")

        def confirm() -> None:
            if not check_var.get():
                return
            self._confirm_answer = True
            dialog.destroy()

        def cancel() -> None:
            self._confirm_answer = False
            dialog.destroy()

        check.configure(command=lambda: run_button.configure(
            state="normal" if check_var.get() else "disabled"
        ))
        run_button.configure(command=confirm)
        run_button.pack(side="right")
        ttk.Button(buttons, text="キャンセル", command=cancel).pack(side="right", padx=(0, self._px(1)))

        dialog.bind("<Escape>", lambda _event: cancel())
        dialog.bind("<Return>", lambda _event: confirm())
        check.focus_set()
        self._center(dialog)
        dialog.wait_window()
        return self._confirm_answer

    def _center(self, window: tk.Toplevel) -> None:
        window.update_idletasks()
        width = window.winfo_reqwidth()
        height = window.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - height) // 3
        window.geometry(f"+{max(0, x)}+{max(0, y)}")

    def show_about(self) -> None:
        messagebox.showinfo(
            APP_TITLE,
            f"backupkit {__version__} / {IDENTITY}\n"
            f"設定: {self.config.path}\n\n"
            "C: と S: はソース・保存先の両方から除外します。\n"
            "robocopy は shell=False で実行し、削除・移動のオプションは使いません。\n"
            "実コピーは確認チェックが必要です。",
            parent=self.root,
        )

    def _report_exception(self, exc_type: Any, exc: Any, tb: Any) -> None:
        message = f"{exc_type.__name__}: {exc}"
        if self.busy:
            # Do not clear job state while the worker thread is still running.
            self.add_activity("UI 失敗", message, "err")
            return
        self._handle_error("UI", message)

    def _capture_ui_state(self) -> dict[str, Any]:
        state = dict(self._ui_state)
        try:
            if self.root.winfo_width() > 1 and self.root.winfo_height() > 1:
                state.update(
                    width=int(self.root.winfo_width()),
                    height=int(self.root.winfo_height()),
                    x=int(self.root.winfo_x()),
                    y=int(self.root.winfo_y()),
                )
        except tk.TclError:
            pass
        sashes: dict[str, int] = {}
        for key, panes in (
            ("main", getattr(self, "main_panes", None)),
            ("right", getattr(self, "right_panes", None)),
            ("dedup", getattr(self, "dedup_panes", None)),
        ):
            if panes is None:
                continue
            try:
                if panes.winfo_height() <= self._px(10):
                    continue
                position = int(panes.sashpos(0))
            except (tk.TclError, IndexError):
                continue
            if position > 0:
                sashes[key] = position
        if sashes:
            state["sashes"] = sashes
        return state

    def on_close(self) -> None:
        if self.busy:
            proceed = messagebox.askyesno(
                "終了の確認",
                "処理中です。終了しますか？（実コピー中なら robocopy は中断されます）",
                parent=self.root,
            )
            if not proceed:
                return
            self._cancel_event.set()
        if self._state_path is not None:
            try:
                save_ui_state(self._state_path, self._capture_ui_state())
            except (OSError, TypeError, ValueError):
                pass
        self.root.destroy()


def launch(config: Config) -> int:
    """Open the desktop UI and block until the window closes."""
    enable_dpi_awareness()
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise BackupError(
            f"デスクトップ UI を開けません（{exc}）。画面のない環境では `python -m backupkit webui` を使ってください。"
        ) from exc
    BackupkitApp(root, config)
    root.mainloop()
    return 0
