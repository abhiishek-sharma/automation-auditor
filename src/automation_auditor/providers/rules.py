"""Deterministic, offline diagnosis heuristics.

These explain the most common silent-failure patterns from check evidence alone. They do not decide the
verdict (``classify`` does); they only explain it. They also serve as the baseline the LLM is compared with.
"""
from __future__ import annotations

import re
from typing import Any

from ..evidence import last_exception
from .base import Diagnosis

_RETRY_RE = re.compile(r"(?i)\bretr(ying|ied)\b(?! (tomorrow|later|next))|\battempt\s*#?([2-9]|\d\d)|\bretry\s*#?\d")
_DATE_RE = re.compile(r"\b\d{4}-\d\d-\d\d\b")
_DUPLICATE_QUERY_RE = re.compile(r"(?is)\bhaving\b.*>\s*1\b|\bcount\s*\(\s*\*\s*\)\s*-\s*count\s*\(\s*distinct")
_EMPTY_VALUE_RE = re.compile(r"[:=]\s*(\[\s*\]|\{\s*\}|null|none|false|0|\"\"|'')[\s\]}]*$", re.I)
_ERRORISH_RE = re.compile(r"(?i)(fatal|traceback|exception|error|cannot|warn(ing)?|timeout|timed out|partial|failed)")



def _first_line_matching(text: str, pattern: re.Pattern[str]) -> str:
    for line in text.splitlines():
        if pattern.search(line) and not _EMPTY_VALUE_RE.search(line):  # "errors": [] is not an error
            return line.strip()[:200]
    return ""


class RulesProvider:
    name = "rules"

    def diagnose(self, bundle: dict[str, Any]) -> Diagnosis:
        d = self._explain(bundle)
        if bundle.get("verdict") != "REPORTED_FAILURE" and bundle.get("failed_or_errored_checks"):
            run = bundle.get("run", {})
            clue = run.get("log_clue", "")
            if clue and clue[:60] not in d.likely_cause:
                d.likely_cause += f" The job's log says: {clue!r}."
        return d

    def _explain(self, bundle: dict[str, Any]) -> Diagnosis:
        run = bundle.get("run", {})
        logs = f"{run.get('stdout_tail', '')}\n{run.get('stderr_tail', '')}"
        checks = bundle.get("failed_or_errored_checks", [])
        verdict = bundle.get("verdict")

        if verdict == "REPORTED_FAILURE" and run.get("launch_error"):
            return self._d("The job never started, so nothing was done in this run.",
                           f"The command could not be launched: {run['launch_error']}",
                           "Correct the command in the job spec: use the program's full path (cron has a short PATH), "
                           "check that it is executable, and check 'cwd'.",
                           "Run the same command by hand in the job's folder.", "low",
                           "The operating system's own error message is the evidence.")
        if verdict == "REPORTED_FAILURE" and run.get("timed_out"):
            last = next((ln.strip()[:200] for ln in reversed(logs.splitlines()) if ln.strip()), "")
            return self._d(f"The job did not finish in time ({bundle.get('verdict_reason')}).",
                           "The job was slow or stuck" + (f"; its last output was: {last}" if last else
                                                          ", and it printed nothing before it was stopped") + ".",
                           "Give the job's own network and database calls a timeout, or raise timeout_seconds in the "
                           "spec if the job normally takes this long.",
                           "Check what the job was waiting for after its last output.", "medium",
                           "The log shows where the job stopped, not why.")
        if verdict == "REPORTED_FAILURE":
            line = (last_exception(logs) or _first_line_matching(run.get("stderr_tail", ""), _ERRORISH_RE)
                    or _first_line_matching(logs, _ERRORISH_RE) or "no error line found in the log tail")
            return self._d(f"The job reported failure ({bundle.get('verdict_reason')}).",
                           f"See the job's own error output: {line}",
                           "Fix the error the job reported, then re-run it under automation-auditor.",
                           "Read the stderr tail in this report.", "medium",
                           "The job's own exit status is the primary evidence; outcome checks are secondary.")

        for c in checks:
            ev = c.get("evidence", {}) or {}
            if c["type"] in {"file", "previous"} and ev.get("exists") is False:
                # A log written next to the output is not "the output under another name".
                written = [f for f in ev.get("nearby_files", []) if isinstance(f, dict) and f.get("modified_during_run")
                           and f.get("name_similarity", 0) >= 0.6]
                expected_name = ev.get("file") or str(ev.get("path", "")).rsplit("/", 1)[-1]
                if written:
                    best = max(written, key=lambda f: f.get("name_similarity", 0))
                    return self._d(
                        f"The job exited 0 but did not write {expected_name}. During this run it wrote "
                        f"{best['name']} in the same directory instead.",
                        f"Output path or filename is built wrongly (wrote {best['name']}, expected {expected_name}); "
                        "check the date format string or path template.",
                        f"Correct the filename template so it produces {expected_name}, and make the job fail "
                        "(non-zero exit) if the expected file is not present after writing.",
                        f"Compare the code that builds the output path with the expected name {expected_name}.",
                        "low" if best.get("name_similarity", 0) >= 0.7 else "medium",
                        "A file with a similar name was written during the run.")
                return self._d(f"The job exited 0 but the expected file {expected_name} was not written.",
                               "The job skipped its write step, or wrote to another directory.",
                               "Make the job verify its output exists before exiting 0.",
                               "Check the job's working directory and output path settings.", "high",
                               "No file with a similar name was written nearby, so the destination is unknown.")
            if c["type"] == "file" and ev.get("modified_during_run") is False:
                return self._d("The expected file exists but was not rewritten by this run (stale output).",
                               "The job exited early or wrote nothing new, and an old file from an earlier run "
                               "is still there.",
                               "Write output atomically (temp file then rename) and fail if nothing was produced.",
                               "Check the job's logs for an early-exit branch.", "medium",
                               "The file's modified time comes before the run start.")
            if c["type"] in {"file", "previous"} and c["status"] == "fail" and ev.get("exists"):
                return self._file_content(c, ev)
            if c["type"] == "previous" and c["status"] == "fail" and ev.get("value") == 0:
                return self._d(
                    f"The job exited 0 but there is nothing in its result ({c['actual']}).",
                    "The job's source was empty or could not be read, or the job skipped its work.",
                    "Count the records before writing the output, and exit non-zero when there are none.",
                    "Check the job's source (file, database or API) for this run.", "medium",
                    "The result is certainly empty; why is not visible from here.")
            if c["type"] == "previous" and c["status"] == "fail" and ev.get("previous"):
                return self._previous(c, ev)
            if c["type"] == "sqlite" and c["status"] == "fail":
                return self._sqlite(c, ev, logs)
            if c["type"] == "http" and ev.get("status") != ev.get("expected_status"):
                status = ev.get("status")
                return self._d(
                    f"The job exited 0 but the endpoint returned HTTP {status} instead of {ev.get('expected_status')}.",
                    "The service itself is failing." if isinstance(status, int) and status >= 500 else
                    "The address, the credentials or the published resource is not what the check expects.",
                    "Make the job verify this response and exit non-zero when the status is wrong.",
                    "Open the address by hand and check the service's own logs for this run window.", "medium",
                    "The status is certain; the reason for it is not visible from here.")
            if c["type"] == "http" and c["status"] == "fail":
                body = str(ev.get("body_head", ""))
                hint = _first_line_matching(body.replace(",", "\n"), _ERRORISH_RE)
                return self._d(
                    f"The endpoint returned HTTP {ev.get('status')} but the response failed the outcome check "
                    f"({c['actual']}).",
                    "The upstream reported success while sending an empty or partial payload"
                    + (f" (response mentions: {hint})" if hint else "") + "; the job trusts the status code alone.",
                    "Check the response body, not just the status: treat a missing or empty required field as "
                    "a failure (non-zero exit) and retry or alert.",
                    "Check the upstream service's health for this run window.", "medium" if hint else "high",
                    "The body shows the symptom; the upstream root cause is not visible from here.")
            if c["type"] == "output":
                exc_line = last_exception(logs)
                return self._d(f"The job exited 0 but its own output failed a check: {c['expected']}.",
                               "The job logged a problem (or missed its success marker) but still exited 0; "
                               "it may have swallowed an error" + (f" ({exc_line})" if exc_line else "") + ".",
                               "Let the error reach the top level (re-raise) so the job exits non-zero.",
                               "Read the log tail in the evidence.", "medium", "Based on log text only.")
            if c["status"] == "error":
                return self._d(f"The outcome check '{c['name']}' could not be evaluated: {c['actual']}.",
                               "The check's configuration or a dependency (endpoint, DB) is broken, not "
                               "necessarily the job.",
                               "Fix the check configuration or make the dependency reachable.",
                               "Run `automation-auditor validate` on the job spec.", "high",
                               "The outcome is unknown.")
        if checks:
            c = checks[0]
            return self._d(f"Outcome check '{c['name']}' failed: expected {c['expected']}, got {c['actual']}.",
                           "No known pattern matched.", "Inspect the evidence below.",
                           "Compare expected with actual output.", "high", "No heuristic matched.")
        return self._d("No problem found.", "n/a", "n/a", "n/a", "low", "All checks passed.")

    def _previous(self, c: dict[str, Any], ev: dict[str, Any]) -> Diagnosis:
        change = ev.get("change_percent")
        if ev.get("same_as"):
            return self._d(
                f"The job exited 0 but its result is exactly the same as on {ev['same_as']} ({c['actual']}).",
                "The source was not updated, so the job worked on an earlier day's data again.",
                "Check the date or age of the source data before using it, and exit non-zero when it is old.",
                "Check when the source was last updated. If nothing really changed, leave out must_change, "
                "or list the weekdays without new data in quiet_days.", "medium",
                "The content is certainly the same; it can still be right if nothing changed.")
        if isinstance(change, (int, float)) and change < 0:
            return self._d(
                f"The job exited 0 but its result is {abs(change):.0f}% smaller than in {ev.get('compared_with', 'a usual run')} ({c['actual']}).",
                "The source delivered only part of its data, or the job stopped part-way.",
                "Compare the number of records read with the number the source says it has, and exit non-zero on a gap.",
                "Compare the source's record count with an earlier run's.", "medium",
                "The drop is certain; it can still be right if there was less to do.")
        return self._d(
            f"The job exited 0 but its result is much larger than in a usual run ({c['actual']}).",
            "The job ran twice, or the source delivered records more than once.",
            "Make the write idempotent: use a unique key, or replace the day's records instead of adding to them.",
            "Look for duplicate records and for a second run at the same time.", "medium",
            "The rise is certain; it can still be right if there was more to do.")

    def _file_content(self, c: dict[str, Any], ev: dict[str, Any]) -> Diagnosis:
        name, actual = ev.get("file") or "the file", c["actual"]
        want_date, got_date = _DATE_RE.search(c["expected"].rsplit("==", 1)[-1]), _DATE_RE.search(actual)
        if "==" in c["expected"] and want_date and got_date and want_date.group(0) != got_date.group(0):
            return self._d(
                f"The job exited 0 and wrote {name}, but its content is for {got_date.group(0)}, not {want_date.group(0)}.",
                "The source still had an older day's data, or the job worked out the date wrongly.",
                "Compare the date in the source data with the run date before writing, and exit non-zero when they differ.",
                "Check whether the source was updated for this run, then the job's date and time zone.", "medium",
                "The wrong date is certain; whether it came from the source or the job is not.")
        if ev.get("size_bytes") == 0 or _EMPTY_VALUE_RE.search(actual):
            return self._d(
                f"The job exited 0 and wrote {name}, but there is no data in it ({actual}).",
                "The job's source was empty or could not be read, and the job wrote its output anyway.",
                "Count the records before writing the output, and exit non-zero when there are none.",
                "Check the job's source (file, database or API) for this run.", "medium",
                "The output is certainly empty; why the source gave nothing is not visible from here.")
        return self._d(
            f"The job exited 0 and wrote {name}, but its content is not as expected ({actual}).",
            "The job ran on incomplete or changed input, or stopped part-way through writing.",
            "Check the content in the job before it reports success, and write to a temporary file that is renamed at the end.",
            "Compare the start of the file in the evidence with a good day's file.", "high",
            f"The check only shows what is missing: expected {c['expected']}.")

    def _sqlite(self, c: dict[str, Any], ev: dict[str, Any], logs: str) -> Diagnosis:
        expected, actual = c["expected"], c["actual"]
        diff, count, want = _compare(expected, "row count", ev.get("row_count"))
        if diff is None:
            diff, count, want = _compare(expected, "first value", ev.get("scalar"))
        if diff == "more":
            retry_line = _first_line_matching(logs, _RETRY_RE)
            looks_like_duplicates = bool(want or retry_line or "dup" in c["name"].lower()
                                         or _DUPLICATE_QUERY_RE.search(str(ev.get("query", ""))))
            if not looks_like_duplicates:  # a query for rows that should not exist, such as "amount IS NULL"
                return self._d(
                    f"The job exited 0 but the database has records that this check says should not be there ({actual}).",
                    "The job wrote, or did not clean up, records that break this rule.",
                    "Validate records before writing them, and exit non-zero when any are rejected.",
                    "Look at the rows shown in the evidence and find where they came from.", "medium",
                    "The rows are visible; how they got there is not.")
            cause = "Non-idempotent write: a retry re-inserted records that had already been committed"
            if retry_line:
                cause += f" (log: {retry_line!r})"
            return self._d(
                f"The job exited 0 but the database has more matching rows than expected ({actual}).",
                cause + ".",
                "Make the write idempotent: add a UNIQUE constraint on the business key and use "
                "INSERT ... ON CONFLICT DO NOTHING (or UPSERT), or check-then-insert inside one transaction.",
                "Inspect the duplicate rows shown in the evidence, then de-duplicate them manually "
                "after review.",
                "low" if retry_line else "medium",
                "A retry is visible in the logs." if retry_line else "No retry is visible in the logs.")
        if diff == "less" and count > 0:
            return self._d(
                f"The job exited 0 but only {count:g} of {want:g} expected records are in the database "
                "(partial batch).",
                "Some records were dropped without an error: likely a filter, a validation step that skips "
                "rows, or a swallowed per-row exception.",
                "Count input and written records in the job and exit non-zero (or log each rejected row) "
                "when they differ.",
                "Diff the source batch against the table to find which records are missing.", "medium",
                "The counts show the gap; which rows are missing and why is not in the evidence.")
        return self._d(f"The job exited 0 but the database does not hold the expected records ({actual}).",
                       "The job's write was skipped, rolled back, or went to another database.",
                       "Commit explicitly and make the job fail if its write affected 0 rows.",
                       "Check the database path the job uses and its transaction handling.", "medium",
                       "Only the row counts were checked.")

    def _d(self, diagnosis: str, cause: str, fix: str, step: str, unc: str, why: str) -> Diagnosis:
        return Diagnosis(diagnosis=diagnosis, likely_cause=cause, suggested_fix=fix, next_step=step,
                         uncertainty=unc, uncertainty_reason=why, provider=self.name, model="heuristics-v1",
                         latency_ms=0)


def _compare(expected: str, subject: str, actual: Any) -> tuple[str | None, float, float]:
    """Read "row count <= 500" and say whether ``actual`` is "more" or "less" than that allows."""
    m = re.search(re.escape(subject) + r" (==|>=|<=|>|<) (-?\d+(?:\.\d+)?)", expected)
    if not m or isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return None, 0, 0
    op, want = m.group(1), float(m.group(2))
    if op in {"==", "<=", "<"} and (actual > want or (op == "<" and actual == want)):
        return "more", actual, want
    if op in {"==", ">=", ">"} and (actual < want or (op == ">" and actual == want)):
        return "less", actual, want
    return None, actual, want
