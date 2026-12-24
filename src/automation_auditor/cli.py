"""Command line interface. Exit codes: 0 OK, 1 SILENT_FAILURE, 2 REPORTED_FAILURE, 3 UNVERIFIED, 4 usage/config error."""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import traceback
import webbrowser
from pathlib import Path

from . import __version__
from .config import ConfigError, load_job, load_job_name
from .doctor import evaluate, save
from .history import History
from .providers import OllamaProvider, ProviderUnavailable, resolve_settings
from .report import render_markdown, render_terminal
from .runner import inspect_run, local_date, parse_time, run_job
from .web import DEFAULT_PORT, Reports, make_server, page

CONFIG_ERROR_EXIT = 4


def _vars(pairs: list[str]) -> dict[str, str]:
    out = {}
    for p in pairs or []:
        if "=" not in p:
            raise ConfigError(f"--var expects NAME=VALUE, got {p!r}")
        k, v = p.split("=", 1)
        out[k] = v
    return out


def _check_date(value: str) -> None:
    try:
        ok = _dt.date.fromisoformat(value).isoformat() == value
    except ValueError:
        ok = False
    if not ok:
        raise ConfigError(f"--run-date must be a date like 2026-11-20, got {value!r}")


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("job", help="path to the job spec (.json, or .yaml with PyYAML installed)")
    p.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="set a ${NAME} variable")
    p.add_argument("--run-date", help="value for ${RUN_DATE} (default: today, YYYY-MM-DD)")
    p.add_argument("--provider", choices=["auto", "ollama", "rules", "none"],
                   help="diagnosis provider (default: job spec, AD_PROVIDER, or auto)")
    p.add_argument("--model", help="Ollama model (default: job spec, AD_OLLAMA_MODEL, or qwen2.5-coder:7b)")
    p.add_argument("--out", default=".automation-auditor/reports", help="where reports are written")
    p.add_argument("--no-save", action="store_true", help="do not write report files")
    p.add_argument("--format", choices=["text", "json", "md"], default="text", help="stdout format")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        """argparse exits with 2, which here means REPORTED_FAILURE."""
        self.print_usage(sys.stderr)
        self.exit(CONFIG_ERROR_EXIT, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="automation-auditor", description=__doc__)
    ap.add_argument("--version", action="version", version=f"automation-auditor {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="run the job's command, then check its outcome")
    _common(p)

    p = sub.add_parser("inspect", help="check the outcome of a run that already happened (e.g. from cron)")
    _common(p)
    p.add_argument("--run-record", help="JSON file: {exit_code, started_at, finished_at, stdout|stdout_file, ...}")
    p.add_argument("--exit-code", type=int, help="the run's exit code")
    p.add_argument("--stdout-file")
    p.add_argument("--stderr-file")
    p.add_argument("--started-at", help="ISO-8601 or epoch seconds; needed for freshness checks")
    p.add_argument("--finished-at")

    p = sub.add_parser("validate", help="validate a job spec without running anything")
    p.add_argument("job")
    p.add_argument("--var", action="append", default=[])

    p = sub.add_parser("reset", help="forget a job's earlier runs, so that 'previous' checks start afresh")
    p.add_argument("job")
    p.add_argument("--var", action="append", default=[])
    p.add_argument("--out", default=".automation-auditor/reports", help="the report folder the job uses")

    p = sub.add_parser("demo", help="run the bundled demo scenarios and write reports")
    p.add_argument("--provider", choices=["auto", "ollama", "rules", "none"], default="rules",
                   help="diagnosis provider for the demo (default: rules, so it needs no model)")
    p.add_argument("--model", help="Ollama model when --provider is ollama/auto")
    p.add_argument("--out", default="demo-output", help="output directory (wiped first)")
    p.add_argument("--results-file", help="also write the measured results table (Markdown) here")
    p.add_argument("--only", action="append", help="run only these scenario names")

    p = sub.add_parser("web", help="show the saved reports in the browser, on this computer only")
    p.add_argument("--out", default=".automation-auditor/reports", help="the report folder the jobs use")
    p.add_argument("--port", type=int, help=f"port on 127.0.0.1 (default: {DEFAULT_PORT}, or a free one if it is taken)")
    p.add_argument("--no-open", action="store_true", help="only print the address")
    p.add_argument("--export", metavar="FILE", help="write one HTML file with the reports in it, and stop")

    p = sub.add_parser("status", help="show whether the local Ollama model is available")
    p.add_argument("--model")
    return ap


def _read(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace") if path else ""


def _read_record(path: str) -> dict:
    try:
        rec = json.loads(_read(path))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(rec, dict):
        raise ConfigError(f"{path}: a run record must be an object such as {{\"exit_code\": 0}}")
    code = rec.get("exit_code")
    if code is not None and (isinstance(code, bool) or not re.fullmatch(r"-?\d+", str(code))):
        raise ConfigError(f"{path}: exit_code must be a whole number, got {code!r}")
    for key in ("stdout", "stderr", "stdout_file", "stderr_file"):
        if not isinstance(rec.get(key) or "", str):
            raise ConfigError(f"{path}: {key} must be text")
    return rec


def _web(args) -> int:
    folder = Path(args.out)
    if args.export:
        data = Reports(folder).load()
        if not data["reports"]:
            raise ConfigError(f"no reports in {folder}")
        Path(args.export).write_text(page(data), encoding="utf-8")
        print(f"ok: {args.export} written with {len(data['reports'])} report(s); it contains job logs, so mind who gets it")
        return 0
    if args.port is not None and not 0 <= args.port <= 65535:
        raise ConfigError(f"--port must be from 0 to 65535, got {args.port}")
    try:
        server = make_server(folder, DEFAULT_PORT if args.port is None else args.port)
    except OSError as exc:
        if args.port is not None:
            raise ConfigError(f"cannot use port {args.port}: {exc.strerror}") from exc
        server = make_server(folder, 0)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Automation Doctor: {url}  (reports from {folder}; Ctrl-C stops it)", flush=True)
    if not args.no_open:
        webbrowser.open(url)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print()
    return 0


def _warn(job) -> None:
    for w in job.warnings:
        print(f"automation-auditor: warning: {w}", file=sys.stderr)


def _history(job, args) -> History | None:
    if not any(c["type"] == "previous" for c in job.checks):
        return None
    history = History.load(History.file_for(Path(args.out), job.name, job.source_path))
    if args.no_save and not history.runs:
        print("automation-auditor: warning: with --no-save this run is not kept, so the next one has nothing to be "
              "compared with", file=sys.stderr)
    return history


def _emit(result, args, history: History | None = None) -> int:
    d = result.to_dict()
    exit_code = result.verdict.exit_code
    failed = [c for c in result.checks if c.status != "pass"]
    # Only a good run may become the one to compare with. A run whose only fault is that it was too small is kept
    # apart: if the same weekday is small again next week, that weekday is simply quiet.
    low = bool(failed) and result.run.exit_code == 0 and all(c.evidence.get("only_too_low") for c in failed)
    if history and not args.no_save and (exit_code == 0 or low):
        try:
            history.save(result.job.variables.get("RUN_DATE", ""), low=low)
        except OSError as exc:
            print(f"automation-auditor: error: could not save {history.path}: {exc}", file=sys.stderr)
            exit_code = CONFIG_ERROR_EXIT
    if not args.no_save:
        try:
            paths = save(result, Path(args.out))
            d["report_files"] = {k: str(v) for k, v in paths.items()}
        except OSError as exc:  # the job has run, so its verdict must still come out
            print(f"automation-auditor: error: could not write reports to {args.out}: {exc}", file=sys.stderr)
            exit_code = exit_code or CONFIG_ERROR_EXIT
    if args.format == "json":
        text = json.dumps(d, indent=2, default=str)
    elif args.format == "md":
        text = render_markdown(d)
    else:
        text = render_terminal(d, color=sys.stdout.isatty())
        if "report_files" in d:
            text += f"\n  report:   {d['report_files']['html']}"
    try:
        print(text, flush=True)
    except BrokenPipeError:  # "... | head -1" stopped reading; the exit code must still be the verdict
        sys.stdout = open(os.devnull, "w")  # keeps Python from failing again when it closes stdout
    return exit_code


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a terminal that can't show a character must not cost the verdict
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "demo":
            from .demo import run_demo
            return run_demo(provider=args.provider, model=args.model, out=Path(args.out),
                            results_file=args.results_file, only=args.only)
        if args.cmd == "status":
            cfg = resolve_settings(load_default_cfg(), model=args.model)
            try:
                OllamaProvider(model=cfg.model, host=cfg.host).check_available()
                print(f"ollama: available, model {cfg.model} is pulled ({cfg.host})")
                found = True
            except (ProviderUnavailable, ValueError) as exc:
                print(f"ollama: unavailable: {exc}\nchecks and rule-based diagnosis still work.")
                found = False
            used = cfg.provider if cfg.provider in {"rules", "none"} else "ollama" if found else "rules"
            print(f"diagnosis provider: {used} (setting: {cfg.provider}; a job spec or --provider can change it)")
            return 0 if found else 1
        if args.cmd == "validate":
            job = load_job(args.job, variables=_vars(args.var))
            _warn(job)
            print(f"ok: {job.name}: {len(job.checks)} check(s): " + ", ".join(c["type"] for c in job.checks))
            return 0

        if args.cmd == "web":
            return _web(args)

        if args.cmd == "reset":
            name = load_job_name(args.job, _vars(args.var))
            path = History.file_for(Path(args.out), name, args.job)
            if not path.exists():
                print(f"nothing to reset: {path} does not exist (use the same --out as the job's runs)")
                return 0
            path.unlink()
            print(f"ok: {name}: earlier runs forgotten; the next good run is the new one to compare with")
            return 0

        rec = _read_record(args.run_record) if args.cmd == "inspect" and args.run_record else {}
        started_text = args.started_at or rec.get("started_at") if args.cmd == "inspect" else None
        started = parse_time(started_text)
        run_date = args.run_date
        if run_date is not None:
            _check_date(run_date)
        elif started is not None:  # inspecting a past run: ${RUN_DATE} is that run's date
            run_date = local_date(started_text)
        job = load_job(args.job, variables=_vars(args.var), run_date=run_date)
        _warn(job)
        diag = resolve_settings(job.diagnosis, provider=args.provider, model=args.model)
        if args.cmd == "run":
            run = run_job(job)
        else:
            exit_code = args.exit_code if args.exit_code is not None else rec.get("exit_code")
            if exit_code is None:
                raise ConfigError("inspect needs --exit-code or a run record with exit_code")
            finished = parse_time(args.finished_at or rec.get("finished_at"))
            if started is not None and finished is not None and finished < started:
                raise ConfigError("the run's finish time is before its start time")
            base = Path(args.run_record).parent if args.run_record else Path.cwd()
            def rec_file(key: str) -> str:
                return _read(str(base / rec[key])) if rec.get(key) else ""
            run = inspect_run(
                job, exit_code=int(exit_code),
                stdout=_read(args.stdout_file) if args.stdout_file else rec.get("stdout", "") or rec_file("stdout_file"),
                stderr=_read(args.stderr_file) if args.stderr_file else rec.get("stderr", "") or rec_file("stderr_file"),
                started_at=started,
                finished_at=finished)
        history = _history(job, args)
        return _emit(evaluate(job, run, diag, history), args, history)
    except (ConfigError, OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"automation-auditor: error: {exc}", file=sys.stderr)
        return CONFIG_ERROR_EXIT
    except KeyboardInterrupt:
        print("automation-auditor: interrupted", file=sys.stderr)
        return 130
    except Exception:  # Python would exit with 1, which here means SILENT_FAILURE
        traceback.print_exc()
        print("automation-auditor: error: unexpected problem, no verdict was reached", file=sys.stderr)
        return CONFIG_ERROR_EXIT


def load_default_cfg():
    from .config import DiagnosisConfig
    return DiagnosisConfig()
