"""Run a job command, or build a record of a run that already happened."""
from __future__ import annotations

import contextlib
import datetime as _dt
import math
import os
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Job
from .sanitize import clean_text, redact, strip_control

STORED_OUTPUT_CHARS = 16_000


@dataclass
class RunRecord:
    job_name: str
    run_id: str
    mode: str  # "run" or "inspect"
    command: str
    cwd: str
    started_at: float | None
    finished_at: float | None
    exit_code: int | None
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    stdout_chars: int = 0
    stderr_chars: int = 0
    launch_error: str = ""
    timeout_seconds: float | None = None
    # Whole output (control characters stripped, not redacted). Only the output checks read it; it is never reported.
    full_output: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at is None or self.finished_at is None:
            return None
        return round(self.finished_at - self.started_at, 3)

    @property
    def reported_success(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.launch_error

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("full_output")
        d["command"], d["cwd"] = clean_text(self.command, 0), clean_text(self.cwd, 0)
        d["duration_seconds"] = self.duration_seconds
        d["started_at_iso"] = iso(self.started_at)
        d["finished_at_iso"] = iso(self.finished_at)
        return d


def iso(ts: float | None) -> str:
    if ts is None:
        return ""
    return _dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def new_run_id() -> str:
    return _dt.datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]


def resolve_cwd(job: Job) -> Path:
    base = Path(job.source_path).resolve().parent if job.source_path else Path.cwd()
    cwd = Path(job.cwd).expanduser()
    return cwd if cwd.is_absolute() else (base / cwd).resolve()


def run_job(job: Job) -> RunRecord:
    cwd = resolve_cwd(job)
    cwd.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if job.variables.get("RUN_DATE"):
        env["RUN_DATE"] = job.variables["RUN_DATE"]  # the same date the checks use
    env.update(job.env)
    if isinstance(job.command, str) and not job.shell:
        argv: list[str] | str = shlex.split(job.command)
    else:
        argv = job.command
    if job.shell and isinstance(argv, list):
        argv = shlex.join(argv)

    record = RunRecord(job_name=job.name, run_id=new_run_id(), mode="run", command=job.command_display,
                       cwd=str(cwd), started_at=time.time(), finished_at=None, exit_code=None,
                       timeout_seconds=job.timeout_seconds)
    # Files rather than pipes: a helper the job leaves in the background keeps a pipe open, and reading it would
    # then wait for the helper instead of the job.
    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, shell=job.shell, stdin=subprocess.DEVNULL,
                                    stdout=out_file, stderr=err_file, start_new_session=True)
        except OSError as exc:
            record.launch_error = clean_text(f"{type(exc).__name__}: {exc}", 500)
        else:
            try:
                with _stop_signals_raise():
                    record.exit_code = proc.wait(timeout=job.timeout_seconds)
            except subprocess.TimeoutExpired:
                record.timed_out = True
                _stop_job(proc)
            except BaseException:  # Ctrl-C or a stop signal: don't leave the job running unwatched
                _stop_job(proc)
                raise
        record.finished_at = time.time()
        out_file.seek(0)
        err_file.seek(0)
        out, err = out_file.read(), err_file.read()
    _store_output(record, out, err)
    return record


@contextlib.contextmanager
def _stop_signals_raise():
    """While a job runs, turn SIGTERM and SIGHUP into SystemExit so that the job is stopped too."""
    def stop(signum, frame):
        raise SystemExit(128 + signum)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (getattr(signal, name, None) for name in ("SIGTERM", "SIGHUP")):
            if sig is not None and signal.getsignal(sig) == signal.SIG_DFL:  # leave nohup's SIG_IGN alone
                previous[sig] = signal.signal(sig, stop)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _stop_job(proc: subprocess.Popen, grace_seconds: float = 2.0) -> None:
    """Stop the job and everything it started: ask first, then kill."""
    if not hasattr(os, "killpg"):  # Windows
        proc.kill()
        proc.wait()
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace_seconds)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def inspect_run(job: Job, *, exit_code: int, stdout: str = "", stderr: str = "",
                started_at: float | None = None, finished_at: float | None = None) -> RunRecord:
    """Build a record for a run that already happened (e.g. from cron logs)."""
    record = RunRecord(job_name=job.name, run_id=new_run_id(), mode="inspect", command=job.command_display,
                       cwd=str(resolve_cwd(job)), started_at=started_at, finished_at=finished_at,
                       exit_code=exit_code)
    _store_output(record, stdout.encode(), stderr.encode())
    return record


def _store_output(record: RunRecord, out: bytes, err: bytes) -> None:
    out_s = strip_control(out.decode("utf-8", errors="replace"))
    err_s = strip_control(err.decode("utf-8", errors="replace"))
    record.full_output = {"stdout": out_s, "stderr": err_s}
    record.stdout_chars, record.stderr_chars = len(out_s), len(err_s)
    record.stdout, record.stderr = _report_tail(out_s), _report_tail(err_s)


def _report_tail(text: str) -> str:
    """Redacted tail for the report. Only the end is redacted, so a huge log stays fast."""
    margin = 4096
    if len(text) <= STORED_OUTPUT_CHARS + margin:
        text, dropped = redact(text), 0
    else:
        dropped = len(text) - STORED_OUTPUT_CHARS - margin
        window = text[dropped:]
        # The cut may fall inside a secret, so drop the first (partial) word.
        text = redact(window.split(None, 1)[1] if len(window.split(None, 1)) > 1 else "")
    dropped += max(0, len(text) - STORED_OUTPUT_CHARS)
    return f"[...{dropped} chars trimmed...]\n{text[-STORED_OUTPUT_CHARS:]}" if dropped else text


def _parse_iso(value: str) -> _dt.datetime:
    text = str(value).strip()
    if text[-1:] in {"Z", "z"}:  # Python 3.10 does not accept the Z suffix
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"not a time: {value!r} (use 2026-11-20T01:30:00 or epoch seconds)") from None
    return dt.astimezone() if dt.tzinfo is None else dt


def parse_time(value: str | float | None) -> float | None:
    """Accept an epoch number or an ISO-8601 timestamp."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _parse_iso(value).timestamp()
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError(f"not a time: {value!r} (use 2026-11-20T01:30:00 or epoch seconds)")
    return number


def local_date(value: str | float) -> str:
    """The run's own calendar date, for ${RUN_DATE}.

    A time with an offset, such as 01:30+05:30, already shows the date where the job ran, whatever this machine's
    zone is. UTC and epoch times don't say where that was, so they are read in this machine's zone.
    """
    try:
        dt = _dt.datetime.fromtimestamp(float(value))
    except (TypeError, ValueError):
        dt = _parse_iso(value)
        if not dt.utcoffset():
            dt = dt.astimezone()
    return dt.date().isoformat()
