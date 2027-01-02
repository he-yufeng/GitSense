"""Watch state for `find --watch`: remember seen issues and their last snapshot.

The state file lives at ``~/.gitsense/watch.json`` (overridable with
``--state-dir``); a legacy ``./.gitsense`` copy is migrated over on first use.
Each distinct filter signature keeps its own seen-set and snapshots, so
tightening a label filter does not flush the history of a looser one.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WatchDiff:
    """Outcome of one watch run: new matches, changed seen issues, baseline date."""

    new: list[dict[str, Any]] = field(default_factory=list)
    changed: list[dict[str, Any]] = field(default_factory=list)
    first_seen: str | None = None


def watch_path(root: str = ".") -> str:
    """Where the watch state lives for a working directory."""
    return os.path.join(root, ".gitsense", "watch.json")


def default_watch_path(state_dir_override: str | None = None) -> str:
    """Per-user watch state location, migrating any legacy CWD-local copy once."""
    from gitsense.state import resolve_state_file

    return resolve_state_file(state_dir_override, "watch.json")


def query_key(
    skills: list[str],
    min_stars: int,
    labels: list[str],
    updated_days: int,
    include_assigned: bool,
    include_linked: bool,
    max_comments: int | None,
) -> str:
    """A stable signature for one filter combination, so each keeps its own history."""
    canonical = json.dumps(
        {
            "skills": sorted(s.lower() for s in skills),
            "stars": min_stars,
            "labels": sorted(lab.lower() for lab in labels),
            "updated_days": updated_days,
            "include_assigned": include_assigned,
            "include_linked": include_linked,
            "max_comments": max_comments,
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def load_watch(path: str) -> dict[str, Any]:
    """Load the watch state, tolerating a missing or corrupt file."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_watch(state: dict[str, Any], path: str) -> None:
    """Persist the watch state for the next run."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1)


def _claim_summary(claim: Any) -> dict[str, str] | None:
    if not isinstance(claim, dict):
        return None
    user = str(claim.get("user") or "").strip() or "someone"
    date = str(claim.get("date") or "").strip()
    return {"user": user, "date": date}


def _snapshot(
    result: dict[str, Any], *, check_claims: bool, previous: dict[str, Any] | None = None
) -> dict[str, Any]:
    try:
        comments = int(result.get("comments", 0) or 0)
    except (TypeError, ValueError):
        comments = 0
    labels = sorted({str(label) for label in (result.get("labels") or []) if label})
    snapshot: dict[str, Any] = {"comments": comments, "labels": labels}
    if check_claims:
        snapshot["claim"] = _claim_summary(result.get("claim"))
    elif isinstance(previous, dict) and "claim" in previous:
        snapshot["claim"] = previous["claim"]
    return snapshot


def _claim_text(claim: dict[str, Any], *, prefix: str) -> str:
    user = claim.get("user") or "someone"
    date = claim.get("date") or ""
    text = f"{prefix} @{user}"
    return f"{text} on {date}" if date else text


def _changes_between(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    changes: list[str] = []
    old_comments = old.get("comments")
    new_comments = new.get("comments")
    if isinstance(old_comments, int) and old_comments != new_comments:
        changes.append(f"comments {old_comments} → {new_comments}")
    if isinstance(old.get("labels"), list):
        old_labels = {str(label) for label in old["labels"]}
        new_labels = {str(label) for label in new.get("labels") or []}
        changes.extend(f"label +{label}" for label in sorted(new_labels - old_labels))
        changes.extend(f"label -{label}" for label in sorted(old_labels - new_labels))
    if "claim" in new:
        new_claim = new.get("claim")
        if isinstance(new_claim, dict):
            old_claim = old.get("claim") if "claim" in old else None
            if not isinstance(old_claim, dict):
                changes.append(_claim_text(new_claim, prefix="possibly claimed by"))
            elif (old_claim.get("user"), old_claim.get("date")) != (
                new_claim.get("user"),
                new_claim.get("date"),
            ):
                changes.append(_claim_text(new_claim, prefix="claim changed to"))
    return changes


def diff_watch_changes(
    state: dict[str, Any],
    key: str,
    results: list[dict[str, Any]],
    *,
    check_claims: bool = False,
) -> WatchDiff:
    """Split results into new matches and changed issues seen on earlier runs.

    ``snapshots`` records comments, labels and optionally claim state per URL.
    A legacy entry with only a ``seen`` list is upgraded silently on its first
    run, so existing watches do not report a wall of fake changes. The seen-set
    still grows by union, so an issue that vanishes from search results stays
    seen.
    """
    entry = state.get(key)
    if not isinstance(entry, dict):
        entry = {}
    seen = set(entry.get("seen", []))
    first_seen = entry.get("first_seen")
    old_snapshots = entry.get("snapshots")
    has_snapshots = isinstance(old_snapshots, dict)
    snapshots: dict[str, Any] = dict(old_snapshots) if has_snapshots else {}
    new_results: list[dict[str, Any]] = []
    changed_results: list[dict[str, Any]] = []
    for result in results:
        url = result.get("url")
        if not url:
            continue
        old = old_snapshots.get(url) if has_snapshots else None
        old_valid = old if isinstance(old, dict) else None
        snapshot = _snapshot(result, check_claims=check_claims, previous=old_valid)
        if url in seen:
            if old_valid is not None:
                changes = _changes_between(old_valid, snapshot)
                if changes:
                    changed_results.append(
                        {
                            "url": url,
                            "repo": result.get("repo", ""),
                            "title": result.get("title", ""),
                            "changes": changes,
                        }
                    )
        else:
            new_results.append(result)
        snapshots[url] = snapshot
    seen |= {result["url"] for result in results if result.get("url")}
    state[key] = {
        "seen": sorted(seen),
        "first_seen": first_seen or _today(),
        "last_seen": _today(),
        "snapshots": snapshots,
    }
    return WatchDiff(new=new_results, changed=changed_results, first_seen=first_seen)


def diff_watch(
    state: dict[str, Any], key: str, results: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str | None]:
    """Backward-compatible (new_results, first_seen_date) view of the watch diff."""
    diff = diff_watch_changes(state, key, results)
    return diff.new, diff.first_seen


def _today() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).date().isoformat()
