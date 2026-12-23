"""End-to-end: run (or inspect) -> outcome checks -> verdict -> optional diagnosis -> stored result."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .checks import CheckContext, CheckResult, run_checks
from .classify import Verdict, classify
from .config import DiagnosisConfig, Job
from .evidence import build_bundle
from .history import History
from .providers import Diagnosis, diagnose
from .runner import RunRecord, resolve_cwd
from .sanitize import clean_text


@dataclass
class Result:
    job: Job
    run: RunRecord
    checks: list[CheckResult]
    verdict: Verdict
    diagnosis: Diagnosis | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": f"automation-auditor {__version__}",
            # ${VAR} may have put a secret into any of these, so they are cleaned like the job's output.
            "job": {"name": self.job.name, "schedule": clean_text(self.job.schedule, 0),
                    "description": clean_text(self.job.description, 0),
                    "expected_outcome": clean_text(self.job.expected_outcome, 0),
                    "command": clean_text(self.job.command_display, 0), "spec": clean_text(self.job.source_path, 0)},
            "run": self.run.to_dict(),
            "checks": [c.to_dict() for c in self.checks],
            "verdict": {"code": self.verdict.code, "label": self.verdict.label, "reason": self.verdict.reason,
                        "alert": self.verdict.alert, "exit_code": self.verdict.exit_code},
            "diagnosis": self.diagnosis.to_dict() if self.diagnosis else None,
        }


def evaluate(job: Job, run: RunRecord, diag_cfg: DiagnosisConfig, history: History | None = None) -> Result:
    results = run_checks(job.checks, CheckContext(cwd=resolve_cwd(job), run=run, history=history,
                                                  run_date=job.variables.get("RUN_DATE", "")))
    verdict = classify(run, results)  # deterministic; nothing below can change it
    diagnosis = diagnose(build_bundle(job, run, results, verdict), diag_cfg) if verdict.alert else None
    return Result(job=job, run=run, checks=results, verdict=verdict, diagnosis=diagnosis)


def save(result: Result, out_dir: Path) -> dict[str, Path]:
    from .report import render_html, render_markdown

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{result.job.name}-{result.run.run_id}"
    paths = {"json": out_dir / f"{stem}.json", "html": out_dir / f"{stem}.html", "md": out_dir / f"{stem}.md"}
    paths["json"].write_text(json.dumps(result.to_dict(), indent=2, default=str), encoding="utf-8")
    paths["html"].write_text(render_html(result.to_dict()), encoding="utf-8")
    paths["md"].write_text(render_markdown(result.to_dict()), encoding="utf-8")
    return paths
