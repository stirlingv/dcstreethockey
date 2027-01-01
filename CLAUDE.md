# DC Street Hockey — Claude Code Guidelines

## Tech stack

- **Backend**: Django 5.2, Python 3.11+
- **Real-time**: Django Channels 4 (WebSockets)
- **Database**: PostgreSQL (production), SQLite (tests)
- **Code style**: Black (88-char line length), enforced via pre-commit

## Running tests

```bash
# Full suite
python manage.py test

# Single module (faster during development)
python manage.py test core.tests.test_standings

# With verbose output
python manage.py test --verbosity=2
```

CI runs the suite under coverage.py on pull requests and the weekly run, and posts the report on the run's summary page (pushes to main skip it, because coverage roughly doubles the run time and Render waits for that run before deploying). To see the same report locally (settings live in `pyproject.toml`):

```bash
coverage run manage.py test
coverage report            # files below 100%, lowest first
coverage html              # browsable report in htmlcov/
```

All tests must pass before committing. The pre-commit hook runs the full suite automatically.

---

## Testing standards

### Rule: every new function and every code change must include tests

- **New view?** Add an integration test that hits the URL with a `Client()` and asserts status code, context keys, and key rendered content.
- **New model method or helper function?** Add unit tests covering the happy path, edge cases (empty queryset, None values), and any error conditions.
- **New API/AJAX endpoint?** Test all response codes (200, 400, 403, 404, 405) and verify the JSON payload structure.
- **Bug fix?** Add a regression test that reproduces the bug _before_ the fix passes, so the bug can never silently return.

### Test file locations

| What you're testing | Where to put the test |
| --- | --- |
| `core/views/schedule.py` helpers & views | `core/tests/test_schedule_views.py` |
| `core/views/standings.py` | `core/tests/test_standings.py` |
| `core/views/players.py` | `core/tests/test_player_stats.py` |
| `core/views/home.py` cancellation logic | `core/tests/test_cancellation.py` |
| Performance / query count regressions | `core/tests/test_performance.py` |
| `leagues/views.py` goalie views & helpers | `leagues/test_goalie_views.py` |
| `leagues/models.py` validation | `leagues/tests.py` |
| `leagues/seasons.py` (which season each division is playing) | `leagues/test_seasons.py` |
| `leagues/results.py` and `leagues/signals.py` (game results → standings) | `leagues/test_results.py` |
| `leagues/standings_switch.py` (hand-kept season → computed standings) | `leagues/test_results.py` |
| Admin pages in `leagues/admin.py` (matchup, week, team, season) | `leagues/tests_matchup_admin.py` |
| Dashboard widgets (`leagues/templatetags/admin_quick_cancel.py`) | `leagues/tests.py` |
| Draft league views & state machine | `leagues/test_draft.py` |
| `leagues/signups.py` (returning-player signup, sharing and closing signups) | `leagues/test_draft.py` |
| Project-level views | `dcstreethockey/tests.py` |
| Every admin page and public URL (smoke sweep) | `dcstreethockey/test_smoke.py` |
| `requirements.txt` hygiene and security floors | `dcstreethockey/test_dependencies.py` |
| Health check page (`dcstreethockey/health.py`) | `dcstreethockey/test_health.py` |
| Live site check (`scripts/live_site_check.py`) | `dcstreethockey/test_live_site_check.py` |
| Bandwidth budgets (page weight, static files, live check, `/healthz`) | `dcstreethockey/test_bandwidth.py` |

### PostgreSQL-specific queries in tests

The test database is SQLite. If a view uses a PostgreSQL-only feature (e.g., `.distinct("field")`), mock that queryset in the test rather than calling it directly. See `core/tests/test_cancellation.py` for an example using `unittest.mock.patch`.

### Smoke tests and new pages

`dcstreethockey/test_smoke.py` opens every admin page and every public URL. It fails when a new admin model, custom admin URL, or public URL isn't covered, so when you add one:

- New model registered in the admin? Add a row for it in `dcstreethockey/smoke_data.py`.
- New public URL? Add its name to `PublicUrlSmokeTest.EXPECTED` with the statuses a GET should return.
- New custom admin URL? Add it to `_custom_admin_urls` (safe to GET) or `STATE_CHANGING_ADMIN_URLS`.

Views that change data must reject GET (`@require_POST`), so links, crawlers and chat-app link previews can't trigger them.

### One odd row must never take a page down

`OddDataSmokeTest` in `dcstreethockey/test_smoke.py` adds rows in every shape the schema
allows but nobody plans for (a week with no division, a team with no roster, a roster row
whose player was deleted, a stat with no team, a record row with no team, a game on no
week) and opens every public and admin page. In November 2026 one such row returned a 500
on the admin home page, and the sweep found a dozen more pages with the same weakness.
When you add a nullable field or a page, add the odd row to that fixture. When the test
fails, make the code skip the row or show a placeholder; don't remove the row. The admin
home page also renders each of its sections on its own (`_render_section` in
`leagues/templatetags/admin_quick_cancel.py`): a section that raises logs its traceback
and shows a notice, and the `dashboard-section-error` marker in that notice fails the
smoke tests and `scripts/smoke_crawl.py`.

### Production smoke test

CI also boots the site with the production settings under uvicorn, against an empty Postgres database seeded by `manage.py seed_smoke_data`, and crawls every page including the admin. To run it locally:

```bash
createdb dcsh_smoke
DATABASE_URL=postgres://dcstreethockey:dcstreethockey@localhost/dcsh_smoke \
    scripts/run_production_smoke.sh
dropdb dcsh_smoke
```

`scripts/smoke_crawl.py` can also crawl any running copy of the site, for example a local server on a copy of production data. Use `--snapshot-dir` to save each page's HTML for a before-and-after diff.

### Health check and live site check

`/healthz` (`dcstreethockey/health.py`) runs one database query and answers 200, or 503
when the database doesn't answer. It reports the deployed commit from Render's
`RENDER_GIT_COMMIT`. It answers with or without the trailing slash and is left out of
the HTTPS redirect (`SECURE_REDIRECT_EXEMPT`), because Render calls it over plain HTTP
and counts a redirect as healthy. With the service's health check path in Render set to
it, a deploy that comes up broken never replaces the running version.

`.github/workflows/live-site-check.yml` runs `scripts/live_site_check.py` against the
live site. Every 10 minutes a quick check (`--quick`) loads the home page, schedule,
print scoresheets page, one printable scoresheet and `/healthz`; every 3 hours a full
check adds a few other key pages and the home page's static files. It asks for gzip
and prints how much it downloaded. It sends only GET requests. Every byte it
downloads counts against the Render workspace's monthly bandwidth, shared by all of
the workspace's sites: in December 2026 a full check every 10 minutes used about 1 MB
a run, roughly the whole 5 GB monthly allowance on its own. Keep the quick check
small. Keep the home page, schedule and print
scoresheets in `KEY_PAGES`; the league needs them every game night. Render deploys a
commit only once every GitHub check on it has passed, so the check never waits for a
deploy, and a broken page only fails the run once the newest commit on main is live
(failing earlier would stop Render deploying that commit, which may be the fix).

### Bandwidth budgets

The Render workspace's 5 GB of outbound bandwidth a month is shared by every
site in it, and use past it is billed. `dcstreethockey/test_bandwidth.py`
fails CI when a change would noticeably raise this site's share:

- **Page weight**: each public page, gzip-compressed, on a test league the size
  of one busy division (`build_busy_league()`). Most normal traffic is search
  engine crawlers walking every team, player and game page.
- **Static files**: the CSS, scripts, icons and background images every page
  loads; no file in `static/` over 300 KB (put big photos on S3 as media); and
  templates link static files with `{% static %}`, whose content-hashed names
  browsers cache for a year. `{% get_static_prefix %}` or a hard-coded
  `/static/` path gets a one-minute cache, so later visits download it again.
  The links that were already written that way are listed in
  `KNOWN_UNHASHED_LINKS`; don't add more.
- **Live site check**: its cron schedules times what one run downloads, under
  250 MB a month.
- **`/healthz`**: Render calls it about half a million times a month, so its
  JSON stays under 256 bytes.

Each budget sits about 30% above the size when it was set. If a change really
needs more, raise the budget in the same pull request with a comment saying
why, as with the query-count ceilings.

### Database connections

Production (`settings/production.py`) uses Django's psycopg connection pool
(`OPTIONS["pool"]`, needs `psycopg-pool`) with `CONN_MAX_AGE = 0` and
`CONN_HEALTH_CHECKS = True`. Under ASGI every request runs in its own thread, so
persistent connections are never reused; without the pool every request and every
Render health check opened a new TLS connection to a database with a tenth of a CPU,
and on 31 Dec 2026 a burst of them took the database (and the site) down for about
five minutes. Don't turn the pool off or raise `max_size` far: the database can only
run a few queries at once.

### Performance tests

`core/tests/test_performance.py` maintains query-count ceilings for key views. If a legitimate change increases the query count:

1. Update the ceiling constant at the top of the file.
2. Add a comment explaining why it changed.
3. Never raise a ceiling without understanding _why_ the count increased.

### Page size

The site runs in one 512 MB process on Render, and every request renders in its own
thread, so a page's size is multiplied by however many visitors (or crawler threads)
fetch it at once. In November 2026 the Goalie Status Board embedded the full list of
goalies in every form of every upcoming game (tens of thousands of `<option>` tags, a
10 MB page) and a burst of parallel requests pushed the process past its memory limit,
restarting the site. Never render a site-wide list (all goalies, all players) once per
game or per form: write it into the page once with `json_script` and fill the controls
in the browser, as `goalie_status_board.html` and `captain_goalie_update.html` do, and
render a sortable list once and re-sort it client-side, as `partials/odds_panels.html`
does. Add a regression test that counts the names or tags in the response when you
change such a page.

---

## Dependencies

- `requirements.txt` holds production packages only. Development and CI tools go in `requirements-dev.txt`, which includes it. Install locally with `pip install -r requirements-dev.txt`.
- `dcstreethockey/test_dependencies.py` fails if a pin isn't needed, or if the code imports a package `requirements.txt` doesn't install. A package production needs but never imports directly belongs in `INDIRECT_RUNTIME_PINS` with the reason.
- Never pin a package below its entry in `PATCHED_DEPENDENCY_FLOORS`. Add an entry whenever a security advisory is fixed.
- Before removing a dependency, run the full suite and the production smoke test. Removing a Django app from `INSTALLED_APPS` also removes its templates, template tags and static files.

## Pre-commit hooks (run automatically on every commit)

| Hook | What it does |
| --- | --- |
| `trailing-whitespace` | Strips trailing whitespace |
| `end-of-file-fixer` | Ensures files end with a newline |
| `check-yaml` / `check-json` | Validates YAML and JSON syntax |
| `black` | Auto-formats Python (88-char limit) |
| `django-check` | Runs `manage.py check` |
| **`django-test`** | **Runs the full test suite** |
| `django-migrations-check` | Ensures no pending migrations are uncommitted |

If a hook fails, fix the underlying issue — do not bypass hooks with `--no-verify`.

---

## Key business logic to protect with tests

### Standings tiebreakers (`core/views/standings.py`)

Three-tier tiebreaker: regulation wins → head-to-head → goal differential.
Tests live in `core/tests/test_standings.py`. Always add a case when changing tiebreaker logic.

### Goalie status (`leagues/views.py`)

- `get_roster_goalie()` — primary goalie flag takes precedence; substitutes are excluded.
- `update_goalie_status()` — status 2 (Sub Needed) must always clear the explicit goalie field.
- Tests live in `leagues/test_goalie_views.py`.

### Draft state machine (`leagues/models.py`, `leagues/draft_views.py`)

Valid transitions: `SETUP → DRAW → ACTIVE ↔ PAUSED → COMPLETE`.
Tests live in `leagues/test_draft.py`.

### Standings computed from game results (`leagues/results.py`)

For a season with `standings_from_games` (every season created after 27 Oct 2026),
`Team_Stat` is a cache rebuilt from the games: score from `Stat` goals, `went_to_overtime`
and `shootout_winner_is_home` from the game. A tied score with no shootout winner is
undecided and the admin refuses to save it. Signals on `Stat` and `MatchUp` keep the cache
fresh; `Week.save()` and the admin's bulk `update()` calls recompute explicitly. Every
season that existed on 27 Oct 2026, including the Fall 2026 seasons that were mid-way
through, has `standings_from_games=False` and keeps its hand-entered records: never
backfill them. In those seasons W/OTW/L/OTL are typed on each game while GF/GA are summed
from the stats, so the two can drift apart; the admin dashboard lists any team whose
record counts fewer games than have scores (`_records_behind_scores` in
`leagues/templatetags/admin_quick_cancel.py`). A hand-kept season can be moved onto
computed standings from its admin page ("Switch to game results"): `leagues/standings_switch.py`
previews each team's typed-in record next to the one its games give, counts the overtime
games that still need the `went_to_overtime` box ticked (games before 27 Oct 2026 have no
mark), and the switch rebuilds every record. Tests live in `leagues/test_results.py`.

### Every game has a winner (seasons from 2022 on)

Ties ended in 2022. Overtime or a shootout decides every game, playoffs included (a
playoff shootout is rare and needs both captains to agree, but it is allowed). The admin
refuses a tied score with no shootout winner in every season from 2022 on, hand-kept or
computed, and the T box only appears for older seasons. A shootout win is recorded as the
tied player-stat goals plus `shootout_winner_is_home`: the scores page and team GF/GA
count one extra goal for the winner, and no player is credited with it. Tests live in
`leagues/tests_matchup_admin.py` and `leagues/test_results.py`.

### Record format (`team_record` in `leagues/templatetags/helpers.py`)

A record is always written W-OTW-L-OTL for seasons from 2022 on (W-L-T before), the same
left-to-right order as the standings table columns. Every template and admin page goes
through `team_record`; never hand-roll the format. Tests live in `leagues/test_templatetags.py`.

### Draft signups: who goes straight in (`leagues/signups.py`)

The public signup form trusts an email address, never a name (names are on the public
stats pages). An email on an approved earlier signup or on a `Player` record is saved
with `is_approved=True`. Any other email is saved with `is_approved=False`: it stays off
the draft board, the public count, the draft pool and next season's invite list until the
commissioner clicks Approve on the admin home page. Every query that feeds the draft goes
through `approved()`. The form's spam checks ask nothing of the player: a hidden field, a
signed time stamp, no web links, and per-visitor hourly limits. The returning-player
lookup must never send the full phone number or the email on file to the browser. Tests
live in `leagues/test_draft.py`; they run with `SIGNUP_BOT_CHECKS=False` except
`SignupSpamCheckTests`.

### Which season is current (`leagues/seasons.py`)

Nothing reads `Season.is_current_season` any more. A division's current season is the
oldest season that still has an unplayed, uncancelled game in it (so a rain-delayed
championship keeps its season current), otherwise the newest season it has played in.
`active_season_ids()` adds any newer season that already has teams or games, for admin
filters. Tests live in `leagues/test_seasons.py`.

### Teams carry their division and season (`MatchUp.clean()`)

A game's week must agree with its teams' division and season. The check runs for new or
re-pointed games and for any game in an active season; historical mismatches (Monday A/B
before the 2022 split, a few Sunday crossover games) are left alone. The matchup page shows
a banner with a one-click "move to the right division" fix when it finds one.

### Score aggregation (`core/views/schedule.py` — `add_goals_for_matchups`)

Goals are annotated from `Stat` rows joined via the home/away team FK.
Tests live in `core/tests/test_schedule_views.py`.

---

## User-friendly and intuitive design — required for all enhancements

Every feature and UI change must be immediately understandable to a non-technical user with no training. Clarity and simplicity are non-negotiable.

- **Zero learning curve**: users should know what to do without instructions. Use plain, familiar language for labels and actions (e.g. "View Draft Board" not "Open Session").
- **Progressive disclosure**: show the most important information first; hide advanced or rarely-needed controls until needed. Don't crowd the primary UI with edge-case options.
- **Consistent patterns**: match the visual language and interaction patterns already used on the site. New UI elements should feel like they belong.
- **Clear feedback**: every user action must produce visible feedback — button states, success/error messages, loading indicators where appropriate.
- **Accessible defaults**: meaningful contrast ratios, readable font sizes (≥ 14px body copy), and clear focus states for keyboard navigation.

---

## Mobile-friendly UI — required for all changes

Every UI change must work well on both desktop and mobile devices. This is not optional polish — it is a hard requirement for all templates, pages, and interactive features.

- Use responsive layouts (flexbox/CSS grid) that reflow naturally at narrow widths.
- Touch targets (buttons, links) must be at least 44px tall on mobile.
- Text must be readable without zooming (minimum ~14px font size in body copy).
- Avoid fixed widths that overflow on small screens; use `min-width` with `overflow: auto` for tables/grids that cannot reflow.
- Test at ≤ 600px viewport width for phone-sized screens and at ≥ 1024px for desktop.
- Use `@media (max-width: 767px)` as the primary breakpoint for mobile overrides.

---

## Terminology — street hockey (a.k.a. ball hockey)

DC Street Hockey is a **street hockey** league — also called **ball hockey**. It shares the same positions and rules as ice hockey, but it is neither ice hockey nor floor hockey: players run instead of skate, and a ball is used instead of a puck. Never call the sport "ice hockey" or "floor hockey". Use the correct vocabulary everywhere: code, comments, templates, and test fixtures.

| Never use | Use instead |
| --- | --- |
| skater | player, or their specific position |
| skating | running |
| field player | player, non-goalie, or their specific position |
| floor hockey / ice hockey | street hockey, or ball hockey |

Acceptable position terms: **player** (generic), **center**, **wing**, **defense**, **goalie**, **forward** (center or wing). When the distinction matters, prefer the specific position.

This applies to:

- Python docstrings and inline comments
- Template copy visible to users
- Test fixture names and test method names (e.g. `_player()`, not `_skater()`)

---

## Environment variables and credentials

- **`RENDER_EXTERNAL_DATABASE_URL`** — production Postgres connection string, already exported in `~/.zshrc`. Use this directly; do not ask the user to fetch it from the Render dashboard.
- **`RENDER_API_KEY`** and **`RENDER_POSTGRES_ID`** — also in `~/.zshrc` and `.env`.
- **Python / venv** — the project venv is at `venv/bin/python`. Git commits require `PATH="$(pwd)/venv/bin:$PATH"` so pre-commit hooks can find `python`.
- **Local DB** — `DB_NAME=dcstreethockey`, `DB_USER=dcstreethockey`, `DB_PASSWORD=dcstreethockey` (in `.env`).
- **`GOALIE_CZAR_NAME`** / **`GOALIE_CZAR_EMAIL`** — the league's goalie coordinator, shown on the Goalie Status Board and captain pages. When the email is set, new "Sub Needed" reports are emailed there. Defaults: name "John Romps", no email.
- **`DRAFT_SIGNUP_NOTIFY_EMAIL`** — where "a new player is waiting for approval" emails go (the Wednesday Draft commissioner). Blank by default, which sends nothing; the admin home page lists who is waiting either way. At most one email every 15 minutes.
- **Outgoing email** is off until `EMAIL_HOST` is set on Render (then SMTP with `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, optional `EMAIL_PORT` and `DEFAULT_FROM_EMAIL`). For Gmail: `smtp.gmail.com` and an app password. Sends are fail-silent with a 5-second timeout, so a dead mail server never breaks a page. The goalie coordinator notification and the new draft signup notification are the only things that send.

### Pushing local → production

**This is destructive and rare.** Use only when you intentionally want to overwrite production data (e.g. after a data migration or seeding exercise that you fully tested locally).

```bash
./scripts/push_local_to_render.sh --confirm
```

The script requires `--confirm` AND an interactive confirmation phrase. **Never run the underlying `psql` commands directly** — always go through this script so the safeguards are enforced.

### Pulling production → local

This happens automatically at the start of each Claude Code session (at most once per 24 hours via the `UserPromptSubmit` hook). To trigger it manually:

```bash
db_migration_scripts/sync_render_to_local.sh
```

---

## Committing changes

Only run the `/commit` skill when the user explicitly asks to commit or push changes. Do not commit automatically after completing a feature or fix.

---

## Common gotchas

- `Team` requires `team_color` and `is_active` — both have no default in the model, so always supply them in test fixtures.
- `Roster.save()` calls `full_clean()`, which enforces the one-primary-goalie-per-team constraint. Creating a second `is_primary_goalie=True` roster entry for the same team will raise `ValidationError`.
- `MatchUp.clean()` rejects `goalie_status=2` (Sub Needed) when an explicit goalie is set. The view handles this by nulling out the goalie before saving.
- Never give a model field choices or a default computed from today's date when the code loads (a list or a number): the migration state then changes on its own at New Year and `makemigrations --check` fails CI, which stops Render deploying. Pass a function, as `Season.year` does with `year_choices` and `current_year`.
- Division integers map to display names: 1=Sunday D1, 2=Sunday D2, 3=Wednesday Draft, 4=Monday A, 5=Monday B.
