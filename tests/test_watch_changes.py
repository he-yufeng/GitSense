"""Tests for watch snapshots: tracked issues that change between runs."""

from click.testing import CliRunner

from gitsense.cli import main
from gitsense.watch import diff_watch_changes, query_key


def _key():
    return query_key(["python"], 100, [], 180, False, False, None)


def _candidate(
    url: str,
    *,
    title: str = "issue",
    repo: str = "o/r",
    comments: int = 0,
    labels: list[str] | None = None,
    claim: dict | None = None,
) -> dict:
    return {
        "url": url,
        "repo": repo,
        "title": title,
        "labels": labels or [],
        "comments": comments,
        "updated_at": "2026-01-02",
        "body": "python repro",
        "claim": claim,
    }


def test_first_watch_records_snapshots_without_reporting_changes():
    state = {}
    key = _key()
    first = diff_watch_changes(
        state,
        key,
        [_candidate("https://github.com/o/r/issues/1", comments=4, labels=["bug"])],
    )

    assert [item["url"] for item in first.new] == ["https://github.com/o/r/issues/1"]
    assert first.changed == []
    assert first.first_seen is None
    snapshot = state[key]["snapshots"]["https://github.com/o/r/issues/1"]
    assert snapshot["comments"] == 4
    assert snapshot["labels"] == ["bug"]

    second = diff_watch_changes(
        state,
        key,
        [_candidate("https://github.com/o/r/issues/1", comments=4, labels=["bug"])],
    )
    assert second.new == []
    assert second.changed == []
    assert second.first_seen is not None


def test_watch_reports_comment_label_and_claim_changes():
    state = {}
    key = _key()
    url = "https://github.com/o/r/issues/1"
    diff_watch_changes(state, key, [_candidate(url, comments=4, labels=["bug"])])

    changed = diff_watch_changes(
        state,
        key,
        [
            _candidate(
                url,
                title="Fix parser",
                comments=7,
                labels=["bug", "help wanted", "good first issue"],
                claim={"user": "alice", "date": "2026-01-02", "phrase": "i'll take it"},
            )
        ],
        check_claims=True,
    )
    assert changed.new == []
    assert len(changed.changed) == 1
    entry = changed.changed[0]
    assert entry["url"] == url
    assert entry["repo"] == "o/r"
    assert entry["title"] == "Fix parser"
    assert entry["changes"] == [
        "comments 4 → 7",
        "label +good first issue",
        "label +help wanted",
        "possibly claimed by @alice on 2026-01-02",
    ]

    next_changed = diff_watch_changes(
        state,
        key,
        [
            _candidate(
                url,
                title="Fix parser",
                comments=7,
                labels=["bug", "help wanted"],
                claim={"user": "alice", "date": "2026-01-02", "phrase": "i'll take it"},
            )
        ],
        check_claims=True,
    )
    assert next_changed.changed[0]["changes"] == ["label -good first issue"]

    quiet = diff_watch_changes(
        state,
        key,
        [
            _candidate(
                url,
                title="Fix parser",
                comments=7,
                labels=["bug", "help wanted"],
                claim={"user": "alice", "date": "2026-01-02", "phrase": "i'll take it"},
            )
        ],
        check_claims=True,
    )
    assert quiet.changed == []


def test_watch_claim_state_survives_runs_without_claim_check():
    state = {}
    key = _key()
    url = "https://github.com/o/r/issues/1"
    first_claim = {"user": "alice", "date": "2026-01-02", "phrase": "claimed"}
    diff_watch_changes(
        state,
        key,
        [_candidate(url, comments=1, claim=first_claim)],
        check_claims=True,
    )

    unchecked = diff_watch_changes(
        state,
        key,
        [_candidate(url, comments=1, claim=None)],
        check_claims=False,
    )
    assert unchecked.changed == []
    assert state[key]["snapshots"][url]["claim"] == {"user": "alice", "date": "2026-01-02"}

    same = diff_watch_changes(
        state,
        key,
        [_candidate(url, comments=1, claim=first_claim)],
        check_claims=True,
    )
    assert same.changed == []

    changed = diff_watch_changes(
        state,
        key,
        [_candidate(url, comments=1, claim={"user": "bob", "date": "2026-01-03"})],
        check_claims=True,
    )
    assert changed.changed[0]["changes"] == ["claim changed to @bob on 2026-01-03"]


def test_watch_upgrades_legacy_seen_entries_without_fake_changes():
    state = {}
    key = _key()
    url = "https://github.com/o/r/issues/1"
    state[key] = {"seen": [url], "first_seen": "2026-01-01", "last_seen": "2026-01-01"}

    upgraded = diff_watch_changes(
        state,
        key,
        [_candidate(url, comments=9, labels=["bug"])],
        check_claims=True,
    )
    assert upgraded.new == []
    assert upgraded.changed == []
    assert state[key]["snapshots"][url]["comments"] == 9

    later = diff_watch_changes(
        state,
        key,
        [_candidate(url, comments=10, labels=["bug"])],
        check_claims=True,
    )
    assert later.changed[0]["changes"] == ["comments 9 → 10"]


def test_watch_ignores_label_order_and_unseen_urls_stay_seen():
    state = {}
    key = _key()
    first = "https://github.com/o/r/issues/1"
    second = "https://github.com/o/r/issues/2"
    diff_watch_changes(state, key, [_candidate(first, labels=["a", "b"])])

    reordered = diff_watch_changes(state, key, [_candidate(first, labels=["b", "a"])])
    assert reordered.changed == []

    diff_watch_changes(state, key, [_candidate(second)])
    returned = diff_watch_changes(
        state, key, [_candidate(first, labels=["a", "b"]), _candidate(second)]
    )
    assert returned.new == []
    assert returned.changed == []


def test_find_watch_cli_prints_changed_issues_and_keeps_new_results(monkeypatch, tmp_path):
    for var in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_BASE_URL", "OPENROUTER_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    url = "https://github.com/o/r/issues/7"
    current = [_candidate(url, comments=4, labels=["bug"])]

    def fake_fetch(*args, **kwargs):
        return [dict(item) for item in current]

    monkeypatch.setattr("gitsense.finder.fetch_candidates", fake_fetch)
    args = [
        "find",
        "--skills",
        "python",
        "--no-llm",
        "--watch",
        "--state-dir",
        str(tmp_path),
        "--limit",
        "5",
    ]
    runner = CliRunner()

    first = runner.invoke(main, args)
    assert first.exit_code == 0, first.output
    assert "First watch" in first.output

    current[:] = [
        _candidate(
            url,
            title="Fix parser",
            comments=7,
            labels=["bug", "good first issue"],
            claim={"user": "alice", "date": "2026-01-02"},
        ),
        _candidate(
            "https://github.com/o/r/issues/8",
            title="Second issue",
            labels=["python"],
        ),
    ]
    second = runner.invoke(main, args)
    assert second.exit_code == 0, second.output
    assert "1 new, 1 changed" in second.output
    assert "Changed since last watch" in second.output
    assert "o/r#7" in second.output
    assert "comments 4 → 7" in second.output
    assert "label +good first issue" in second.output
    assert "Second issue" in second.output
