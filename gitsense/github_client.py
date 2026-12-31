"""GitHub API client for searching issues and repos."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

import httpx

GITHUB_API = "https://api.github.com"
GITHUB_GRAPHQL = "https://api.github.com/graphql"


def _gh_cli_token() -> str | None:
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


@lru_cache(maxsize=1)
def _get_token() -> str | None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token
    token = _gh_cli_token()
    if token:
        print("gitsense: using GitHub token from the gh CLI", file=sys.stderr)
    return token


def _get_headers() -> dict[str, str]:
    token = _get_token()
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def search_issues(
    query: str,
    sort: str = "created",
    order: str = "desc",
    per_page: int = 30,
) -> list[dict[str, Any]]:
    """Search GitHub issues matching a query string.

    Uses the GitHub Search API:
    https://docs.github.com/en/rest/search/search#search-issues-and-pull-requests
    """
    resp = httpx.get(
        f"{GITHUB_API}/search/issues",
        params={"q": query, "sort": sort, "order": order, "per_page": per_page},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json().get("items", [])


def search_issue_count(query: str) -> int:
    """Return the total count for a GitHub issue/PR search."""
    resp = httpx.get(
        f"{GITHUB_API}/search/issues",
        params={"q": query, "per_page": 1},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return int(resp.json().get("total_count", 0))


def get_repo_info(owner: str, repo: str) -> dict[str, Any]:
    """Get repository metadata."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}",
        headers=_get_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def get_issue_comments(owner: str, repo: str, number: int) -> list[dict[str, Any]]:
    """Get issue comments for a GitHub issue or pull request number."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/issues/{number}/comments",
        params={"per_page": 100},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def get_repo_languages(owner: str, repo: str) -> dict[str, int]:
    """Get language breakdown for a repo."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/languages",
        headers=_get_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def list_workflow_runs(
    owner: str, repo: str, branch: str | None = None, per_page: int = 10
) -> list[dict[str, Any]]:
    """Recent workflow runs for a repo, optionally restricted to one branch."""
    params: dict[str, Any] = {"per_page": per_page}
    if branch:
        params["branch"] = branch
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/actions/runs",
        params=params,
        headers=_get_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("workflow_runs", [])


def list_releases(owner: str, repo: str, per_page: int = 50) -> list[dict[str, Any]]:
    """Published releases for a repo, newest first."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/releases",
        params={"per_page": per_page},
        headers=_get_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def get_pull_request(owner: str, repo: str, number: int) -> dict[str, Any]:
    """Get a single pull request (draft, additions, changed_files, mergeable_state, ...)."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}",
        headers=_get_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def get_pull_request_files(owner: str, repo: str, number: int) -> list[dict[str, Any]]:
    """List the files changed by a pull request."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}/files",
        params={"per_page": 100},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def get_pull_request_reviews(owner: str, repo: str, number: int) -> list[dict[str, Any]]:
    """List the reviews on a pull request."""
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}/reviews",
        params={"per_page": 100},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def get_commit_status_state(owner: str, repo: str, ref: str) -> str:
    """Combined CI signal for a commit across legacy statuses and check runs.

    The legacy /status endpoint does not include GitHub Actions check runs.
    GitHub also returns "pending" when there are no legacy statuses. Only
    report success if all available signals are complete and successful;
    an empty string means no verified CI status.
    """
    resp = httpx.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/commits/{ref}/status",
        headers=_get_headers(),
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()
    state = payload.get("state", "")
    if state in ("failure", "error"):
        return "failure"
    if payload.get("total_count") == 0:
        state = ""
    pending = state == "pending"
    successful = state == "success"
    unverified = state not in ("", "pending", "success")
    page = 1
    while True:
        runs_resp = httpx.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/commits/{ref}/check-runs",
            params={"per_page": 100, "page": page},
            headers=_get_headers(),
            timeout=15,
        )
        runs_resp.raise_for_status()
        runs = runs_resp.json().get("check_runs", [])
        for run in runs:
            conclusion = run.get("conclusion")
            if conclusion in ("failure", "timed_out", "action_required"):
                return "failure"
            if conclusion is None or run.get("status", "completed") != "completed":
                pending = True
            elif conclusion in ("success", "neutral", "skipped"):
                successful = True
            else:
                unverified = True
        if len(runs) < 100:
            break
        page += 1
    if pending:
        return "pending"
    if successful and not unverified:
        return "success"
    return ""


def fetch_user_repos(username: str, per_page: int = 100) -> list[dict[str, Any]]:
    """List a user's public repos, most recently pushed first."""
    resp = httpx.get(
        f"{GITHUB_API}/users/{username}/repos",
        params={"per_page": per_page, "sort": "pushed", "type": "owner"},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run a GraphQL query against the GitHub API and return the full payload.

    Callers must check the ``errors`` key themselves: GitHub happily returns
    partial data alongside errors.
    """
    resp = httpx.post(
        GITHUB_GRAPHQL,
        json={"query": query, "variables": variables or {}},
        headers=_get_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def rate_limit_reset(resp: httpx.Response) -> str | None:
    """Human-readable rate-limit reset time from response headers, if present."""
    reset = resp.headers.get("X-RateLimit-Reset", "")
    if not reset.isdigit():
        return None
    return datetime.fromtimestamp(int(reset), timezone.utc).strftime("%H:%M UTC")


def describe_http_error(exc: httpx.HTTPError, *, what: str = "GitHub request") -> str:
    """Render an httpx failure as one clean line for CLI output (no traceback)."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return f"{what} failed: {exc}"
    resp = exc.response
    status = resp.status_code
    if status == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
        when = rate_limit_reset(resp)
        suffix = f"; it resets at {when}" if when else ""
        return f"{what} hit the GitHub rate limit{suffix}"
    if status == 401:
        return f"{what} failed: GitHub rejected the token (401). Check GITHUB_TOKEN or gh auth login."
    if status == 403:
        if "secondary rate limit" in resp.text:
            return f"{what} hit a GitHub secondary rate limit; wait a few minutes and retry"
        return f"{what} failed: GitHub said 403 Forbidden (rate limit or token scope)"
    if status == 404:
        return f"{what} failed: not found (404). Check the name and that it is public"
    return f"{what} failed: GitHub returned HTTP {status}"
