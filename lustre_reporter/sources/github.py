"""GitHub access for EMF via the ``gh`` CLI.

EMF lives on GitHub (``whamcloud/exascaler-management-framework``), so we shell
out to ``gh`` (already authenticated in the user's keyring) exactly as the other
sources shell out to their CLIs. ``gh api`` emits JSON on stdout, so we reuse
``cli.run_json``. ``--jq`` slims each payload to one JSON value.

Three jobs, mirroring the Lustre reports:
- ``workflow_runs`` — CI run conclusions for the build-stability trend.
- ``releases`` + ``landed`` — CalVer releases and what merged since the newest one.
- ``open_prs`` — open PRs to corroborate "in review" for the forecast.
"""

from __future__ import annotations

import re
from collections import Counter

from ..cli import ToolResult, run_json, run_text
from ..util import parse_tickets, subsystem

_GH = "gh"
_PR_RE = re.compile(r"\(#(\d+)\)")
# Release plumbing commits, not real changes — skip like Lustre's "New tag".
_SKIP_RE = re.compile(r"^\s*(?:-\s*)?(?:Bump CalVer|Update changelog|New tag)\b", re.I)


def _api(path: str, jq: str, *, timeout: int = 90) -> ToolResult:
    return run_json(_GH, ["api", path, "--jq", jq], timeout=timeout)


_RUN_JQ = ('[.workflow_runs[] | {id, run_number, conclusion, status, created_at, '
           'head_branch, head_sha, event, url: .html_url}]')


def workflow_runs(repo: str, workflow: str, *, since: str | None = None,
                  until: str | None = None, per_page: int = 100,
                  max_pages: int = 8) -> ToolResult:
    """Runs of one workflow: [{conclusion, status, created_at, head_branch, event, url}].

    Optionally bounded to a ``created`` date window (``since``/``until`` as
    YYYY-MM-DD) and **paginated**, so a long window (e.g. a year) isn't silently
    truncated at GitHub's one-page cap of 100.
    """
    created = None
    if since and until:
        created = f"{since}..{until}"
    elif since:
        created = f">={since}"
    elif until:
        created = f"<={until}"
    runs: list = []
    for page in range(1, max_pages + 1):
        args = ["api", "-X", "GET", f"repos/{repo}/actions/workflows/{workflow}/runs",
                "-F", f"per_page={per_page}", "-F", f"page={page}"]
        if created:
            args += ["-f", f"created={created}"]
        args += ["--jq", _RUN_JQ]
        res = run_json(_GH, args, timeout=90)
        if not res.ok:
            return res
        page_runs = res.data or []
        runs.extend(page_runs)
        if len(page_runs) < per_page:      # last page reached
            break
    return ToolResult(ok=True, data=runs)


def run(repo: str, run_id: int) -> ToolResult:
    """One workflow run: {id, run_number, run_attempt, conclusion, created_at,
    head_branch, head_sha, event, url, title}."""
    jq = ('{id, run_number, run_attempt, conclusion, status, created_at, head_branch, '
          'head_sha, event, url: .html_url, title: .display_title}')
    return _api(f"repos/{repo}/actions/runs/{run_id}", jq)


def failed_jobs(repo: str, run_id: int, *, per_page: int = 30, max_pages: int = 10) -> ToolResult:
    """Failed jobs of a run's latest attempt: [{id, name, url, failed_steps}].

    Paged at 30: the nightly has ~100 jobs and bigger pages fail with HTTP 502.
    """
    jq = ('[.jobs[] | {id, name, conclusion, url: .html_url, '
          'failed_steps: [.steps[] | select(.conclusion == "failure") | .name]}]')
    out: list = []
    for page in range(1, max_pages + 1):
        res = _api(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest"
                   f"&per_page={per_page}&page={page}", jq)
        if not res.ok:
            return res
        rows = res.data or []
        out.extend(j for j in rows if j.get("conclusion") == "failure")
        if len(rows) < per_page:          # last page reached
            break
    return ToolResult(ok=True, data=out)


def failed_log(repo: str, job_id: int) -> ToolResult:
    """One job's whole log as text, from the job-logs API.

    Not ``gh run view --log-failed``: it downloads the whole run's log zip into
    a cache that every call for that run shares, so parallel calls broke each
    other's download, and it reported "log not found" for matrix jobs it could
    not match in the zip. ``gh api`` refuses to print the log's ANSI colours
    unless ``--allow-escape-sequences`` is given.
    """
    return run_text(_GH, ["api", "--allow-escape-sequences",
                          f"repos/{repo}/actions/jobs/{job_id}/logs"], timeout=180)


def failure_notes(repo: str, job_id: int) -> ToolResult:
    """A job's failure annotations: [message]. They give the reason when GitHub
    kept no log (HTTP 404), e.g. a self-hosted runner that lost contact."""
    return _api(f"repos/{repo}/check-runs/{job_id}/annotations",
                '[.[] | select(.annotation_level == "failure") | .message]')


def releases(repo: str, *, limit: int = 40) -> ToolResult:
    """Releases newest-first: [{tag, name, published_at, prerelease, draft}]."""
    jq = '[.[] | {tag: .tag_name, name, published_at, prerelease, draft}]'
    return _api(f"repos/{repo}/releases?per_page={limit}", jq)


def default_branch(repo: str) -> ToolResult:
    """The repo's default branch: {name}."""
    return _api(f"repos/{repo}", "{name: .default_branch}")


def compare(repo: str, base: str, head: str, *, per_page: int = 100,
            max_pages: int = 50) -> ToolResult:
    """`base...head` commits, oldest first: {total, commits: [{sha, message, author, date, url}]}.

    Paginated: without ``page`` GitHub returns only the newest 250 commits, so
    a longer range silently lost its oldest ones.
    """
    jq = ('{total: .total_commits, commits: [.commits[] | {sha: .sha[0:12], '
          'message: .commit.message, author: .commit.author.name, '
          'date: .commit.committer.date, url: .html_url}]}')
    total, commits = None, []
    for page in range(1, max_pages + 1):
        res = _api(f"repos/{repo}/compare/{base}...{head}?per_page={per_page}&page={page}", jq)
        if not res.ok:
            return res
        total = res.data.get("total")
        rows = res.data.get("commits") or []
        commits.extend(rows)
        if len(rows) < per_page:          # last page reached
            break
    return ToolResult(ok=True, data={"total": total, "commits": commits})


def open_prs(repo: str, *, limit: int = 2000) -> ToolResult:
    """Open PRs: [{number, title, url, isDraft, headRefName, updatedAt}].

    The limit is only a safety cap: EMF keeps hundreds of PRs open, and a cap
    of 100 dropped the older ones, so their tickets showed no PR.
    """
    return run_json(_GH, ["pr", "list", "-R", repo, "--state", "open",
                          "--limit", str(limit),
                          "--json", "number,title,url,isDraft,headRefName,updatedAt"])


def _parse_commit(c: dict, repo: str) -> dict | None:
    """One compare commit -> a patch record, or None to skip a plumbing commit."""
    subject = (c.get("message") or "").split("\n", 1)[0].strip()
    if not subject or _SKIP_RE.search(subject):
        return None
    m = _PR_RE.search(subject)
    number = int(m.group(1)) if m else None
    return {
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}" if number else c.get("url"),
        "subject": subject,
        "owner": c.get("author"),
        "date": (c.get("date") or "")[:10] or None,
        "tickets": parse_tickets(subject),
        "subsystem": subsystem(subject),
    }


def _areas(patches: list[dict]) -> list[list]:
    counts = Counter(p["subsystem"] for p in patches if p.get("subsystem"))
    return [[name, n] for name, n in counts.most_common()]


def landed(repo: str, branch: str, *, tag: str | None = None) -> dict:
    """What merged onto ``branch`` since the newest CalVer release (or ``tag``),
    newest first.

    A release cut from a release branch is not an ancestor of ``branch``, so
    ``base...branch`` also holds the originals of changes it shipped as
    backports (subject ``... (#orig) (#backport)``). Those are left out and
    counted in ``in_release``.

    Mirrors the Lustre "since last tag" changelog shape:
    {ok, repo, branch, tag, tag_date, manual, ahead, in_release, count, patches[], areas}.
    """
    rel = releases(repo)
    if not rel.ok:
        return {"ok": False, "error": rel.error, "kind": rel.kind}
    calvers = [r for r in rel.data if not r.get("draft")]
    if tag:
        base = tag
        base_date = next((r.get("published_at") for r in calvers if r.get("tag") == tag), None)
    elif calvers:
        base, base_date = calvers[0].get("tag"), calvers[0].get("published_at")
    else:
        return {"ok": False, "error": f"no releases found for {repo}", "kind": "error"}

    cmp = compare(repo, base, branch)
    if not cmp.ok:
        return {"ok": False, "error": cmp.error, "kind": cmp.kind, "tag": base}
    back = compare(repo, branch, base)      # in the release but not on the branch
    if not back.ok:
        return {"ok": False, "error": back.error, "kind": back.kind, "tag": base}
    shipped = {int(n) for c in (back.data or {}).get("commits") or []
               for n in _PR_RE.findall((c.get("message") or "").split("\n", 1)[0])}
    commits = (cmp.data or {}).get("commits") or []      # GitHub lists oldest first
    parsed = [p for p in (_parse_commit(c, repo) for c in reversed(commits)) if p]
    patches = [p for p in parsed if p["number"] not in shipped]
    return {"ok": True, "repo": repo, "branch": branch, "tag": base,
            "tag_date": (base_date or "")[:10] or None, "manual": bool(tag),
            "ahead": (cmp.data or {}).get("total"), "in_release": len(parsed) - len(patches),
            "count": len(patches), "patches": patches, "areas": _areas(patches)}
