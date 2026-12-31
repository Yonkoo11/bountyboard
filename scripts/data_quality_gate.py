"""Fail loudly when a discovery run completed with materially degraded coverage.

The gate does not decide which opportunities are good. It checks whether the
radar had enough functioning inputs for a green run to be meaningful.

It also decides whether a person should hear about it. One source that is
blocked for a few hours is "watching"; a source that stays broken for a day, or
a scan that is broken as a whole, is "alert".
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

REPO_DIR = Path(__file__).parent.parent
LAST_RUN_FILE = REPO_DIR / "data" / "last_run.json"
SOURCE_HEALTH_FILE = REPO_DIR / "data" / "source_health.json"
COVERAGE_STATE_FILE = REPO_DIR / "data" / "coverage_state.json"

CORE_SOURCES = {"ethglobal", "devpost"}
EXPECTED_SOURCES = {"devfolio", "hacklist"}
OPTIONAL_SOURCES = {"lablab", "mlh", "solana", "twitter", "exa"}
RETIRED_SOURCES = {"dorahacks", "gitcoin"}
MINIMUM_TOTAL_RESULTS = 10
ALERT_AFTER = timedelta(hours=24)


def findings(manifest: dict[str, Any], health: dict[str, Any]) -> list[tuple[str | None, str, bool]]:
    """Return (source, message, blocking) per problem; source None = whole scan."""
    found: list[tuple[str | None, str, bool]] = []
    counts = manifest.get("source_counts") or {}
    tolerated = OPTIONAL_SOURCES | RETIRED_SOURCES

    for error in manifest.get("source_errors") or []:
        source = str(error).split(":", 1)[0]
        found.append((source, f"source error: {error}", source not in tolerated))

    missing_required = sorted((CORE_SOURCES | EXPECTED_SOURCES) - counts.keys())
    if missing_required:
        found.append((None, f"sources did not report a result: {', '.join(missing_required)}", True))
    missing_optional = sorted(OPTIONAL_SOURCES - counts.keys())
    if missing_optional:
        found.append((None, f"optional sources did not report a result: {', '.join(missing_optional)}", False))

    for label, sources in (("core", CORE_SOURCES), ("expected", EXPECTED_SOURCES)):
        for source in sorted(sources):
            if int(counts.get(source, 0)) <= 0:
                found.append((source, f"{label} source {source} returned zero results", True))
    for source in sorted(OPTIONAL_SOURCES & counts.keys()):
        if int(counts.get(source, 0)) <= 0:
            found.append((source, f"optional source {source} returned zero results", False))

    total = sum(max(0, int(value or 0)) for value in counts.values())
    if total < MINIMUM_TOTAL_RESULTS:
        found.append((None, f"only {total} raw results were collected (minimum {MINIMUM_TOTAL_RESULTS})", True))

    for source, current in counts.items():
        history = (health.get(source) or {}).get("history") or []
        previous = [int(value) for value in history[:-1] if int(value) > 0]
        if len(previous) < 3:
            continue
        baseline = median(previous)
        if baseline >= 5 and int(current or 0) < baseline * 0.25:
            message = f"source {source} collapsed to {current} results from a median of {baseline:g}"
            found.append((source, message, source not in tolerated))
    return found


def evaluate(manifest: dict[str, Any], health: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return blocking failures and non-blocking warnings for one scan."""
    found = findings(manifest, health)
    return (
        [message for _, message, blocking in found if blocking],
        [message for _, message, blocking in found if not blocking],
    )


def decide(
    found: list[tuple[str | None, str, bool]], since: dict[str, str], now: datetime
) -> tuple[str, dict[str, str]]:
    """Return ("ok" | "watching" | "alert", first-failure time per broken source)."""
    blocked = {source for source, _, blocking in found if blocking}
    if not blocked:
        return "ok", {}
    whole_scan = None in blocked or CORE_SOURCES <= blocked
    first_seen = {source: since.get(source) or now.isoformat() for source in sorted(blocked - {None})}
    lasting = any(now - datetime.fromisoformat(value) >= ALERT_AFTER for value in first_seen.values())
    return ("alert" if whole_scan or lasting else "watching"), first_seen


def _publish_state(state: str, failures: list[str]) -> None:
    """Hand the decision to the workflow's alert job."""
    output = os.getenv("GITHUB_OUTPUT")
    if output:
        with open(output, "a") as handle:
            handle.write(f"state={state}\ndetail={json.dumps(failures)}\n")


def main() -> int:
    if not LAST_RUN_FILE.exists():
        print(f"QUALITY GATE FAILED: missing {LAST_RUN_FILE.relative_to(REPO_DIR)}")
        return 1
    if not SOURCE_HEALTH_FILE.exists():
        print(f"QUALITY GATE FAILED: missing {SOURCE_HEALTH_FILE.relative_to(REPO_DIR)}")
        return 1

    try:
        manifest = json.loads(LAST_RUN_FILE.read_text())
        health = json.loads(SOURCE_HEALTH_FILE.read_text())
        since = json.loads(COVERAGE_STATE_FILE.read_text()) if COVERAGE_STATE_FILE.exists() else {}
        now = datetime.fromisoformat(manifest["completed_at"])
    except (OSError, KeyError, ValueError) as error:
        print(f"QUALITY GATE FAILED: operational state is unreadable: {error}")
        return 1

    failures, warnings = evaluate(manifest, health)
    state, since = decide(findings(manifest, health), since, now)
    COVERAGE_STATE_FILE.write_text(json.dumps(since, indent=2) + "\n")
    _publish_state(state, failures)
    for warning in warnings:
        print(f"WARNING: {warning}")
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        print(f"ALERT STATE: {state} (broken since {since})")
        return 1

    counts = manifest.get("source_counts") or {}
    print(f"QUALITY GATE PASSED: {sum(counts.values())} raw results across {len(counts)} sources")
    return 0


if __name__ == "__main__":
    sys.exit(main())
