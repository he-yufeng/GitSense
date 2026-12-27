"""Difficulty calibration: check effort estimates against your own history.

``matcher.estimate_difficulty`` scores how much effort an issue looks like,
but any such estimate is a prior. The honest check is your own track record:
the issues *you* actually closed, and how long they took from open to close.
This module pulls that history, buckets it by what the estimator would have
said, and reports whether harder-looking issues really took you longer. The
report is persisted so ``find`` can annotate new results with what "easy" or
"hard" has meant in days for you personally.
"""

from __future__ import annotations

import json
import os
import statistics
from dataclasses import asdict, dataclass, field
from typing import Any

from gitsense.github_client import search_issues
from gitsense.matcher import estimate_difficulty
from gitsense.state import resolve_state_file

_BUCKETS = ("easy", "medium", "hard")
_STATE_FILE = "calibration.json"


@dataclass
class Bucket:
    name: str
    count: int = 0
    median_days: float | None = None
    closes: list[float] = field(default_factory=list)


@dataclass
class ReviewLatency:
    repo: str
    count: int = 0
    median_days: float | None = None


@dataclass
class CalibrationReport:
    username: str
    total_closed: int
    buckets: list[Bucket]
    verdict: str
    review_latency: list[ReviewLatency] = field(default_factory=list)

    def days_for(self, difficulty: int) -> float | None:
        """Median close time for the bucket an estimate falls into, if any."""
        return next(
            (b.median_days for b in self.buckets if b.name == bucket_name(difficulty) and b.count),
            None,
        )

    def review_days_for(self, repo: str) -> float | None:
        """Median days from opening a PR to its first non-self review in repo."""
        return next(
            (
                r.median_days
                for r in self.review_latency
                if r.repo == repo and r.count and r.median_days is not None
            ),
            None,
        )


def bucket_name(difficulty: int) -> str:
    if difficulty <= 3:
        return "easy"
    if difficulty <= 6:
        return "medium"
    return "hard"


def fetch_closed_issues(username: str, per_page: int = 50) -> list[dict[str, Any]]:
    """Issues assigned to the user that are now closed, newest close first."""
    return search_issues(
        f"is:issue is:closed assignee:{username}",
        sort="updated",
        order="desc",
        per_page=per_page,
    )


def fetch_merged_pull_requests(username: str, per_page: int = 20) -> list[dict[str, Any]]:
    """Merged PRs authored by the user, used to measure reviewer wait per repo."""
    return search_issues(
        f"is:pr is:merged author:{username}",
        sort="updated",
        order="desc",
        per_page=per_page,
    )


def _repo_from_item(item: dict[str, Any]) -> str:
    url = item.get("repository_url") or ""
    if "/repos/" not in url:
        return ""
    parts = url.rsplit("/repos/", 1)[-1].split("/")
    return "/".join(parts[:2]) if len(parts) >= 2 else ""


def _first_review_days(
    username: str, item: dict[str, Any], reviews: list[dict[str, Any]]
) -> float | None:
    """Days from PR open to its first non-self human review, if any."""
    from gitsense.radar import _days_between

    days = []
    for review in reviews:
        user = review.get("user") or {}
        login = user.get("login") or ""
        state = (review.get("state") or "").upper()
        if (
            not login
            or login.lower() == username.lower()
            or user.get("type") == "Bot"
            or state in ("", "PENDING")
        ):
            continue
        elapsed = _days_between(item.get("created_at"), review.get("submitted_at"))
        if elapsed is not None:
            days.append(elapsed)
    return min(days) if days else None


def build_review_latency(
    username: str,
    pull_requests: list[dict[str, Any]],
    reviews_by_pr: dict[str, list[dict[str, Any]]],
) -> list[ReviewLatency]:
    """Summarize first-review wait per repository without touching the network."""
    by_repo: dict[str, list[float]] = {}
    for item in pull_requests:
        repo = _repo_from_item(item)
        number = item.get("number")
        if not repo or number is None:
            continue
        days = _first_review_days(username, item, reviews_by_pr.get(f"{repo}#{number}", []))
        if days is not None:
            by_repo.setdefault(repo, []).append(days)
    return [
        ReviewLatency(
            repo=repo,
            count=len(values),
            median_days=round(statistics.median(values), 1),
        )
        for repo, values in sorted(by_repo.items())
    ]


def collect_review_latency(
    username: str,
    per_page: int = 20,
    fetch_reviews=None,
) -> list[ReviewLatency]:
    """Fetch the user's merged PRs and their reviews, then summarize latency."""
    import httpx

    from gitsense import github_client

    pull_requests = fetch_merged_pull_requests(username, per_page=per_page)
    if fetch_reviews is None:
        fetch_reviews = github_client.get_pull_request_reviews
    reviews_by_pr: dict[str, list[dict[str, Any]]] = {}
    for item in pull_requests:
        repo = _repo_from_item(item)
        number = item.get("number")
        if not repo or number is None:
            continue
        owner, name = repo.split("/", 1)
        key = f"{repo}#{number}"
        try:
            reviews_by_pr[key] = fetch_reviews(owner, name, number) or []
        except httpx.HTTPError:
            reviews_by_pr[key] = []
    return build_review_latency(username, pull_requests, reviews_by_pr)


def _close_days(item: dict[str, Any]) -> float | None:
    """Days from issue open to close, the observable proxy for effort."""
    from gitsense.radar import _days_between

    return _days_between(item.get("created_at"), item.get("closed_at"))


def build_report(
    username: str,
    items: list[dict[str, Any]],
    skills: list[str],
    review_latency: list[ReviewLatency] | None = None,
) -> CalibrationReport:
    """Pair each closed issue with the estimate it would have gotten, then
    bucket the observed close times by that estimate."""
    by_name = {name: Bucket(name=name) for name in _BUCKETS}
    usable = 0
    for item in items:
        days = _close_days(item)
        if days is None:
            continue
        estimate, _ = estimate_difficulty(item, skills)
        bucket = by_name[bucket_name(estimate)]
        bucket.count += 1
        bucket.closes.append(days)
        usable += 1

    for bucket in by_name.values():
        if bucket.closes:
            bucket.median_days = round(statistics.median(bucket.closes), 1)

    medians = [b.median_days for b in by_name.values() if b.median_days is not None]
    if usable < 3:
        verdict = (
            f"only {usable} closed issue(s) with usable dates; treat the "
            "calibration as anecdote until more history accumulates"
        )
    elif medians == sorted(medians):
        verdict = "harder-looking issues did take you longer; the estimate tracks your reality"
    else:
        verdict = (
            "your close times do not rise with the estimate; treat the raw "
            "score with care until more history accumulates"
        )

    return CalibrationReport(
        username=username,
        total_closed=usable,
        buckets=list(by_name.values()),
        verdict=verdict,
        review_latency=list(review_latency or []),
    )


def save_report(report: CalibrationReport, state_dir_override: str | None = None) -> str:
    path = resolve_state_file(state_dir_override, _STATE_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(asdict(report), fh, indent=1)
    return path


def load_report(state_dir_override: str | None = None) -> CalibrationReport | None:
    path = resolve_state_file(state_dir_override, _STATE_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return CalibrationReport(
        username=data["username"],
        total_closed=data["total_closed"],
        buckets=[Bucket(**b) for b in data["buckets"]],
        verdict=data["verdict"],
        review_latency=[ReviewLatency(**entry) for entry in data.get("review_latency", [])],
    )


def effort_note(difficulty: int, report: CalibrationReport | None, repo: str | None = None) -> str:
    """One-line annotation for a find result, e.g.
    ``effort ~4/10 · your medium closes took a median of 9d``."""
    note = f"effort ~{difficulty}/10"
    if report is not None:
        days = report.days_for(difficulty)
        if days is not None:
            note += f" · your {bucket_name(difficulty)} closes took a median of {days:g}d"
        if repo:
            review_days = report.review_days_for(repo)
            if review_days is not None:
                note += f" · your {repo} PRs wait {review_days:g}d to first review"
    return note
