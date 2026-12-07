"""Local-only web UI (stdlib http.server, no third-party dependency).

The server binds 127.0.0.1 (or ::1) only, rejects non-local Host headers, and
never exposes a shell. Copy jobs run in a background thread so the browser can
poll without holding a single HTTP request open for a multi-hour robocopy.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import uuid
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import IDENTITY, __version__
from .config import Config, ConfigError
from .fingerprint import FingerprintError
from .manifest import ManifestError
from .planner import BackupError
from . import service

WEB_ROOT = Path(__file__).resolve().parent / "web"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
MAX_BODY = 2 * 1024 * 1024
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start(self, kind: str, work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        self.prune()
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": kind,
            "status": "running",
            "created_at": _now(),
            "started_at": _now(),
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job
        thread = threading.Thread(
            target=self._run, args=(job_id, work), name=f"backupkit-{kind}-{job_id}", daemon=True
        )
        thread.start()
        return dict(job)

    def _run(self, job_id: str, work: Callable[[], dict[str, Any]]) -> None:
        try:
            result = work()
            with self._lock:
                job = self._jobs[job_id]
                job.update(
                    status="succeeded",
                    result=result,
                    finished_at=_now(),
                )
        except Exception as exc:  # noqa: BLE001 - job errors are shown in the UI
            with self._lock:
                job = self._jobs[job_id]
                job.update(
                    status="failed",
                    error=str(exc),
                    finished_at=_now(),
                )

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def prune(self, keep: int = 40) -> None:
        with self._lock:
            if len(self._jobs) <= keep:
                return
            finished = sorted(
                (j for j in self._jobs.values() if j["status"] != "running"),
                key=lambda j: j.get("finished_at") or j["created_at"],
            )
            for job in finished[: max(0, len(self._jobs) - keep)]:
                self._jobs.pop(job["id"], None)


class _Handler(BaseHTTPRequestHandler):
    server_version = f"backupkit/{__version__}"
    protocol_version = "HTTP/1.1"

    config: Config
    jobs: JobManager

    # Keep the console quiet; errors are shown in the UI.
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if os.environ.get("BACKUPKIT_UI_LOG"):
            super().log_message(fmt, *args)

    def _local_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        if host.startswith("["):
            host = host.split("]")[0] + "]"
        else:
            host = host.split(":")[0]
        return host in ALLOWED_HOSTS

    def _common_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        )

    def _json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as exc:
            raise BackupError("Content-Length が不正です。") from exc
        if length > MAX_BODY:
            raise BackupError("リクエストが大きすぎます。")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackupError("JSON を解析できません。") from exc
        if not isinstance(data, dict):
            raise BackupError("JSON オブジェクトを送ってください。")
        return data

    def do_GET(self) -> None:  # noqa: N802
        if not self._local_host():
            self._error(403, "localhost 以外からのアクセスは拒否します。")
            return
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/health":
                self._json(200, {"ok": True, "app": "backupkit", "version": __version__, "identity": IDENTITY})
                return
            if path == "/api/config":
                self._json(
                    200,
                    {
                        "ok": True,
                        "version": __version__,
                        "identity": IDENTITY,
                        "config": self.config.to_public_dict(),
                    },
                )
                return
            if path == "/api/scan":
                query = parse_qs(parsed.query)
                fingerprint = (query.get("fingerprint", ["0"])[0] or "").lower() in (
                    "1", "true", "yes", "on"
                )
                drive = (query.get("drive", [None])[0] or None)
                dest = (query.get("dest", [None])[0] or None)
                sources = query.get("source", [])
                data = service.scan(
                    self.config,
                    dest=dest,
                    fingerprint=fingerprint,
                    drive=drive,
                    sources=sources,
                )
                self._json(200, data)
                return
            if path == "/api/job":
                query = parse_qs(parsed.query)
                job_id = (query.get("id", [""])[0] or "").strip()
                job = self.jobs.get(job_id)
                if not job:
                    self._error(404, "ジョブが見つかりません。")
                    return
                self._json(200, {"ok": True, "job": job})
                return

            static = STATIC_FILES.get(path)
            if static:
                filename, content_type = static
                target = WEB_ROOT / filename
                if not target.exists():
                    self._error(404, f"{filename} がありません。")
                    return
                self._bytes(200, target.read_bytes(), content_type)
                return
            self._error(404, "not found")
        except (BackupError, ConfigError, FingerprintError, ManifestError) as exc:
            self._error(400, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"サーバーエラー: {exc}")

    def do_POST(self) -> None:  # noqa: N802
        if not self._local_host():
            self._error(403, "localhost 以外からのアクセスは拒否します。")
            return
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()
            dest = payload.get("dest")
            drive = payload.get("drive")
            sources = payload.get("sources")
            if sources is not None and not (
                isinstance(sources, list) and all(isinstance(s, str) for s in sources)
            ):
                raise BackupError("sources は文字列配列で指定してください。")
            if parsed.path == "/api/plan":
                def work_plan() -> dict[str, Any]:
                    plan = service.make_plan(
                        self.config,
                        dest=str(dest) if dest else None,
                        drive=str(drive) if drive else None,
                        sources=sources,
                    )
                    return plan.to_dict(self.config)

                job = self.jobs.start("plan", work_plan)
                self._json(202, {"ok": True, "job": job})
                return
            if parsed.path == "/api/run":
                dry_run = bool(payload.get("dry_run", False))
                confirm = bool(payload.get("confirm", False))
                if not dry_run and not confirm:
                    raise BackupError("実コピーには confirm=true が必要です。")

                def work_run() -> dict[str, Any]:
                    return service.run(
                        self.config,
                        dest=str(dest) if dest else None,
                        drive=str(drive) if drive else None,
                        sources=sources,
                        dry_run=dry_run,
                        confirm=confirm,
                    )

                job = self.jobs.start("run", work_run)
                self._json(202, {"ok": True, "job": job})
                return
            self._error(404, "not found")
        except (BackupError, ConfigError, FingerprintError, ManifestError) as exc:
            self._error(400, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"サーバーエラー: {exc}")


def serve(
    config: Config,
    host: str | None = None,
    port: int | None = None,
    open_browser: bool = True,
) -> None:
    bind_host = host or config.ui_host
    if bind_host not in ("127.0.0.1", "localhost", "::1"):
        raise BackupError("UI は localhost にのみバインドできます。")
    start_port = port or config.ui_port
    if not 1 <= start_port <= 65535:
        raise BackupError("ポートは 1-65535 にしてください。")

    jobs = JobManager()

    class Handler(_Handler):
        pass

    Handler.config = config
    Handler.jobs = jobs

    class _Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET

    server: ThreadingHTTPServer | None = None
    last_error: OSError | None = None
    for candidate in range(start_port, min(start_port + 10, 65535) + 1):
        try:
            server = _Server((bind_host, candidate), Handler)
            server.daemon_threads = True
            break
        except OSError as exc:
            last_error = exc
    if server is None:
        raise BackupError(f"UI サーバーを起動できません: {last_error}")

    actual_port = server.server_address[1]
    if bind_host == "localhost":
        display_host = "127.0.0.1"
    elif bind_host == "::1":
        display_host = "[::1]"
    else:
        display_host = bind_host
    url = f"http://{display_host}:{actual_port}/"
    print(f"backupkit {__version__} UI: {url}")
    print("停止: Ctrl+C（ローカルホストのみ / shell=False / 削除なし）")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.4)
    finally:
        server.server_close()
