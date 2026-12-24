"""The browser view: what it reads, what it serves, and that it stays on this computer."""
import json
import os
import socket
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from automation_auditor.web import RUNS_PER_JOB, RUNS_WITH_LOGS, Reports, make_server, page
from helpers import TempDirCase


def report(name="nightly", run=1, code="OK", **over):
    return {"job": {"name": name, "schedule": "daily", "expected_outcome": "a file", "command": "sh job.sh"},
            "run": {"run_id": f"{name}-{run}", "started_at": 1_800_000_000 + run, "exit_code": 0, "timed_out": False,
                    "duration_seconds": 1.5, "stdout": "done", "stderr": ""},
            "checks": [{"name": "written", "type": "file", "status": "pass", "expected": "x", "actual": "y",
                        "message": "", "evidence": {"path": "/secret/place"}}],
            "verdict": {"code": code, "reason": "r"}, "diagnosis": None, **over}


class WebTests(TempDirCase):
    def put(self, *reports):
        for r in reports:
            (self.dir / f"{r['run']['run_id']}.json").write_text(json.dumps(r))

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "automation_auditor", "web", *args], cwd=self.dir,
                              env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
                              capture_output=True, text=True, timeout=20)

    def serve(self):
        server = make_server(self.dir, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def get(self, port, path, **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as res:
            return res.headers, res.read().decode()

    def test_reads_the_newest_runs_and_skips_other_files(self):
        self.put(*[report(run=i) for i in range(RUNS_PER_JOB + 5)], report("weekly"))
        for name, text in {"broken.json": "{", "list.json": "[]", "other.json": '{"job": {}}'}.items():
            (self.dir / name).write_text(text)
        data = Reports(self.dir).load()
        nightly = [r for r in data["reports"] if r["job"]["name"] == "nightly"]
        self.assertEqual(len(nightly), RUNS_PER_JOB)
        self.assertEqual(nightly[0]["run"]["run_id"], f"nightly-{RUNS_PER_JOB + 4}")
        self.assertEqual([bool(r["run"]["stdout"]) for r in nightly[:RUNS_WITH_LOGS + 1]], [True] * RUNS_WITH_LOGS + [False])
        self.assertEqual(data["unreadable"], 3)
        self.assertNotIn("/secret/place", json.dumps(data))

    def test_sees_new_and_removed_reports(self):
        reports = Reports(self.dir / "none-yet")
        self.assertEqual(reports.load()["reports"], [])
        reports = Reports(self.dir)
        self.put(report())
        self.assertEqual(len(reports.load()["reports"]), 1)
        self.put(report(run=2, code="SILENT_FAILURE"))
        self.assertEqual(reports.load()["reports"][0]["verdict"]["code"], "SILENT_FAILURE")
        for f in self.dir.glob("*.json"):
            f.unlink()
        self.assertEqual(reports.load()["reports"], [])

    def test_server_answers_only_local_names(self):
        self.put(report())
        port = self.serve()
        headers, text = self.get(port, "/")
        self.assertIn("<title>Automation Doctor</title>", text)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(json.loads(self.get(port, "/api/reports")[1])["reports"][0]["job"]["name"], "nightly")
        for path, host, status in (("/api/reports", "evil.example", 403), ("/../pyproject.toml", "localhost", 404)):
            with self.assertRaises(urllib.error.HTTPError) as got:
                self.get(port, path, Host=host)
            self.assertEqual(got.exception.code, status)
            got.exception.close()

    def test_export_keeps_a_log_from_ending_the_script(self):
        nasty = report()
        nasty["run"]["stdout"] = "</script><script>alert(1)</script>"
        self.put(nasty)
        r = self.cli("--out", ".", "--export", "view.html")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (self.dir / "view.html").read_text()
        self.assertNotIn("<script>alert", text)
        self.assertEqual(text.count("</script>"), page().count("</script>"))

    def test_mistakes_exit_4(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            for args in (["--export", "view.html"], ["--port", "70000"], ["--port", str(busy.getsockname()[1])]):
                r = self.cli("--no-open", *args)
                self.assertEqual(r.returncode, 4, args)
                self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
