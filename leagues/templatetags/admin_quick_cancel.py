import logging
from collections import defaultdict
from datetime import date, timedelta

from django import template
from django.db.models import Count, F, Q, Sum
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import urlencode

from leagues import signups as signup_tools
from leagues.models import (
    Division,
    DraftSession,
    MatchUp,
    Season,
    SeasonSignup,
    Stat,
    Team,
    Team_Stat,
    Week,
)
from leagues.results import game_result, standings_from_games
from leagues.seasons import active_season_ids
from leagues.templatetags.helpers import team_record

register = template.Library()
logger = logging.getLogger(__name__)

# Present in the page only when a dashboard section failed to load. The smoke
# tests and scripts/smoke_crawl.py look for it, so a broken section still
# fails CI even though the page itself now returns 200.
SECTION_ERROR_MARKER = "dashboard-section-error"


def _render_section(template_name, build, context, title):
    """Render one section of the admin home page, and never let it take the
    page down.

    The home page is the only way into the rest of the admin, and its
    sections read whatever the schedule holds that week. One row in a shape
    nobody expected used to return a 500 for the whole page, locking the
    admin out of the screens needed to fix that row. A section that fails
    now logs its traceback and shows a short notice in its place.
    """
    try:
        return render_to_string(template_name, build(context))
    except Exception:
        logger.exception("Admin home page section %r failed to load", title)
        return format_html(
            '<div class="module {}" style="margin-bottom:20px;">'
            "<h2>{}</h2>"
            '<p style="padding:12px;margin:0;font-size:14px;line-height:1.5;'
            'color:#7f1d1d;background:#fce4e4;">'
            "This section couldn\u2019t load. Everything else in the admin "
            "still works: use <strong>All models</strong> below.</p></div>",
            SECTION_ERROR_MARKER,
            title,
        )


def _division_order(division):
    """Sort key for a week's division; a week filed without one goes last."""
    return division.division if division and division.division else 99


@register.simple_tag(takes_context=True, name="quick_cancel_widget")
def _quick_cancel_widget_tag(context):
    return _render_section(
        "admin/quick_cancel_widget.html",
        quick_cancel_widget,
        context,
        "Quick Game Cancellation",
    )


@register.simple_tag(takes_context=True, name="stats_entry_widget")
def _stats_entry_widget_tag(context):
    return _render_section(
        "admin/stats_entry_widget.html", stats_entry_widget, context, "Enter Stats"
    )


@register.simple_tag(takes_context=True, name="draft_signups_widget")
def _draft_signups_widget_tag(context):
    return _render_section(
        "admin/draft_signups_widget.html",
        draft_signups_widget,
        context,
        "Wednesday Draft Signups",
    )


def draft_signups_widget(context=None):
    """Where Wednesday Draft signups stand, with the one button that fits.

    state is one of:
      "open"      a signup form is live: counts, copy link, close
      "closed"    signups were closed before the draft: reopen
      "drafting"  the latest draft has started but isn't finalized
      "offer"     nothing in progress: open signups for the next season
      None        the user can't manage drafts, so the section is hidden
    """
    context = context or {}
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is not None and not user.has_perm("leagues.change_draftsession"):
        return {"state": None}

    sessions = DraftSession.objects.select_related("season").order_by(
        "-season__year", "-season__season_type"
    )
    session = sessions.filter(signups_open=True).first()
    if session is None:
        latest = sessions.first()
        if latest is None or latest.finalized_at:
            return {
                "state": "offer",
                "start_url": reverse("admin:leagues_draftsession_start_signups"),
            }
        session = latest

    if session.signups_open:
        state = "open"
    elif session.state == DraftSession.STATE_SETUP:
        state = "closed"
    else:
        state = "drafting"

    season = session.season
    path = signup_tools.signup_path(season)
    return {
        "state": state,
        "season_label": signup_tools.season_label(season),
        "signup_count": signup_tools.approved(season.signups).count(),
        "goalie_count": signup_tools.approved(season.signups)
        .filter(primary_position=SeasonSignup.POSITION_GOALIE)
        .count(),
        **_waiting_signups(season),
        "signup_url": request.build_absolute_uri(path) if request else path,
        "signups_url": "{}?season__id__exact={}".format(
            reverse("admin:leagues_seasonsignup_changelist"), season.pk
        ),
        "session_url": reverse("admin:leagues_draftsession_change", args=[session.pk]),
        "open_url": reverse(
            "admin:leagues_draftsession_open_signups", args=[session.pk]
        ),
        "close_url": reverse(
            "admin:leagues_draftsession_close_signups", args=[session.pk]
        ),
        "next_url": reverse("admin:index"),
        "copy_script_url": static("admin/js/copy_emails.js"),
        "csrf_token": context.get("csrf_token", ""),
    }


# How many waiting signups the home page lists before pointing at the full
# list. A burst of junk must not turn the home page into a wall of rows.
WAITING_SIGNUPS_SHOWN = 8


def _waiting_signups(season):
    """New players waiting for the commissioner's approval, oldest first."""
    waiting = signup_tools.pending(season.signups).select_related("linked_player")
    count = waiting.count()
    rows = []
    for signup in waiting.order_by("submitted_at", "pk")[:WAITING_SIGNUPS_SHOWN]:
        rows.append(
            {
                "name": signup.full_name,
                "email": signup.email,
                "position": signup.get_primary_position_display(),
                # The form matched the name to a player, but the email is one
                # we've never seen. Worth a glance: names are public.
                "matched_player": signup.linked_player,
                "approve_url": reverse(
                    "admin:leagues_seasonsignup_approve", args=[signup.pk]
                ),
                "remove_url": reverse(
                    "admin:leagues_seasonsignup_remove_waiting", args=[signup.pk]
                ),
            }
        )
    return {
        "waiting": rows,
        "waiting_count": count,
        "waiting_more": max(count - len(rows), 0),
        "waiting_url": "{}?season__id__exact={}&is_approved__exact=0".format(
            reverse("admin:leagues_seasonsignup_changelist"), season.pk
        ),
    }


def quick_cancel_widget(context):
    today = date.today()
    cutoff = today + timedelta(days=7)

    upcoming_weeks = (
        Week.objects.filter(date__range=(today, cutoff))
        .select_related("division", "season")
        .order_by("date", "division__division", "pk")
    )

    # De-duplicate overlapping seasons: keep highest-pk week per (date, division).
    date_buckets = defaultdict(dict)  # {date: {division_id: week}}
    for week in upcoming_weeks:
        date_buckets[week.date][week.division_id] = week

    week_ids = [w.pk for d in date_buckets.values() for w in d.values()]
    matchups_by_week = defaultdict(list)
    for m in (
        MatchUp.objects.filter(week_id__in=week_ids, week__date__range=(today, cutoff))
        .select_related("hometeam", "awayteam")
        .order_by("time")
    ):
        matchups_by_week[m.week_id].append(m)

    grouped = {}
    for week_date in sorted(date_buckets.keys()):
        division_weeks = list(date_buckets[week_date].values())
        division_weeks.sort(key=lambda w: _division_order(w.division))
        week_data = []
        for week in division_weeks:
            games = matchups_by_week[week.pk]
            all_c = all(g.is_cancelled for g in games) if games else week.is_cancelled
            any_c = any(g.is_cancelled for g in games) if games else week.is_cancelled
            week_data.append(
                {
                    "week": week,
                    "games": games,
                    "all_cancelled": all_c,
                    "any_cancelled": any_c,
                    "some_cancelled": any_c and not all_c,
                }
            )
        grouped[week_date] = {
            "divisions": week_data,
            "all_cancelled": all(d["all_cancelled"] for d in week_data),
            "any_cancelled": any(d["any_cancelled"] for d in week_data),
        }

    return {
        "grouped_weeks": grouped,
        "today": today,
        "csrf_token": (context or {}).get("csrf_token"),
    }


def _attach_actions(matchup):
    """Links for a game that wasn't played or still needs its stats: cancel
    it on the spot (rain) or jump to the schedule manager to move it."""
    matchup.cancel_url = reverse(
        "admin:leagues_matchup_quick_cancel", args=[matchup.pk]
    )
    matchup.reschedule_url = (
        reverse("admin:leagues_matchup_schedule_manager")
        + "?"
        + urlencode(
            {
                "division_id": matchup.week.division_id or "",
                "filter_date": matchup.week.date.isoformat(),
            }
        )
    )


def _older_games_needing_attention(today, since):
    """Regular-season games older than the recent window, in a season still
    being played, that have no stats or an undecided result. They stay here
    until stats are entered, the game is cancelled, or it is rescheduled, so
    a forgotten scoresheet can't quietly drop out of the standings."""
    games = list(
        MatchUp.objects.filter(
            week__date__lt=since,
            week__season_id__in=active_season_ids(today=today),
            is_cancelled=False,
            is_postseason=False,
            week__is_cancelled=False,
        )
        .select_related("hometeam", "awayteam", "week__division", "week__season")
        .annotate(stat_count=Count("stat"))
        .order_by("week__date", "week__division__division", "time")
    )
    flagged = []
    with_stats = [g for g in games if g.stat_count]
    goals = {}
    if with_stats:
        for row in (
            Stat.objects.filter(matchup_id__in=[g.pk for g in with_stats])
            .values("matchup_id", "team_id")
            .annotate(total=Sum("goals"))
        ):
            goals[(row["matchup_id"], row["team_id"])] = row["total"] or 0
    for game in games:
        if game.stat_count == 0:
            game.reason = "No stats entered"
        elif standings_from_games(game.week.season):
            home = goals.get((game.pk, game.hometeam_id), 0)
            away = goals.get((game.pk, game.awayteam_id), 0)
            if game_result(game, home, away) is not None:
                continue
            game.reason = "Tied score, no shootout winner picked"
        else:
            continue
        _attach_actions(game)
        flagged.append(game)
    return flagged


def _records_behind_scores(today):
    """Teams in a hand-kept season still being played whose typed-in record
    counts fewer games than have scores entered.

    In a hand-kept season the W / OTW / L / OTL totals are typed on each
    game while goals for and against are summed from the player stats, so
    one forgotten Game Outcome leaves a team's record short of its scores
    for good: the standings show a game fewer than the scores page, and the
    recent-games list above stops flagging it after a week. Each entry here
    names the team, its record, the counts, and links to the team's latest
    game, where the season totals are typed in.
    """
    seasons = Season.objects.filter(
        pk__in=active_season_ids(today=today), standings_from_games=False
    )
    season_ids = [season.pk for season in seasons]
    if not season_ids:
        return []
    game_filter = Q(
        matchup__week__season_id__in=season_ids,
        matchup__week__date__lte=today,
        matchup__is_cancelled=False,
        matchup__is_postseason=False,
        matchup__week__is_cancelled=False,
    )
    with_scores = {
        (
            row["team_id"],
            row["matchup__week__division_id"],
            row["matchup__week__season_id"],
        ): row["games"]
        for row in Stat.objects.filter(game_filter)
        .values("team_id", "matchup__week__division_id", "matchup__week__season_id")
        .annotate(games=Count("matchup_id", distinct=True))
    }
    if not with_scores:
        return []
    records = {
        (row.team_id, row.division_id, row.season_id): row
        for row in Team_Stat.objects.filter(
            season_id__in=season_ids, team_id__in={k[0] for k in with_scores}
        )
    }
    teams = Team.objects.in_bulk({key[0] for key in with_scores})
    divisions = Division.objects.in_bulk({key[1] for key in with_scores})
    seasons_by_id = {season.pk: season for season in seasons}

    behind = []
    for key, games in with_scores.items():
        team_id, division_id, season_id = key
        row = records.get(key)
        gp = row.win + row.otw + row.loss + row.otl + row.tie if row else 0
        if gp >= games or team_id not in teams:
            continue
        season = seasons_by_id.get(season_id)
        if season is None:
            continue
        latest_game_id = (
            MatchUp.objects.filter(
                Q(hometeam_id=team_id) | Q(awayteam_id=team_id),
                week__season_id=season_id,
                week__division_id=division_id,
                week__date__lte=today,
                is_cancelled=False,
                is_postseason=False,
                stat__isnull=False,
            )
            .order_by("-week__date", "-time")
            .values_list("pk", flat=True)
            .first()
        )
        if latest_game_id is None:
            # A stat credited to a team that isn't one of the two playing
            # (a sub filed under their own team, say). That is not a missing
            # result for that team, and there is no game of theirs to fix.
            continue
        behind.append(
            {
                "team": teams[team_id],
                "division": divisions.get(division_id),
                "season": season,
                "record": (
                    team_record(
                        season.year,
                        row.win,
                        row.loss,
                        otw=row.otw,
                        otl=row.otl,
                        ties=row.tie,
                    )
                    if row
                    else team_record(season.year, 0, 0)
                ),
                "games_played": gp,
                "games_with_scores": games,
                "missing": games - gp,
                "fix_url": reverse(
                    "admin:leagues_matchup_change", args=[latest_game_id]
                ),
                "switch_url": reverse(
                    "admin:leagues_season_switch_to_computed", args=[season.pk]
                ),
            }
        )
    behind.sort(
        key=lambda entry: (
            entry["division"].division if entry["division"] else 0,
            entry["team"].team_name.lower(),
        )
    )
    return behind


def stats_entry_widget(context=None):
    today = date.today()
    since = today - timedelta(days=7)

    matchups = list(
        MatchUp.objects.filter(
            week__date__range=(since, today),
            is_cancelled=False,
            week__is_cancelled=False,
        )
        .select_related("hometeam", "awayteam", "week__division", "week__season")
        .annotate(stat_count=Count("stat"))
        .order_by("week__date", "week__division__division", "time")
    )
    for m in matchups:
        _attach_actions(m)

    # Bulk-compute outcome status for all matchups in two queries.
    #
    # outcome_missing = True when a matchup has Stat rows (the score is visible)
    # but the team's Team_Stat games-played count (W+OTW+L+OTL+T) is lower than
    # the number of matchups this season that have Stat rows — meaning at least
    # one game's result wasn't recorded in the Game Outcome section.
    if matchups:
        team_ids = set()
        div_ids = set()
        season_ids = set()
        for m in matchups:
            team_ids.update([m.hometeam_id, m.awayteam_id])
            div_ids.add(m.week.division_id)
            season_ids.add(m.week.season_id)

        # Count distinct matchups-with-stats per (team, division, season) — season-wide.
        # Exclude postseason: playoff games don't write Team_Stat, so counting
        # them here would make games-with-stats exceed Team_Stat games-played and
        # wrongly flag the team's games as "Outcome Needed".
        stat_game_counts = {
            (
                row["team_id"],
                row["matchup__week__division_id"],
                row["matchup__week__season_id"],
            ): row["game_count"]
            for row in Stat.objects.filter(
                matchup__week__date__lte=today,
                matchup__week__season_id__in=season_ids,
                matchup__week__division_id__in=div_ids,
                matchup__is_cancelled=False,
                team_id__in=team_ids,
            )
            .exclude(matchup__is_postseason=True)
            .values(
                "team_id",
                "matchup__week__division_id",
                "matchup__week__season_id",
            )
            .annotate(game_count=Count("matchup_id", distinct=True))
        }

        # Team_Stat games played (W+OTW+L+OTL+T) per (team, division, season)
        ts_gp = {
            (row["team_id"], row["division_id"], row["season_id"]): row["gp"]
            for row in Team_Stat.objects.filter(
                team_id__in=team_ids,
                division_id__in=div_ids,
                season_id__in=season_ids,
            )
            .annotate(gp=F("win") + F("otw") + F("loss") + F("otl") + F("tie"))
            .values("team_id", "division_id", "season_id", "gp")
        }

        # Per-game goals and goals-against per team, for the goalie-stats check.
        # A goalie's performance is a Stat row with goals_against; if a team
        # conceded goals (opponent scored) but no goals_against is recorded for
        # that team in the game, the goalie's stats were forgotten.
        gf_ga_by_matchup_team = {
            (row["matchup_id"], row["team_id"]): (
                row["g"] or 0,
                row["ga"] or 0,
            )
            for row in Stat.objects.filter(matchup_id__in=[m.pk for m in matchups])
            .values("matchup_id", "team_id")
            .annotate(g=Sum("goals"), ga=Sum("goals_against"))
        }

        for m in matchups:
            m.is_playoff = m.is_postseason
            if m.stat_count == 0:
                m.outcome_missing = False
                m.goalie_missing = False
                continue

            # Goalie-stats check applies to every game with stats, playoffs
            # included (playoff goalie stats feed the postseason GAA scope).
            home_gf, home_ga = gf_ga_by_matchup_team.get((m.pk, m.hometeam_id), (0, 0))
            away_gf, away_ga = gf_ga_by_matchup_team.get((m.pk, m.awayteam_id), (0, 0))
            # Home conceded the away team's goals (and vice versa).
            home_goalie_missing = away_gf > 0 and home_ga == 0
            away_goalie_missing = home_gf > 0 and away_ga == 0
            m.goalie_missing = home_goalie_missing or away_goalie_missing

            # Playoff games have no standings outcome to record.
            if m.is_postseason:
                m.outcome_missing = False
                continue
            if standings_from_games(m.week.season):
                m.outcome_missing = game_result(m, home_gf, away_gf) is None
                continue
            key_home = (m.hometeam_id, m.week.division_id, m.week.season_id)
            key_away = (m.awayteam_id, m.week.division_id, m.week.season_id)
            home_gp = ts_gp.get(key_home, 0)
            away_gp = ts_gp.get(key_away, 0)
            home_stat_games = stat_game_counts.get(key_home, 0)
            away_stat_games = stat_game_counts.get(key_away, 0)
            m.outcome_missing = home_gp < home_stat_games or away_gp < away_stat_games
    else:
        for m in matchups:
            m.is_playoff = m.is_postseason
            m.outcome_missing = False
            m.goalie_missing = False

    # Group by date, then by division
    date_buckets = defaultdict(lambda: defaultdict(list))
    for m in matchups:
        date_buckets[m.week.date][m.week.division].append(m)

    grouped = {}
    for game_date in sorted(date_buckets.keys(), reverse=True):
        divisions = []
        for division, games in sorted(
            date_buckets[game_date].items(), key=lambda x: _division_order(x[0])
        ):
            divisions.append(
                {
                    "division": division,
                    "games": games,
                    "all_entered": all(g.stat_count > 0 for g in games),
                    "any_missing": any(g.stat_count == 0 for g in games),
                    "outcome_needed": any(g.outcome_missing for g in games),
                    "goalie_needed": any(
                        getattr(g, "goalie_missing", False) for g in games
                    ),
                }
            )
        grouped[game_date] = {
            "divisions": divisions,
            "all_entered": all(d["all_entered"] for d in divisions),
        }

    records_behind = _records_behind_scores(today)
    # Each hand-kept season with a record behind, once, so the hint can
    # offer the lasting fix: records that come from the games.
    switchable = {}
    for row in records_behind:
        switchable.setdefault(row["season"].pk, row)
    return {
        "grouped_games": grouped,
        "older_games": _older_games_needing_attention(today, since),
        "records_behind": records_behind,
        "records_behind_seasons": [
            {"season": row["season"], "switch_url": row["switch_url"]}
            for row in switchable.values()
        ],
        "today": today,
        "csrf_token": (context or {}).get("csrf_token"),
    }
