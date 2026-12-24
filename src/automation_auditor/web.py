"""A read-only page that shows saved reports in the browser: one job at a time, on a robot mannequin.

It only listens on this computer. It never runs a job, and it only answers GET requests.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .sanitize import clean_text

DEFAULT_PORT = 8765
RUNS_PER_JOB = 30
MAX_FILES = 3000
RUNS_WITH_LOGS = 3
LOG_CHARS = 4000
_NEEDED = {"job": dict, "run": dict, "checks": list, "verdict": dict}
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
}


def _pick(source: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: source.get(k) for k in keys}


def _slim(d: dict[str, Any]) -> dict[str, Any]:
    """The parts of a report that the page shows."""
    if not all(isinstance(d.get(k), t) for k, t in _NEEDED.items()) or not d["job"].get("name"):
        raise ValueError("not a report")
    dg = d.get("diagnosis")
    return {
        "job": _pick(d["job"], "name", "schedule", "expected_outcome", "command"),
        "run": _pick(d["run"], "run_id", "started_at", "exit_code", "timed_out", "duration_seconds", "stdout", "stderr"),
        "checks": [_pick(c, "name", "type", "status", "expected", "actual", "message") for c in d["checks"]],
        "verdict": _pick(d["verdict"], "code", "reason"),
        "diagnosis": dg and _pick(dg, "diagnosis", "likely_cause", "suggested_fix", "next_step", "uncertainty"),
    }


class Reports:
    """The newest reports of each job in a report folder. A file is read again only when it has changed."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._seen: dict[Path, tuple[int, dict[str, Any] | None]] = {}

    def load(self) -> dict[str, Any]:
        stamps = {}
        for path in self.folder.glob("*.json"):
            try:
                stamps[path] = path.stat().st_mtime_ns
            except OSError:  # removed since it was listed
                continue
        newest = sorted(stamps, key=lambda p: stamps[p], reverse=True)[:MAX_FILES]
        seen = {}
        for path in newest:
            known = self._seen.get(path)
            seen[path] = known if known and known[0] == stamps[path] else (stamps[path], self._read(path))
        self._seen = seen
        per_job: dict[str, int] = {}
        reports = []
        for report in sorted((r for _, r in seen.values() if r), key=lambda r: r["run"]["started_at"] or 0, reverse=True):
            n = per_job[report["job"]["name"]] = per_job.get(report["job"]["name"], 0) + 1
            if n > RUNS_PER_JOB:
                continue
            logs = {k: clean_text(report["run"][k] or "", LOG_CHARS, keep="tail") if n <= RUNS_WITH_LOGS else ""
                    for k in ("stdout", "stderr")}
            reports.append({**report, "run": {**report["run"], **logs}})
        return {"folder": str(self.folder), "unreadable": sum(r is None for _, r in seen.values()), "reports": reports}

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            return _slim(json.loads(path.read_text(encoding="utf-8", errors="replace")))
        except (OSError, ValueError, AttributeError, TypeError):
            return None


def page(data: dict[str, Any] | None = None) -> str:
    """The page itself. With ``data`` it stands alone; without, it asks the server for the reports."""
    text = Path(__file__).with_name("web.html").read_text(encoding="utf-8")
    if data is None:
        return text
    inline = json.dumps(data).replace("<", "\\u003c")  # a log may contain "</script>"
    return text.replace('type="application/json">null<', f'type="application/json">{inline}<', 1)


def make_server(folder: Path, port: int) -> ThreadingHTTPServer:
    reports = Reports(folder)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            # Another website could point its own name at 127.0.0.1 and read the logs, so only local names count.
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            path = self.path.split("?", 1)[0]
            if host not in {"127.0.0.1", "localhost"}:
                self._send(403, "text/plain", "Open this page as http://127.0.0.1\n")
            elif path == "/":
                self._send(200, "text/html", page())
            elif path == "/api/reports":
                self._send(200, "application/json", json.dumps(reports.load()))
            else:
                self._send(404, "text/plain", "Not found\n")

        def _send(self, status: int, kind: str, text: str) -> None:
            body = text.encode("utf-8", "replace")
            self.send_response(status)
            for name, value in {"Content-Type": f"{kind}; charset=utf-8", "Content-Length": str(len(body)), **_HEADERS}.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the tab was closed

        def log_message(self, *args: Any) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
