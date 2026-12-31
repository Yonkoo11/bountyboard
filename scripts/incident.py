"""Keep exactly one GitHub issue open while the radar is broken.

GitHub mails the owner once when the issue opens and once when it closes.
Repeats of the same outage only edit the issue text, which sends no mail.

    python3 scripts/incident.py --state ok|watching|alert|crashed|stale
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Callable

TITLE = "BountyBoard: the radar needs attention"
BOT_LOGINS = {"app/github-actions", "github-actions[bot]", "github-actions"}
BROKEN = {
    "alert": "A required source has been broken for a day, or the whole scan is broken.",
    "crashed": "The refresh stopped before it finished, so the page was not updated.",
    "stale": "No refresh has finished for more than a day.",
}


def plan(state: str, open_issue: int | None) -> str:
    """Return the one action to take: open, update, close or none."""
    if state in BROKEN:
        return "update" if open_issue else "open"
    if state == "ok":
        return "close" if open_issue else "none"
    if state == "watching":
        return "none"
    raise ValueError(f"unknown state: {state!r}")


def body(state: str, details: list[str], run_url: str) -> str:
    # Details can quote other websites, so they stay inside an indented block.
    lines = [f"    {' '.join(str(detail).split())[:300]}" for detail in details]
    parts = [BROKEN[state], *(["\n".join(lines)] if lines else []), f"Latest run: {run_url}",
             "This issue closes by itself after the next healthy refresh."]
    return "\n\n".join(parts)


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def find_open_issue(gh: Callable[..., str]) -> int | None:
    # The repository is public: only an issue opened by our own workflow counts,
    # otherwise a stranger could silence the alert with the same title.
    rows = json.loads(gh("issue", "list", "--state", "open", "--limit", "200",
                         "--json", "number,title,author"))
    numbers = [row["number"] for row in rows
               if row["title"] == TITLE and (row.get("author") or {}).get("login") in BOT_LOGINS]
    return min(numbers) if numbers else None


def run(state: str, details: list[str], owner: str, run_url: str, gh: Callable[..., str] = _gh) -> str:
    issue = find_open_issue(gh)
    action = plan(state, issue)
    if action == "open":
        gh("issue", "create", "--title", TITLE, "--body", body(state, details, run_url), "--assignee", owner)
    elif action == "update":
        gh("issue", "edit", str(issue), "--body", body(state, details, run_url))
    elif action == "close":
        gh("issue", "close", str(issue))
    return action


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, choices=["ok", "watching", *BROKEN])
    args = parser.parse_args()
    details = json.loads(os.getenv("INCIDENT_DETAIL") or "[]")
    repository = os.environ["GITHUB_REPOSITORY"]
    run_url = f"https://github.com/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    try:
        action = run(args.state, details, os.environ["GITHUB_REPOSITORY_OWNER"], run_url)
    except subprocess.CalledProcessError as error:
        print(f"INCIDENT ALERT FAILED: {error.stderr}")
        return 1
    print(f"state {args.state}: {action}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
