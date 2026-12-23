"""Real command-line runs of small jobs: what a user sees from start to verdict."""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from helpers import JsonServer, TempDirCase

ROOT = Path(__file__).resolve().parents[1]


class RunCase(TempDirCase):
    def cli(self, *args, env=None):
        base = {k: v for k, v in os.environ.items() if k != "RUN_DATE" and not k.startswith("AD_")}
        base.update({"PYTHONPATH": str(ROOT / "src"), "AD_PROVIDER": "rules", **(env or {})})
        r = subprocess.run([sys.executable, "-m", "automation_auditor", *map(str, args)], capture_output=True,
                           env=base, cwd=self.dir, timeout=60)
        r.out, r.err = r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
        self.assertNotIn("Traceback", r.err)
        return r

    def spec(self, checks, command="true", **extra):
        path = self.dir / "job.json"
        path.write_text(json.dumps({"name": "job", "command": command, "checks": checks, **extra}))
        return path

    def run_job(self, checks, command="true", *args, env=None, **extra):
        self.spec(checks, command, **extra)
        return self.cli("run", "job.json", *args, env=env)

    def report(self, ext="json"):
        text = sorted((self.dir / ".automation-auditor/reports").glob(f"*.{ext}"))[-1].read_text(encoding="utf-8")
        return json.loads(text) if ext == "json" else text


def sh(script):
    return ["sh", "-c", script]


DONE = {"type": "output", "contains": "done"}


class LongLogTests(RunCase):
    def test_error_early_in_a_long_log_is_caught(self):
        r = self.run_job([{"type": "output", "not_contains": "Traceback"}], sh("echo Traceback here; seq 1 9000"))
        self.assertEqual(r.returncode, 1, r.out)
        self.assertIn("Traceback here", self.report()["checks"][0]["evidence"]["found_in"])

    def test_marker_early_in_a_long_log_is_found(self):
        self.assertEqual(self.run_job([DONE], sh("echo done; seq 1 9000")).returncode, 0)

    def test_check_sees_text_that_the_report_redacts(self):
        r = self.run_job([{"type": "output", "contains": "token: refreshed"}], ["echo", "token: refreshed"])
        self.assertEqual(r.returncode, 0, r.out)
        self.assertNotIn("refreshed", self.report()["run"]["stdout"])

    def test_report_keeps_only_a_redacted_tail(self):
        self.run_job([DONE], sh("echo password=hunter2; seq 1 9000; echo password=hunter2; echo done"))
        run = self.report()["run"]
        self.assertTrue(run["stdout"].startswith("[..."))
        self.assertLess(len(run["stdout"]), 17_000)
        self.assertNotIn("hunter2", run["stdout"])
        self.assertNotIn("full_output", run)


class SqliteRunTests(RunCase):
    def db(self, rows, name="o.db"):
        conn = sqlite3.connect(self.dir / name)
        conn.execute("CREATE TABLE o(i)")
        conn.executemany("INSERT INTO o VALUES (?)", [(i,) for i in range(rows)])
        conn.commit()
        conn.close()

    def rows_check(self, op, value, **extra):
        return [{"type": "sqlite", "db": "o.db", "query": "SELECT * FROM o", "expect_rows": {"op": op, "value": value},
                 **extra}]

    def test_every_row_is_counted(self):
        self.db(12_345)
        self.assertEqual(self.run_job(self.rows_check("equals", 12_345)).returncode, 0)
        r = self.run_job(self.rows_check("lte", 500))
        self.assertEqual(r.returncode, 1, r.out)
        self.assertIn("row count = 12345", r.out)

    def test_broken_evidence_query_does_not_hide_the_failure(self):
        self.db(0)
        r = self.run_job(self.rows_check("gt", 0, evidence_query="SELECT nope FROM o"))
        self.assertEqual(r.returncode, 1, r.out)
        self.assertIn("evidence_query failed", self.report()["checks"][0]["evidence"]["evidence_error"])

    def test_special_characters_in_the_database_name(self):
        self.db(1, "o#1 50%?.db")
        r = self.run_job([{**self.rows_check("equals", 1)[0], "db": "o#1 50%?.db"}])
        self.assertEqual(r.returncode, 0, r.out)


class ExitCodeTests(RunCase):
    def test_usage_mistakes_do_not_look_like_verdicts(self):
        for args in ([], ["run"], ["frobnicate"], ["run", "x.json", "--provider", "gpt"],
                     ["inspect", "x.json", "--exit-code", "abc"]):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args).returncode, 4)
        self.assertEqual(self.cli("--help").returncode, 0)
