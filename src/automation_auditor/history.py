"""What 'previous' checks measured in earlier good runs of a job: one small JSON file per job spec."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

KEEP_RUNS = 30


class History:
    def __init__(self, path: Path, runs: list[dict[str, Any]], problem: str = ""):
        self.path, self.runs, self.problem = path, runs, problem
        self.measured: dict[str, dict[str, Any]] = {}  # this run; saved only if its verdict is OK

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

    def last(self, key: str, *, not_on: str | None = None) -> dict[str, Any] | None:
        """The newest good run that measured ``key``, optionally leaving out one run date."""
        for run in reversed(self.runs):
            if key in run["checks"] and run["run_date"] != not_on:
                return {**run["checks"][key], "run_date": run["run_date"]}
        return None

    def save(self, run_date: str) -> None:
        if not self.measured or self.problem:
            return
        entry = {"run_date": run_date, "saved_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                 "checks": self.measured}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".history-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"runs": [*self.runs, entry][-KEEP_RUNS:]}, fh, indent=1)
            os.replace(tmp, self.path)  # a run that is stopped half-way must not leave a broken file
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
