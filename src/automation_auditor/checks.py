"""Deterministic outcome checks.

Each check returns a ``CheckResult`` with status:
  * ``pass``  – the expected outcome is present
  * ``fail``  – the outcome is missing or wrong (this is what catches "reported success, wrong outcome")
  * ``error`` – the check itself could not be evaluated (bad query, unreachable endpoint, ...)

Checks only read. SQLite databases are opened read-only; HTTP checks only issue GET requests.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import gzip
import hashlib
import http.client
import json
import math
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .history import WEEKDAYS, drop_percent, weekday
from .sanitize import clean_obj, clean_text

if TYPE_CHECKING:  # pragma: no cover
    from .history import History
    from .runner import RunRecord

PASS, FAIL, ERROR = "pass", "fail", "error"
MTIME_TOLERANCE_S = 1.0
MAX_JSON_BYTES = 50_000_000  # JSON has to be loaded whole; text searches read any size in pieces
MAX_BODY_BYTES = 20_000_000
COMMON_OPTIONS = {"type", "name", "description"}
OPS = {"exists", "equals", "not_equals", "non_empty", "empty", "gte", "lte", "gt", "lt", "contains", "matches"}


@dataclass
class CheckResult:
    name: str
    type: str
    status: str
    expected: str
    actual: str
    message: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CheckContext:
    cwd: Path
    run: "RunRecord"
    history: "History | None" = None  # only 'previous' checks use it
    run_date: str = ""


# --------------------------------------------------------------------------- assertions

_MISSING = object()


def get_field(data: Any, path: str) -> Any:
    """Look up a dotted path such as ``data.items.0.id``. Returns ``_MISSING`` if absent."""
    cur = data
    for part in [p for p in path.split(".") if p]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and re.fullmatch(r"-?\d+", part) and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


def describe_expectation(op: str, value: Any = None, subject: str = "value") -> str:
    words = {
        "exists": f"{subject} exists", "non_empty": f"{subject} is non-empty", "empty": f"{subject} is empty",
        "equals": f"{subject} == {value!r}", "not_equals": f"{subject} != {value!r}",
        "gte": f"{subject} >= {value!r}", "lte": f"{subject} <= {value!r}", "gt": f"{subject} > {value!r}",
        "lt": f"{subject} < {value!r}", "contains": f"{subject} contains {value!r}",
        "matches": f"{subject} matches /{value}/",
    }
    return words.get(op, f"{subject} {op} {value!r}")


def assert_value(actual: Any, op: str, value: Any = None) -> bool:
    if op == "exists":
        return actual is not _MISSING
    if actual is _MISSING:
        return False
    if op == "non_empty":
        return actual not in (None, "", [], {})
    if op == "empty":
        return actual in (None, "", [], {})
    if op == "equals":
        if isinstance(actual, bool) and not isinstance(value, bool):
            return False  # Python says True == 1, but JSON true is not the number 1
        return actual == value
    if op == "not_equals":
        return actual != value
    if op in {"gte", "lte", "gt", "lt"}:
        try:
            a, b = float(actual), float(value)
        except (TypeError, ValueError):
            return False
        return {"gte": a >= b, "lte": a <= b, "gt": a > b, "lt": a < b}[op]
    if op == "contains":
        if isinstance(actual, (list, dict)):
            return value in actual
        return str(value) in str(actual)
    if op == "matches":
        return re.search(str(value), str(actual)) is not None
    raise ValueError(f"unknown op {op!r}")


def show(value: Any, limit: int = 300) -> str:
    if value is _MISSING:
        return "<missing>"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = repr(value)
    return clean_text(text, limit, keep="head")


def _validate_op(check: dict[str, Any], key: str = "op") -> str | None:
    op = check.get(key)
    if not isinstance(op, str) or op not in OPS:
        return f"'{key}' must be one of {sorted(OPS)}"
    if op in {"exists", "non_empty", "empty"}:
        return f"'value' has no effect with op '{op}'; use an op such as 'equals'" if "value" in check else None
    if "value" not in check:
        return f"op '{op}' needs a 'value'"
    if op in {"gte", "lte", "gt", "lt"} and not _is_number(check["value"]):
        return f"op '{op}' needs a number as 'value', got {check['value']!r}"
    if op in {"contains", "matches"} and check["value"] in (None, ""):
        return f"op '{op}' needs a 'value' that is not empty"
    if op == "matches":
        try:
            re.compile(str(check["value"]))
        except re.error as exc:
            return f"invalid regex: {exc}"
    return None


def _is_number(value: Any) -> bool:
    try:
        return not isinstance(value, bool) and math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _validate_field_or_text(check: dict[str, Any]) -> str | None:
    """Shared by file and http checks: a JSON field with an op, or a text search, not both."""
    if "json_field" in check:
        if not isinstance(check["json_field"], str) or not check["json_field"]:
            return "'json_field' must be a path such as \"items.0.id\""
        if "contains" in check:
            return "use either 'json_field' or 'contains'; add a second check for the other"
        check.setdefault("op", "exists")
        return _validate_op(check)
    for key in ("op", "value"):
        if key in check:
            return f"'{key}' needs a 'json_field' to look at"
    return _validate_text(check, "contains") if "contains" in check else None


def _validate_text(check: dict[str, Any], key: str) -> str | None:
    value = check[key]
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or value == "":
        return f"'{key}' must be text that is not empty, got {value!r}"
    return None


def _assertion(check: dict[str, Any]) -> tuple[str, Any]:
    return check.get("op", "non_empty"), check.get("value")


# --------------------------------------------------------------------------- file check

def _ts(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


class FileCheck:
    """Expected file exists, (optionally) was written during this run, and has the right content."""

    OPTIONS = {"path", "fresh", "json_field", "op", "value", "contains"}

    @staticmethod
    def validate(check: dict[str, Any]) -> str | None:
        if not isinstance(check.get("path"), str) or not check["path"]:
            return "'path' is required"
        if not isinstance(check.get("fresh", False), bool):
            return f"'fresh' must be true or false (no quotes), got {check['fresh']!r}"
        return _validate_field_or_text(check)

    @staticmethod
    def evaluate(check: dict[str, Any], ctx: CheckContext) -> CheckResult:
        raw_path = Path(check["path"]).expanduser()
        path = raw_path if raw_path.is_absolute() else ctx.cwd / raw_path
        name = check["name"]
        fresh = bool(check.get("fresh", False))
        result = CheckResult(name=name, type="file", status=PASS, expected="", actual="")
        exp = [f"file {check['path']} exists"]
        if fresh:
            exp.append("written during this run")
        field_name = check.get("json_field")
        if field_name is not None:
            op, value = _assertion(check)
            exp.append("JSON " + describe_expectation(op, value, field_name))
        elif "contains" in check:
            exp.append(f"text contains {check['contains']!r}")
        result.expected = "; ".join(exp)
        ev: dict[str, Any] = {"file": path.name, "path": str(path)}  # a long path is cut short, the name isn't
        result.evidence = ev

        if path.is_dir():
            result.status, result.actual = FAIL, "this is a folder, not a file"
            result.message = "Point 'path' at a file inside the folder"
            return result
        if not path.is_file():
            result.status = FAIL
            result.actual = "file does not exist"
            ev["exists"] = False
            ev["nearby_files"] = _nearby(path, ctx.run.started_at)
            near_written = [f["name"] for f in ev["nearby_files"] if f.get("modified_during_run")]
            result.message = f"Expected file is missing: {path.name}"
            if near_written:
                result.message += f"; files written in the same directory during this run: {', '.join(near_written)}"
            return result

        st = path.stat()
        ev.update(exists=True, size_bytes=st.st_size, modified_at=_ts(st.st_mtime))
        if fresh:
            if ctx.run.started_at is None:
                result.status = ERROR
                result.actual = "file exists, but run start time is unknown"
                result.message = "Freshness cannot be verified without a run start time (pass --started-at)"
                return result
            is_fresh = st.st_mtime + MTIME_TOLERANCE_S >= ctx.run.started_at
            ev["modified_during_run"] = is_fresh
            ev["run_started_at"] = _ts(ctx.run.started_at)
            if not is_fresh:
                result.status = FAIL
                result.actual = f"file is stale: last modified {_ts(st.st_mtime)}, before the run started"
                result.message = "The file was not rewritten by this run"
                return result

        with path.open(encoding="utf-8", errors="replace") as fh:
            ev["content_head"] = clean_text(fh.read(2000), 800, keep="head")

        if field_name is not None:
            if st.st_size > MAX_JSON_BYTES:
                result.status = ERROR
                result.actual = f"file too large to read as JSON ({st.st_size} bytes, limit {MAX_JSON_BYTES})"
                return result
            try:
                data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                result.status = FAIL
                result.actual = f"file is not valid JSON ({exc.msg} at line {exc.lineno})"
                return result
            op, value = _assertion(check)
            actual = get_field(data, field_name)
            result.actual = f"{field_name} = {show(actual)}"
            if not assert_value(actual, op, value):
                result.status = FAIL
                result.message = f"Field check failed: expected {describe_expectation(op, value, field_name)}"
            return result
        if "contains" in check:
            needle = str(check["contains"])
            found = _file_contains(path, needle)
            result.actual = "text found" if found else "text not found"
            if not found:
                result.status = FAIL
                result.message = f"File does not contain {needle!r}"
            return result
        result.actual = f"file exists ({st.st_size} bytes)"
        return result


def _file_contains(path: Path, needle: str, chunk_chars: int = 1_000_000) -> bool:
    """Search a text file of any size without loading it whole."""
    tail = ""
    with path.open(encoding="utf-8", errors="replace") as fh:
        while chunk := fh.read(chunk_chars):
            if needle in tail + chunk:
                return True
            tail = (tail + chunk)[-(len(needle) - 1):] if len(needle) > 1 else ""
    return False


def _nearby(path: Path, started_at: float | None, limit: int = 15) -> list[dict[str, Any]]:
    """List siblings of a missing file, closest names first, to show where output went instead."""
    parent = path.parent
    if not parent.is_dir():
        return [{"note": f"directory {parent} does not exist"}]
    entries = []
    for child in parent.iterdir():
        if not child.is_file():
            continue
        st = child.stat()
        entry: dict[str, Any] = {"name": child.name, "size_bytes": st.st_size, "modified_at": _ts(st.st_mtime),
                                 "name_similarity": round(difflib.SequenceMatcher(None, child.name, path.name).ratio(), 2)}
        if started_at is not None:
            entry["modified_during_run"] = st.st_mtime + MTIME_TOLERANCE_S >= started_at
        entries.append(entry)
    entries.sort(key=lambda e: (-e.get("modified_during_run", False), -e["name_similarity"]))
    return entries[:limit]


# --------------------------------------------------------------------------- sqlite check

class SqliteCheck:
    """Run a read-only query and assert on the row count or the first value."""

    OPTIONS = {"db", "query", "params", "expect_rows", "expect_scalar", "evidence_query", "evidence_params"}

    @staticmethod
    def validate(check: dict[str, Any]) -> str | None:
        if not isinstance(check.get("db"), str) or not check["db"]:
            return "'db' is required"
        if not isinstance(check.get("query"), str) or not check["query"].strip():
            return "'query' is required"
        if not re.match(r"(?is)^\s*(select|with)\b", check["query"]):
            return "'query' must be a SELECT (checks are read-only)"
        if "expect_rows" not in check and "expect_scalar" not in check:
            return "set 'expect_rows' or 'expect_scalar', e.g. {\"op\": \"equals\", \"value\": 1}"
        for key in ("params", "evidence_params"):
            if not isinstance(check.get(key, []), (list, dict)):
                return f"'{key}' must be a list, e.g. [\"A-1001\"]"
        if not isinstance(check.get("evidence_query", ""), str):
            return "'evidence_query' must be text"
        for key in ("expect_rows", "expect_scalar"):
            if key in check:
                if not isinstance(check[key], dict):
                    return f"'{key}' must be an object"
                problem = _validate_op(check[key])
                if problem:
                    return f"{key}: {problem}"
        return None

    @staticmethod
    def evaluate(check: dict[str, Any], ctx: CheckContext) -> CheckResult:
        raw_path = Path(check["db"]).expanduser()
        db = raw_path if raw_path.is_absolute() else ctx.cwd / raw_path
        result = CheckResult(name=check["name"], type="sqlite", status=PASS, expected="", actual="",
                             evidence={"db": str(db), "query": check["query"]})
        exps = []
        if "expect_rows" in check:
            exps.append(describe_expectation(check["expect_rows"]["op"], check["expect_rows"].get("value"), "row count"))
        if "expect_scalar" in check:
            exps.append(describe_expectation(check["expect_scalar"]["op"], check["expect_scalar"].get("value"),
                                             "first value"))
        result.expected = f"query on {db.name}: " + "; ".join(exps)
        if not db.is_file():
            result.status = FAIL
            result.actual = "database file does not exist"
            return result
        try:
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error as exc:
            result.status, result.actual = ERROR, f"cannot open database: {exc}"
            return result
        try:
            conn.execute("PRAGMA query_only = ON")
            cur = conn.execute(check["query"], check.get("params", []))
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(500)
            row_count = len(rows)
            while batch := cur.fetchmany(10_000):  # keep the sample small, but count every row
                row_count += len(batch)
            result.evidence["columns"] = cols
            result.evidence["rows_sample"] = [list(r) for r in rows[:10]]
            result.evidence["row_count"] = row_count
            if check.get("evidence_query"):
                result.evidence["evidence_query"] = check["evidence_query"]
                try:
                    ecur = conn.execute(check["evidence_query"], check.get("evidence_params", []))
                    result.evidence["evidence_columns"] = [d[0] for d in ecur.description or []]
                    result.evidence["evidence_rows"] = [list(r) for r in ecur.fetchmany(20)]
                except sqlite3.Error as exc:  # extra detail only; it must not change the result
                    result.evidence["evidence_error"] = f"evidence_query failed: {exc}"
        except sqlite3.Error as exc:
            result.status, result.actual = ERROR, f"query failed: {exc}"
            return result
        finally:
            conn.close()

        actual_parts, failed = [], []
        if "expect_rows" in check:
            e = check["expect_rows"]
            actual_parts.append(f"row count = {row_count}")
            if not assert_value(row_count, e["op"], e.get("value")):
                failed.append(describe_expectation(e["op"], e.get("value"), "row count"))
        if "expect_scalar" in check:
            e = check["expect_scalar"]
            scalar = rows[0][0] if rows and rows[0] else _MISSING
            actual_parts.append(f"first value = {show(scalar)}")
            result.evidence["scalar"] = None if scalar is _MISSING else scalar
            if not assert_value(scalar, e["op"], e.get("value")):
                failed.append(describe_expectation(e["op"], e.get("value"), "first value"))
        result.actual = "; ".join(actual_parts)
        if failed:
            result.status = FAIL
            result.message = "Expected " + " and ".join(failed)
        return result


# --------------------------------------------------------------------------- http check

class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but keep the spec's own headers (often a token) from reaching another server."""

    def __init__(self, own_headers: set[str], follow: bool):
        self.own_headers, self.follow = {h.lower() for h in own_headers}, follow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.follow:
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not _same_server(req.full_url, newurl):
            new.headers = {k: v for k, v in new.headers.items() if k.lower() not in self.own_headers}
        return new


def _same_server(old: str, new: str) -> bool:
    a, b = urllib.parse.urlsplit(old), urllib.parse.urlsplit(new)
    if a.hostname != b.hostname:
        return False
    default = {"http": 80, "https": 443}
    ports = (a.port or default.get(a.scheme), b.port or default.get(b.scheme))
    if (a.scheme, b.scheme, ports) == ("http", "https", (80, 443)):
        return True  # the usual upgrade to https
    return a.scheme == b.scheme and ports[0] == ports[1]


class HttpCheck:
    """GET a URL; assert on status and (optionally) a JSON field or substring of the body."""

    OPTIONS = {"url", "expect_status", "json_field", "op", "value", "contains", "headers", "timeout_seconds"}

    @staticmethod
    def validate(check: dict[str, Any]) -> str | None:
        url = check.get("url")
        if not isinstance(url, str) or not re.match(r"(?i)^https?://", url):
            return "'url' must be an http(s) URL"
        if re.search(r"[\s\x00-\x1f]", url):
            return "'url' contains a space or line break; write a space as %20"
        if not re.fullmatch(r"[1-5]\d\d", str(check.get("expect_status", 200))):
            return f"'expect_status' must be one HTTP status such as 200, got {check['expect_status']!r}"
        if not isinstance(check.get("headers") or {}, dict):
            return "'headers' must be an object, e.g. {\"Accept\": \"application/json\"}"
        if not _is_number(check.get("timeout_seconds", 10)) or float(check.get("timeout_seconds", 10)) <= 0:
            return "'timeout_seconds' must be a number above 0"
        return _validate_field_or_text(check)

    @staticmethod
    def evaluate(check: dict[str, Any], ctx: CheckContext) -> CheckResult:
        url = check["url"]
        expect_status = int(check.get("expect_status", 200))
        result = CheckResult(name=check["name"], type="http", status=PASS, expected="", actual="",
                             evidence={"url": clean_text(url, 300)})
        exp = [f"GET {clean_text(url, 200)} returns HTTP {expect_status}"]
        field_name = check.get("json_field")
        if field_name is not None:
            exp.append("JSON " + describe_expectation(check["op"], check.get("value"), field_name))
        elif "contains" in check:
            exp.append(f"body contains {check['contains']!r}")
        result.expected = "; ".join(exp)

        headers = {"User-Agent": "automation-auditor/0.1", "Accept": "application/json, */*"}
        own = {str(k): str(v) for k, v in (check.get("headers") or {}).items()}
        headers.update(own)
        req = urllib.request.Request(url, headers=headers, method="GET")
        # A check that expects a redirect status looks at the redirect itself.
        opener = urllib.request.build_opener(_Redirects(set(own), follow=not 300 <= expect_status < 400))
        t0 = time.monotonic()
        try:
            with opener.open(req, timeout=float(check.get("timeout_seconds", 10))) as resp:
                status, body = resp.status, resp.read(MAX_BODY_BYTES + 1)
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            status, body, ctype = exc.code, exc.read(MAX_BODY_BYTES + 1), exc.headers.get("Content-Type", "")
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            result.status = ERROR
            result.actual = f"request failed: {clean_text(getattr(exc, 'reason', exc), 200)}"
            return result
        text = body.decode("utf-8", errors="replace")
        result.evidence.update(status=status, expected_status=expect_status, content_type=clean_text(ctype, 100),
                               latency_ms=round((time.monotonic() - t0) * 1000), body_head=clean_text(text, 1200, keep="head"))
        actual = [f"HTTP {status}"]
        if status != expect_status:
            result.status = FAIL
            result.actual = actual[0]
            result.message = f"Expected HTTP {expect_status}"
            return result
        if len(body) > MAX_BODY_BYTES and (field_name is not None or "contains" in check):
            result.status = ERROR
            result.actual = f"HTTP {status}, body too large to inspect (over {MAX_BODY_BYTES} bytes)"
            return result
        if field_name is not None:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                result.status, result.actual = FAIL, f"HTTP {status}, body is not JSON"
                return result
            value = get_field(data, field_name)
            actual.append(f"{field_name} = {show(value)}")
            if not assert_value(value, check["op"], check.get("value")):
                result.status = FAIL
                result.message = (f"HTTP {status} but response failed: "
                                  f"{describe_expectation(check['op'], check.get('value'), field_name)}")
        elif "contains" in check:
            found = str(check["contains"]) in text
            actual.append("text found" if found else "text not found")
            if not found:
                result.status = FAIL
                result.message = f"HTTP {status} but body does not contain {check['contains']!r}"
        result.actual = ", ".join(actual)
        return result


# --------------------------------------------------------------------------- output check

class OutputCheck:
    """Assert on the job's own stdout/stderr (e.g. 'rows written: N', no 'WARNING')."""

    OPTIONS = {"stream", "contains", "not_contains", "matches"}

    @staticmethod
    def validate(check: dict[str, Any]) -> str | None:
        if check.get("stream", "stdout") not in {"stdout", "stderr"}:
            return "'stream' must be stdout or stderr"
        keys = [k for k in ("contains", "not_contains", "matches") if k in check]
        if len(keys) != 1:
            return "set exactly one of 'contains', 'not_contains', 'matches'"
        problem = _validate_text(check, keys[0])
        if problem:
            return problem
        if keys[0] == "matches":
            try:
                re.compile(str(check["matches"]))
            except re.error as exc:
                return f"invalid regex: {exc}"
        return None

    @staticmethod
    def evaluate(check: dict[str, Any], ctx: CheckContext) -> CheckResult:
        stream = check.get("stream", "stdout")
        text = ctx.run.full_output.get(stream, getattr(ctx.run, stream))  # the whole log, not the report's tail
        result = CheckResult(name=check["name"], type="output", status=PASS, expected="", actual="",
                             evidence={"stream": stream})
        if "contains" in check:
            ok = str(check["contains"]) in text
            result.expected = f"{stream} contains {check['contains']!r}"
        elif "not_contains" in check:
            pos = text.find(str(check["not_contains"]))
            ok = pos < 0
            result.expected = f"{stream} does not contain {check['not_contains']!r}"
            if not ok:
                result.evidence["found_in"] = clean_text(text[max(0, pos - 200):pos + 600], 800, keep="head")
        else:
            m = re.search(str(check["matches"]), text)
            ok = m is not None
            result.expected = f"{stream} matches /{check['matches']}/"
            if m:
                result.evidence["match"] = clean_text(m.group(0), 200)
        result.actual = "as expected" if ok else "text found" if "not_contains" in check else "text not found"
        if not ok:
            result.status = FAIL
            result.evidence["tail"] = clean_text(text, 800)
        return result


# --------------------------------------------------------------------------- previous check

class PreviousCheck:
    """Compare the size of the result with earlier good runs: half the data, or the same data again."""

    OPTIONS = {"path", "json_field", "db", "query", "params", "max_drop_percent", "max_rise_percent", "must_change",
               "quiet_days"}
    DEFAULT_DROP = 30
    DEFAULT_QUIET = ["sat", "sun"]

    @staticmethod
    def validate(check: dict[str, Any]) -> str | None:
        if ("path" in check) == ("db" in check):
            return "set either 'path' (a file) or 'db' and 'query' (a number from SQLite)"
        if "path" in check:
            if not isinstance(check["path"], str) or not check["path"]:
                return "'path' must be a file name"
            if "query" in check or "params" in check:
                return "'query' and 'params' need a 'db', not a 'path'"
            if "json_field" in check and (not isinstance(check["json_field"], str) or not check["json_field"]):
                return "'json_field' must be a path such as \"items\""
        else:
            if "json_field" in check:
                return "'json_field' needs a 'path', not a 'db'"
            problem = SqliteCheck.validate({"expect_rows": {"op": "exists"}, **check})
            if problem:
                return problem
        for key, low, high in (("max_drop_percent", 0, 100), ("max_rise_percent", 0, math.inf)):
            if key in check and not (_is_number(check[key]) and low <= float(check[key]) <= high):
                return f"'{key}' must be a number" + (" from 0 to 100" if high == 100 else " of 0 or more")
        if not isinstance(check.get("must_change", False), bool):
            return f"'must_change' must be true or false (no quotes), got {check['must_change']!r}"
        days = check.get("quiet_days", [])
        if not isinstance(days, list) or not all(isinstance(d, str) and _full_weekday(d) for d in days):
            return "'quiet_days' must be a list of weekdays such as [\"sat\", \"sun\"]"
        return None

    @staticmethod
    def evaluate(check: dict[str, Any], ctx: CheckContext) -> CheckResult:
        today = weekday(ctx.run_date)
        quiet_days = {_full_weekday(d) for d in check.get("quiet_days", PreviousCheck.DEFAULT_QUIET)}
        nothing_ok = "quiet_days" in check and today in quiet_days  # the user said so; weekends are only a guess
        drop = float(check.get("max_drop_percent", PreviousCheck.DEFAULT_DROP))
        rise = float(check["max_rise_percent"]) if "max_rise_percent" in check else None
        must_change = check.get("must_change", False)
        subject = PreviousCheck._subject(check)
        expected = [f"{subject} is at most {drop:g}% below a usual run"]
        if rise is not None:
            expected.append(f"at most {rise:g}% above it")
        if must_change:
            expected.append("not the same content as on the run date before")
        result = CheckResult(name=check["name"], type="previous", status=PASS, expected="; ".join(expected), actual="")
        if ctx.history is None or ctx.history.problem:
            result.status = ERROR
            result.actual = ctx.history.problem if ctx.history else "no history is available"
            result.message = "Start afresh with: automation-auditor reset <job spec>"
            return result
        try:
            value, fingerprint = PreviousCheck._measure(check, ctx, must_change)
        except _Unmeasurable as exc:
            result.status, result.actual = exc.status, str(exc)
            if "path" in check:
                result.evidence = {"file": Path(check["path"]).name, "exists": "does not exist" not in str(exc)}
            return result
        if value == 0 and drop < 100 and not nothing_ok:  # as a mark, zero would let every later run pass
            result.status, result.actual = FAIL, f"{subject} = 0"
            result.message = "There is nothing in the result. If that can be right, " + (
                f"list the quiet weekdays: \"quiet_days\": [\"{today[:3].lower()}\"]" if today else "set max_drop_percent to 100")
            result.evidence = {"value": 0, "previous": None}
            return result

        kind = "file" if "path" in check else "db"
        key = f"{check['name']}|{kind}|{check.get('json_field', '')}"
        previous, why = ctx.history.mark(key, value, drop, ctx.run_date, quiet_days)
        older = ctx.history.last(key, not_on=ctx.run_date) if must_change and not nothing_ok else None
        measured = ctx.history.measured[key] = {"value": value, "fingerprint": fingerprint}
        result.evidence = {"value": value, "previous": previous and {k: previous[k] for k in ("value", "run_date")}}
        if previous is None:
            result.actual = f"{subject} = {_amount(value)}"
            result.message = "No earlier good run to compare with yet; this one becomes the first if its verdict is OK"
            return result
        before = previous["value"]
        change = 0.0 if value == before else math.inf if before == 0 else (value - before) / abs(before) * 100
        mark = f"the usual {today}" if why == "weekday" else "a usual run"
        result.actual = f"{subject} = {_amount(value)}, {mark} ({previous['run_date']}) = {_amount(before)}"
        if math.isfinite(change) and change:
            result.actual += f" ({abs(change):.0f}% {'less' if change < 0 else 'more'})"
        result.evidence["change_percent"] = round(change, 1) if math.isfinite(change) else "from zero"
        result.evidence["compared_with"] = mark
        problems = []
        too_low = why != "first" and not nothing_ok and drop_percent(value, before) > drop
        if too_low:
            problems.append(f"much less than on {mark}" if why == "weekday" else f"much less than in {mark}")
            measured["low"] = True
        elif why != "usual":
            measured["quiet"] = True  # not a mark for the other weekdays
        if why == "first":
            result.message = f"Less than usual, but this is the first {today} measured; later ones are compared with it"
        if rise is not None and why == "usual" and change > rise:
            problems.append(f"much more than in {mark}")
        if older and older.get("fingerprint") and older["fingerprint"] == fingerprint:
            result.evidence["same_as"] = older["run_date"]
            problems.append(f"exactly the same content as on {older['run_date']}")
        result.evidence["only_too_low"] = too_low and len(problems) == 1
        if problems:
            result.status = FAIL
            result.message = (_capital(" and ".join(problems)) + ". If this is the new normal, run: "
                              "automation-auditor reset <job spec>")
            if today and not (rise is not None and change > rise):
                result.message += f'. If every {today} is like this, add "quiet_days": ["{today[:3].lower()}"]'
        return result

    @staticmethod
    def _subject(check: dict[str, Any]) -> str:
        if "db" in check:
            return "first value of the query"
        name = Path(check["path"]).name
        return f"{check['json_field']} in {name}" if "json_field" in check else f"size of {name} in bytes"

    @staticmethod
    def _measure(check: dict[str, Any], ctx: CheckContext, want_fingerprint: bool) -> tuple[float, str]:
        raw = Path(check.get("path") or check["db"]).expanduser()
        path = raw if raw.is_absolute() else ctx.cwd / raw
        if not path.is_file():
            raise _Unmeasurable(FAIL, f"{'file' if 'path' in check else 'database file'} does not exist")
        if "db" in check:
            return PreviousCheck._measure_query(path, check, want_fingerprint)
        if "json_field" not in check:
            return path.stat().st_size, _file_hash(path) if want_fingerprint else ""
        if path.stat().st_size > MAX_JSON_BYTES:
            raise _Unmeasurable(ERROR, f"file too large to read as JSON (limit {MAX_JSON_BYTES} bytes)")
        try:
            found = get_field(json.loads(path.read_text(encoding="utf-8", errors="replace")), check["json_field"])
        except json.JSONDecodeError as exc:
            raise _Unmeasurable(FAIL, f"file is not valid JSON ({exc.msg} at line {exc.lineno})") from None
        value = len(found) if isinstance(found, (list, dict)) else found
        if isinstance(value, str) or not _is_number(value):
            raise _Unmeasurable(FAIL, f"{check['json_field']} = {show(found)}, which is not a number or a list")
        text = json.dumps(found, sort_keys=True)
        return value, hashlib.sha256(text.encode("utf-8", "replace")).hexdigest() if want_fingerprint else ""

    @staticmethod
    def _measure_query(db: Path, check: dict[str, Any], want_fingerprint: bool) -> tuple[float, str]:
        digest, first = hashlib.sha256(), None
        try:
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
            try:
                conn.execute("PRAGMA query_only = ON")
                cur = conn.execute(check["query"], check.get("params", []))
                for i, row in enumerate(cur):
                    first = row if i == 0 else first
                    if not want_fingerprint:
                        break
                    digest.update(repr(row).encode("utf-8", "replace"))
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise _Unmeasurable(ERROR, f"query failed: {exc}") from None
        value = first[0] if first else None
        if isinstance(value, str) or not _is_number(value):
            raise _Unmeasurable(FAIL, f"first value = {show(value)}, which is not a number")
        return value, digest.hexdigest() if want_fingerprint else ""


def _full_weekday(text: str) -> str:
    """'sat' or 'Saturday' -> 'Saturday'; empty if it is not a weekday."""
    return next((d for d in WEEKDAYS if text.lower() in (d.lower(), d[:3].lower())), "")


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]  # str.capitalize() would write "saturday"


def _amount(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


class _Unmeasurable(Exception):
    def __init__(self, status: str, text: str):
        super().__init__(text)
        self.status = status


def _file_hash(path: Path) -> str:
    """Hash the content; for .gz the unpacked content, because gzip stores the time of packing."""
    for opener in ((gzip.open, open) if path.suffix == ".gz" else (open,)):
        digest = hashlib.sha256()
        try:
            with opener(path, "rb") as fh:
                while chunk := fh.read(1_000_000):
                    digest.update(chunk)
            return digest.hexdigest()
        except (gzip.BadGzipFile, EOFError, zlib.error):
            continue
    return ""


CHECK_TYPES: dict[str, Any] = {"file": FileCheck, "sqlite": SqliteCheck, "http": HttpCheck, "output": OutputCheck,
                               "previous": PreviousCheck}


def run_checks(checks: list[dict[str, Any]], ctx: CheckContext) -> list[CheckResult]:
    results = []
    for check in checks:
        evaluator: Callable[[dict[str, Any], CheckContext], CheckResult] = CHECK_TYPES[check["type"]].evaluate
        try:
            res = evaluator(check, ctx)
        except Exception as exc:  # a broken check must never crash the doctor
            res = CheckResult(name=check.get("name", "?"), type=check["type"], status=ERROR, expected="",
                              actual=f"check crashed: {type(exc).__name__}: {clean_text(exc, 200)}")
        res.evidence = clean_obj(res.evidence)
        # These are printed to the terminal and may hold file names, response text or a secret from ${VAR}.
        res.name = clean_text(res.name, 200, keep="head")
        res.expected, res.actual, res.message = (clean_text(t, 1000, keep="head")
                                                 for t in (res.expected, res.actual, res.message))
        results.append(res)
    return results
