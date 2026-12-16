"""Weekly delivery numbers: how long pull requests take to merge after their
last push, how often CI is green the first time, and whether the quarantine
list has expired entries. One tracking issue stays open while a limit is
crossed. Stdlib only."""

from __future__ import annotations

import base64
import math
import json
import os
import re
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import gh

TITLE = "Delivery numbers need a look"
RED = ("failure", "timed_out")
# Release pull requests (head branch release/YYYYMMDD-HHMMSS) are cut by a
# release tool, not written by a person, and are left out of every count.
RELEASE_BRANCH = re.compile(r"release/[0-9]{8}-[0-9]{6}")


def is_release(pr: Dict[str, Any]) -> bool:
    """True when the pull request's head branch is a release branch. A pull
    request whose head branch cannot be read is counted, never dropped."""
    ref = (pr.get("head") or {}).get("ref")
    return isinstance(ref, str) and RELEASE_BRANCH.fullmatch(ref) is not None


def _time(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _median(values: List[float]) -> Optional[float]:
    return round(statistics.median(values), 1) if values else None


def parse_quarantine(text: str) -> List[Dict[str, Any]]:
    """The quarantine file: a JSON array of objects with `id` and `expires`
    (YYYY-MM-DD). Anything else raises ValueError; it is never read as empty."""
    entries = json.loads(text)
    if not isinstance(entries, list):
        raise ValueError("quarantine file: expected a JSON array")
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise ValueError("quarantine file: every entry needs an id")
        date.fromisoformat(str(entry.get("expires")))  # ValueError when not a date
    return entries


def evaluate(prs: List[Dict[str, Any]], open_prs: int,
             quarantine: Optional[List[Dict[str, Any]]], today: date,
             max_median_minutes: float = 60, min_first_green_percent: float = 80) -> Dict[str, Any]:
    """Pure arithmetic. `prs` are the merged pull requests in the window, each
    with pushed_at (the last push, see last_push), merged_at (ISO) and
    first_green (bool). Time to merge runs from the last push, so the hours a
    finished pull request waits for a person's go-ahead before its last update
    are not counted. `quarantine` is None when there is no list. Returns the
    numbers and the crossed limits."""
    def minutes(items):
        # Never negative: a merge stamped before the last commit (clock skew) counts as zero.
        return [max(0.0, (_time(p["merged_at"]) - _time(p["pushed_at"])).total_seconds() / 60)
                for p in items]
    green = [p for p in prs if p["first_green"]]
    expired = [q for q in quarantine or [] if date.fromisoformat(str(q["expires"])) < today]
    n = {"merges": len(prs), "open_prs": open_prs,
         "median_minutes": _median(minutes(prs)),
         "median_minutes_first_green": _median(minutes(green)),
         "first_green": len(green),
         # No merges means no share, not a share of zero.
         "first_green_percent": round(100 * len(green) / len(prs), 1) if prs else None,
         "quarantine_entries": len(quarantine or []), "quarantine_expired": len(expired)}
    crossed = []
    if green and n["median_minutes_first_green"] > max_median_minutes:
        crossed.append(f"Median last push to merge for first-time-green pull requests is "
                       f"{n['median_minutes_first_green']} minutes (limit {max_median_minutes:g}).")
    if prs and n["first_green_percent"] < min_first_green_percent:
        crossed.append(f"{n['first_green_percent']}% of merged pull requests were green the "
                       f"first time (limit {min_first_green_percent:g}%).")
    if expired:
        crossed.append(f"{len(expired)} quarantine entries are past their expiry date.")
    if not prs and open_prs:
        crossed.append(f"No merges in the window while {open_prs} pull requests are open.")
    n["crossed"] = crossed
    return n


def render(n: Dict[str, Any], days: int) -> str:
    """Numbers and crossed limits only: no titles, branches, authors or links."""
    def show(value):
        return "n/a" if value is None else str(value)
    rows = [(f"Merges in the last {days} days", n["merges"]),
            ("Median last push to merge, minutes", n["median_minutes"]),
            ("Median last push to merge, first-time-green only, minutes", n["median_minutes_first_green"]),
            ("Green the first time", f"{n['first_green']} of {n['merges']} "
                                     f"({show(n['first_green_percent'])}%)"),
            ("Quarantine entries", n["quarantine_entries"]),
            ("Quarantine entries past expiry", n["quarantine_expired"]),
            ("Open pull requests now", n["open_prs"])]
    lines = ["| Number | Value |", "| --- | --- |"] + [f"| {k} | {show(v)} |" for k, v in rows]
    lines += ["", "Limits crossed:" if n["crossed"] else "No limit crossed."]
    return "\n".join(lines + [f"- {c}" for c in n["crossed"]])


# ------------------------------------------------------------ GitHub wrapper

def first_green(api: gh.GitHub, repo: str, commits: List[Dict[str, Any]]) -> bool:
    """True when no check run failed or timed out on any of the PR's commits.
    Reruns count (filter=all). It cannot see commits removed by a force push,
    and it reads check runs only, not legacy commit statuses."""
    for commit in commits:
        runs = api.paginate(f"/repos/{repo}/commits/{commit['sha']}/check-runs",
                            {"filter": "all"}, item_key="check_runs")
        if any(r.get("conclusion") in RED for r in runs):
            return False
    return True


def last_push(pr: Dict[str, Any], commits: List[Dict[str, Any]]) -> str:
    """When the pull request was last updated: the newest committed date of its
    commits (a rebase or amend restamps it), or when it was opened if that is
    later. The API has no push time, so a commit made long before it was pushed
    starts the clock early. A commit without a committed date raises KeyError,
    which fails the job rather than guessing."""
    stamps = [c["commit"]["committer"]["date"] for c in commits]
    return max(stamps + [pr["created_at"]], key=_time)


def merged_prs(api: gh.GitHub, repo: str, base: str, since: datetime) -> List[Dict[str, Any]]:
    """Merged pull requests into `base` since `since`. Pages newest-updated
    first and stops at the first page that ends before the window."""
    found, page = [], 1
    while True:
        batch = api.get(f"/repos/{repo}/pulls", {"state": "closed", "base": base, "sort": "updated",
                                                 "direction": "desc", "per_page": 100, "page": page})
        if not isinstance(batch, list):
            raise gh.GitHubError(f"GET /repos/{repo}/pulls: expected a list")
        found += [p for p in batch if p.get("merged_at") and _time(p["merged_at"]) >= since]
        if not batch or _time(batch[-1]["updated_at"]) < since:
            return found
        page += 1


def sync_issue(api: gh.GitHub, repo: str, label: str, body: str, crossed: bool) -> str:
    """Keep one tracking issue: open or comment when a limit is crossed, close when none is."""
    # Only this job's own issue: a repo may use the same label for other work.
    issues = [i for i in api.paginate(f"/repos/{repo}/issues", {"labels": label, "state": "open"})
              if "pull_request" not in i and i.get("title") == TITLE]
    if not issues and not crossed:
        return "no issue needed"
    if issues:
        number = min(i["number"] for i in issues)
        api.post(f"/repos/{repo}/issues/{number}/comments", {"body": body})
        if crossed:
            return f"commented on #{number}"
        api.request("PATCH", f"/repos/{repo}/issues/{number}", body={"state": "closed"})
        return f"closed #{number}"
    try:
        api.post(f"/repos/{repo}/labels", {"name": label, "color": "FBCA04",
                                           "description": "Delivery numbers crossed a limit"})
    except gh.GitHubError as e:
        if e.status != 422:  # 422 = label already exists
            raise
    issue = api.post(f"/repos/{repo}/issues", {"title": TITLE, "body": body, "labels": [label]})
    return f"opened #{issue['number']}"


def finite_input(name: str, default: str) -> float:
    """A limit input as a number; nan or inf would turn the limit off, so they fail."""
    value = float(gh.env_input(name, default))
    if not math.isfinite(value):
        raise ValueError(f"input {name}: must be a finite number")
    return value


def run(api: gh.GitHub, repo: str, now: datetime) -> Dict[str, Any]:
    days = gh.env_int("days", 7)
    if days < 1:
        raise ValueError("input days: must be at least 1")
    base = api.get(f"/repos/{repo}")["default_branch"]
    prs = []
    for p in merged_prs(api, repo, base, now - timedelta(days=days)):
        if is_release(p):
            continue
        commits = api.paginate(f"/repos/{repo}/pulls/{p['number']}/commits")
        if len(commits) >= 250:
            # GitHub lists at most 250 commits of a pull request and gives no
            # next page past that, so the last push could be missing: fail
            # instead of reporting a time that is too long.
            raise gh.GitHubError(f"pull request #{p['number']} has 250 or more commits; "
                                 "GitHub lists only the first 250, so its last push cannot be read")
        prs.append({"pushed_at": last_push(p, commits), "merged_at": p["merged_at"],
                    "first_green": first_green(api, repo, commits)})
    # The same set the merge rows count: ready pull requests into the default branch.
    open_prs = len([p for p in api.paginate(f"/repos/{repo}/pulls", {"state": "open", "base": base})
                    if not is_release(p) and not p.get("draft")])
    quarantine = None
    path = gh.env_input("quarantine-file").strip().lstrip("/")
    if path:  # A path that is set but missing or malformed fails the job.
        blob = api.get(f"/repos/{repo}/contents/{path}")
        if not isinstance(blob, dict) or "content" not in blob:
            raise ValueError("quarantine file: not a file")
        quarantine = parse_quarantine(base64.b64decode(blob["content"]).decode("utf-8"))
    n = evaluate(prs, open_prs, quarantine, now.date(),
                 finite_input("max-median-minutes", "60"),
                 finite_input("min-first-green-percent", "80"))
    body = render(n, days)
    print(body, flush=True)
    gh.write_summary(f"## Delivery numbers\n\n{body}")
    result = sync_issue(api, repo, gh.env_input("label", "delivery"), body, bool(n["crossed"]))
    gh.write_summary(f"\nTracking issue: {result}.")
    return n


def main() -> int:
    try:
        api = gh.GitHub(gh.env_input("token"),
                        os.environ.get("GITHUB_API_URL", "https://api.github.com"))
        run(api, os.environ.get("GITHUB_REPOSITORY", ""), datetime.now(timezone.utc))
    except (gh.GitHubError, ValueError, KeyError) as e:
        # A failed read is never reported as zero merges: the job fails instead.
        gh.annotate("error", f"delivery-numbers could not finish: {e!r}", "delivery-numbers")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
