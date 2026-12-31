"""Core logic: find and rank open source contribution opportunities."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from openai import OpenAI, OpenAIError

from gitsense.github_client import describe_http_error, get_issue_comments, search_issues


class SearchError(Exception):
    """The GitHub searches failed: nothing to rank, and it is not 'no results'."""


def llm_credentials_available(api_key: str | None = None) -> bool:
    """Mirror of rank_with_llm's key resolution, so the CLI can pick a ranker."""
    if api_key:
        return True
    return bool(os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENROUTER_API_KEY"))


# comment phrases that read like someone holding the issue, EN and CN.
# GitHub has no "claimed" state beyond assignment, so people hold issues in
# comments; treat only recent claims as real, since an old "I'll take this"
# that went nowhere should not scare anyone off.
_CLAIM_PHRASES = (
    "i'll work on this",
    "i will work on this",
    "i'd like to work on this",
    "i wanna work on this",
    "let me work on this",
    "i can take this",
    "i'll take this",
    "let me take this",
    "taking this",
    "working on this",
    "i'm on it",
    "assign me",
    "assign this to me",
    "我来",
    "我认领",
    "认领这个",
    "我来做",
    "交给我",
)


def detect_claims(comments: list[dict], *, days: int = 60) -> dict[str, str] | None:
    """Spot a recent comment that reads like someone claiming the issue."""
    if not comments:
        return None
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    for comment in comments:
        created = (comment.get("created_at") or "")[:10]
        if created and created < cutoff:
            continue
        body = (comment.get("body") or "").lower()
        for phrase in _CLAIM_PHRASES:
            if phrase in body:
                return {
                    "user": (comment.get("user") or {}).get("login", "someone"),
                    "date": created,
                    "phrase": phrase,
                }
    return None


def build_search_queries(
    skills: list[str],
    min_stars: int,
    labels: list[str],
    updated_days: int | None = 180,
    include_assigned: bool = False,
    include_linked: bool = False,
) -> list[str]:
    """Build GitHub search queries from user skills and filters."""
    if not skills:
        raise ValueError("skills must not be empty: pass at least one skill")
    queries = []
    filters = ["is:issue", "is:open", "archived:false"]
    if not include_assigned:
        filters.append("no:assignee")
    if not include_linked:
        # an unassigned issue with a PR already linked is usually taken in
        # practice, even if nobody was formally assigned
        filters.append("-linked:pr")
    if min_stars > 0:
        filters.append(f"stars:>={min_stars}")
    if updated_days is not None:
        if updated_days <= 0:
            raise ValueError(f"updated_days must be greater than zero, got {updated_days}")
        since = datetime.now(timezone.utc).date() - timedelta(days=updated_days)
        filters.append(f"updated:>={since.isoformat()}")
    if labels:
        filters.extend(f'label:"{lab}"' for lab in labels)
    filter_str = " ".join(filters)

    for skill in skills:
        queries.append(f"{skill} {filter_str}")

    # Also search for "good first issue" across skills
    skill_str = " OR ".join(skills[:3])
    queries.append(f'{skill_str} {filter_str} label:"good first issue"')

    return queries


def fetch_candidates(
    skills: list[str],
    min_stars: int = 100,
    labels: list[str] | None = None,
    max_results: int = 30,
    updated_days: int | None = 180,
    max_comments: int | None = None,
    include_assigned: bool = False,
    include_linked: bool = False,
    check_claims: bool = False,
    claim_days: int = 60,
) -> list[dict[str, Any]]:
    """Fetch candidate issues from GitHub."""
    queries = build_search_queries(
        skills,
        min_stars,
        labels or [],
        updated_days=updated_days,
        include_assigned=include_assigned,
        include_linked=include_linked,
    )

    seen_urls = set()
    candidates = []
    errors: list[httpx.HTTPError] = []

    for query in queries:
        try:
            issues = search_issues(query, per_page=min(max_results, 20))
        except httpx.HTTPError as exc:
            # collect and decide below: a dead query must not masquerade as
            # "no matching issues" when every query actually failed
            errors.append(exc)
            continue

        for issue in issues:
            url = issue.get("html_url", "")
            if url in seen_urls:
                continue
            seen_urls.add(url)
            comments = issue.get("comments", 0)
            if max_comments is not None and comments > max_comments:
                continue

            repo_url = issue.get("repository_url", "")
            repo_name = "/".join(repo_url.split("/")[-2:]) if repo_url else ""

            claim = None
            if check_claims and comments > 0 and repo_name:
                owner, repo = repo_name.split("/", 1)
                try:
                    number = int(url.rstrip("/").rsplit("/", 1)[-1])
                    claim = detect_claims(get_issue_comments(owner, repo, number), days=claim_days)
                except httpx.HTTPError:
                    # claim check is best-effort; never block a result on it
                    claim = None

            candidates.append(
                {
                    "title": issue.get("title", ""),
                    "url": url,
                    "repo": repo_name,
                    "labels": [lab["name"] for lab in issue.get("labels", [])],
                    "comments": comments,
                    "created_at": issue.get("created_at", "")[:10],
                    "updated_at": issue.get("updated_at", "")[:10],
                    "body": (issue.get("body") or "")[:1000],
                    "claim": claim,
                }
            )

    if not candidates and errors:
        raise SearchError(describe_http_error(errors[0], what="GitHub issue search"))
    return candidates[:max_results]


def rank_with_llm(
    candidates: list[dict],
    skills: list[str],
    model: str = "gpt-4o-mini",
    api_key: str | None = None,
    base_url: str | None = None,
    limit: int = 8,
) -> list[dict]:
    """Use an LLM to rank and explain candidates based on skill match."""
    if not candidates:
        return []
    top_n = min(limit, len(candidates))

    if base_url is None:
        base_url = os.environ.get("OPENAI_BASE_URL") or os.environ.get("OPENROUTER_BASE_URL")
    if api_key is None:
        # Key and host must come from the same provider: an OpenAI key on the
        # OpenAI default host, an OpenRouter key on OpenRouter. The previous
        # default sent OPENAI_API_KEY users to OpenRouter, where the key 401s.
        openai_key = os.environ.get("OPENAI_API_KEY")
        openrouter_key = os.environ.get("OPENROUTER_API_KEY")
        if openai_key:
            api_key = openai_key
        elif openrouter_key:
            api_key = openrouter_key
            if base_url is None:
                base_url = "https://openrouter.ai/api/v1"
    if not api_key:
        # Without LLM, return candidates as-is with no ranking
        for c in candidates:
            c["match_score"] = 5
            c["reason"] = "LLM ranking unavailable (no API key set)"
            c["approach"] = ""
        return candidates[:top_n]

    client = OpenAI(api_key=api_key, base_url=base_url)

    # Prepare condensed issue list for the LLM
    issue_summaries = []
    for i, c in enumerate(candidates[: max(20, top_n)]):
        issue_summaries.append(
            f"[{i}] {c['repo']}: {c['title']} (labels: {', '.join(c['labels'][:3])}) "
            f"comments: {c.get('comments', 0)}, updated: {c.get('updated_at', '')} — "
            f"{c['body'][:200]}"
        )

    prompt = f"""You are an open source contribution advisor. A developer with these skills wants to contribute:
Skills: {", ".join(skills)}

Here are {len(issue_summaries)} open GitHub issues. For each, evaluate:
1. How well it matches the developer's skills (1-10)
2. A one-line reason why it's a good match (or not)
3. A brief approach hint (how to start fixing it)

Respond as a JSON array of objects, sorted by match score descending. Only include the top {top_n}.
Each object: {{"index": <int>, "score": <1-10>, "reason": "<string>", "approach": "<string>"}}

Issues:
{chr(10).join(issue_summaries)}

Respond with ONLY the JSON array."""

    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=max(2000, top_n * 150),
        )
    except (httpx.HTTPError, OpenAIError):
        # Provider errors (auth, quota, network) degrade to the unranked shape
        # instead of killing the whole run.
        for c in candidates[:top_n]:
            c["match_score"] = 5
            c["reason"] = "LLM ranking unavailable (provider error)"
            c["approach"] = ""
        return candidates[:top_n]

    try:
        if not resp.choices or not isinstance(resp.choices[0].message.content, str):
            raise ValueError("Missing LLM ranking content")
        content = resp.choices[0].message.content.strip()
        if content.startswith("```"):
            lines = [line for line in content.split("\n") if not line.strip().startswith("```")]
            content = "\n".join(lines)
        rankings = json.loads(content)
        if not isinstance(rankings, list) or any(
            not isinstance(r, dict) or type(r.get("index")) is not int for r in rankings
        ):
            raise ValueError("Invalid LLM ranking format")
    except ValueError:
        for c in candidates[:top_n]:
            c["match_score"] = 5
            c["reason"] = "LLM ranking failed"
            c["approach"] = ""
        return candidates[:top_n]

    # Merge rankings back into candidates
    result = []
    for r in rankings:
        idx = r["index"]
        if 0 <= idx < len(candidates):
            c = candidates[idx].copy()
            c["match_score"] = r.get("score", 5)
            c["reason"] = r.get("reason", "")
            c["approach"] = r.get("approach", "")
            result.append(c)

    return result[:top_n]


def render_markdown(results: list[dict], skills: list[str]) -> str:
    """Render find results as a Markdown report for --out."""
    lines = [f"# GitSense results for: {', '.join(skills)}", ""]
    for i, r in enumerate(results, 1):
        score = r.get("match_score", "-")
        lines.append(f"## {i}. [{score}/10] {r['repo']}")
        lines.append("")
        lines.append(f"[{r['title']}]({r['url']})")
        if r.get("labels"):
            lines.append(f"\nLabels: {', '.join(r['labels'][:4])}")
        claim = r.get("claim")
        if claim:
            lines.append(f"\nPossibly claimed by @{claim['user']} on {claim['date']}")
        if r.get("reason"):
            lines.append(f"\n> {r['reason']}")
        if r.get("approach"):
            lines.append(f"\nHow to start: {r['approach']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_html(results: list[dict], skills: list[str]) -> str:
    """Render find results as a self-contained, email-friendly HTML report.

    Inline styles only, no external assets, single column: it renders in
    Gmail/Outlook the same as in a browser. Every dynamic string is escaped.
    """
    from html import escape

    def esc(value) -> str:
        return escape(str(value), quote=True)

    blocks: list[str] = []
    for i, r in enumerate(results, 1):
        score = esc(r.get("match_score", "-"))
        meta: list[str] = []
        if r.get("labels"):
            meta.append(f"Labels: {esc(', '.join(r['labels'][:4]))}")
        claim = r.get("claim")
        if claim:
            meta.append(f"Possibly claimed by @{esc(claim['user'])} on {esc(claim['date'])}")
        meta_html = (
            f'<div style="color:#6a737d;font-size:12px;margin-top:4px">'
            f"{' &middot; '.join(meta)}</div>"
            if meta
            else ""
        )
        reason_html = (
            f'<blockquote style="margin:8px 0 0 0;padding:6px 10px;border-left:3px solid #dfe2e5;'
            f'color:#444d56;font-size:13px">{esc(r["reason"])}</blockquote>'
            if r.get("reason")
            else ""
        )
        approach_html = (
            f'<div style="margin-top:6px;font-size:13px"><b>How to start:</b> {esc(r["approach"])}</div>'
            if r.get("approach")
            else ""
        )
        blocks.append(
            f'<div style="border:1px solid #e1e4e8;border-radius:6px;padding:12px 16px;'
            f'margin:12px 0">'
            f'<div style="font-size:13px;color:#6a737d">#{i} &middot; '
            f'<b style="color:#24292e">{score}/10</b> &middot; {esc(r["repo"])}</div>'
            f'<div style="margin-top:6px;font-size:15px">'
            f'<a href="{esc(r["url"])}" style="color:#0366d6;text-decoration:none">{esc(r["title"])}</a></div>'
            f"{meta_html}{reason_html}{approach_html}"
            f"</div>"
        )
    skills_line = esc(", ".join(skills))
    return (
        "<!DOCTYPE html>\n"
        '<html><body style="margin:0;padding:16px;background:#ffffff;font-family:'
        "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif\">"
        '<div style="max-width:680px;margin:0 auto">'
        f'<h2 style="margin:0 0 4px 0;font-size:18px;color:#24292e">GitSense results</h2>'
        f'<div style="color:#6a737d;font-size:13px;margin-bottom:8px">for: {skills_line}</div>'
        + "".join(blocks)
        + "</div></body></html>\n"
    )
