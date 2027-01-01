"""
Bandwidth budgets: fail CI when a change would noticeably raise how much the
site sends over the network.

The Render workspace is on the Hobby plan, whose 5 GB of outbound bandwidth a
month is shared by every site in it (this one and two others), and use past
it is billed. On a normal day in December 2026 this site sent about 1-3 MB an
hour, mostly HTML pages to search engine crawlers walking every team and
player page. The live site check (.github/workflows/live-site-check.yml) once
loaded every key page every 10 minutes, about 1 MB a run, which on its own
came close to the whole monthly allowance.

So these tests guard the things a code change can grow:

- ``PageWeightBudgetTest``: the gzip-compressed size of each public page, on
  a test league the size of one busy division. Crawlers and visitors download
  these over and over, so a heavier template multiplies across every visit.
- ``StaticFileBudgetTest``: the CSS, scripts and images every page loads, no
  oversized image committed to static/, and static links that get WhiteNoise's
  long browser caching instead of being downloaded again on later visits.
- ``LiveSiteCheckBudgetTest``: the live site check's schedule times what one
  run downloads, kept under a monthly budget.
- ``HealthCheckBudgetTest``: /healthz, which Render calls every few seconds.

Every budget sits about 30% above what the page or file weighed when the
budget was set (the "today" figure in each table), so an ordinary change
passes and a big one fails. When a change really needs more, raise the budget
in the same pull request and say why in a comment, as with the query-count
ceilings in core/tests/test_performance.py.
"""

import gzip
import importlib.util
import random
import re
import sys
import datetime
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import Client, SimpleTestCase, TestCase
from django.utils import timezone
from whitenoise.compress import Compressor

from dcstreethockey.smoke_data import build_smoke_data
from dcstreethockey.test_smoke import sqlite_safe_distinct
from leagues.models import MatchUp, Player, Roster, Stat, Team, Week

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
STATIC_DIR = REPO / "static"
WORKFLOW = REPO / ".github" / "workflows" / "live-site-check.yml"

# File types WhiteNoise serves as they are, because they're already
# compressed. Everything else it serves gzip or brotli compressed.
ALREADY_COMPRESSED = set(Compressor.SKIP_COMPRESS_EXTENSIONS)


def kb(size):
    return f"{size / 1024:.1f} KB"


def gzipped_size(body):
    """Bytes on the wire for a response sent gzip-compressed, as Render and
    WhiteNoise send them to anything that asks for it (every browser and most
    crawlers)."""
    return len(gzip.compress(body, compresslevel=6))


def static_file_wire_size(path):
    """Bytes WhiteNoise sends for a static file: compressed, unless the file
    type is already compressed or compressing it saves nothing."""
    data = Path(path).read_bytes()
    if path.rsplit(".", 1)[-1].lower() in ALREADY_COMPRESSED:
        return len(data)
    return min(len(data), gzipped_size(data))


def budget_message(what, size, budget_kb, today_kb, why):
    return (
        f"{what} is {kb(size)}, over its {budget_kb} KB budget "
        f"({today_kb} KB when the budget was set, so it grew by "
        f"{kb(size - today_kb * 1024)}). {why} If the extra weight is needed, "
        "raise the budget in dcstreethockey/test_bandwidth.py and say why."
    )


# -- A busy division ---------------------------------------------------------

FIRST_NAMES = [
    "Alex", "Jordan", "Sam", "Taylor", "Casey", "Morgan", "Riley", "Jamie",
    "Drew", "Avery", "Quinn", "Reese", "Rowan", "Parker", "Hayden", "Kendall",
    "Emerson", "Finley", "Logan", "Peyton",
]  # fmt: skip
LAST_NAMES = [
    "Alvarez", "Brennan", "Castillo", "Dempsey", "Okafor", "Fitzgerald",
    "Gallagher", "Hernandez", "Ivanova", "Jablonski", "Kowalczyk", "Lindqvist",
    "Mbeki", "Nakamura", "O'Sullivan", "Petrov", "Quintero", "Rasmussen",
    "Schneider", "Thibodeaux",
]  # fmt: skip
TEAM_NAMES = ["Rink Rats", "Curb Crushers", "Alley Cats", "Blacktop Bandits"]
EXTRA_COLORS = ["Green", "Red", "Purple", "Teal"]
CENTER, WING, DEFENSE, GOALIE = 1, 2, 3, 4


def build_busy_league():
    """The smoke-test league grown to one busy division: six teams of about
    twelve players, ten played weeks of three games with goals and assists,
    and four weeks still to play. The pages then carry real rows, so markup
    added per game or per player shows up in their size. Names and numbers
    come from a fixed random seed, so sizes are the same on every run."""
    data = build_smoke_data()
    rng = random.Random(2026)
    today = timezone.localdate()
    season, division = data["season"], data["division"]

    teams = [data["home"], data["away"]]
    for name, color in zip(TEAM_NAMES, EXTRA_COLORS):
        teams.append(
            Team.objects.create(
                team_name=name,
                team_color=color,
                division=division,
                season=season,
                is_active=True,
            )
        )

    # Player names are unique, so deal them from every first and last name
    # pair in a shuffled order.
    names = [(first, last) for first in FIRST_NAMES for last in LAST_NAMES]
    rng.shuffle(names)
    roster = {team.pk: [] for team in teams}
    for team in teams:
        new_team = team not in (data["home"], data["away"])
        count = 12 if new_team else 9
        for i in range(count):
            first, last = names.pop()
            player = Player.objects.create(first_name=first, last_name=last)
            position = (
                GOALIE
                if new_team and i == 0
                else rng.choice((CENTER, WING, WING, DEFENSE, DEFENSE))
            )
            Roster.objects.create(
                player=player,
                team=team,
                position1=position,
                is_captain=new_team and i == 1,
                is_primary_goalie=position == GOALIE,
                player_number=rng.randint(1, 99),
            )
            if position != GOALIE:
                roster[team.pk].append(player)

    pairings = [(0, 1), (2, 3), (4, 5), (0, 2), (1, 4), (3, 5), (0, 4), (1, 5)]
    times = [datetime.time(9, 0), datetime.time(10, 15), datetime.time(11, 30)]

    def add_week(days, played):
        week = Week.objects.create(
            division=division,
            season=season,
            date=today + datetime.timedelta(days=days),
        )
        for slot, game_time in enumerate(times):
            home_i, away_i = pairings[(days + slot) % len(pairings)]
            home, away = teams[home_i], teams[away_i]
            game = MatchUp.objects.create(
                week=week, time=game_time, hometeam=home, awayteam=away
            )
            if not played:
                continue
            # The home side always wins by one, so no game is left tied.
            away_goals = rng.randint(0, 4)
            for team, goals in ((home, away_goals + 1), (away, away_goals)):
                # Four players a side get a stat line; the goals go to them.
                lines = rng.sample(roster[team.pk], k=4)
                scored = [0] * len(lines)
                for _ in range(goals):
                    scored[rng.randrange(len(lines))] += 1
                for player, player_goals in zip(lines, scored):
                    Stat.objects.create(
                        player=player,
                        team=team,
                        matchup=game,
                        goals=player_goals,
                        assists=rng.randint(0, 2),
                    )

    for week in range(10):
        add_week(-14 - 7 * week, played=True)
    for week in range(4):
        add_week(14 + 7 * week, played=False)
    return data


# -- Page weight -------------------------------------------------------------


def busy_page_paths(data):
    """The public pages to weigh, as {name: path}."""
    played_week = data["played"].week.date.isoformat()
    upcoming_week = data["upcoming"].week.date.isoformat()
    return {
        "Home page": "/",
        "Schedule": "/schedule/",
        "Print scoresheets": "/roster/",
        "Printable scoresheet": f"/roster/{upcoming_week}",
        "Past scoresheet": f"/roster/{played_week}",
        "Scores": "/scores/",
        "Standings": "/team_standings/",
        "Player stats": "/player_stats/",
        "Goalie status board": "/goalie-status/",
        "Hall of fame": "/hof/",
        "Cups": "/cups/",
        "Player trends": "/player_trends/",
        "Team page": f"/teams/{data['home'].pk}/",
        "Player page": f"/player/{data['players']['home_center'].pk}/",
        "Game page": f"/matchup/{data['played'].pk}/",
        "Team photo upload": f"/team/{data['home'].pk}/upload-photo/",
        "Player photo upload": (
            f"/player/{data['players']['home_center'].pk}/upload-photo/"
        ),
    }


def get_body(client, path):
    with sqlite_safe_distinct():
        response = client.get(path, secure=True)
    if response.streaming:
        body = b"".join(response.streaming_content)
    else:
        body = response.content
    return response.status_code, body


class PageWeightBudgetTest(TestCase):
    """Each public page, gzip-compressed, stays within its budget.

    Search engine crawlers walk every team, player and game page and come
    back often; most of the site's normal traffic is them. A template change
    that adds, say, an inline script or a row of markup per player is paid
    for on every one of those visits.
    """

    # Show only the explanation when a budget fails, not the raw numbers.
    longMessage = False

    # name: (KB today, budget in KB), gzip-compressed, on build_busy_league().
    BUDGETS = {
        "Home page": (3.0, 4),
        "Schedule": (4.2, 6),
        "Print scoresheets": (2.8, 4),
        "Printable scoresheet": (3.0, 4),
        "Past scoresheet": (3.0, 4),
        "Scores": (2.6, 4),
        "Standings": (3.7, 5),
        "Player stats": (4.0, 6),
        "Goalie status board": (7.2, 10),
        "Hall of fame": (4.4, 6),
        "Cups": (2.0, 3),
        "Player trends": (3.2, 5),
        "Team page": (5.9, 8),
        "Player page": (5.6, 8),
        "Game page": (2.9, 4),
        "Team photo upload": (3.4, 5),
        "Player photo upload": (3.4, 5),
    }

    @classmethod
    def setUpTestData(cls):
        cls.data = build_busy_league()

    def test_every_page_is_within_its_budget(self):
        paths = busy_page_paths(self.data)
        self.assertEqual(
            set(paths),
            set(self.BUDGETS),
            "Every page weighed needs a budget, and every budget a page.",
        )
        client = Client()
        for name, path in paths.items():
            with self.subTest(page=name, path=path):
                status, body = get_body(client, path)
                self.assertEqual(status, 200, f"{path} answered {status}")
                size = gzipped_size(body)
                today_kb, budget_kb = self.BUDGETS[name]
                self.assertLessEqual(
                    size,
                    budget_kb * 1024,
                    budget_message(
                        f"{name} ({path}, {kb(len(body))} before compression)",
                        size,
                        budget_kb,
                        today_kb,
                        "Every visit and every crawler pays for it.",
                    ),
                )


# -- Static files ------------------------------------------------------------

BASE_TEMPLATE = REPO / "core" / "templates" / "core" / "base.html"
STATIC_REF_RE = re.compile(
    r"""\{%\s*static\s+['"]([^'"]+)['"]\s*%\}"""
    r"""|\{%\s*get_static_prefix\s*%\}([^"'?\s>]+)"""
)
CSS_URL_RE = re.compile(r"""url\(\s*['"]?([^'")]+)['"]?\s*\)""")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def static_files_every_page_loads():
    """The site's own static files the base template loads on every page,
    and the images its stylesheets use, as names under static/. Files inside
    HTML comments (old Internet Explorer fallbacks) are left out."""
    template = HTML_COMMENT_RE.sub("", BASE_TEMPLATE.read_text())
    names = []
    for match in STATIC_REF_RE.finditer(template):
        name = match.group(1) or match.group(2)
        if name not in names:
            names.append(name)
    for css in [n for n in names if n.endswith(".css")]:
        folder = css.rsplit("/", 1)[0]
        for url in CSS_URL_RE.findall(finders_text(css)):
            if url.startswith(("http:", "https:", "data:", "//", "#")):
                continue
            image = f"{folder}/{url}"
            if image not in names and finders.find(image):
                names.append(image)
    return names


def finders_text(name):
    return Path(finders.find(name)).read_text(errors="replace")


class StaticFileBudgetTest(SimpleTestCase):
    """The site's static files stay small and cacheable."""

    # Show only the explanation when a budget fails, not the raw numbers.
    longMessage = False

    # The CSS, scripts, icons and background images every page loads, as
    # WhiteNoise sends them (compressed where that helps). A first visit
    # downloads all of it.
    PAGE_SHELL_TODAY_KB = 119
    PAGE_SHELL_BUDGET_KB = 155

    # No single file in static/ above this. The biggest today is a 273 KB
    # photo. A bigger image should be resized, or uploaded to S3 as media,
    # which doesn't count against Render's bandwidth.
    MAX_STATIC_FILE_KB = 300

    # Static links written as {% get_static_prefix %}name instead of
    # {% static 'name' %}. They skip WhiteNoise's content-hashed file names,
    # so browsers may only cache them for a minute and must ask again on
    # every later visit. These were there when this test was written; don't
    # add more. Use {% static %}, which browsers cache for a year.
    KNOWN_UNHASHED_LINKS = {
        ("core/templates/core/base.html", "assets/css/main.css"),
        ("core/templates/core/base.html", "assets/css/overwrite.css"),
        ("core/templates/core/base.html", "assets/js/jquery.min.js"),
        ("core/templates/core/base.html", "assets/js/skel.min.js"),
        ("core/templates/core/base.html", "assets/js/skel-viewport.min.js"),
        ("core/templates/core/base.html", "assets/js/util.js"),
        ("core/templates/core/base.html", "assets/js/ie/respond.min.js"),
        ("core/templates/core/base.html", "assets/js/main.js"),
        ("leagues/templates/partials/schedule.html", "images/print.png"),
    }
    UNHASHED_RE = re.compile(
        r"""\{%\s*get_static_prefix\s*%\}([^"'?\s>]+)"""
        r"""|(?:src|href)=["']/static/([^"'?\s>]+)"""
    )

    def test_files_every_page_loads_are_within_budget(self):
        names = static_files_every_page_loads()
        self.assertIn("assets/css/main.css", names, "base.html wasn't parsed")
        sizes = {name: static_file_wire_size(finders.find(name)) for name in names}
        total = sum(sizes.values())
        biggest = ", ".join(
            f"{name} {kb(size)}"
            for name, size in sorted(sizes.items(), key=lambda kv: -kv[1])[:5]
        )
        self.assertLessEqual(
            total,
            self.PAGE_SHELL_BUDGET_KB * 1024,
            budget_message(
                "The files every page loads (CSS, scripts, icons, background "
                "images)",
                total,
                self.PAGE_SHELL_BUDGET_KB,
                self.PAGE_SHELL_TODAY_KB,
                f"Every first visit downloads them. Biggest: {biggest}.",
            ),
        )

    def test_no_oversized_static_file(self):
        too_big = []
        for path in sorted(STATIC_DIR.rglob("*")):
            if path.is_file() and path.stat().st_size > self.MAX_STATIC_FILE_KB * 1024:
                too_big.append(f"{path.relative_to(REPO)} ({kb(path.stat().st_size)})")
        self.assertEqual(
            too_big,
            [],
            f"These static files are over {self.MAX_STATIC_FILE_KB} KB: "
            f"{', '.join(too_big)}. Every visit that loads one sends all of it "
            "through Render. Resize or recompress it, or upload it as media "
            "(served from S3) instead.",
        )

    def test_static_links_use_hashed_names(self):
        found = set()
        for folder in settings.TEMPLATES[0]["DIRS"] + [
            str(REPO / "core" / "templates"),
            str(REPO / "leagues" / "templates"),
        ]:
            for template in Path(folder).resolve().rglob("*.html"):
                text = template.read_text(errors="replace")
                for match in self.UNHASHED_RE.finditer(text):
                    name = match.group(1) or match.group(2)
                    found.add((str(template.relative_to(REPO)), name))
        new = sorted(found - self.KNOWN_UNHASHED_LINKS)
        self.assertEqual(
            new,
            [],
            "These templates link to static files without {% static %}: "
            + ", ".join(f"{name} in {template}" for template, name in new)
            + ". Without the content-hashed name WhiteNoise lets browsers "
            "cache the file for only a minute, so later visits ask for it "
            "again. Write {% static 'name' %} instead.",
        )

    def test_known_unhashed_links_still_exist(self):
        # Once a link moves to {% static %}, take it off the list above so
        # it can't come back unnoticed.
        for template, name in sorted(self.KNOWN_UNHASHED_LINKS):
            with self.subTest(template=template, name=name):
                self.assertIn(name, (REPO / template).read_text())


# -- Live site check ---------------------------------------------------------


def _load_live_site_check():
    # The script imports smoke_crawl from its own folder, which is on the
    # path when it runs as a script but not inside the test suite.
    with mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
        spec = importlib.util.spec_from_file_location(
            "live_site_check_for_budget", SCRIPTS / "live_site_check.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


live_check = _load_live_site_check()
CRON_RE = re.compile(r"""^\s*-\s*cron:\s*['"]([^'"]+)['"]""", re.MULTILINE)
# The workflow runs a quick check when the schedule that started it is this
# one: github.event.schedule == '<cron>' in its run step.
QUICK_CRON_RE = re.compile(r"""github\.event\.schedule\s*==\s*'([^']+)'""")


def cron_field_count(field, low, high):
    """How many values a cron minute or hour field matches: *, */n, a, a-b,
    a-b/n, or a comma-separated list of those."""
    values = set()
    for part in field.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            start, end = low, high
        elif "-" in rng:
            start, end = (int(x) for x in rng.split("-"))
        else:
            start = int(rng)
            end = high if step else start
        values.update(range(start, end + 1, int(step or 1)))
    return len(values)


def cron_runs_per_month(expression):
    """Runs in a 30-day month for a cron line that runs every day."""
    minute, hour, day, month, weekday = expression.split()
    if (day, month, weekday) != ("*", "*", "*"):
        raise ValueError(
            f"cron '{expression}' doesn't run every day; teach "
            "cron_runs_per_month in dcstreethockey/test_bandwidth.py about it"
        )
    return cron_field_count(minute, 0, 59) * cron_field_count(hour, 0, 23) * 30


def workflow_schedules():
    return CRON_RE.findall(WORKFLOW.read_text())


def workflow_quick_cron():
    found = QUICK_CRON_RE.findall(WORKFLOW.read_text())
    return found[0] if found else None


class ClientCrawler:
    """Stands in for the live site check's crawler: answers its GETs from the
    test site, and counts the bytes a real run would download, with HTML and
    other compressible files gzip-compressed as the live site sends them."""

    def __init__(self, client):
        self.client = client
        self.bytes_received = 0
        self.requests = []
        self.normalize = live_check.Crawler(
            "https://site.example",
            behind_proxy=False,
            per_pattern=1,
            max_pages=100,
            timeout=20,
        ).normalize

    def get(self, path):
        self.requests.append(path)
        if path.startswith(settings.STATIC_URL):
            name = path[len(settings.STATIC_URL) :].split("?", 1)[0]
            found = finders.find(name)
            if not found:
                return path, 404, {}, b"", 0.0
            self.bytes_received += static_file_wire_size(found)
            return path, 200, {}, Path(found).read_bytes(), 0.0
        status, body = get_body(self.client, path)
        self.bytes_received += gzipped_size(body)
        return path, status, {}, body, 0.0


class LiveSiteCheckBudgetTest(TestCase):
    """The live site check stays a small share of the monthly allowance.

    Its bandwidth is how often it runs (the cron lines in
    .github/workflows/live-site-check.yml) times what one run downloads. A run
    here downloads from the test league, whose pages are smaller than the
    live site's, so the estimate scales the sizes measured on the live site
    on 31 Dec 2026 (a quick run 33 KB, a full run 224 KB, response bodies as
    the check reports them) by how much a run here has grown since then.
    Headers and TLS come on top, which is why the budget stays well under
    the 5 GB allowance.
    """

    # Show only the explanation when a budget fails, not the raw numbers.
    longMessage = False

    LIVE_KB = {"quick": 33, "full": 224}
    # What a run downloaded from build_busy_league() when those were measured.
    TEST_LEAGUE_KB_THEN = {"quick": 13.1, "full": 112.6}
    MONTHLY_BUDGET_MB = 250  # 5% of the workspace's 5 GB
    # The quick check runs every 10 minutes, so it must stay small even if
    # the monthly total has room.
    QUICK_RUN_GROWTH_LIMIT = 1.3

    @classmethod
    def setUpTestData(cls):
        cls.data = build_busy_league()

    def run_check(self, quick):
        crawler = ClientCrawler(Client())
        results = live_check.check_site(
            crawler,
            today=timezone.localdate(),
            sleep=lambda seconds: None,
            attempts=1,
            quick=quick,
        )
        failed = [(path, problem) for path, _, problem in results if problem]
        self.assertEqual(failed, [], "the check failed against the test site")
        return crawler

    def test_schedules_are_the_ones_this_test_knows(self):
        schedules = workflow_schedules()
        self.assertIn(
            workflow_quick_cron(),
            schedules,
            "The run step must name one of the cron schedules as the quick "
            "check (github.event.schedule == '<cron>').",
        )
        self.assertEqual(
            len(schedules),
            2,
            f"expected a quick and a full schedule, found {schedules}",
        )

    def test_monthly_bandwidth_is_within_budget(self):
        measured = {
            "quick": self.run_check(quick=True).bytes_received / 1024,
            "full": self.run_check(quick=False).bytes_received / 1024,
        }
        lines, total_kb = [], 0.0
        for expression in workflow_schedules():
            kind = "quick" if expression == workflow_quick_cron() else "full"
            runs = cron_runs_per_month(expression)
            per_run = (
                self.LIVE_KB[kind] * measured[kind] / self.TEST_LEAGUE_KB_THEN[kind]
            )
            total_kb += runs * per_run
            lines.append(
                f"{kind} check '{expression}': {runs} runs a month x about "
                f"{per_run:.0f} KB = {runs * per_run / 1024:.0f} MB (a run here "
                f"is {measured[kind]:.1f} KB, was {self.TEST_LEAGUE_KB_THEN[kind]} KB)"
            )
        total_mb = total_kb / 1024
        self.assertLessEqual(
            total_mb,
            self.MONTHLY_BUDGET_MB,
            f"The live site check would download about {total_mb:.0f} MB a "
            f"month, over its {self.MONTHLY_BUDGET_MB} MB budget (about 190 MB "
            "when the budget was set). " + "; ".join(lines) + ". Every byte "
            "counts against the Render workspace's 5 GB a month, shared by all "
            "of its sites. Run it less often, or check fewer or smaller pages "
            "in the quick check.",
        )

    def test_quick_run_stays_small(self):
        crawler = self.run_check(quick=True)
        size = crawler.bytes_received / 1024
        limit = self.TEST_LEAGUE_KB_THEN["quick"] * self.QUICK_RUN_GROWTH_LIMIT
        self.assertLessEqual(
            size,
            limit,
            f"A quick live site check now downloads {size:.1f} KB from the test "
            f"league, up from {self.TEST_LEAGUE_KB_THEN['quick']} KB "
            f"(limit {limit:.1f} KB). It loaded: {', '.join(crawler.requests)}. "
            "It runs every 10 minutes, about 4,300 times a month, so keep it "
            "to the game-night pages.",
        )


# -- Health check ------------------------------------------------------------


class HealthCheckBudgetTest(SimpleTestCase):
    """Render calls /healthz every few seconds (about 12 times a minute in
    December 2026's logs, half a million times a month), so its answer stays
    a few dozen bytes of JSON."""

    # Show only the explanation when a budget fails, not the raw numbers.
    longMessage = False

    BUDGET_BYTES = 256

    def test_health_check_answer_is_tiny(self):
        commit = "0123456789abcdef0123456789abcdef01234567"
        with mock.patch.dict("os.environ", {"RENDER_GIT_COMMIT": commit}):
            with mock.patch("dcstreethockey.health.connection") as connection:
                cursor = connection.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = (1,)
                response = Client().get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(response.content),
            self.BUDGET_BYTES,
            f"/healthz now answers {len(response.content)} bytes, over its "
            f"{self.BUDGET_BYTES}-byte budget (about 100 when it was set). "
            "Render calls it about half a million times a month; keep it to "
            "the commit and the database status.",
        )
