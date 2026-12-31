#!/usr/bin/env python3
"""
Check the key pages of the live site and fail if one is broken.

Run by .github/workflows/live-site-check.yml and by hand. A full check loads
the pages that must always be up: the home page, the schedule, the print
scoresheets page and one printable scoresheet, plus a few other key pages, the
stylesheets and scripts the home page uses, the admin login page and the
health check page (/healthz), which also checks the database. A quick check
(``--quick``) loads only the pages the league relies on every game night (the
home page, the schedule, the print scoresheets page and one printable
scoresheet) and /healthz. The workflow runs a quick check every 10 minutes and
a full check every few hours, because every byte the check downloads counts
against the Render workspace's monthly bandwidth. It asks for gzip-compressed
responses for the same reason, and reports how much it downloaded. It only
sends GET requests, so it never changes anything on the live site.

A page fails when it doesn't answer 200, shows an error page, or takes longer
than the timeout. Each page gets a few tries before it counts as failed, so a
single dropped connection doesn't raise a false alarm.

With ``--newest-commit`` (the newest commit on main), the check also says
whether Render has put that commit live yet. Render deploys a commit only
once every GitHub check on it has passed, so while a newer commit is still
waiting to deploy, a broken page is reported as a warning instead of failing
the run: a failed run would count as a failed check on that commit and stop
Render from deploying it, which could hold back the very fix for the broken
page. Once the newest commit is live, a broken page fails the run.

Standard library only, so it runs without the project's packages.

Usage:
    python scripts/live_site_check.py \\
        --base-url https://dcstreethockey.onrender.com \\
        [--quick] [--newest-commit SHA [--strict]]

Exit status is 1 when a key page fails (see above for while a deploy waits).
"""

import argparse
import datetime
import http.client
import json
import os
import re
import sys
import time

from smoke_crawl import ERROR_MARKERS, Crawler, LinkParser

# The pages that must always be up, with a name for the report. The first
# three are the ones the league relies on every game night.
KEY_PAGES = [
    ("/", "Home page"),
    ("/schedule/", "Schedule"),
    ("/roster/", "Print scoresheets"),
    ("/scores/", "Scores"),
    ("/team_standings/", "Standings"),
    ("/player_stats/", "Player stats"),
    ("/goalie-status/", "Goalie status board"),
    ("/admin/login/", "Admin login"),
]
# The pages a quick check loads (with one printable scoresheet and /healthz):
# the ones the league needs every game night.
GAME_NIGHT_PAGES = ("/", "/schedule/", "/roster/")
SCORESHEET_LINK_RE = re.compile(r"^/roster/\d{4}-\d{2}-\d{2}$")
HEALTH_PATH = "/healthz"


def fetch(crawler, path):
    """GET one page. Returns (body, problem); problem is None when the page
    answered 200 without an error page."""
    try:
        final, status, _, body, _ = crawler.get(path)
    except (OSError, http.client.HTTPException) as exc:
        return None, f"request failed: {exc}"
    text = body.decode("utf-8", "replace")
    if status != 200:
        moved = f" (redirected to {final})" if final != path else ""
        return None, f"HTTP {status}{moved}"
    if any(marker in text for marker in ERROR_MARKERS):
        return None, "shows an error page"
    return text, None


def check_page(crawler, path, attempts=3, retry_delay=10, sleep=time.sleep):
    """Fetch a page, trying again on failure. Returns (body, problem)."""
    problem = None
    for attempt in range(attempts):
        body, problem = fetch(crawler, path)
        if problem is None:
            return body, None
        if attempt + 1 < attempts:
            sleep(retry_delay)
    return None, problem


def read_health(crawler):
    """Return (http_status, data) from the health check page. data is None
    when the page didn't answer with JSON (for example before the first
    deploy that has it)."""
    try:
        _, status, _, body, _ = crawler.get(HEALTH_PATH)
    except (OSError, http.client.HTTPException):
        return None, None
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return status, None
    return status, data if isinstance(data, dict) else None


def same_commit(a, b):
    """True when two commit hashes name the same commit (either may be
    abbreviated)."""
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def live_commit(crawler):
    """The commit the live site reports on its health check page, or ""."""
    _, data = read_health(crawler)
    return str((data or {}).get("commit") or "")


def scoresheet_pages(print_page, today):
    """Pick the printable scoresheet pages to check from the links on the
    print scoresheets page: the first game night listed. Between seasons the
    page lists none, so fall back to today's date, which still renders."""
    parser = LinkParser()
    parser.feed(print_page or "")
    for href in parser.links:
        if SCORESHEET_LINK_RE.match(href):
            return [href]
    return [f"/roster/{today.isoformat()}"]


def asset_paths(page, crawler):
    """The site's own stylesheets and scripts a page links to."""
    parser = LinkParser()
    parser.feed(page or "")
    assets = []
    for src in parser.assets:
        path = crawler.normalize(src, "/")
        if path and path.startswith("/static/") and path not in assets:
            assets.append(path)
    return assets


def check_site(
    crawler,
    today=None,
    sleep=time.sleep,
    attempts=3,
    deadline=None,
    clock=time.monotonic,
    quick=False,
):
    """Check every key page, or with ``quick`` only the game-night pages (see
    GAME_NIGHT_PAGES), one printable scoresheet and /healthz. Returns a list
    of (path, name, problem); problem is None for a page that passed. Pages
    left when ``deadline`` (a ``clock()`` value) has passed count as failed,
    so a site that times out on every request still fails the run instead of
    running out the clock."""
    today = today or datetime.date.today()
    results = []
    bodies = {}

    def check(path, name):
        if deadline is not None and clock() >= deadline:
            results.append((path, name, "not checked: the check ran out of time"))
            return None
        body, problem = check_page(crawler, path, attempts=attempts, sleep=sleep)
        results.append((path, name, problem))
        return body

    for path, name in KEY_PAGES:
        if quick and path not in GAME_NIGHT_PAGES:
            continue
        bodies[path] = check(path, name)
    for path in scoresheet_pages(bodies.get("/roster/"), today):
        check(path, "Printable scoresheet")
    if bodies.get("/") and not quick:
        for path in asset_paths(bodies["/"], crawler):
            check(path, "Home page file (CSS, JS, image)")

    status, data = read_health(crawler)
    if status == 200 and data and data.get("database") == "ok":
        problem = None
    elif data:
        problem = f"HTTP {status}, database {data.get('database', 'unknown')}"
    else:
        problem = f"HTTP {status}" if status else "request failed"
    results.append((HEALTH_PATH, "Health check (database)", problem))
    return results


def report(
    base_url,
    results,
    out=sys.stdout,
    summary_path=None,
    level="error",
    bytes_received=None,
):
    """Print the results, add a GitHub annotation (``level`` is "error" or
    "warning") for each failure, and write a table to the run's summary page
    when ``summary_path`` is set. ``bytes_received`` (how much the check
    downloaded) is printed when given. Returns the number of failed pages."""
    failures = [r for r in results if r[2]]
    for path, name, problem in results:
        mark = "FAIL" if problem else "ok  "
        print(f"{mark}  {name:<32} {path}  {problem or ''}".rstrip(), file=out)
    for path, name, problem in failures:
        print(f"::{level} title={name} is down::{base_url}{path} {problem}", file=out)
    if summary_path:
        lines = [
            f"### Live site check: {base_url}",
            "",
            "| Page | Path | Result |",
            "| --- | --- | --- |",
        ]
        for path, name, problem in results:
            lines.append(f"| {name} | `{path}` | {problem or 'OK'} |")
        if bytes_received is not None:
            lines += ["", f"Downloaded {bytes_received / 1024:.0f} KB."]
        with open(summary_path, "a") as fh:
            fh.write("\n".join(lines) + "\n")
    if failures:
        print(f"\n{len(failures)} key page(s) failed on {base_url}", file=out)
    else:
        print(f"\nAll {len(results)} key pages OK on {base_url}", file=out)
    if bytes_received is not None:
        print(f"Downloaded {bytes_received / 1024:.0f} KB", file=out)
    return len(failures)


def main(
    argv=None, crawler=None, out=sys.stdout, sleep=time.sleep, clock=time.monotonic
):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--base-url", required=True)
    parser.add_argument(
        "--newest-commit",
        help="the newest commit on main; broken pages only fail the run once "
        "it is live",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="check only the game-night pages and /healthz, to save bandwidth",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail on a broken page even while a newer commit waits to deploy",
    )
    parser.add_argument("--timeout", type=float, default=20, help="per request")
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=6,
        help="pages still unchecked after this long count as failed",
    )
    args = parser.parse_args(argv)
    base_url = args.base_url.rstrip("/")

    started = clock()
    crawler = crawler or Crawler(
        base_url,
        behind_proxy=False,
        per_pattern=1,
        max_pages=100,
        timeout=args.timeout,
        accept_gzip=True,
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")

    live = live_commit(crawler)
    newest_is_live = True
    if args.newest_commit:
        newest_is_live = same_commit(live, args.newest_commit)
        if newest_is_live:
            print(f"The newest commit on main ({live[:7]}) is live.", file=out)
        else:
            shown = live[:7] if live else "unknown"
            print(
                f"The newest commit on main ({args.newest_commit[:7]}) isn't "
                f"live yet; the live site runs {shown}.",
                file=out,
            )

    # While a newer commit waits to deploy, a failed run would stop Render
    # from deploying it (see the top of this file), so report as a warning,
    # and try each page once with a short timeout so the run (itself a check
    # on that commit) finishes quickly.
    blocking = newest_is_live or args.strict
    if not blocking:
        crawler.timeout = min(crawler.timeout, 10)
    results = check_site(
        crawler,
        sleep=sleep,
        attempts=3 if blocking else 1,
        deadline=started + args.max_minutes * 60,
        clock=clock,
        quick=args.quick,
    )
    failed = report(
        base_url,
        results,
        out=out,
        summary_path=summary,
        level="error" if blocking else "warning",
        bytes_received=getattr(crawler, "bytes_received", None),
    )
    if not failed:
        return 0
    if blocking:
        return 1
    print(
        "::warning title=Not failing while a deploy waits::"
        f"{args.newest_commit[:7]} isn't live yet, and Render won't deploy it "
        "if this run fails. The pages above are from the version live now.",
        file=out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
