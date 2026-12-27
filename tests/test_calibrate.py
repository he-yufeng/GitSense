"""Difficulty estimation and calibration against closed-issue history."""

import json
from datetime import datetime, timedelta, timezone

import httpx
from click.testing import CliRunner

from gitsense.calibrate import (
    ReviewLatency,
    bucket_name,
    build_report,
    build_review_latency,
    collect_review_latency,
    effort_note,
    load_report,
    save_report,
)
from gitsense.cli import main
from gitsense.matcher import estimate_difficulty


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()


def _candidate(**over):
    base = {
        "repo": "o/r",
        "title": "untitled issue",
        "url": "https://github.com/o/r/issues/1",
        "labels": [],
        "comments": 0,
        "created_at": _iso(30),
        "updated_at": _iso(5),
        "body": "nothing relevant here",
        "claim": None,
    }
    base.update(over)
    return base


# --- estimate_difficulty ------------------------------------------------------


def test_baseline_issue_is_medium():
    score, _ = estimate_difficulty(_candidate(), skills=[])
    assert 4 <= score <= 6


def test_newcomer_label_pulls_down():
    score, reasons = estimate_difficulty(_candidate(labels=["good first issue"]), skills=[])
    assert score <= 3
    assert any("newcomers" in r for r in reasons)


def test_skill_area_pulls_down():
    easy, _ = estimate_difficulty(_candidate(title="fix cuda graph capture"), skills=["cuda"])
    hard, _ = estimate_difficulty(_candidate(title="fix cuda graph capture"), skills=[])
    assert easy < hard


def test_noisy_and_stale_push_up():
    score, reasons = estimate_difficulty(_candidate(comments=87, created_at=_iso(500)), skills=[])
    assert score >= 7
    assert any("thread" in r for r in reasons)
    assert any("year" in r for r in reasons)


def test_claim_adds_effort():
    claimed, _ = estimate_difficulty(_candidate(claim={"user": "x", "date": "d"}), skills=[])
    plain, _ = estimate_difficulty(_candidate(), skills=[])
    assert claimed == plain + 1


def test_score_is_clamped():
    score, _ = estimate_difficulty(
        _candidate(labels=["good first issue"], title="python sql redis"),
        skills=["python", "sql", "redis"],
    )
    assert 1 <= score <= 10


# --- buckets and report --------------------------------------------------------


def _closed_item(difficulty_hint: str, close_days: float):
    """Build a search-API-shaped closed issue landing in a chosen bucket."""
    created = datetime.now(timezone.utc) - timedelta(days=close_days + 30)
    closed = created + timedelta(days=close_days)
    item = {
        "title": "some issue",
        "labels": ["good first issue"] if difficulty_hint == "easy" else [],
        "comments": 0 if difficulty_hint == "easy" else 60,
        "created_at": created.isoformat(),
        "closed_at": closed.isoformat(),
        "body": "",
        "claim": None,
    }
    return item


def test_bucket_boundaries():
    assert bucket_name(1) == "easy"
    assert bucket_name(3) == "easy"
    assert bucket_name(4) == "medium"
    assert bucket_name(6) == "medium"
    assert bucket_name(7) == "hard"


def test_report_tracks_reality_when_harder_took_longer():
    items = [
        _closed_item("easy", 2.0),
        _closed_item("easy", 4.0),
        _closed_item("hard", 40.0),
        _closed_item("hard", 60.0),
    ]
    report = build_report("me", items, skills=[])
    easy = next(b for b in report.buckets if b.name == "easy")
    hard = next(b for b in report.buckets if b.name == "hard")
    assert easy.median_days == 3.0
    assert hard.median_days == 50.0
    assert "tracks" in report.verdict


def test_report_flags_inversion():
    items = [
        _closed_item("easy", 40.0),
        _closed_item("easy", 60.0),
        _closed_item("hard", 2.0),
        _closed_item("hard", 4.0),
    ]
    report = build_report("me", items, skills=[])
    assert "do not rise" in report.verdict


def test_report_is_honest_with_too_little_history():
    report = build_report("me", [_closed_item("easy", 2.0)], skills=[])
    assert "anecdote" in report.verdict


# --- persistence and annotation ----------------------------------------------


def test_save_and_load_roundtrip(tmp_path):
    items = [_closed_item("easy", 2.0), _closed_item("easy", 4.0), _closed_item("hard", 50.0)]
    report = build_report("me", items, skills=[])
    save_report(report, str(tmp_path))
    loaded = load_report(str(tmp_path))
    assert loaded is not None
    assert loaded.username == "me"
    assert loaded.total_closed == 3
    assert loaded.days_for(2) == 3.0
    assert loaded.days_for(8) == 50.0


def test_load_missing_report_returns_none(tmp_path):
    assert load_report(str(tmp_path)) is None


def test_effort_note_with_and_without_calibration(tmp_path):
    plain = effort_note(4, None)
    assert plain == "effort ~4/10"
    items = [_closed_item("easy", 2.0), _closed_item("easy", 4.0), _closed_item("hard", 9.0)]
    report = build_report("me", items, skills=[])
    note = effort_note(4, report)
    assert "effort ~4/10" in note
    # bucket for 4 is medium; only easy/hard have data, so no days suffix
    assert note == "effort ~4/10"
    note_hard = effort_note(8, report)
    assert "median of 9d" in note_hard


# --- PR review latency --------------------------------------------------------


def _pr(number: int, repo: str = "o/r") -> dict:
    return {
        "number": number,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "created_at": "2026-01-01T00:00:00Z",
    }


def _review(user: str, submitted_at: str, state: str = "COMMENTED", kind: str = "User") -> dict:
    return {
        "user": {"login": user, "type": kind},
        "state": state,
        "submitted_at": submitted_at,
    }


def test_review_latency_ignores_self_bots_and_pending_reviews():
    pulls = [_pr(1), _pr(2), _pr(3, "o/quiet")]
    reviews = {
        "o/r#1": [
            _review("me", "2026-01-01T12:00:00Z"),
            _review("dependabot[bot]", "2026-01-02T00:00:00Z", "APPROVED", kind="Bot"),
            _review("alice", "2026-01-01T12:00:00Z", "PENDING"),
            _review("alice", "2026-01-03T12:00:00Z"),
            _review("bob", "2026-01-05T00:00:00Z", "APPROVED"),
        ],
        "o/r#2": [_review("carol", "2026-01-02T12:00:00Z", "APPROVED")],
        "o/quiet#3": [_review("me", "2026-01-02T00:00:00Z")],
    }

    latency = build_review_latency("me", pulls, reviews)

    assert latency == [ReviewLatency(repo="o/r", count=2, median_days=2.0)]


def test_review_latency_survives_save_load_and_old_reports(tmp_path):
    report = build_report(
        "me",
        [_closed_item("easy", 2.0), _closed_item("easy", 4.0), _closed_item("hard", 9.0)],
        skills=[],
        review_latency=[ReviewLatency("o/r", 2, 1.5)],
    )
    assert report.review_days_for("o/r") == 1.5
    assert report.review_days_for("o/other") is None

    save_report(report, str(tmp_path))
    loaded = load_report(str(tmp_path))
    assert loaded.review_latency == [ReviewLatency("o/r", 2, 1.5)]
    assert loaded.review_days_for("o/r") == 1.5

    # Old calibration.json files predate review latency and must still load.
    state_file = tmp_path / "calibration.json"
    with state_file.open(encoding="utf-8") as fh:
        data = json.load(fh)
    data.pop("review_latency")
    state_file.write_text(json.dumps(data), encoding="utf-8")
    old = load_report(str(tmp_path))
    assert old is not None
    assert old.review_latency == []


def test_effort_note_adds_review_wait_only_for_matching_repo():
    items = [_closed_item("easy", 2.0), _closed_item("easy", 4.0), _closed_item("hard", 9.0)]
    report = build_report("me", items, skills=[], review_latency=[ReviewLatency("o/r", 3, 1.5)])

    assert effort_note(4, report, "o/r") == (
        "effort ~4/10 · your o/r PRs wait 1.5d to first review"
    )
    assert effort_note(8, report, "o/r") == (
        "effort ~8/10 · your hard closes took a median of 9d"
        " · your o/r PRs wait 1.5d to first review"
    )
    assert effort_note(8, report, "o/other") == (
        "effort ~8/10 · your hard closes took a median of 9d"
    )
    assert effort_note(8, report) == "effort ~8/10 · your hard closes took a median of 9d"


def test_collect_review_latency_skips_prs_whose_reviews_fail(monkeypatch):
    pulls = [_pr(1), _pr(2)]
    monkeypatch.setattr("gitsense.calibrate.fetch_merged_pull_requests", lambda u, per_page: pulls)

    def fetch_reviews(owner, repo, number):
        if number == 1:
            request = httpx.Request(
                "GET", f"https://api.github.com/repos/{owner}/{repo}/pulls/1/reviews"
            )
            raise httpx.ConnectError("boom", request=request)
        return [_review("alice", "2026-01-03T00:00:00Z", "APPROVED")]

    latency = collect_review_latency("me", per_page=2, fetch_reviews=fetch_reviews)
    assert latency == [ReviewLatency(repo="o/r", count=1, median_days=2.0)]


def test_calibrate_cli_prints_review_latency_and_can_skip_it(monkeypatch, tmp_path):
    from gitsense import calibrate as calibrate_mod

    items = [_closed_item("easy", 2.0), _closed_item("easy", 4.0), _closed_item("hard", 9.0)]
    monkeypatch.setattr(calibrate_mod, "fetch_closed_issues", lambda u, per_page: items)
    calls = []

    def fake_latency(username, per_page=20):
        calls.append((username, per_page))
        return [ReviewLatency("o/r", 2, 1.5)]

    monkeypatch.setattr(calibrate_mod, "collect_review_latency", fake_latency)

    result = CliRunner().invoke(
        main, ["calibrate", "me", "--state-dir", str(tmp_path), "--review-prs", "5"]
    )

    assert result.exit_code == 0, result.output
    assert calls == [("me", 5)]
    assert "o/r" in result.output
    assert "1.5d" in result.output

    def must_not_fetch(username, per_page=20):
        raise AssertionError("review latency should be skipped")

    monkeypatch.setattr(calibrate_mod, "collect_review_latency", must_not_fetch)
    skipped = CliRunner().invoke(
        main, ["calibrate", "me", "--state-dir", str(tmp_path), "--review-prs", "0"]
    )
    assert skipped.exit_code == 0, skipped.output
    assert "First-review wait" not in skipped.output
