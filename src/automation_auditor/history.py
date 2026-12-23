"""What 'previous' checks measured in earlier good runs of a job: one small JSON file per job spec."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Collection

KEEP_RUNS = 45  # run dates, so that a daily job keeps each weekday six times
USUAL_RUNS = 5  # the middle one of these is "usual", so one very busy day does not raise the mark
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def weekday(run_date: str) -> str:
    """'Saturday' for 2026-12-05; empty if the run date is not a date."""
    try:
        return WEEKDAYS[_dt.date.fromisoformat(run_date).weekday()]
    except ValueError:
        return ""


def _days_between(earlier: str, later: str) -> float:
    try:
        return (_dt.date.fromisoformat(later) - _dt.date.fromisoformat(earlier)).days
    except ValueError:
        return float("inf")


def _middle(entries: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(entries[:USUAL_RUNS], key=lambda e: e["value"])
    return ordered[(len(ordered) - 1) // 2]


def drop_percent(value: float, before: float) -> float:
    """How far ``value`` is below ``before``, in percent; 0 when it is not below."""
    if value >= before:
        return 0.0
    return (before - value) / abs(before) * 100 if before else float("inf")


class History:
    def __init__(self, path: Path, runs: list[dict[str, Any]], problem: str = ""):
        self.path, self.runs, self.problem = path, runs, problem
        self.measured: dict[str, dict[str, Any]] = {}  # this run; it can become a mark only if its verdict is OK

    @staticmethod
    def file_for(out_dir: Path, job_name: str, spec_path: str) -> Path:
        # Two specs may share a name, so the spec's own path is part of the file name.
        tag = hashlib.sha256(str(Path(spec_path).resolve()).encode("utf-8", "replace")).hexdigest()[:8]
        return out_dir / "history" / f"{job_name}-{tag}.json"

    @classmethod
    def load(cls, path: Path) -> "History":
        try:
            runs = json.loads(path.read_text(encoding="utf-8"))["runs"]
            if not all(isinstance(r["run_date"], str) and isinstance(r["checks"], dict) for r in runs):
                raise ValueError("unexpected content")
        except FileNotFoundError:
            return cls(path, [])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return cls(path, [], problem=f"cannot read {path}: {type(exc).__name__}")
        return cls(path, runs)

    def _entries(self, key: str) -> list[dict[str, Any]]:
        """What was measured for ``key``, newest first, runs that were only too small ("low") included."""
        return [{**run["checks"][key], "run_date": run["run_date"], "low": bool(run.get("low"))}
                for run in reversed(self.runs) if key in run["checks"]]

    def last(self, key: str, *, not_on: str | None = None) -> dict[str, Any] | None:
        """The newest good run that measured ``key``, optionally leaving out one run date."""
        return next((e for e in self._entries(key) if not e["low"] and e["run_date"] != not_on), None)

    def mark(self, key: str, value: float, max_drop: float, run_date: str,
             quiet_days: Collection[str]) -> tuple[dict[str, Any] | None, str]:
        """The earlier run to compare ``value`` with, and why that one.

        "usual"    a usual run: the middle one of the last good runs that were not on a quiet day
        "weekday"  too little for a usual day, so an earlier run on the same weekday
        "first"    too little for a usual day, but the first run of a daily job on a weekday that may be quiet
        """
        entries = self._entries(key)
        good = [e for e in entries if not e["low"]]
        if not good:
            return None, "usual"
        usual = _middle([e for e in good if not e.get("quiet")] or good)
        if drop_percent(value, usual["value"]) <= max_drop:
            return usual, "usual"
        today = weekday(run_date)
        same_day = [e for e in entries if today and weekday(e["run_date"]) == today
                    and 0 < _days_between(e["run_date"], run_date) <= 35]
        if same_day and same_day[0]["low"]:
            # That run raised an alarm. If the job then went back to its usual size, this weekday is simply quiet;
            # if it never did, the job is still broken. One bad day does not outweigh a usual-sized one before it.
            since = entries[:entries.index(same_day[0])]
            recovered = any(not e["low"] and not e.get("quiet") for e in since)
            full = [e for e in same_day if not e["low"] and not e.get("quiet")]
            if recovered and (not full or same_day[1]["low"]):
                return same_day[0], "weekday"
            same_day = [e for e in same_day if not e["low"]]
        if same_day:
            alike = [e for e in same_day if not e["low"] and bool(e.get("quiet")) == bool(same_day[0].get("quiet"))]
            return _middle(alike), "weekday"
        broken = next((e["low"] for e in entries if e["run_date"] != run_date), False)  # already too low the run before
        if today in quiet_days and not broken and _days_between(good[0]["run_date"], run_date) <= 4:  # runs daily
            return usual, "first"
        return usual, "usual"

    def save(self, run_date: str, *, low: bool = False) -> None:
        """Remember this run. ``low``: its result was too small, so it counts only for finding quiet weekdays."""
        if not self.measured or self.problem:
            return
        checks = {k: m for k, m in self.measured.items() if not low or m.get("low")}
        others = [r for r in self.runs if r["run_date"] != run_date or bool(r.get("low")) != low]
        entry = {"run_date": run_date, **({"low": True} if low else {}),
                 "saved_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                 "checks": checks}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".history-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"runs": [*others, entry][-KEEP_RUNS:]}, fh, indent=1)
            os.replace(tmp, self.path)  # a run that is stopped half-way must not leave a broken file
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
