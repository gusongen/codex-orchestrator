"""Aggregate terminal attempt summaries from local runs directories."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from statistics import mean

from . import env
from .single_runner import MAX_DURABLE_SUMMARY_BYTES, RUNS_DIR, _uncached_input


MAX_SUMMARY_BYTES = MAX_DURABLE_SUMMARY_BYTES
MAX_DEPTH = 8
EXCLUDED_DIRS = {"_worktrees", ".git", "__pycache__", "node_modules"}
ATTEMPT_NAME = re.compile(r"attempt-[0-9]{3,}")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _read_summary(directory_fd: int) -> dict:
    name = "summary.json"
    if not stat.S_ISREG(os.lstat(name, dir_fd=directory_fd).st_mode):
        raise ValueError("summary must be a regular file")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SUMMARY_BYTES:
            raise ValueError("summary must be a bounded regular file")
        raw = stream.read(MAX_SUMMARY_BYTES + 1)
    if len(raw) > MAX_SUMMARY_BYTES:
        raise ValueError("summary exceeds the byte limit")
    summary = json.loads(raw)
    if not isinstance(summary, dict):
        raise ValueError("summary must be an object")
    return summary


def _terminal(summary: dict) -> bool:
    status = summary.get("status")
    return isinstance(status, str) and bool(status.strip()) and status not in {"running", "starting"}


def _summary_identity(summary: dict, attempt_path: Path | None = None) -> set[tuple[str, str]]:
    keys = set()
    for field in ("invocation_id", "attempt_dir"):
        value = summary.get(field)
        if isinstance(value, str) and value:
            keys.add((field, os.path.abspath(value) if field == "attempt_dir" else value))
    if attempt_path is not None:
        keys.add(("attempt_dir", str(attempt_path)))
    return keys


def _scan(root: Path, *, exclude: tuple[str, ...] = ()) -> tuple[list[dict], int, int]:
    root = root.absolute()
    attempts = []
    aliases = {}
    canonical_runs = set()
    canonical_keys = set()
    skipped_files = symlink_skips = 0

    def walk(directory_fd: int, parts: tuple[str, ...], *, canonical: bool = False) -> None:
        nonlocal skipped_files, symlink_skips
        attempt_container = bool(parts) and parts[-1] == "attempts"
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                name = entry.name
                if name in EXCLUDED_DIRS or (*parts, name) == exclude:
                    continue
                if entry.is_symlink():
                    symlink_skips += 1
                    continue
                if name == "summary.json" and not attempt_container:
                    try:
                        summary = _read_summary(directory_fd)
                    except (OSError, ValueError, RecursionError):
                        skipped_files += 1
                        continue
                    if canonical:
                        canonical_runs.add(parts[:-2])
                        if _terminal(summary):
                            attempts.append(summary)
                            canonical_keys.update(_summary_identity(summary, root.joinpath(*parts)))
                    elif _terminal(summary):
                        aliases[parts] = summary
                elif (not canonical and len(parts) < MAX_DEPTH
                      and (not attempt_container or ATTEMPT_NAME.fullmatch(name))
                      and entry.is_dir(follow_symlinks=False)):
                    try:
                        child_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_fd)
                    except OSError:
                        continue
                    try:
                        walk(child_fd, (*parts, name), canonical=attempt_container)
                    finally:
                        os.close(child_fd)

    try:
        root_stat = os.lstat(root)
    except FileNotFoundError:
        return [], 0, 0
    if not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError("--runs-dir must be a directory and must not be a symlink")
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        walk(root_fd, ())
    finally:
        os.close(root_fd)

    for run, summary in aliases.items():
        if run not in canonical_runs and canonical_keys.isdisjoint(_summary_identity(summary)):
            attempts.append(summary)
    return attempts, skipped_files, symlink_skips


def _deduplicate(attempts: list[dict]) -> list[dict]:
    def fallback(summary: dict) -> tuple[str, str | int | float | None] | None:
        path = summary.get("attempt_dir")
        started = summary.get("started_at")
        if isinstance(path, str) and path and type(started) in (str, int, float, type(None)):
            return os.path.abspath(path), started
        return None

    identified, unidentified = {}, []
    seen_locations = set()
    for summary in attempts:
        invocation_id = summary.get("invocation_id")
        if isinstance(invocation_id, str) and invocation_id:
            identified.setdefault(invocation_id, summary)
            seen_locations.add(fallback(summary))
        else:
            unidentified.append(summary)
    unique = list(identified.values())
    for summary in unidentified:
        key = fallback(summary)
        if key is None or key not in seen_locations:
            unique.append(summary)
            seen_locations.add(key)
    return unique


def _scan_default() -> tuple[list[dict], int, int]:
    roots = []
    try:
        durable = env.plugin_data_dir() / "runs"
        if stat.S_ISDIR(durable.lstat().st_mode):
            roots.append(durable)
    except (OSError, RuntimeError, ValueError):
        pass
    try:
        if stat.S_ISDIR(RUNS_DIR.lstat().st_mode):
            roots.append(RUNS_DIR)
    except FileNotFoundError:
        pass

    attempts = []
    skipped_files = symlink_skips = 0
    for index, root in enumerate(roots):
        exclude = ()
        if index:
            # The unconfigured plugin data fallback lives inside the temporary runs tree.
            durable_path, root_path = roots[0].resolve(), root.resolve()
            if durable_path == root_path:
                continue
            if durable_path.is_relative_to(root_path):
                exclude = durable_path.relative_to(root_path).parts
        found, invalid, symlinks = _scan(root, exclude=exclude)
        attempts.extend(found)
        skipped_files += invalid
        symlink_skips += symlinks
    return _deduplicate(attempts), skipped_files, symlink_skips


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _average(samples: list[int | float], places: int) -> int | float | None:
    if not samples:
        return None
    try:
        return round(mean(samples), places)
    except OverflowError:
        # At this magnitude a JSON integer preserves more precision than a float.
        return round(mean(map(Fraction, samples)))


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _boolean(*values: object) -> bool | None:
    return next((value for value in values if type(value) is bool), None)


def _metrics(attempts: list[dict]) -> dict:
    completed = resumes = verified_attempts = verified_passed = tdd_attempts = tdd_passed = 0
    durations, uncached = [], []
    for attempt in attempts:
        ok = attempt["status"] == "ok"
        completed += ok
        resumes += attempt.get("mode") == "resume"
        verification = _object(attempt.get("verification"))
        green = _object(verification.get("green"))
        verified = _boolean(verification.get("ok"), green.get("ok"))
        verified_attempts += verified is not None
        verified_passed += verified is True
        tdd = _object(attempt.get("tdd"))
        if isinstance(attempt.get("tdd"), dict) or {"red", "green"}.intersection(verification):
            tdd_attempts += 1
            green_ok = _boolean(verification.get("green_ok"), tdd.get("green_ok"),
                                green.get("ok"), _object(tdd.get("green")).get("ok"))
            tdd_passed += ok and green_ok is True

        duration = attempt.get("duration_s")
        if type(duration) is int or (type(duration) is float and math.isfinite(duration)):
            durations.append(duration)
        tokens = _object(attempt.get("tokens"))
        sample = tokens.get("uncached_input")
        if type(sample) is not int:
            sample = _uncached_input(tokens.get("input"), tokens.get("cached"))
        if sample is not None:
            uncached.append(sample)

    return {
        "attempts": len(attempts),
        "completed": completed,
        "completion_rate": _rate(completed, len(attempts)),
        "resumes": resumes,
        "verified_attempts": verified_attempts,
        "verified_passed": verified_passed,
        "verification_pass_rate": _rate(verified_passed, verified_attempts),
        "tdd_attempts": tdd_attempts,
        "tdd_passed": tdd_passed,
        "tdd_pass_rate": _rate(tdd_passed, tdd_attempts),
        "duration_samples": len(durations),
        "avg_duration_s": _average(durations, 3),
        "uncached_input_samples": len(uncached),
        "avg_uncached_input_tokens": _average(uncached, 1),
    }


def _group_value(value: object) -> str:
    return value if isinstance(value, str) and value.strip() else "unknown"


def _report(root: Path | None) -> dict:
    attempts, skipped_files, symlink_skips = _scan(root) if root is not None else _scan_default()
    grouped = defaultdict(list)
    for attempt in attempts:
        key = tuple(_group_value(attempt.get(field)) for field in ("mode", "model", "effort"))
        grouped[key].append(attempt)
    groups = [dict(mode=mode, model=model, effort=effort, **_metrics(grouped[mode, model, effort]))
              for mode, model, effort in sorted(grouped, key=lambda key: (-len(grouped[key]), *key))]
    return {
        "routing_basis": "recorded_request",
        "total_attempts": len(attempts),
        "overall": _metrics(attempts),
        "groups": groups,
        "skipped_files": skipped_files,
        "symlink_skips": symlink_skips,
    }


def _print_table(report: dict) -> None:
    def rate(value: float | None) -> str:
        return "-" if value is None else f"{value:.1%}"

    def average(value: int | float | None, places: int) -> str:
        if value is None:
            return "-"
        return f"{value:.{places}f}" if isinstance(value, float) else str(value)

    rows = [("Mode", "Model", "Effort", "Attempts", "Completed", "Resumes", "Verified",
             "TDD", "Avg s (n)", "Avg uncached (n)")]
    for item in [report["overall"], *report["groups"]]:
        labels = tuple(ascii(item[field])[1:-1] for field in ("mode", "model", "effort")) if "mode" in item else (
            "Overall", "-", "-")
        rows.append((*labels, str(item["attempts"]), f"{item['completed']} ({rate(item['completion_rate'])})",
                     str(item["resumes"]),
                     f"{item['verified_passed']}/{item['verified_attempts']} ({rate(item['verification_pass_rate'])})",
                     f"{item['tdd_passed']}/{item['tdd_attempts']} ({rate(item['tdd_pass_rate'])})",
                     f"{average(item['avg_duration_s'], 3)} ({item['duration_samples']})",
                     f"{average(item['avg_uncached_input_tokens'], 1)} ({item['uncached_input_samples']})"))
    widths = [max(map(len, column)) for column in zip(*rows)]
    print("  ".join(heading.ljust(width) for heading, width in zip(rows[0], widths)).rstrip())
    print("  ".join("-" * width for width in widths))
    for row in rows[1:]:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())
    print(f"Skipped summaries: {report['skipped_files']} | Symlink skips: {report['symlink_skips']}")
    print("Model and effort come from the recorded request.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex-orch analytics", description=__doc__)
    parser.add_argument("--runs-dir", type=Path,
                        help=f"scan only this directory (default: plugin data receipts and {RUNS_DIR})")
    parser.add_argument("--format", choices=("table", "json"), default="table", help="output format (default: table)")
    args = parser.parse_args(argv)
    try:
        report = _report(args.runs_dir)
    except (OSError, ValueError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        _print_table(report)
    return 0
