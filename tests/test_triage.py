from datetime import datetime, timedelta, timezone

from gitsense.triage import (
    TriageRow,
    build_row,
    diff_snapshots,
    load_snapshot,
    next_action,
    save_snapshot,
    sort_rows,
)


def _action(**overrides) -> str:
    signals = {
        "review_decision": None,
        "is_draft": False,
        "mergeable_state": "clean",
        "ci_failing": False,
        "updated_days": 2.0,
        "stale_days": 14,
    }
    signals.update(overrides)
    return next_action(**signals)


def test_next_action_priority_order():
    # draft beats everything: nobody will look until it's ready
    assert _action(is_draft=True, review_decision="CHANGES_REQUESTED") == "mark ready for review"
    # requested changes beat red CI and conflicts
    assert _action(review_decision="CHANGES_REQUESTED", ci_failing=True) == "address the review"
    # red CI beats conflicts
    assert _action(ci_failing=True, mergeable_state="DIRTY") == "fix CI"
    assert _action(mergeable_state="CONFLICTING") == "rebase to clear conflicts"


def test_next_action_approved_and_stale():
    assert _action(review_decision="APPROVED", ci_state="success") == (
        "approved & green — nudge for merge"
    )
    assert _action(review_decision="APPROVED") == "approved — CI not verified"
    assert _action(updated_days=20.0) == "no review in 20d — ping"
    assert _action(updated_days=3.0) == "waiting on reviewer"


def _search_item(**overrides):
    item = {
        "number": 42,
        "title": "fix the thing",
        "html_url": "https://github.com/o/r/pull/42",
        "repository_url": "https://api.github.com/repos/o/r",
        "draft": False,
        "created_at": "2026-07-01T00:00:00Z",
        "updated_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
    }
    item.update(overrides)
    return item


def _pr_payload(**overrides):
    pr = {
        "draft": False,
        "additions": 25,
        "changed_files": 2,
        "mergeable_state": "clean",
        "created_at": "2026-07-01T00:00:00Z",
    }
    pr.update(overrides)
    return pr


def test_build_row_shallow_has_no_score():
    row = build_row(_search_item(), stale_days=14)
    assert row.repo == "o/r"
    assert row.number == 42
    assert row.score is None
    assert row.action == "waiting on reviewer"


def test_build_row_enriched_scores_and_acts():
    row = build_row(
        _search_item(),
        pr=_pr_payload(),
        review_decision="APPROVED",
        ci_failing=False,
        ci_state="success",
        touches_tests=True,
        stale_days=14,
    )
    assert row.score is not None and row.score >= 70
    assert row.action == "approved & green — nudge for merge"
    assert row.notes


def test_build_row_enriched_changes_requested():
    row = build_row(
        _search_item(),
        pr=_pr_payload(),
        review_decision="CHANGES_REQUESTED",
        ci_failing=True,
        touches_tests=False,
        stale_days=14,
    )
    assert row.action == "address the review"


def test_sort_rows_worst_first_unscored_last():
    good = build_row(
        _search_item(number=1), pr=_pr_payload(), review_decision="APPROVED", touches_tests=True
    )
    bad = build_row(
        _search_item(number=2),
        pr=_pr_payload(),
        review_decision="CHANGES_REQUESTED",
        ci_failing=True,
    )
    shallow = build_row(_search_item(number=3))
    rows = sort_rows([good, shallow, bad])
    assert [r.number for r in rows] == [2, 1, 3]
    assert rows[0].score is not None and rows[0].score < rows[1].score


def _row(repo: str, number: int, action: str) -> TriageRow:
    return TriageRow(repo=repo, number=number, title="t", url="", action=action)


def test_diff_snapshots_buckets_new_changed_gone():
    old = [
        {"repo": "a/b", "number": 1, "action": "fix CI", "title": "x"},
        {"repo": "a/b", "number": 2, "action": "waiting on reviewer", "title": "y"},
        {"repo": "a/b", "number": 3, "action": "fix CI", "title": "z"},
    ]
    new_rows = [
        _row("a/b", 2, "waiting on reviewer"),  # unchanged
        _row("a/b", 3, "approved & green — nudge for merge"),  # changed
        _row("c/d", 9, "fix CI"),  # new
    ]
    delta = diff_snapshots(old, new_rows)
    assert [(e["repo"], e["number"]) for e in delta["new"]] == [("c/d", 9)]
    assert delta["changed"][0]["was"] == "fix CI"
    assert delta["changed"][0]["now"].startswith("approved")
    assert [(e["repo"], e["number"]) for e in delta["gone"]] == [("a/b", 1)]


def test_diff_snapshots_empty_old_is_all_new():
    delta = diff_snapshots([], [_row("a/b", 1, "fix CI")])
    assert len(delta["new"]) == 1 and not delta["changed"] and not delta["gone"]


def test_snapshot_round_trip(tmp_path):
    path = str(tmp_path / ".gitsense" / "triage-last.json")
    rows = [_row("a/b", 1, "fix CI"), _row("c/d", 2, "waiting on reviewer")]
    save_snapshot(rows, path)
    loaded = load_snapshot(path)
    assert [r["number"] for r in loaded] == [1, 2]
    assert diff_snapshots(loaded, rows) == {"new": [], "changed": [], "gone": []}


def test_load_snapshot_missing_or_corrupt(tmp_path):
    missing = str(tmp_path / "nope.json")
    assert load_snapshot(missing) == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_snapshot(str(bad)) == []


def _review(user, state, body, submitted="2026-10-08T10:00:00Z"):
    return {
        "user": {"login": user},
        "state": state,
        "body": body,
        "submitted_at": submitted,
    }


def test_latest_review_highlight_prefers_newest_changes_requested(monkeypatch):
    from gitsense import github_client
    from gitsense.triage import latest_review_highlight

    monkeypatch.setattr(
        github_client,
        "get_pull_request_reviews",
        lambda o, r, n: [
            _review("alice", "CHANGES_REQUESTED", "first round: split the migration"),
            _review("bob", "COMMENTED", "drive-by thought"),
            _review("alice", "CHANGES_REQUESTED", "second round: still need the guard"),
        ],
    )
    h = latest_review_highlight("o", "r", 42)
    assert h["user"] == "alice"
    assert h["state"] == "CHANGES_REQUESTED"
    assert h["excerpt"].startswith("second round")
    assert h["date"] == "2026-10-08"


def test_latest_review_highlight_falls_back_to_latest_with_body(monkeypatch):
    from gitsense import github_client
    from gitsense.triage import latest_review_highlight

    monkeypatch.setattr(
        github_client,
        "get_pull_request_reviews",
        lambda o, r, n: [
            _review("alice", "APPROVED", ""),
            _review("bob", "COMMENTED", "looks fine, one nit below"),
        ],
    )
    h = latest_review_highlight("o", "r", 42)
    assert h["user"] == "bob"
    assert h["state"] == "COMMENTED"


def test_latest_review_highlight_none_when_all_bodies_empty(monkeypatch):
    from gitsense import github_client
    from gitsense.triage import latest_review_highlight

    monkeypatch.setattr(
        github_client,
        "get_pull_request_reviews",
        lambda o, r, n: [_review("alice", "APPROVED", "  ")],
    )
    assert latest_review_highlight("o", "r", 42) is None


def test_review_highlight_collapses_whitespace(monkeypatch):
    from gitsense import github_client
    from gitsense.triage import latest_review_highlight

    monkeypatch.setattr(
        github_client,
        "get_pull_request_reviews",
        lambda o, r, n: [_review("alice", "CHANGES_REQUESTED", "line one\n\nline   two\t end")],
    )
    assert latest_review_highlight("o", "r", 42)["excerpt"] == "line one line two end"
