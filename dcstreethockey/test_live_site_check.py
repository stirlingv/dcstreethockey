"""Tests for scripts/live_site_check.py, the check of the live site that
.github/workflows/live-site-check.yml runs every 10 minutes."""

import datetime
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase
from django.urls import Resolver404, resolve

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load_script():
    # The script imports smoke_crawl from its own folder, which is on the
    # path when it runs as a script but not inside the test suite.
    with mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
        spec = importlib.util.spec_from_file_location(
            "live_site_check", SCRIPTS / "live_site_check.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


check = _load_script()

HEALTHY = json.dumps({"commit": "abc1234def", "status": "ok", "database": "ok"})
ROSTER_PAGE = (
    '<html><a href="/roster/2027-01-04" class="date-card">Jan 4</a>'
    '<a href="/roster/2027-01-11" class="date-card">Jan 11</a></html>'
)
HOME_PAGE = (
    '<html><link rel="stylesheet" href="/static/assets/css/main.css?v=2">'
    '<script src="/static/js/site.js"></script>'
    '<img src="https://example-bucket.s3.amazonaws.com/team.jpg"></html>'
)


class FakeSite:
    """Answers the crawler's GETs from a dict of path -> (status, body)."""

    def __init__(self, pages=None, default=(200, "<html>ok</html>")):
        self.pages = {
            "/": (200, HOME_PAGE),
            "/roster/": (200, ROSTER_PAGE),
            "/healthz": (200, HEALTHY),
        }
        self.pages.update(pages or {})
        self.default = default
        self.requests = []

    def get(self, path):
        self.requests.append(path)
        answer = self.pages.get(path, self.default)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return path, status, {}, body.encode(), 0.01


def make_crawler(site):
    crawler = check.Crawler(
        "https://site.example",
        behind_proxy=False,
        per_pattern=1,
        max_pages=100,
        timeout=20,
    )
    crawler.get = site.get
    return crawler


def no_sleep(seconds):
    pass


class KeyPagesTest(SimpleTestCase):
    def test_the_pages_the_league_relies_on_are_checked(self):
        paths = [path for path, _ in check.KEY_PAGES]
        for required in ("/", "/schedule/", "/roster/"):
            self.assertIn(required, paths)
        # Every key page must exist on the site.
        for path in paths:
            with self.subTest(path=path):
                try:
                    resolve(path)
                except Resolver404:
                    self.fail(f"{path} is not a page on the site")


class FetchTest(SimpleTestCase):
    def test_ok_page(self):
        crawler = make_crawler(FakeSite({"/schedule/": (200, "<p>games</p>")}))
        self.assertEqual(check.fetch(crawler, "/schedule/"), ("<p>games</p>", None))

    def test_non_200_fails(self):
        crawler = make_crawler(FakeSite({"/schedule/": (502, "Bad gateway")}))
        body, problem = check.fetch(crawler, "/schedule/")
        self.assertIsNone(body)
        self.assertEqual(problem, "HTTP 502")

    def test_error_page_with_200_fails(self):
        site = FakeSite({"/schedule/": (200, "<h1>Server Error (500)</h1>")})
        _, problem = check.fetch(make_crawler(site), "/schedule/")
        self.assertEqual(problem, "shows an error page")

    def test_connection_error_fails(self):
        site = FakeSite({"/schedule/": ConnectionResetError("reset")})
        _, problem = check.fetch(make_crawler(site), "/schedule/")
        self.assertIn("request failed", problem)


class CheckPageTest(SimpleTestCase):
    def test_retries_before_failing(self):
        site = FakeSite({"/schedule/": (503, "")})
        sleeps = []
        _, problem = check.check_page(
            make_crawler(site), "/schedule/", attempts=3, sleep=sleeps.append
        )
        self.assertEqual(problem, "HTTP 503")
        self.assertEqual(site.requests.count("/schedule/"), 3)
        self.assertEqual(len(sleeps), 2)

    def test_passes_when_a_retry_succeeds(self):
        answers = iter([(503, ""), (200, "<p>back</p>")])
        site = FakeSite()
        site.pages["/schedule/"] = None
        original = site.get

        def flaky(path):
            if path == "/schedule/":
                site.pages["/schedule/"] = next(answers)
            return original(path)

        crawler = make_crawler(site)
        crawler.get = flaky
        body, problem = check.check_page(crawler, "/schedule/", sleep=no_sleep)
        self.assertIsNone(problem)
        self.assertEqual(body, "<p>back</p>")


class HealthTest(SimpleTestCase):
    def test_reads_the_live_commit(self):
        self.assertEqual(check.live_commit(make_crawler(FakeSite())), "abc1234def")

    def test_live_commit_is_blank_without_a_health_page(self):
        site = FakeSite({"/healthz": (404, "<h1>Not found</h1>")})
        self.assertEqual(check.live_commit(make_crawler(site)), "")

    def test_live_commit_is_blank_when_unreachable(self):
        site = FakeSite({"/healthz": TimeoutError("timed out")})
        self.assertEqual(check.live_commit(make_crawler(site)), "")

    def test_same_commit_accepts_abbreviations(self):
        self.assertTrue(check.same_commit("abc1234def", "abc1234"))
        self.assertTrue(check.same_commit("abc1234", "abc1234def"))
        self.assertFalse(check.same_commit("abc1234def", "fff0000"))
        self.assertFalse(check.same_commit("", "abc1234"))
        self.assertFalse(check.same_commit("abc1234", None))


class ScoresheetPagesTest(SimpleTestCase):
    def test_checks_the_first_game_night_listed(self):
        pages = check.scoresheet_pages(ROSTER_PAGE, datetime.date(2027, 1, 1))
        self.assertEqual(pages, ["/roster/2027-01-04"])

    def test_falls_back_to_today_between_seasons(self):
        pages = check.scoresheet_pages("<p>No games</p>", datetime.date(2027, 2, 3))
        self.assertEqual(pages, ["/roster/2027-02-03"])

    def test_falls_back_to_today_when_the_page_failed(self):
        pages = check.scoresheet_pages(None, datetime.date(2027, 2, 3))
        self.assertEqual(pages, ["/roster/2027-02-03"])


class CheckSiteTest(SimpleTestCase):
    def run_check(self, site, **kwargs):
        return check.check_site(
            make_crawler(site),
            today=datetime.date(2027, 1, 1),
            sleep=no_sleep,
            **kwargs,
        )

    def test_all_ok(self):
        site = FakeSite()
        results = self.run_check(site)
        self.assertEqual([r for r in results if r[2]], [])
        checked = [r[0] for r in results]
        for path, _ in check.KEY_PAGES:
            self.assertIn(path, checked)
        self.assertIn("/roster/2027-01-04", checked)
        self.assertIn("/static/assets/css/main.css?v=2", checked)
        self.assertIn("/static/js/site.js", checked)
        self.assertIn("/healthz", checked)
        # Pictures stored elsewhere aren't the site's own files.
        self.assertFalse(any("amazonaws" in path for path in checked))

    def test_only_sends_gets_to_known_pages(self):
        site = FakeSite()
        self.run_check(site)
        self.assertFalse(any("logout" in p or "delete" in p for p in site.requests))

    def test_broken_print_page_is_reported(self):
        site = FakeSite({"/roster/2027-01-04": (500, "Server Error (500)")})
        failures = {r[0]: r for r in self.run_check(site) if r[2]}
        self.assertEqual(list(failures), ["/roster/2027-01-04"])
        self.assertEqual(failures["/roster/2027-01-04"][1], "Printable scoresheet")

    def test_missing_stylesheet_is_reported(self):
        site = FakeSite({"/static/assets/css/main.css?v=2": (404, "")})
        failures = [r[0] for r in self.run_check(site) if r[2]]
        self.assertEqual(failures, ["/static/assets/css/main.css?v=2"])

    def test_database_down_is_reported(self):
        down = json.dumps({"commit": "abc", "status": "error", "database": "down"})
        site = FakeSite({"/healthz": (503, down)})
        failures = {r[0]: r[2] for r in self.run_check(site) if r[2]}
        self.assertEqual(failures, {"/healthz": "HTTP 503, database down"})

    def test_pages_left_after_the_deadline_count_as_failed(self):
        ticks = iter(range(100))
        results = self.run_check(
            FakeSite(), deadline=3, clock=lambda: next(ticks), attempts=1
        )
        late = [r for r in results if r[2] and "ran out of time" in r[2]]
        self.assertTrue(late)
        self.assertEqual(late[0][0], check.KEY_PAGES[3][0])


class MainTest(SimpleTestCase):
    def run_main(self, site, *args):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            summary = os.path.join(tmp, "summary.md")
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}):
                code = check.main(
                    ["--base-url", "https://site.example/", *args],
                    crawler=make_crawler(site),
                    out=out,
                    sleep=no_sleep,
                )
            with open(summary) as fh:
                summary_text = fh.read()
        return code, out.getvalue(), summary_text

    def test_healthy_site_passes(self):
        code, out, summary = self.run_main(FakeSite(), "--newest-commit", "abc1234")
        self.assertEqual(code, 0)
        self.assertIn("is live", out)
        self.assertIn("All", out)
        self.assertIn("| Home page | `/` | OK |", summary)

    def test_broken_page_fails_once_the_newest_commit_is_live(self):
        site = FakeSite({"/schedule/": (500, "")})
        code, out, summary = self.run_main(site, "--newest-commit", "abc1234")
        self.assertEqual(code, 1)
        self.assertIn("::error title=Schedule is down::", out)
        self.assertIn("https://site.example/schedule/", out)
        self.assertIn("| Schedule | `/schedule/` | HTTP 500 |", summary)

    def test_broken_page_fails_without_a_newest_commit(self):
        site = FakeSite({"/schedule/": (500, "")})
        self.assertEqual(self.run_main(site)[0], 1)

    def test_broken_page_only_warns_while_a_newer_commit_waits(self):
        # Failing here would stop Render from deploying the newer commit,
        # which may be the fix.
        site = FakeSite({"/schedule/": (500, "")})
        code, out, _ = self.run_main(site, "--newest-commit", "fff9999")
        self.assertEqual(code, 0)
        self.assertIn("isn't live yet", out)
        self.assertIn("::warning title=Schedule is down::", out)
        self.assertNotIn("::error", out)
        # Each page is tried once, so the run finishes quickly.
        self.assertEqual(site.requests.count("/schedule/"), 1)

    def test_strict_fails_even_while_a_newer_commit_waits(self):
        site = FakeSite({"/schedule/": (500, "")})
        code, out, _ = self.run_main(site, "--newest-commit", "fff9999", "--strict")
        self.assertEqual(code, 1)
        self.assertIn("::error title=Schedule is down::", out)

    def test_site_without_a_health_page_counts_as_not_live(self):
        site = FakeSite({"/healthz": (404, "")})
        code, out, _ = self.run_main(site, "--newest-commit", "abc1234")
        self.assertEqual(code, 0)
        self.assertIn("the live site runs unknown", out)
