"""Real command-line runs of small jobs: what a user sees from start to verdict."""
import datetime
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import unittest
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
        files = (self.dir / ".automation-auditor/reports").glob(f"*.{ext}")
        text = max(files, key=lambda p: p.stat().st_mtime_ns).read_text(encoding="utf-8")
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


class RunDateTests(RunCase):
    FILE = [{"type": "file", "path": "r-${RUN_DATE}"}]

    def test_job_and_checks_get_the_same_date(self):
        touch = sh('touch "r-$RUN_DATE"')
        self.assertEqual(self.run_job(self.FILE, touch, env={"RUN_DATE": "2020-01-01"}).returncode, 0)
        r = self.run_job(self.FILE, touch, "--run-date", "2026-01-02", env={"RUN_DATE": "2020-01-01"})
        self.assertEqual(r.returncode, 0, r.out)
        self.assertTrue((self.dir / "r-2026-01-02").exists())

    def test_run_date_must_be_a_date(self):
        for bad in ("20/11/2026", "2026-13-01", "today"):
            self.assertEqual(self.run_job(self.FILE, "true", "--run-date", bad).returncode, 4)

    def test_inspect_uses_the_date_where_the_job_ran(self):
        (self.dir / "r-2026-11-20").write_text("x")
        self.spec(self.FILE)
        for zone in ("UTC", "Asia/Kolkata", "America/New_York"):
            for started in ("2026-11-20T01:30:00+05:30", "2026-11-20T23:30:00-05:00", "2026-11-20T01:30:00"):
                with self.subTest(zone=zone, started=started):
                    r = self.cli("inspect", "job.json", "--exit-code", "0", "--started-at", started, env={"TZ": zone})
                    self.assertEqual(r.returncode, 0, r.out)


class StoppingTests(RunCase):
    def test_timeout_stops_everything_the_job_started(self):
        r = self.run_job([DONE], sh("echo early; (sleep 2; echo late > late.txt) & wait"), timeout_seconds=0.5)
        self.assertEqual(r.returncode, 2, r.out)
        self.assertIn("timed out after 0.5 s", r.out)
        self.assertIn("early", self.report()["run"]["stdout"])
        time.sleep(2.2)
        self.assertFalse((self.dir / "late.txt").exists())

    def test_background_helper_does_not_hold_up_the_verdict(self):
        t0 = time.monotonic()
        r = self.run_job([DONE], sh("echo done; sleep 20 &"), timeout_seconds=10)
        self.assertEqual(r.returncode, 0, r.out)
        self.assertLess(time.monotonic() - t0, 8)

    def test_stopping_the_tool_stops_the_job(self):
        for sig, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(sig=sig):
                self.spec([DONE], sh("echo $$ > pid; exec sleep 30"))
                pid_file = self.dir / "pid"
                pid_file.unlink(missing_ok=True)
                p = subprocess.Popen([sys.executable, "-m", "automation_auditor", "run", "job.json"], cwd=self.dir,
                                     env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, stderr=subprocess.PIPE)
                for _ in range(100):
                    if pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.05)
                p.send_signal(sig)
                _, err = p.communicate(timeout=10)
                self.assertEqual(p.returncode, code)
                self.assertNotIn(b"Traceback", err)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), 0)

    def test_killed_job_is_explained(self):
        r = self.run_job([DONE], sh("kill -9 $$"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("killed by signal SIGKILL", r.out)


class InspectTests(RunCase):
    def inspect(self, record):
        (self.dir / "rec.json").write_text(record if isinstance(record, str) else json.dumps(record))
        self.spec([DONE])
        return self.cli("inspect", "job.json", "--run-record", "rec.json").returncode

    def test_bad_records_are_config_errors(self):
        for bad in ("{", [1], {}, {"exit_code": "zero"}, {"exit_code": True}, {"exit_code": [0]},
                    {"exit_code": 0, "stdout": ["done"]}, {"exit_code": 0, "started_at": "yesterday"},
                    {"exit_code": 0, "started_at": "2026-11-20T02:00", "finished_at": "2026-11-20T01:00"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.inspect(bad), 4)

    def test_good_records(self):
        for good in ({"exit_code": "0"}, {"exit_code": 0, "started_at": "2026-11-20T01:30:00Z"},
                     {"exit_code": 0, "started_at": 1795000000, "finished_at": 1795000004.5}):
            with self.subTest(good=good):
                self.assertEqual(self.inspect({"stdout": "done", **good}), 0)


class ReportTests(RunCase):
    def test_secret_from_a_variable_is_not_reported(self):
        self.run_job([{**DONE, "contains": "password=${PW}"}], ["echo", "postgres://u:${PW}@h/db"], env={"PW": "s3cr3tpw"})
        for ext in ("json", "md", "html"):
            self.assertNotIn("s3cr3tpw", self.report(ext))

    def test_verdict_is_shown_when_the_report_cannot_be_written(self):
        (self.dir / "blocked").write_text("a file, not a folder")
        for word, verdict, code in (("done", "[OK]", 4), ("no", "[SILENT_FAILURE]", 1)):
            r = self.run_job([DONE], ["echo", word], "--out", "blocked")
            self.assertEqual(r.returncode, code)
            self.assertIn(verdict, r.out)
            self.assertIn("could not write reports", r.err)

    def test_verdict_survives_a_terminal_without_unicode(self):
        r = self.run_job([{**DONE, "contains": "नमस्ते"}], ["echo", "x"], env={"PYTHONIOENCODING": "ascii"})
        self.assertEqual(r.returncode, 1, r.err)
        self.assertIn("SILENT_FAILURE", r.out)

    def test_unknown_times_and_other_alphabets(self):
        self.spec([DONE, {"type": "file", "path": "o/a"}])
        (self.dir / "o").mkdir()
        (self.dir / "o/रिपोर्ट.csv").write_text("x")
        r = self.cli("inspect", "job.json", "--exit-code", "0")
        self.assertIn("duration: -\n", r.out)
        self.assertIn("duration: -\n", self.report("md"))
        self.assertIn("<dt>Duration</dt><dd>-</dd>", self.report("html"))
        self.assertIn("रिपोर्ट.csv", self.report("html").split("Evidence")[-1])

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs a file system that accepts any bytes in names")
    def test_hostile_file_name(self):
        make = "import os; os.mkdir('o'); open(b'o/\\xff\\x1b[31mred', 'w')"
        r = self.run_job([{"type": "file", "path": "o/want"}], [sys.executable, "-c", make])
        self.assertEqual(r.returncode, 1, r.err)
        self.assertNotIn("\x1b", r.out)


class ExplanationTests(RunCase):
    def explain(self, checks, command="true", **extra):
        self.run_job(checks, command, **extra)
        d = self.report()["diagnosis"]
        return d["diagnosis"] + " " + d["likely_cause"]

    def db_check(self, values, **check):
        conn = sqlite3.connect(self.dir / "o.db")
        conn.execute("DROP TABLE IF EXISTS o")
        conn.execute("CREATE TABLE o(i)")
        conn.executemany("INSERT INTO o VALUES (?)", [(v,) for v in values])
        conn.commit()
        conn.close()
        return [{"type": "sqlite", "db": "o.db", **check}]

    def test_rows_that_should_not_exist_are_not_blamed_on_a_retry(self):
        text = self.explain(self.db_check([None], query="SELECT * FROM o WHERE i IS NULL",
                                          expect_rows={"op": "equals", "value": 0}))
        self.assertNotIn("retry", text)
        self.assertIn("should not be there", text)
        text = self.explain(self.db_check([1, 1], query="SELECT i, COUNT(*) FROM o GROUP BY i HAVING COUNT(*) > 1",
                                          expect_rows={"op": "equals", "value": 0}))
        self.assertIn("re-inserted", text)

    def test_too_few_rows_is_a_partial_batch_even_with_a_retry_in_the_log(self):
        for check in ({"query": "SELECT COUNT(*) FROM o", "expect_scalar": {"op": "equals", "value": 10}},
                      {"query": "SELECT * FROM o", "expect_rows": {"op": "gte", "value": 10}}):
            text = self.explain(self.db_check([1] * 7, **check), ["echo", "attempt 1 ok"])
            self.assertIn("only 7 of 10", text)

    def test_wrong_http_status(self):
        with JsonServer({"/x": (500, "oops"), "/y": (200, {"items": [], "errors": [], "warning": None})}) as s:
            text = self.explain([{"type": "http", "url": s.url + "/x"}])
            self.assertIn("HTTP 500 instead of 200", text)
            self.assertNotIn("reported success", text)
            text = self.explain([{"type": "http", "url": s.url + "/y", "json_field": "items", "op": "non_empty"}])
            self.assertNotIn("response mentions", text)

    def test_file_with_the_wrong_content(self):
        report = [{"type": "file", "path": "r.json", "fresh": True, "json_field": "date", "op": "equals",
                   "value": "2026-12-02"}]
        text = self.explain(report, sh("""echo '{"date": "2026-12-01"}' > r.json"""))
        self.assertIn("content is for 2026-12-01, not 2026-12-02", text)
        text = self.explain([{**report[0], "json_field": "n", "op": "gt", "value": 0}], sh("""echo '{"n": 0}' > r.json"""))
        self.assertIn("there is no data in it", text)
        text = self.explain([{"type": "file", "path": "r.csv", "contains": "id"}], sh(": > r.csv"))
        self.assertIn("there is no data in it", text)
        text = self.explain([{"type": "file", "path": "r.csv", "contains": "COMMIT"}], sh("echo half > r.csv"))
        self.assertIn("content is not as expected", text)

    def test_log_line_that_explains_the_failure_is_quoted(self):
        for script, clue in (("echo 'jq: command not found' >&2; : > o.csv", "jq: command not found"),
                             ("echo 'lock file found, another run in progress'", "another run in progress")):
            for tail in ("", "; seq 1 4000"):  # a long log must not push the line out of sight
                text = self.explain([{"type": "file", "path": "o.csv", "contains": "id"}], sh(script + tail))
                self.assertIn(clue, text)

    def test_log_next_to_the_output_is_not_taken_for_the_output(self):
        text = self.explain([{"type": "file", "path": "latest.json"}], sh("echo x > cron.out"))
        self.assertNotIn("cron.out", text)

    def test_promise_to_retry_later_is_not_a_retry(self):
        text = self.explain(self.db_check([1], query="SELECT COUNT(*) FROM o WHERE i < 30",
                                          expect_scalar={"op": "equals", "value": 0}),
                            ["echo", "error during run, will retry tomorrow"])
        self.assertNotIn("re-inserted", text)

    def test_missing_command_and_timeout_are_named(self):
        self.assertIn("no-such-cmd", self.explain([DONE], ["no-such-cmd"]))
        text = self.explain([DONE], sh("echo step 3; sleep 9"), timeout_seconds=0.5)
        self.assertIn("did not finish in time", text)
        self.assertIn("step 3", text)

    def test_real_failure_is_explained_before_a_check_that_could_not_run(self):
        text = self.explain([{"type": "http", "url": "http://127.0.0.1:9/"}, {"type": "file", "path": "want.csv"}])
        self.assertIn("want.csv", text)

    def test_long_folder_path_and_folder_instead_of_file(self):
        folder = "/".join(["a-long-folder-name-for-this"] * 16)
        text = self.explain([{"type": "file", "path": folder + "/want-this.csv"}],
                            sh(f"mkdir -p {folder}; echo > {folder}/want-that.csv"))
        self.assertIn("did not write want-this.csv", text)
        self.assertIn("want-that.csv", text)
        r = self.run_job([{"type": "file", "path": folder}])
        self.assertIn("this is a folder", r.out)


class DemoOptionTests(RunCase):
    def test_demo_that_runs_nothing_is_an_error(self):
        r = self.cli("demo", "--only", "typo")
        self.assertEqual(r.returncode, 4, r.out)
        self.assertIn("04_duplicate_on_retry", r.err)
        self.assertEqual(self.cli("demo", env={"AD_DEMO_DIR": str(self.dir / "none")}).returncode, 4)

    def test_only_one_scenario(self):
        r = self.cli("demo", "--only", "04_duplicate_on_retry")
        self.assertEqual(r.returncode, 0, r.err)
        self.assertIn("1/1 scenarios", r.out)


class ProviderSettingTests(RunCase):
    def test_status_shows_which_provider_will_be_used(self):
        with JsonServer({"/api/tags": (200, {"models": [{"name": "m:1"}]})}) as s:
            for setting, used in (("auto", "ollama"), ("rules", "rules"), ("none", "none")):
                r = self.cli("status", "--model", "m:1",
                             env={"AD_PROVIDER": setting, "AD_OLLAMA_HOST": s.url.removeprefix("http://")})
                self.assertEqual(r.returncode, 0, r.out)
                self.assertIn(f"diagnosis provider: {used} ", r.out)
        r = self.cli("status", env={"AD_PROVIDER": "auto", "AD_OLLAMA_HOST": "127.0.0.1:9"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("diagnosis provider: rules ", r.out)

    def test_another_service_on_the_port(self):
        for routes in ({}, {"/api/tags": (200, [1])}, {"/api/tags": (200, {"models": None})}):
            with JsonServer(routes) as s:
                r = self.cli("status", env={"AD_OLLAMA_HOST": s.url})
            self.assertEqual(r.returncode, 1, r.err)
            self.assertIn("not Ollama", r.out)

    def test_unknown_provider_setting_is_refused(self):
        self.assertEqual(self.run_job([DONE], "true", env={"AD_PROVIDER": "gpt"}).returncode, 4)


class PipeTests(RunCase):
    def test_reader_that_stops_early_does_not_change_the_exit_code(self):
        self.spec([DONE], ["echo", "no"])
        for fmt in ("text", "json", "md"):
            read, write = os.pipe()
            os.close(read)  # nobody is reading, as after "| head -1" has finished
            try:
                p = subprocess.run([sys.executable, "-m", "automation_auditor", "run", "job.json", "--format", fmt],
                                   cwd=self.dir, env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, stdout=write,
                                   stderr=subprocess.PIPE)
            finally:
                os.close(write)
            self.assertEqual((p.returncode, p.stderr), (1, b""))


class PreviousRunTests(RunCase):
    def day(self, n, date, rows=None, *args, **check):
        """One run of a job that writes ``rows`` lines, on the given run date."""
        spec = [{"type": "previous", "name": "usual size", "path": "out.txt", **check}]
        r = self.run_job(spec, sh(f"seq 1 {n} > out.txt" if rows is None else rows), "--run-date", date, *args)
        return r.returncode, r.out

    def test_first_run_sets_the_mark_and_a_big_drop_fails(self):
        code, text = self.day(1000, "2026-12-01")
        self.assertEqual(code, 0, text)
        self.assertIn("No earlier good run", text)
        self.assertEqual(self.day(900, "2026-12-02")[0], 0)
        code, text = self.day(450, "2026-12-03")
        self.assertEqual(code, 1, text)
        self.assertIn("% less", text)
        self.assertIn("only part of its data", text)

    def test_bad_run_does_not_become_the_new_normal(self):
        self.day(1000, "2026-12-01")
        for date in ("2026-12-02", "2026-12-03"):
            self.assertEqual(self.day(450, date)[0], 1)
        self.assertEqual(self.day(1000, "2026-12-04")[0], 0)

    def test_reset_accepts_a_new_normal(self):
        self.day(1000, "2026-12-01")
        self.assertEqual(self.day(100, "2026-12-02")[0], 1)
        self.assertEqual(self.cli("reset", "job.json").returncode, 0)
        self.assertEqual(self.day(100, "2026-12-03")[0], 0)
        self.assertIn("nothing to reset", self.cli("reset", "job.json", "--out", "elsewhere").out)

    def days(self, sizes, **check):
        """Exit codes for one run a day from Tuesday 2026-12-01 on; None leaves a day out."""
        start = datetime.date(2026, 12, 1)
        return [self.day(n, (start + datetime.timedelta(i)).isoformat(), **check)[0]
                for i, n in enumerate(sizes) if n is not None]

    def test_quiet_weekends_are_learned_and_still_watched(self):
        week = [1000, 1000, 1000, 1000, 200, 150, 1000]  # Tuesday to Monday
        self.assertEqual(self.days(week + week), [0] * 14)
        code, text = self.day(100, "2026-12-19")
        self.assertEqual(code, 1, text)  # half of a quiet Saturday
        self.assertIn("the usual Saturday", text)
        self.assertEqual(self.day(500, "2026-12-21")[0], 1)  # a bad Monday is not compared with the quiet Sunday
        self.assertEqual(self.day(1000, "2026-12-21")[0], 0)

    def test_weekend_without_quiet_days_is_held_to_the_usual_size(self):
        self.assertEqual(self.days([1000] * 11), [0] * 11)
        self.assertEqual(self.day(500, "2026-12-12")[0], 1)

    def test_another_quiet_weekday_alarms_once_then_is_known(self):
        week = [1000, 300, 1000, 1000, 1000, 1000, 1000]  # quiet on Wednesdays
        self.assertEqual(self.days(week * 3), [0, 1, 0, 0, 0, 0, 0] + [0] * 14)

    def test_a_job_that_stays_broken_does_not_become_quiet(self):
        self.assertEqual(self.days([1000, 1000, 1000] + [450] * 10), [0] * 3 + [1] * 10)

    def test_one_bad_day_does_not_make_a_quiet_weekday(self):
        self.assertEqual(self.days([1000] * 8 + [450] + [1000] * 6 + [450]), [0] * 8 + [1] + [0] * 6 + [1])

    def test_named_quiet_days(self):
        week = [1000, 1000, 1000, 0, 0, 1000, 1000]
        self.assertEqual(self.days(week * 2, quiet_days=["fri", "Saturday"], must_change=False), [0] * 14)
        self.assertEqual(self.day(200, "2026-12-13", quiet_days=[])[0], 1)
        self.assertEqual(self.day(0, "2026-12-15", quiet_days=["fri"])[0], 1)

    def test_nothing_new_on_a_named_quiet_day(self):
        self.assertEqual(self.day(50, "2026-12-04", must_change=True)[0], 0)
        code, text = self.day(50, "2026-12-05", must_change=True)
        self.assertEqual(code, 1, text)
        self.assertIn('"quiet_days": ["sat"]', text)
        self.assertEqual(self.day(50, "2026-12-05", must_change=True, quiet_days=["sat"])[0], 0)

    def test_one_very_busy_day_does_not_raise_the_mark(self):
        self.assertEqual(self.days([1000, 1000, 1000, 5000, 1000, 1000]), [0] * 6)

    def test_weekly_job_is_compared_with_last_week(self):
        self.assertEqual(self.day(1000, "2026-12-04")[0], 0)
        self.assertEqual(self.day(300, "2026-12-19")[0], 1)

    def test_same_content_on_another_day(self):
        self.assertEqual(self.day(50, "2026-12-01", must_change=True)[0], 0)
        self.assertEqual(self.day(50, "2026-12-01", must_change=True)[0], 0)  # the same day run again
        code, text = self.day(50, "2026-12-02", must_change=True)
        self.assertEqual(code, 1, text)
        self.assertIn("same content as on 2026-12-01", text)
        self.assertEqual(self.day(50, "2026-12-02")[0], 0)  # not asked for: no alarm

    def test_repacked_gzip_with_the_same_content_counts_as_the_same(self):
        for date, code in (("2026-12-01", 0), ("2026-12-02", 1)):
            # gzip stores the file's time, so the two files differ. "touch -t" works on Linux and macOS alike.
            pack = f"seq 1 50 > a; touch -t {date.replace('-', '')}0000 a; gzip -c a > out.gz"
            self.assertEqual(self.day(0, date, pack, path="out.gz", must_change=True)[0], code)

    def test_empty_result_never_becomes_the_mark(self):
        code, text = self.day(0, "2026-12-01", ": > out.txt")
        self.assertEqual(code, 1, text)
        self.assertIn("nothing in its result", text)
        self.assertEqual(self.day(0, "2026-12-01", ": > out.txt", max_drop_percent=100)[0], 0)

    def test_unreadable_result_is_explained(self):
        for script, words in (("echo '<html>' > out.txt", "content is not as expected"), ("true", "was not written")):
            (self.dir / "out.txt").unlink(missing_ok=True)
            code, text = self.day(0, "2026-12-01", script, json_field="items")
            self.assertEqual(code, 1, text)
            self.assertIn(words, text)

    def test_rise_is_checked_only_when_asked_for(self):
        self.day(100, "2026-12-01")
        self.assertEqual(self.day(300, "2026-12-02", max_rise_percent=50)[0], 1)
        self.assertEqual(self.day(300, "2026-12-02")[0], 0)

    def test_json_field_and_database_number(self):
        spec = [{"type": "previous", "path": "o.json", "json_field": "items"},
                {"type": "previous", "db": "o.db", "query": "SELECT COUNT(*) FROM o"}]
        make = ("import json,sqlite3,sys; n=int(sys.argv[1]); json.dump({'items': list(range(n))}, open('o.json','w')); "
                "c=sqlite3.connect('o.db'); c.execute('DROP TABLE IF EXISTS o'); c.execute('CREATE TABLE o(i)'); "
                "c.executemany('INSERT INTO o VALUES (?)', [(i,) for i in range(n)]); c.commit()")
        for n, code in ((40, 0), (35, 0), (20, 1)):
            r = self.run_job(spec, [sys.executable, "-c", make, str(n)])
            self.assertEqual(r.returncode, code, r.out)
        self.assertIn("2 outcome check(s) failed", r.out)
        r = self.run_job([{**spec[0], "json_field": "nope"}], [sys.executable, "-c", make, "40"])
        self.assertEqual(r.returncode, 1, r.out)

    def test_missing_file_broken_history_and_unsaved_runs(self):
        self.assertEqual(self.day(0, "2026-12-01", "true")[0], 1)
        r = self.run_job([{"type": "previous", "path": "out.txt"}], sh("seq 1 9 > out.txt"), "--no-save")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--no-save", r.err)
        self.day(50, "2026-12-01")
        next((self.dir / ".automation-auditor/reports/history").glob("*.json")).write_text("{")
        code, text = self.day(50, "2026-12-02")
        self.assertEqual(code, 3, text)  # can't tell, so not OK
        self.assertEqual(self.cli("reset", "job.json").returncode, 0)
        self.assertEqual(self.day(50, "2026-12-02")[0], 0)

    def test_mistakes_in_the_check_are_rejected(self):
        for bad in ({}, {"path": "a", "db": "b", "query": "SELECT 1"}, {"db": "b"}, {"path": "a", "query": "SELECT 1"},
                    {"path": "a", "max_drop_percent": 120}, {"path": "a", "max_drop_percent": "a lot"},
                    {"path": "a", "max_rise_percent": -1}, {"path": "a", "must_change": "yes"},
                    {"path": "a", "quiet_days": "sat"}, {"path": "a", "quiet_days": ["weekend"]},
                    {"db": "b", "query": "SELECT 1", "json_field": "x"}, {"db": "b", "query": "DELETE FROM x"}):
            with self.subTest(bad=bad):
                self.spec([{"type": "previous", **bad}])
                self.assertEqual(self.cli("validate", "job.json").returncode, 4)
