"""
Views for the Wednesday Draft League signup and real-time draft board.
"""

import csv
import io
import random

from django.conf import settings
from django.db.models import Case, Count, Exists, OuterRef, Q, Sum, Value, When
from django.http import HttpResponse, JsonResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import signups as signup_tools
from .signups import (
    approved,
    has_wednesday_history,
    is_known_email,
    masked_phone,
    previous_signup_for_email,
    season_label,
)

from .models import (
    DraftPick,
    DraftRound,
    DraftSession,
    DraftTeam,
    Division,
    MatchUp,
    Player,
    Roster,
    Season,
    SeasonSignup,
    Stat,
    Team,
    Team_Stat,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_wednesday_stats(player):
    """
    Return career Wednesday Draft League stats for a linked Player.
    Non-goalies:  per-season averages for goals, assists, points.
    Goalies:  GAA (goals against per game played).
    New players (no recorded stats): is_new=True, all averages zero.
    Also returns adp: average round drafted across all past sessions (None if no history).
    """
    if player is None:
        return None

    WED_DIVISION = 3  # "Wednesday Draft League" in Division.DIVISION_TYPE

    qs = Stat.objects.filter(
        player=player,
        team__division__division=WED_DIVISION,
    )

    seasons_played = qs.values("team__season").distinct().count()

    # Average draft round across all past sessions this player appeared in
    past_picks = list(
        DraftPick.objects.filter(signup__linked_player=player).values_list(
            "round_number", flat=True
        )
    )
    adp_count = len(past_picks)
    adp = round(sum(past_picks) / adp_count, 1) if adp_count else None

    if seasons_played == 0:
        return {
            "is_new": True,
            "seasons": 0,
            "goals_per_season": 0,
            "assists_per_season": 0,
            "points_per_season": 0,
            "gaa": None,
            "adp": adp,
            "adp_count": adp_count,
        }

    agg = qs.aggregate(
        goals=Sum("goals"),
        assists=Sum("assists"),
    )

    goals = agg["goals"] or 0
    assists = agg["assists"] or 0
    points = goals + assists

    def per_season(n):
        return round(n / seasons_played, 1)

    # GAA: only count stats from teams where this player was rostered as goalie.
    # Players like Ryan Jacob who played many seasons as a non-goalie before switching
    # would otherwise have their goals_against diluted across all their seasons' games.
    goalie_qs = qs.filter(
        Exists(
            Roster.objects.filter(
                player=player,
                team_id=OuterRef("team_id"),
                position1=4,
                is_substitute=False,
            )
        )
    )
    goalie_agg = goalie_qs.aggregate(
        goals_against=Sum("goals_against"),
        goalie_games=Count("matchup", distinct=True),
    )
    goals_against = goalie_agg["goals_against"] or 0
    # Production data: each Stat row has a real MatchUp FK → count distinct matchups.
    # Seed / legacy data: matchup=None (season-total rows) → fall back to row count so
    # GAA is still calculable (each row represents one game in that case).
    goalie_games = goalie_agg["goalie_games"] or goalie_qs.count()
    # goalie_games > 0 is the correct guard; a shutout goalie has valid GAA of 0.00
    gaa = round(goals_against / goalie_games, 2) if goalie_games > 0 else None

    return {
        "is_new": False,
        "seasons": seasons_played,
        "goals_per_season": per_season(goals),
        "assists_per_season": per_season(assists),
        "points_per_season": per_season(points),
        "gaa": gaa,
        "adp": adp,
        "adp_count": adp_count,
    }


def _batch_wednesday_stats(player_ids):
    """
    Batch version of _get_wednesday_stats.
    Returns {player_id: stats_dict} for all given player IDs in 3 queries,
    regardless of how many players are passed.
    """
    player_ids = [p for p in player_ids if p is not None]
    if not player_ids:
        return {}

    WED_DIVISION = 3

    # Query 1: per-player season counts + aggregated scoring stats + row count fallback
    agg_rows = {
        row["player_id"]: row
        for row in Stat.objects.filter(
            player_id__in=player_ids,
            team__division__division=WED_DIVISION,
        )
        .values("player_id")
        .annotate(
            seasons=Count("team__season", distinct=True),
            goals=Sum("goals"),
            assists=Sum("assists"),
            stat_rows=Count("id"),
        )
    }

    # Query 2: ADP — average round drafted across all past sessions
    adp_raw: dict = {}
    for pid, rnd in DraftPick.objects.filter(
        signup__linked_player_id__in=player_ids
    ).values_list("signup__linked_player_id", "round_number"):
        adp_raw.setdefault(pid, []).append(rnd)

    # Query 3: GAA — only count stats from teams where the player was rostered as
    # goalie. Players who played many seasons as a non-goalie before switching would
    # otherwise have their goals_against diluted across all their seasons' games.
    _goalie_roster = Roster.objects.filter(
        player_id=OuterRef("player_id"),
        team_id=OuterRef("team_id"),
        position1=4,
        is_substitute=False,
    )
    goalie_agg_rows = {
        row["player_id"]: row
        for row in Stat.objects.filter(
            player_id__in=player_ids,
            team__division__division=WED_DIVISION,
        )
        .filter(Exists(_goalie_roster))
        .values("player_id")
        .annotate(
            goals_against=Sum("goals_against"),
            goalie_games=Count("matchup", distinct=True),
            goalie_rows=Count("id"),
        )
    }

    result = {}
    for pid in player_ids:
        past_picks = adp_raw.get(pid, [])
        adp_count = len(past_picks)
        adp = round(sum(past_picks) / adp_count, 1) if adp_count else None

        agg = agg_rows.get(pid)
        if not agg or not agg["seasons"]:
            result[pid] = {
                "is_new": True,
                "seasons": 0,
                "goals_per_season": 0,
                "assists_per_season": 0,
                "points_per_season": 0,
                "gaa": None,
                "adp": adp,
                "adp_count": adp_count,
            }
            continue

        seasons = agg["seasons"]
        goals = agg["goals"] or 0
        assists = agg["assists"] or 0
        points = goals + assists

        goalie_agg = goalie_agg_rows.get(pid)
        if goalie_agg:
            goals_against = goalie_agg["goals_against"] or 0
            # Prefer distinct matchup count; fall back to row count for legacy seed data
            goalie_games = goalie_agg["goalie_games"] or goalie_agg["goalie_rows"] or 0
            gaa = round(goals_against / goalie_games, 2) if goalie_games > 0 else None
        else:
            gaa = None

        def per_season(n, s=seasons):
            return round(n / s, 1)

        result[pid] = {
            "is_new": False,
            "seasons": seasons,
            "goals_per_season": per_season(goals),
            "assists_per_season": per_season(assists),
            "points_per_season": per_season(points),
            "gaa": gaa,
            "adp": adp,
            "adp_count": adp_count,
        }
    return result


def _draft_advisory(session):
    """
    Compute roster-balance advisory for the commissioner.

    Returns a dict with:
      total_signups  – all SeasonSignup rows for this season
      current_slots  – num_teams × num_rounds (how many players will be drafted)
      surplus        – current_slots − total_signups
                       positive → empty draft slots at end
                       negative → players left undrafted
      recommended_rounds – ceil(total_signups / num_teams)
      is_even        – True when total_signups divides evenly across teams
      leftover_teams – how many teams get one extra player when not even
    """
    num_teams = session.num_teams or 1
    total_signups = approved(session.season.signups).count()
    current_slots = session.num_teams * session.num_rounds
    surplus = current_slots - total_signups
    recommended_rounds = (
        (total_signups + num_teams - 1) // num_teams if num_teams else 0
    )
    leftover_teams = total_signups % num_teams if num_teams else 0
    return {
        "total_signups": total_signups,
        "num_teams": session.num_teams,
        "num_rounds": session.num_rounds,
        "current_slots": current_slots,
        "surplus": surplus,
        "recommended_rounds": recommended_rounds,
        "is_even": leftover_teams == 0,
        "leftover_teams": leftover_teams,
        "players_per_team_min": total_signups // num_teams if num_teams else 0,
        "players_per_team_max": recommended_rounds,
    }


def _draft_completion_warnings(session):
    """
    Return a list of warning dicts for a completed (or near-complete) draft.
    Covers: undrafted players, teams with no goalie, teams with small
    rosters, and uneven roster sizes (spread of 2+ players between teams).
    """
    warnings = []

    drafted_ids = set(session.picks.values_list("signup_id", flat=True))

    # Undrafted players
    undrafted = list(
        approved(session.season.signups)
        .exclude(pk__in=drafted_ids)
        .values("pk", "first_name", "last_name")
    )
    if undrafted:
        count = len(undrafted)
        names = [f"{s['first_name']} {s['last_name']}" for s in undrafted[:5]]
        name_list = ", ".join(names)
        if count > 5:
            name_list += f" +{count - 5} more"
        warnings.append(
            {
                "type": "undrafted_players",
                "message": f"{count} player{'s' if count != 1 else ''} not drafted: {name_list}",
                "count": count,
            }
        )

    # Teams without a goalie, teams with small rosters, and uneven rosters
    MIN_ROSTER = 8
    teams = list(
        session.teams.select_related("captain").prefetch_related("draft_picks__signup")
    )
    no_goalie_teams = []
    small_teams = []
    roster_sizes = {}
    for team in teams:
        has_goalie = team.captain.is_goalie
        pick_list = list(team.draft_picks.all())
        for pick in pick_list:
            if pick.signup.is_goalie:
                has_goalie = True
        if not has_goalie:
            no_goalie_teams.append(team.team_name)
        if len(pick_list) < MIN_ROSTER:
            small_teams.append((team.team_name, len(pick_list)))
        roster_sizes[team.team_name] = len(pick_list)

    if no_goalie_teams:
        warnings.append(
            {
                "type": "no_goalie_teams",
                "message": f"No goalie on: {', '.join(no_goalie_teams)}",
                "teams": no_goalie_teams,
            }
        )
    if small_teams:
        details = ", ".join(f"{name} ({n})" for name, n in small_teams)
        warnings.append(
            {
                "type": "small_rosters",
                "message": f"Fewer than {MIN_ROSTER} players: {details}",
                "teams": [name for name, _ in small_teams],
            }
        )

    # A normal draft can only leave a spread of 0 or 1 between rosters
    # (when signups don't divide evenly), so 2+ means picks were edited
    # or deleted unevenly.
    if len(roster_sizes) >= 2:
        max_size = max(roster_sizes.values())
        min_size = min(roster_sizes.values())
        if max_size - min_size >= 2:
            details = ", ".join(
                f"{name} ({n})"
                for name, n in sorted(roster_sizes.items(), key=lambda kv: kv[1])
            )
            warnings.append(
                {
                    "type": "roster_imbalance",
                    "message": (
                        f"Uneven rosters — largest has {max_size}, "
                        f"smallest has {min_size}: {details}"
                    ),
                }
            )

    return warnings


def _signup_payload(signup, stats_cache=None):
    """
    Serialise a SeasonSignup to a dict safe for JSON / template context.
    Includes historical stats if a linked_player exists.
    Pass stats_cache (from _batch_wednesday_stats) to avoid per-player queries.
    """
    if stats_cache is not None:
        stats = (
            stats_cache.get(signup.linked_player_id)
            if signup.linked_player_id
            else None
        )
    else:
        stats = _get_wednesday_stats(signup.linked_player)
    return {
        "id": signup.pk,
        "full_name": signup.full_name,
        "first_name": signup.first_name,
        "last_name": signup.last_name,
        "is_goalie": signup.is_goalie,
        "is_returning": signup.is_returning,
        "primary_position": signup.get_primary_position_display(),
        "secondary_position": signup.get_secondary_position_display(),
        "captain_interest": signup.get_captain_interest_display(),
        "stats": stats,
    }


def _session_state_payload(session, stats_cache=None):
    """
    Full snapshot of the current draft state for broadcasting / page load.

    Pass a pre-built stats_cache (from _batch_wednesday_stats) to avoid
    recomputing it when the caller already has one (e.g. the commissioner view).
    """
    teams = list(
        session.teams.select_related("captain", "league_team")
        .prefetch_related("draft_picks__signup")
        .order_by("draft_position", "pk")
    )

    drafted_signup_ids = set(
        DraftPick.objects.filter(session=session).values_list("signup_id", flat=True)
    )

    captain_signup_ids = set(session.teams.values_list("captain_id", flat=True))

    all_signups = list(
        approved(session.season.signups)
        .select_related("linked_player")
        .order_by("last_name")
    )

    if stats_cache is None:
        player_ids = [s.linked_player_id for s in all_signups if s.linked_player_id]
        stats_cache = _batch_wednesday_stats(player_ids)

    available = [
        _signup_payload(s, stats_cache)
        for s in all_signups
        if s.pk not in drafted_signup_ids and s.pk not in captain_signup_ids
    ]

    # Batch-fetch regular-season records for any finalized teams
    league_team_ids = [t.league_team_id for t in teams if t.league_team_id]
    if league_team_ids:
        _team_stats_map = {
            ts.team_id: ts
            for ts in Team_Stat.objects.filter(team_id__in=league_team_ids)
        }
    else:
        _team_stats_map = {}

    teams_data = []
    for team in teams:
        picks_by_round = {}
        # A goalie-captain counts even before their auto-pick round fires.
        has_goalie = team.captain.is_goalie
        for pick in team.draft_picks.all():
            payload = _signup_payload(pick.signup, stats_cache)
            payload["is_captain_pick"] = pick.is_auto_captain
            payload["pick_id"] = pick.pk
            picks_by_round[pick.round_number] = payload
            if payload["is_goalie"]:
                has_goalie = True

        ts = _team_stats_map.get(team.league_team_id) if team.league_team_id else None
        if ts:
            w = ts.win + ts.otw
            l = ts.loss + ts.otl
            record = f"{w}-{l}" + (f"-{ts.tie}" if ts.tie else "")
        else:
            record = None

        teams_data.append(
            {
                "id": team.pk,
                "team_name": team.team_name,
                "display_name": (
                    team.league_team.team_name
                    if team.league_team_id
                    else team.team_name
                ),
                "league_team_id": team.league_team_id,
                "record": record,
                "captain_name": team.captain.full_name,
                "captain_signup_id": team.captain_id,
                "draft_position": team.draft_position,
                "captain_draft_round": team.captain_draft_round,
                "picks": picks_by_round,
                "has_goalie": has_goalie,
            }
        )

    current = session.current_pick
    if current:
        cur_round, cur_pick_idx = current
        order = session.pick_order_for_round(cur_round)
        active_team_pk = order[cur_pick_idx] if cur_pick_idx < len(order) else None
    else:
        cur_round, cur_pick_idx, active_team_pk = None, None, None

    completion_warnings = (
        _draft_completion_warnings(session)
        if session.state == DraftSession.STATE_COMPLETE
        else []
    )

    return {
        "state": session.state,
        "num_teams": session.num_teams,
        "num_rounds": session.num_rounds,
        "teams": teams_data,
        "available_players": available,
        "current_round": cur_round,
        "current_pick_index": cur_pick_idx,
        "active_team_pk": active_team_pk,
        "finalized": session.finalized_at is not None,
        "completion_warnings": completion_warnings,
        "signups_open": session.signups_open,
    }


# ---------------------------------------------------------------------------
# Public signup form
# ---------------------------------------------------------------------------


def _normalize_phone(raw):
    """
    Normalise a user-entered phone number for consistent display and export.

    A 10-digit US number (or 11 digits starting with 1) becomes
    "(202) 555-0143".  Anything else is returned stripped but otherwise
    untouched, so international or extension formats are never mangled.
    Returns ("", None) style: the normalised value, or "" when blank.
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return raw


def _phone_is_valid(raw):
    """True when a phone number has enough digits to be callable."""
    return len("".join(ch for ch in (raw or "") if ch.isdigit())) >= 10


def _email_is_valid(email):
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    try:
        validate_email(email)
    except ValidationError:
        return False
    return len(email) <= 254


def _choice(raw, valid):
    """An integer form value if it is one of the allowed choices, else None."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value in valid else None


def _returning_context(previous, post):
    """What the short "welcome back" form needs to know about a past signup.

    The form is public and anyone can type in someone else's email, so this
    carries what the public draft board already shows (name, positions), the
    shirt size, and the phone number with all but its last four digits
    masked. The full phone number and the email on file are never sent to
    the browser.
    """
    return {
        "full_name": previous.full_name,
        "season_label": season_label(previous.season),
        # The phone box shows "xxx-xxx-0143" until the player types over it.
        "cell_phone": post.get("cell_phone") or masked_phone(previous.cell_phone),
        "tshirt_size": post.get("tshirt_size") or previous.tshirt_size,
        "primary_position": post.get("primary_position")
        or str(previous.primary_position),
        "secondary_position": post.get("secondary_position")
        or str(previous.secondary_position),
    }


def draft_signup(request, season_pk):
    """Public signup form for a Wednesday Draft League season.

    A POST carries a `step`:
      * "lookup": a returning player typed their email. If they signed up
        for an earlier season they get the short form, otherwise the full
        form with a note.
      * "returning": the short form. The name is copied from the earlier
        signup on the server, and so is the phone number unless the
        masked one in the box was typed over.
      * anything else: the full form.
    """
    season = get_object_or_404(Season, pk=season_pk)

    try:
        draft_session = season.draft_session
    except DraftSession.DoesNotExist:
        # A link sent out before the draft was moved to a different season
        # (or one from last season) lands on whichever form is open now.
        open_session = (
            DraftSession.objects.filter(signups_open=True)
            .order_by("-season__year", "-season__season_type")
            .first()
        )
        if open_session is not None:
            return redirect("draft_signup", season_pk=open_session.season_id)
        raise Http404("No active signup for this season.")

    if not draft_session.signups_open:
        return render(
            request,
            "leagues/draft_signup_closed.html",
            {"season": season},
        )

    error = None
    notice = None
    submitted = False
    # True when the signup was saved but is waiting for the commissioner.
    pending_approval = False
    previous = None  # the earlier signup the short form is copying from

    VALID_PRIMARY = {c[0] for c in SeasonSignup.PRIMARY_POSITION_CHOICES}
    VALID_SECONDARY = {c[0] for c in SeasonSignup.SECONDARY_POSITION_CHOICES}
    VALID_CAPTAIN = {c[0] for c in SeasonSignup.CAPTAIN_INTEREST_CHOICES}
    VALID_TSHIRT = {c[0] for c in SeasonSignup.TSHIRT_SIZE_CHOICES}

    post = request.POST if request.method == "POST" else None
    if post is not None and signup_tools.looks_like_a_bot(post):
        # The hidden field was filled in. Answer exactly as if it worked and
        # save nothing, so there is nothing for the bot to adapt to.
        submitted = True
        post = None
    elif post is not None:
        error = signup_tools.timing_error(post)
        if error:
            # Keep a returning player on the short form they were filling in.
            if post.get("step") == "returning":
                previous = previous_signup_for_email(post.get("email", ""), season)
            post = None

    if post is not None:
        step = request.POST.get("step", "")
        email = request.POST.get("email", "").strip()
        already_signed_up = bool(email) and (
            SeasonSignup.objects.filter(season=season, email__iexact=email).exists()
        )
        if step in ("lookup", "returning") and email and not already_signed_up:
            previous = previous_signup_for_email(email, season)

        if step == "lookup":
            if signup_tools.over_limit("lookup", request):
                previous = None
                error = (
                    "Too many lookups from this connection. Please fill out "
                    "the form below instead."
                )
            elif not email:
                error = "Enter your email address so we can find your details."
            elif already_signed_up:
                error = (
                    "You're already signed up for this season with that "
                    "email address."
                )
            else:
                # Every lookup counts, found or not, so the box can't be
                # used to run through a list of email addresses.
                signup_tools.count_against_limit("lookup", request)
                if previous is None:
                    notice = (
                        "We couldn't find an earlier signup with that email. "
                        "Fill out the form below and you're in."
                    )
        else:
            first_name = request.POST.get("first_name", "").strip()
            last_name = request.POST.get("last_name", "").strip()
            cell_phone = request.POST.get("cell_phone", "").strip()
            tshirt_size = request.POST.get("tshirt_size", "").strip()
            notes = request.POST.get("notes", "").strip()
            linked_player = None

            if previous is not None:
                # Short form: the name always comes from the earlier signup.
                # The phone number and shirt size do too, unless the player
                # typed over the masked number or picked a different size.
                first_name = previous.first_name
                last_name = previous.last_name
                on_file = masked_phone(previous.cell_phone)
                if on_file and cell_phone in ("", on_file):
                    cell_phone = previous.cell_phone
                if tshirt_size not in VALID_TSHIRT and previous.tshirt_size:
                    tshirt_size = previous.tshirt_size
                linked_player = previous.linked_player

            primary_position = _choice(
                request.POST.get("primary_position"), VALID_PRIMARY
            )
            secondary_position = _choice(
                request.POST.get("secondary_position"), VALID_SECONDARY
            )
            captain_interest = _choice(
                request.POST.get("captain_interest"), VALID_CAPTAIN
            )

            if signup_tools.over_limit("signup", request):
                error = (
                    "Too many signups from this connection in the last hour. "
                    "Please try again later."
                )
            elif already_signed_up:
                error = "An entry with this email address is already signed up for this season."
            elif not first_name or not last_name:
                error = "First and last name are required."
            elif not email:
                error = "Email is required."
            elif not _email_is_valid(email):
                error = "Please enter a valid email address."
            elif len(first_name) > 30 or len(last_name) > 30:
                error = "Names can be at most 30 characters each."
            elif len(notes) > 500:
                error = "Please keep your notes under 500 characters."
            elif signup_tools.contains_link(first_name, last_name, notes):
                error = "Web links aren't allowed on this form."
            elif not cell_phone:
                error = "Cell phone number is required."
            elif not _phone_is_valid(cell_phone):
                error = "Please enter a valid phone number with at least 10 digits."
            elif tshirt_size not in VALID_TSHIRT:
                error = "Please select a t-shirt size."
            elif primary_position is None:
                error = "Please select a primary position."
            elif secondary_position is None:
                error = "Please select a secondary position."
            elif captain_interest is None:
                error = "Please answer the captain interest question."

            if not error:
                # Try to link to an existing Player record — first by name,
                # then by email as a fallback (handles nicknames like Mike
                # vs. Michael).
                if linked_player is None:
                    linked_player = Player.objects.filter(
                        first_name__iexact=first_name,
                        last_name__iexact=last_name,
                    ).first()
                if linked_player is None:
                    linked_player = Player.objects.filter(email__iexact=email).first()

                # People we know go straight in. An email we have never
                # seen waits for the commissioner, off the public board.
                known = previous is not None or is_known_email(email, season)
                signup = SeasonSignup.objects.create(
                    season=season,
                    is_approved=known,
                    first_name=first_name,
                    last_name=last_name,
                    email=email,
                    cell_phone=_normalize_phone(cell_phone),
                    tshirt_size=tshirt_size,
                    primary_position=primary_position,
                    secondary_position=secondary_position,
                    captain_interest=captain_interest,
                    notes=notes,
                    linked_player=linked_player,
                    # Shown to captains on the draft board. It used to stay
                    # unticked unless someone ran link_draft_players.
                    is_returning=has_wednesday_history(linked_player),
                )
                submitted = True
                signup_tools.count_against_limit("signup", request)
                if known:
                    # Keep anyone already watching the spectator board
                    # (linked from this page) live-updated as signups come in.
                    _broadcast_state_change(draft_session)
                else:
                    pending_approval = True
                    signup_tools.notify_new_signup(
                        signup, request.build_absolute_uri(reverse("admin:index"))
                    )

    # Public tally — no names or contact details, just how full the season is
    signup_count = approved(season.signups).count()
    goalie_count = (
        approved(season.signups)
        .filter(primary_position=SeasonSignup.POSITION_GOALIE)
        .count()
    )

    context = {
        "season": season,
        "submitted": submitted,
        "pending_approval": pending_approval,
        "started_token": signup_tools.new_started_token(),
        "honeypot_field": signup_tools.HONEYPOT_FIELD,
        "started_field": signup_tools.STARTED_FIELD,
        "error": error,
        "notice": notice,
        "returning": (
            _returning_context(previous, request.POST)
            if previous is not None and not submitted
            else None
        ),
        "signup_count": signup_count,
        "goalie_count": goalie_count,
        "primary_position_choices": SeasonSignup.PRIMARY_POSITION_CHOICES,
        "secondary_position_choices": SeasonSignup.SECONDARY_POSITION_CHOICES,
        "captain_interest_choices": SeasonSignup.CAPTAIN_INTEREST_CHOICES,
        "tshirt_size_choices": SeasonSignup.TSHIRT_SIZE_CHOICES,
    }
    return render(request, "leagues/draft_signup.html", context)


# ---------------------------------------------------------------------------
# Spectator draft board (read-only, public)
# ---------------------------------------------------------------------------


def draft_board_spectator(request, session_pk):
    """
    Public read-only view of a draft session.
    Receives live updates via WebSocket — this view just renders the shell.
    """
    session = get_object_or_404(DraftSession, pk=session_pk)

    rounds = list(session.rounds.order_by("round_number"))
    initial_state = _session_state_payload(session)

    champion = _get_session_champion(session)
    context = {
        "session": session,
        "rounds": rounds,
        "initial_state": initial_state,
        "is_captain": False,
        "is_commissioner": False,
        "champion": champion,
        "champion_league_team_id": champion["team"].id if champion else None,
    }
    return render(request, "leagues/draft_board.html", context)


# ---------------------------------------------------------------------------
# Commissioner control view
# ---------------------------------------------------------------------------


def draft_board_commissioner(request, session_pk, token):
    """
    Commissioner's control panel for the draft.
    Full control: advance state, undo last pick, re-randomize rounds.
    """
    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)
    rounds = list(session.rounds.order_by("round_number"))

    # Build stats cache once; share across state payload and all_players
    all_signups = list(
        approved(session.season.signups)
        .select_related("linked_player")
        .order_by("last_name", "first_name")
    )
    stats_cache = _batch_wednesday_stats(
        [s.linked_player_id for s in all_signups if s.linked_player_id]
    )

    initial_state = _session_state_payload(session, stats_cache=stats_cache)
    all_players = [_signup_payload(s, stats_cache) for s in all_signups]
    advisory = _draft_advisory(session)

    champion = _get_session_champion(session)
    context = {
        "session": session,
        "rounds": rounds,
        "initial_state": initial_state,
        "is_captain": False,
        "is_commissioner": True,
        "commissioner_token": str(token),
        "all_players": all_players,
        "advisory": advisory,
        "champion": champion,
        "champion_league_team_id": champion["team"].id if champion else None,
        "dev_mode": settings.DEBUG,
    }
    return render(request, "leagues/draft_board.html", context)


# ---------------------------------------------------------------------------
# Captain pick view
# ---------------------------------------------------------------------------


def draft_board_captain(request, session_pk, token):
    """
    Captain's view — same board as spectator but with pick controls
    when it's this captain's turn.
    """
    team = get_object_or_404(DraftTeam, session_id=session_pk, captain_token=token)
    session = team.session

    rounds = list(session.rounds.order_by("round_number"))
    initial_state = _session_state_payload(session)

    champion = _get_session_champion(session)
    context = {
        "session": session,
        "rounds": rounds,
        "initial_state": initial_state,
        "is_captain": True,
        "is_commissioner": False,
        "captain_team_pk": team.pk,
        "captain_token": str(token),
        "captain_name": team.captain.full_name,
        "champion": champion,
        "champion_league_team_id": champion["team"].id if champion else None,
    }
    return render(request, "leagues/draft_board.html", context)


# ---------------------------------------------------------------------------
# Captain portal — single shareable URL listing all captain links
# ---------------------------------------------------------------------------


def draft_captain_portal(request, session_pk):
    """
    Public page listing every team's captain name and their unique draft-board
    link.  The commissioner shares this one URL with all captains; each captain
    finds their own name and clicks through to their private board.
    """
    session = get_object_or_404(DraftSession, pk=session_pk)
    teams = session.teams.select_related("captain").order_by(
        "draft_position", "captain__last_name"
    )
    return render(
        request,
        "leagues/draft_captain_portal.html",
        {"session": session, "teams": teams},
    )


# ---------------------------------------------------------------------------
# Draw phase: commissioner triggers position reveal
# ---------------------------------------------------------------------------


@require_POST
def draw_positions(request, session_pk, token):
    """
    Assign draft positions randomly (live reveal).
    POST-only; called by the commissioner.

    Accepts setup or draw state — if called from setup it auto-advances,
    removing the need for a separate "Start Draw Phase" button click.
    Also closes signups so no new players can register after the draw.
    """
    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state not in (DraftSession.STATE_SETUP, DraftSession.STATE_DRAW):
        return JsonResponse(
            {"error": "Positions can only be drawn in setup or draw phase."}, status=400
        )

    teams = list(session.teams.select_related("captain").all())
    if not teams:
        return JsonResponse({"error": "No teams configured."}, status=400)

    if session.state == DraftSession.STATE_SETUP:
        session.state = DraftSession.STATE_DRAW
        session.save(update_fields=["state"])

    positions = list(range(1, len(teams) + 1))
    random.shuffle(positions)

    reveal_order = []
    for team, position in zip(teams, positions):
        team.draft_position = position
        team.save(update_fields=["draft_position"])
        reveal_order.append(
            {
                "team_pk": team.pk,
                "team_name": team.team_name,
                "captain_name": team.captain.full_name,
                "position": position,
            }
        )

    # Sort so clients can animate in position order
    reveal_order.sort(key=lambda x: x["position"])

    # Close signups now that the draw has happened
    if session.signups_open:
        session.signups_open = False
        session.save(update_fields=["signups_open"])

    # Broadcast the new DRAW state so all clients update state.state before
    # the overlay animation completes — the commissioner's panel will then
    # correctly render the captain-rounds UI when the overlay is closed.
    _broadcast_state_change(session)

    # Broadcast the reveal order separately so clients can animate the draw.
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync

    channel_layer = get_channel_layer()
    group_name = f"draft_{session_pk}"
    async_to_sync(channel_layer.group_send)(
        group_name,
        {
            "type": "draft.positions_drawn",
            "reveal_order": reveal_order,
        },
    )

    return JsonResponse(
        {"reveal_order": reveal_order, "state": _session_state_payload(session)}
    )


# ---------------------------------------------------------------------------
# Commissioner: advance session state
# ---------------------------------------------------------------------------


@require_POST
def advance_state(request, session_pk, token):
    """Move the session to the next logical state."""
    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    transitions = {
        DraftSession.STATE_SETUP: DraftSession.STATE_DRAW,
        DraftSession.STATE_DRAW: DraftSession.STATE_ACTIVE,
        DraftSession.STATE_ACTIVE: DraftSession.STATE_PAUSED,
        DraftSession.STATE_PAUSED: DraftSession.STATE_ACTIVE,
    }

    next_state = transitions.get(session.state)
    if not next_state:
        return JsonResponse({"error": "No transition available."}, status=400)

    update_fields = ["state"]

    # Require every team to have a captain_draft_round before going active.
    # Captains are excluded from the available player pool and can only be
    # drafted via the auto-captain mechanism, so a missing round means they
    # would never be picked.
    if (
        next_state == DraftSession.STATE_ACTIVE
        and session.state == DraftSession.STATE_DRAW
    ):
        missing = session.teams.filter(captain_draft_round__isnull=True).select_related(
            "captain"
        )
        if missing.exists():
            names = ", ".join(t.captain.full_name for t in missing)
            return JsonResponse(
                {
                    "error": f"Captain round not set for: {names}. "
                    "Set a draft round for every captain before starting."
                },
                status=400,
            )

    # Close signups when the draft first goes active from the draw phase
    if (
        next_state == DraftSession.STATE_ACTIVE
        and session.state == DraftSession.STATE_DRAW
    ):
        session.signups_open = False
        update_fields.append("signups_open")

    session.state = next_state
    session.save(update_fields=update_fields)

    # If the draft just went active (from draw or resume), process any captain
    # auto-picks that fall on the very first slot(s).
    if next_state == DraftSession.STATE_ACTIVE:
        _process_auto_captain_picks(session)

    _broadcast_state_change(session)

    return JsonResponse({"state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Commissioner: end the draft early
# ---------------------------------------------------------------------------


@require_POST
def end_draft(request, session_pk, token):
    """
    Mark the draft COMPLETE without every slot being filled.

    The normal completion check (in make_pick / _process_auto_captain_picks)
    only fires once total picks reach num_teams * num_rounds — if the signup
    pool runs out first (e.g. a signup count that doesn't divide evenly
    across teams), that condition is never reached and the draft would
    otherwise be stuck ACTIVE forever with no available players. This gives
    the commissioner an explicit way out; _session_state_payload's
    completion_warnings (undrafted players, missing goalies, roster
    imbalance) surface immediately afterward so nothing is silently lost.
    """
    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state not in (DraftSession.STATE_ACTIVE, DraftSession.STATE_PAUSED):
        return JsonResponse(
            {"error": "Draft must be active or paused to end it."}, status=400
        )

    session.state = DraftSession.STATE_COMPLETE
    session.save(update_fields=["state"])

    _broadcast_state_change(session)

    return JsonResponse({"success": True, "state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Commissioner: undo last pick
# ---------------------------------------------------------------------------


@require_POST
def undo_last_pick(request, session_pk, token):
    """Remove the most recently made pick."""
    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    last_pick = DraftPick.objects.filter(session=session).order_by("-picked_at").first()

    if not last_pick:
        return JsonResponse({"error": "No picks to undo."}, status=400)

    was_auto_captain = last_pick.is_auto_captain
    undone = {
        "team_name": last_pick.team.team_name,
        "player_name": last_pick.signup.full_name,
        "round": last_pick.round_number,
        "pick": last_pick.pick_number + 1,
        "was_auto_captain": was_auto_captain,
    }
    last_pick.delete()

    # If we just undid an auto-captain pick, keep undoing until we reach a
    # manual pick (so the commissioner doesn't have to undo one-by-one through
    # a chain of consecutive captain slots).
    if was_auto_captain:
        while True:
            prev = (
                DraftPick.objects.filter(session=session).order_by("-picked_at").first()
            )
            if prev and prev.is_auto_captain:
                prev.delete()
            else:
                break

    _broadcast_state_change(session, extra={"undone_pick": undone})

    return JsonResponse({"undone": undone, "state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Captain: make a pick (also commissioner can make picks on behalf)
# ---------------------------------------------------------------------------


def _process_auto_captain_picks(session):
    """
    After any pick (or state transition to active), check whether the next
    draft slot belongs to a team whose captain_draft_round matches the current
    round. If so, auto-draft the captain and keep checking (handles consecutive
    captain slots, e.g. in a snake draft where two captain rounds land back-to-back).

    Returns a list of the auto-picks created (may be empty).
    """
    auto_picks = []

    while True:
        current = session.current_pick
        if not current:
            break

        cur_round, cur_pick_idx = current
        order = session.pick_order_for_round(cur_round)
        if cur_pick_idx >= len(order):
            break

        active_team_pk = order[cur_pick_idx]
        try:
            active_team = DraftTeam.objects.select_related("captain").get(
                pk=active_team_pk
            )
        except DraftTeam.DoesNotExist:
            break

        # Only auto-pick if this round is designated as this team's captain round
        if active_team.captain_draft_round != cur_round:
            break

        captain_signup = active_team.captain

        # Safety: captain already drafted (e.g. trade moved them) — skip silently
        if DraftPick.objects.filter(session=session, signup=captain_signup).exists():
            break

        pick = DraftPick.objects.create(
            session=session,
            team=active_team,
            signup=captain_signup,
            round_number=cur_round,
            pick_number=cur_pick_idx,
            is_auto_captain=True,
        )
        auto_picks.append(pick)

    # If any auto-picks were made, check for draft completion
    if auto_picks:
        total_picks = session.picks.count()
        expected = session.num_teams * session.num_rounds
        if total_picks >= expected:
            session.state = DraftSession.STATE_COMPLETE
            session.save(update_fields=["state"])

    return auto_picks


@require_POST
def make_pick(request, session_pk):
    """
    Submit a draft pick.
    Either captain_token or commissioner_token must be in POST data.
    """
    session = get_object_or_404(DraftSession, pk=session_pk)

    if session.state != DraftSession.STATE_ACTIVE:
        return JsonResponse({"error": "Draft is not active."}, status=400)

    captain_token = request.POST.get("captain_token")
    commissioner_token = request.POST.get("commissioner_token")
    signup_pk = request.POST.get("signup_pk")

    # Determine who is picking
    is_commissioner = (
        commissioner_token and str(session.commissioner_token) == commissioner_token
    )
    picking_team = None

    if captain_token:
        picking_team = (
            DraftTeam.objects.select_related("captain")
            .filter(session=session, captain_token=captain_token)
            .first()
        )
        if not picking_team:
            return JsonResponse({"error": "Invalid captain token."}, status=403)
    elif not is_commissioner:
        return JsonResponse({"error": "Authentication required."}, status=403)

    # Determine whose turn it is
    current = session.current_pick
    if not current:
        return JsonResponse({"error": "Draft is complete."}, status=400)

    cur_round, cur_pick_idx = current
    order = session.pick_order_for_round(cur_round)
    active_team_pk = order[cur_pick_idx]

    if picking_team and picking_team.pk != active_team_pk:
        return JsonResponse({"error": "It is not your turn."}, status=400)

    if not picking_team:
        picking_team = DraftTeam.objects.select_related("captain").get(
            pk=active_team_pk
        )

    # If this slot is the team's designated captain auto-draft round and the captain
    # has not yet been picked, fire the auto-pick regardless of what was submitted.
    # This guards against manual picks sneaking through when _process_auto_captain_picks
    # hasn't run (e.g. after a server restart with an already-active draft).
    if (
        picking_team.captain_draft_round == cur_round
        and not DraftPick.objects.filter(
            session=session, signup=picking_team.captain
        ).exists()
    ):
        _process_auto_captain_picks(session)
        _broadcast_state_change(session, prev_round=cur_round)
        return JsonResponse({"success": True, "state": _session_state_payload(session)})

    # Validate the signup
    try:
        # A signup still waiting for the commissioner's approval can't be
        # drafted.
        signup = SeasonSignup.objects.get(
            pk=signup_pk, season=session.season, is_approved=True
        )
    except SeasonSignup.DoesNotExist:
        return JsonResponse({"error": "Player not found."}, status=400)

    if DraftPick.objects.filter(session=session, signup=signup).exists():
        return JsonResponse({"error": "Player already drafted."}, status=400)

    # Captains may only be drafted by their own team
    captain_team = session.teams.filter(captain=signup).first()
    if captain_team and captain_team.pk != picking_team.pk:
        return JsonResponse(
            {
                "error": f"{signup.full_name} is the captain of {captain_team.team_name} and can only be on their own team."
            },
            status=400,
        )

    if signup.primary_position == SeasonSignup.POSITION_GOALIE:
        # A goalie-captain counts as the team's goalie even before their
        # auto-pick round fires, so block any additional goalie pick.
        captain_is_goalie = (
            picking_team.captain.primary_position == SeasonSignup.POSITION_GOALIE
        )
        team_already_has_goalie = (
            captain_is_goalie
            or DraftPick.objects.filter(
                session=session,
                team=picking_team,
                signup__primary_position=SeasonSignup.POSITION_GOALIE,
            ).exists()
        )
        # Captains can't give their team a second goalie. The commissioner
        # can, after confirming on the board, because they may need to set a
        # team up any way the league decides.
        override = is_commissioner and request.POST.get("allow_second_goalie") == "1"
        if team_already_has_goalie and not override:
            if is_commissioner:
                return JsonResponse(
                    {
                        "error": f"{picking_team.team_name} already has a goalie.",
                        "code": "team_has_goalie",
                    },
                    status=400,
                )
            return JsonResponse(
                {"error": f"{picking_team.team_name} already has a goalie."},
                status=400,
            )

    pick = DraftPick.objects.create(
        session=session,
        team=picking_team,
        signup=signup,
        round_number=cur_round,
        pick_number=cur_pick_idx,
    )

    # Check if draft is now complete
    total_picks = session.picks.count()
    expected = session.num_teams * session.num_rounds
    if total_picks >= expected:
        session.state = DraftSession.STATE_COMPLETE
        session.save(update_fields=["state"])
    else:
        # Advance through any consecutive captain auto-pick slots
        _process_auto_captain_picks(session)

    _broadcast_state_change(
        session,
        extra={
            "pick": {
                "team_pk": picking_team.pk,
                "team_name": picking_team.team_name,
                "player": _signup_payload(signup),
                "round": cur_round,
                "pick_number": cur_pick_idx + 1,
            }
        },
        prev_round=cur_round,
    )

    return JsonResponse({"success": True, "state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Dev-only: auto-fill the draft board with random valid picks
#
# Lets a commissioner testing locally skip clicking through dozens of picks
# to exercise the live board / chat sync. Hard-gated on settings.DEBUG so it
# 404s in production even if the URL is guessed.
# ---------------------------------------------------------------------------


@require_POST
def dev_autofill_draft(request, session_pk, token):
    """Randomly complete every remaining pick in an ACTIVE draft. Local dev only."""
    if not settings.DEBUG:
        raise Http404

    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state != DraftSession.STATE_ACTIVE:
        return JsonResponse(
            {"error": "Draft must be active to auto-fill. Resume it first."}, status=400
        )

    captain_ids = set(session.teams.values_list("captain_id", flat=True))
    pool = list(approved(session.season.signups).exclude(pk__in=captain_ids))

    max_iterations = session.num_teams * session.num_rounds + 20
    picks_made = 0

    for _ in range(max_iterations):
        current = session.current_pick
        if not current:
            break

        cur_round, cur_pick_idx = current
        order = session.pick_order_for_round(cur_round)
        active_team_pk = order[cur_pick_idx]
        team = DraftTeam.objects.select_related("captain").get(pk=active_team_pk)

        # Mirror make_pick's guard: fire any due captain auto-pick first.
        if (
            team.captain_draft_round == cur_round
            and not DraftPick.objects.filter(
                session=session, signup=team.captain
            ).exists()
        ):
            _process_auto_captain_picks(session)
            _broadcast_state_change(session, prev_round=cur_round)
            continue

        drafted_ids = set(
            DraftPick.objects.filter(session=session).values_list(
                "signup_id", flat=True
            )
        )
        team_has_goalie = (
            team.captain.is_goalie
            or DraftPick.objects.filter(
                session=session,
                team=team,
                signup__primary_position=SeasonSignup.POSITION_GOALIE,
            ).exists()
        )

        # Never let a team pick a 2nd goalie — same rule make_pick enforces.
        # There is deliberately no "if no candidates, allow anything" escape
        # hatch here: that used to let a team double up on a goalie whenever
        # the only signups left were goalies, which is exactly how one team
        # ends up with two and another with none.
        candidates = [
            s
            for s in pool
            if s.pk not in drafted_ids
            and not (
                s.primary_position == SeasonSignup.POSITION_GOALIE and team_has_goalie
            )
        ]
        if not candidates:
            break

        if not team_has_goalie:
            goalie_candidates = [
                s
                for s in candidates
                if s.primary_position == SeasonSignup.POSITION_GOALIE
            ]
            if goalie_candidates:
                # Reserve goalies for teams that still need one once supply
                # is at (or below) the number of teams still waiting on one —
                # otherwise a run of bad luck on other picks can leave a
                # later team with no goalie left to take at all.
                needy_teams = sum(
                    1
                    for t in session.teams.select_related("captain")
                    if not (
                        t.captain.is_goalie
                        or DraftPick.objects.filter(
                            session=session,
                            team=t,
                            signup__primary_position=SeasonSignup.POSITION_GOALIE,
                        ).exists()
                    )
                )
                goalies_left = sum(
                    1
                    for s in pool
                    if s.pk not in drafted_ids
                    and s.primary_position == SeasonSignup.POSITION_GOALIE
                )
                if goalies_left <= needy_teams:
                    candidates = goalie_candidates

        signup = random.choice(candidates)
        DraftPick.objects.create(
            session=session,
            team=team,
            signup=signup,
            round_number=cur_round,
            pick_number=cur_pick_idx,
        )
        picks_made += 1

        total_picks = session.picks.count()
        expected = session.num_teams * session.num_rounds
        if total_picks >= expected:
            session.state = DraftSession.STATE_COMPLETE
            session.save(update_fields=["state"])
        else:
            _process_auto_captain_picks(session)

        _broadcast_state_change(
            session,
            extra={
                "pick": {
                    "team_pk": team.pk,
                    "team_name": team.team_name,
                    "player": _signup_payload(signup),
                    "round": cur_round,
                    "pick_number": cur_pick_idx + 1,
                }
            },
            prev_round=cur_round,
        )

    return JsonResponse(
        {
            "success": True,
            "picks_made": picks_made,
            "state": _session_state_payload(session),
        }
    )


# ---------------------------------------------------------------------------
# Internal: broadcast helpers
# ---------------------------------------------------------------------------


def _broadcast_state_change(session, extra=None, prev_round=None):
    """Push a full state refresh to all connected WebSocket clients.

    prev_round: the round number that was active *before* the triggering pick
    (including any auto-captain picks processed afterwards).  When provided,
    a round-boundary crossing can be detected even if auto-captain picks
    consumed slot 0 of the new round before the broadcast ran.
    """
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer

    state_payload = _session_state_payload(session)
    payload = {"type": "draft.state_update", "state": state_payload}

    cur_round = state_payload["current_round"]

    # Detect whether we just crossed into a new round.  Prefer the explicit
    # prev_round signal (handles auto-captain picks at slot 0); fall back to
    # the pick-index check for callers that don't supply it (advance_state,
    # undo, etc.).
    just_entered_new_round = (
        prev_round is not None and cur_round is not None and prev_round != cur_round
    )
    at_round_start = state_payload["current_pick_index"] == 0

    if (
        state_payload["state"] == DraftSession.STATE_ACTIVE
        and cur_round is not None
        and (just_entered_new_round or at_round_start)
    ):
        cur_round = state_payload["current_round"]
        try:
            round_obj = session.rounds.get(round_number=cur_round)
            if round_obj.order_type == DraftRound.ORDER_RANDOMIZED:
                order_pks = session.pick_order_for_round(cur_round)
                teams_by_pk = {
                    t.pk: t for t in session.teams.select_related("captain").all()
                }
                payload["randomized_round_reveal"] = {
                    "round": cur_round,
                    "order": [
                        {
                            "position": i + 1,
                            "team_name": teams_by_pk[pk].team_name,
                            "captain_name": teams_by_pk[pk].captain.full_name,
                        }
                        for i, pk in enumerate(order_pks)
                        if pk in teams_by_pk
                    ],
                }
        except DraftRound.DoesNotExist:
            pass

    if extra:
        payload.update(extra)

    channel_layer = get_channel_layer()
    group_name = f"draft_{session.pk}"
    async_to_sync(channel_layer.group_send)(group_name, payload)

    # Broadcast a system chat message for each pick so the chat log
    # automatically records every selection without commissioner effort.
    if extra and "pick" in extra:
        pick = extra["pick"]
        from leagues.models import DraftChatMessage
        from leagues.consumers import _serialize_message

        body = (
            f"\U0001f3d2 {pick['team_name']} drafted "
            f"{pick['player']['full_name']} — "
            f"Round {pick['round']}, Pick {pick['pick_number']}"
        )
        chat_msg = DraftChatMessage.objects.create(
            session=session,
            sender_name="Draft",
            sender_type=DraftChatMessage.SENDER_SYSTEM,
            body=body,
        )
        async_to_sync(channel_layer.group_send)(
            group_name,
            {
                "type": "draft.chat_message",
                "message": _serialize_message(chat_msg),
            },
        )


# ---------------------------------------------------------------------------
# Commissioner: finalize draft → create Team and Roster records
# ---------------------------------------------------------------------------


@require_POST
def finalize_draft(request, session_pk, token):
    """
    Convert draft picks into real Team and Roster records.

    First call:  creates Team objects and builds Roster from picks.
    Re-finalize: keeps existing Teams, wipes their Rosters and rebuilds from
                 current picks — so edits made via swap_pick are reflected.
    """
    from django.db import transaction

    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state != DraftSession.STATE_COMPLETE:
        return JsonResponse(
            {"error": "Draft must be complete before finalizing."}, status=400
        )

    wed_division, _ = Division.objects.get_or_create(division=3)

    draft_teams = list(
        session.teams.select_related("captain").order_by("draft_position", "pk")
    )

    created_teams = 0
    created_rosters = 0

    with transaction.atomic():
        for draft_team in draft_teams:
            # Create the real Team once; keep it on re-finalize
            if draft_team.league_team_id is not None:
                league_team = draft_team.league_team
            else:
                league_team = Team.objects.create(
                    team_name=draft_team.team_name,
                    season=session.season,
                    division=wed_division,
                    team_color="Maroon",
                    is_active=True,
                    team_photo=None,
                )
                draft_team.league_team = league_team
                draft_team.save(update_fields=["league_team"])
                created_teams += 1

            # Always wipe and rebuild rosters so edits are reflected
            Roster.objects.filter(team=league_team).delete()
            # A team has one primary goalie. If the commissioner gave a team
            # a second goalie, the first one drafted stays primary.
            primary_goalie_set = False

            for pick in draft_team.draft_picks.select_related(
                "signup", "signup__linked_player"
            ).all():
                signup = pick.signup

                # Resolve or create the Player record
                if signup.linked_player:
                    player = signup.linked_player
                else:
                    # Try email before falling back to get_or_create by name,
                    # so a nickname mismatch (Mike vs. Michael) doesn't create
                    # a duplicate Player record.
                    player = None
                    if signup.email:
                        player = Player.objects.filter(
                            email__iexact=signup.email
                        ).first()
                    if player is None:
                        player, _ = Player.objects.get_or_create(
                            first_name=signup.first_name,
                            last_name=signup.last_name,
                        )
                    signup.linked_player = player
                    signup.save(update_fields=["linked_player"])

                pos2 = (
                    signup.secondary_position
                    if signup.secondary_position != SeasonSignup.POSITION_ONE_THING
                    else None
                )

                is_primary_goalie = signup.is_goalie and not primary_goalie_set
                primary_goalie_set = primary_goalie_set or is_primary_goalie

                Roster.objects.create(
                    player=player,
                    team=league_team,
                    position1=signup.primary_position,
                    position2=pos2,
                    is_captain=(signup.pk == draft_team.captain_id),
                    is_primary_goalie=is_primary_goalie,
                )
                created_rosters += 1

        session.finalized_at = timezone.now()
        session.save(update_fields=["finalized_at"])

    warnings = _draft_completion_warnings(session)
    return JsonResponse(
        {
            "success": True,
            "created_teams": created_teams,
            "created_rosters": created_rosters,
            "warnings": warnings,
            "state": _session_state_payload(session),
        }
    )


@require_POST
def swap_pick(request, session_pk, token):
    """
    Swap the player assigned to one pick slot with another player.

    If the target player is already in another pick, their slots are exchanged.
    If they are undrafted, they simply replace the current pick.
    Requires the draft to be complete.
    """
    from django.db import transaction

    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state not in (DraftSession.STATE_COMPLETE, DraftSession.STATE_PAUSED):
        return JsonResponse(
            {"error": "Can only edit picks when the draft is paused or complete."},
            status=400,
        )

    pick_id = request.POST.get("pick_id")
    new_signup_pk = request.POST.get("new_signup_pk")

    try:
        pick_a = DraftPick.objects.get(pk=pick_id, session=session)
    except DraftPick.DoesNotExist:
        return JsonResponse({"error": "Pick not found."}, status=404)

    try:
        new_signup = SeasonSignup.objects.get(
            pk=new_signup_pk, season=session.season, is_approved=True
        )
    except SeasonSignup.DoesNotExist:
        return JsonResponse({"error": "Player not found."}, status=404)

    if pick_a.signup_id == new_signup.pk:
        return JsonResponse({"success": True, "state": _session_state_payload(session)})

    # Captains stay on their own team unless the commissioner confirms the
    # move: only the commissioner reaches this view, and they can set up any
    # roster the league decides on.
    captain_team = session.teams.filter(captain=new_signup).first()
    if (
        captain_team
        and captain_team.pk != pick_a.team_id
        and request.POST.get("allow_captain_move") != "1"
    ):
        return JsonResponse(
            {
                "error": f"{new_signup.full_name} is the captain of {captain_team.team_name} and can only be on their own team.",
                "code": "captain_of_other_team",
                "confirm": (
                    f"{new_signup.full_name} is the captain of "
                    f"{captain_team.team_name}. Move them to "
                    f"{pick_a.team.team_name} anyway? {captain_team.team_name} "
                    "will have no captain on its roster until you choose one "
                    "in the admin."
                ),
            },
            status=400,
        )

    # Capture data for audit trail before the transaction modifies it
    old_signup = SeasonSignup.objects.get(pk=pick_a.signup_id)
    pick_a_team_name = pick_a.team.team_name

    with transaction.atomic():
        # If the target player is already in a different pick, swap their slots.
        pick_b = (
            DraftPick.objects.select_related("team")
            .filter(session=session, signup=new_signup)
            .exclude(pk=pick_a.pk)
            .first()
        )

        old_signup_id = pick_a.signup_id
        pick_b_team_name = pick_b.team.team_name if pick_b else None

        if pick_b:
            # Delete pick_b first so there is no momentary duplicate signup
            # (SQLite checks unique constraints per-row even within a single
            # UPDATE statement, so sequential saves or a CASE UPDATE both fail).
            pick_b_team_id = pick_b.team_id
            pick_b_round = pick_b.round_number
            pick_b_number = pick_b.pick_number
            pick_b.delete()

            pick_a.signup_id = new_signup.pk
            pick_a.is_auto_captain = False
            pick_a.save(update_fields=["signup_id", "is_auto_captain"])

            DraftPick.objects.create(
                session=session,
                team_id=pick_b_team_id,
                signup_id=old_signup_id,
                round_number=pick_b_round,
                pick_number=pick_b_number,
                is_auto_captain=False,
            )
        else:
            pick_a.signup = new_signup
            pick_a.is_auto_captain = False
            pick_a.save(update_fields=["signup", "is_auto_captain"])

    # Audit trail: log swap as a system chat message
    from leagues.models import DraftChatMessage

    if pick_b_team_name:
        audit_body = (
            f"Swap: {old_signup.full_name} ({pick_a_team_name}) "
            f"↔ {new_signup.full_name} ({pick_b_team_name})"
        )
    else:
        audit_body = (
            f"{new_signup.full_name} replaced {old_signup.full_name} "
            f"on {pick_a_team_name}"
        )
    DraftChatMessage.objects.create(
        session=session,
        sender_name="Draft",
        sender_type=DraftChatMessage.SENDER_SYSTEM,
        body=audit_body,
    )

    _broadcast_state_change(session)
    return JsonResponse({"success": True, "state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Commissioner: set captain draft rounds (during setup or draw phase)
# ---------------------------------------------------------------------------


@require_POST
def set_captain_rounds(request, session_pk, token):
    """
    Set the captain_draft_round for each team.  Only allowed before the draft
    goes active (setup or draw state).

    POST body (JSON): {"rounds": {"<team_pk>": <round_number_or_null>, ...}}
    """
    import json as _json

    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state not in (DraftSession.STATE_SETUP, DraftSession.STATE_DRAW):
        return JsonResponse(
            {"error": "Captain rounds can only be set before the draft starts."},
            status=400,
        )

    try:
        body = _json.loads(request.body)
        rounds_map = body.get("rounds", {})
    except (_json.JSONDecodeError, AttributeError):
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    teams = {str(t.pk): t for t in session.teams.all()}
    num_rounds = session.num_rounds

    for team_pk_str, round_val in rounds_map.items():
        team = teams.get(team_pk_str)
        if not team:
            continue
        if round_val is None:
            team.captain_draft_round = None
        else:
            try:
                r = int(round_val)
            except (TypeError, ValueError):
                return JsonResponse(
                    {"error": f"Invalid round value for team {team_pk_str}."},
                    status=400,
                )
            if r < 1 or r > num_rounds:
                return JsonResponse(
                    {"error": f"Round {r} is out of range (1–{num_rounds})."},
                    status=400,
                )
            team.captain_draft_round = r
        team.save(update_fields=["captain_draft_round"])

    _broadcast_state_change(session)
    return JsonResponse({"success": True, "state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Captain: email-team data
# ---------------------------------------------------------------------------


def email_team_data(request, session_pk, token):
    """
    Return the captain's team roster with player emails and position info
    so the client can build a mailto: link or a welcome-email template.
    Only accessible via the captain's private token. Draft must be
    complete.
    """
    captain_team = get_object_or_404(
        DraftTeam, session_id=session_pk, captain_token=token
    )
    session = captain_team.session

    if session.state != DraftSession.STATE_COMPLETE:
        return JsonResponse(
            {"error": "Team email is only available after the draft is complete."},
            status=400,
        )

    picks = captain_team.draft_picks.select_related("signup").order_by(
        "round_number", "pick_number"
    )

    roster = []
    for pick in picks:
        s = pick.signup
        has_secondary = s.secondary_position != s.POSITION_ONE_THING
        roster.append(
            {
                "full_name": s.full_name,
                "email": s.email,
                "primary_position": s.get_primary_position_display(),
                "secondary_position": (
                    s.get_secondary_position_display() if has_secondary else None
                ),
                "is_captain": s.pk == captain_team.captain_id,
            }
        )

    return JsonResponse(
        {
            "team_name": captain_team.team_name,
            "season_name": str(session.season),
            "captain_name": captain_team.captain.full_name,
            "roster": roster,
        }
    )


# ---------------------------------------------------------------------------
# Captain: full roster signup details (contact info, shirt size, etc.)
# ---------------------------------------------------------------------------


def captain_roster_details(request, session_pk, token):
    """
    Full signup details — email, cell phone, t-shirt size, notes — for
    everyone a captain has drafted. Gated by the same private captain
    token as the rest of the draft-captain views, with no expiration and
    no draft-complete gate: captains use this in place of the shared
    spreadsheet they used to keep by hand, so the link is meant to keep
    working for the life of the season.
    """
    captain_team = get_object_or_404(
        DraftTeam, session_id=session_pk, captain_token=token
    )
    session = captain_team.session

    picks = captain_team.draft_picks.select_related("signup").order_by(
        "round_number", "pick_number"
    )
    roster = [
        {"signup": pick.signup, "is_captain": pick.signup_id == captain_team.captain_id}
        for pick in picks
    ]

    return render(
        request,
        "leagues/captain_roster_details.html",
        {
            "session": session,
            "captain_team": captain_team,
            "roster": roster,
        },
    )


# ---------------------------------------------------------------------------
# Commissioner: add a late signup after the draw
# ---------------------------------------------------------------------------


@require_POST
def add_late_signup(request, session_pk, token):
    """
    Add a player to the available pool after signups have closed.

    Allowed states: draw, active, paused.
    The new signup is immediately visible to all connected clients via WebSocket.
    """
    from leagues.models import DraftChatMessage

    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state not in (
        DraftSession.STATE_DRAW,
        DraftSession.STATE_ACTIVE,
        DraftSession.STATE_PAUSED,
    ):
        return JsonResponse(
            {
                "error": "Late signups can only be added during the draw, active, or paused phase."
            },
            status=400,
        )

    first_name = request.POST.get("first_name", "").strip()
    last_name = request.POST.get("last_name", "").strip()
    email = request.POST.get("email", "").strip()

    VALID_PRIMARY = {c[0] for c in SeasonSignup.PRIMARY_POSITION_CHOICES}
    VALID_SECONDARY = {c[0] for c in SeasonSignup.SECONDARY_POSITION_CHOICES}

    try:
        primary_position = int(request.POST.get("primary_position", ""))
        if primary_position not in VALID_PRIMARY:
            raise ValueError
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid primary position."}, status=400)

    try:
        secondary_position = int(request.POST.get("secondary_position", ""))
        if secondary_position not in VALID_SECONDARY:
            raise ValueError
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid secondary position."}, status=400)

    if not first_name or not last_name:
        return JsonResponse({"error": "First and last name are required."}, status=400)
    if not email:
        return JsonResponse({"error": "Email is required."}, status=400)

    if SeasonSignup.objects.filter(season=session.season, email__iexact=email).exists():
        return JsonResponse(
            {"error": "A signup with this email already exists for this season."},
            status=400,
        )

    # Auto-link to existing Player record (same logic as public signup form)
    linked_player = Player.objects.filter(
        first_name__iexact=first_name,
        last_name__iexact=last_name,
    ).first()
    if linked_player is None:
        linked_player = Player.objects.filter(email__iexact=email).first()

    # Optional here by design — the commissioner is adding a player mid-draft
    # and can fill these in from the admin afterwards.
    tshirt_size = request.POST.get("tshirt_size", "").strip()
    if tshirt_size not in {c[0] for c in SeasonSignup.TSHIRT_SIZE_CHOICES}:
        tshirt_size = ""

    signup = SeasonSignup.objects.create(
        season=session.season,
        first_name=first_name,
        last_name=last_name,
        email=email,
        cell_phone=_normalize_phone(request.POST.get("cell_phone", "")),
        tshirt_size=tshirt_size,
        primary_position=primary_position,
        secondary_position=secondary_position,
        captain_interest=SeasonSignup.CAPTAIN_NO,
        linked_player=linked_player,
    )

    DraftChatMessage.objects.create(
        session=session,
        sender_name="Draft",
        sender_type=DraftChatMessage.SENDER_SYSTEM,
        body=f"Commissioner added {signup.full_name} as a late signup.",
    )

    _broadcast_state_change(session)
    return JsonResponse(
        {
            "success": True,
            "signup": _signup_payload(signup),
            "state": _session_state_payload(session),
        }
    )


# ---------------------------------------------------------------------------
# Commissioner: reset draft back to pre-draw setup
# ---------------------------------------------------------------------------


@require_POST
def reset_draft(request, session_pk, token):
    """
    Wipe all picks and draft positions for this session, returning it to
    the SETUP state.  Picks are permanently deleted so they do not affect
    historical ADP calculations.
    """
    from django.db import transaction

    session = get_object_or_404(DraftSession, pk=session_pk, commissioner_token=token)

    if session.state == DraftSession.STATE_SETUP:
        return JsonResponse({"error": "Draft has not been started yet."}, status=400)

    with transaction.atomic():
        # Remove all picks — these must not count towards ADP
        DraftPick.objects.filter(session=session).delete()

        # Clear chat history — reset returns session to a clean slate
        session.chat_messages.all().delete()

        # Clear draft positions and any league_team links on every team slot
        session.teams.update(draft_position=None, league_team=None)

        # Return session to pre-draw state
        session.state = DraftSession.STATE_SETUP
        session.signups_open = True
        session.finalized_at = None
        session.save(update_fields=["state", "signups_open", "finalized_at"])

    _broadcast_state_change(session)
    return JsonResponse({"success": True, "state": _session_state_payload(session)})


# ---------------------------------------------------------------------------
# Draft results download (CSV / XLSX)
# ---------------------------------------------------------------------------

_DOWNLOAD_HEADERS = [
    "Round",
    "Pick #",
    "Team",
    "Captain",
    "Player",
    "Position",
    "Goals/Season",
    "Assists/Season",
    "Points/Season",
    "GAA",
    "ADP",
]


def _draft_results_rows(session):
    """
    Return list of rows for the draft results table.
    One row per pick, ordered by round then pick number.
    """
    picks = (
        DraftPick.objects.filter(session=session)
        .select_related("team__captain", "signup__linked_player")
        .order_by("round_number", "pick_number")
    )

    rows = []
    for pick in picks:
        stats = _get_wednesday_stats(pick.signup.linked_player)
        rows.append(
            [
                pick.round_number,
                pick.pick_number,
                pick.team.team_name,
                pick.team.captain.full_name,
                pick.signup.full_name,
                pick.signup.get_primary_position_display(),
                (
                    stats["goals_per_season"]
                    if stats and not pick.signup.is_goalie
                    else ""
                ),
                (
                    stats["assists_per_season"]
                    if stats and not pick.signup.is_goalie
                    else ""
                ),
                (
                    stats["points_per_season"]
                    if stats and not pick.signup.is_goalie
                    else ""
                ),
                stats["gaa"] if stats and pick.signup.is_goalie else "",
                stats["adp"] if stats else "",
            ]
        )
    return rows


def draft_results_download(request, session_pk):
    """
    Public download of the draft results as CSV or XLSX.
    Query param: ?format=xlsx  (default: csv)
    Only available once the draft is complete — partial results mid-draft
    would be confusing to hand around as if they were final.
    """
    session = get_object_or_404(DraftSession, pk=session_pk)

    if session.state != DraftSession.STATE_COMPLETE:
        return HttpResponse(
            "Draft results aren't available until the draft is complete.", status=404
        )

    fmt = request.GET.get("format", "csv").lower()
    rows = _draft_results_rows(session)
    season_label = str(session.season).replace(" ", "_")
    filename_base = f"draft_results_{season_label}"

    if fmt == "xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment

        wb = Workbook()
        ws = wb.active
        ws.title = "Draft Results"

        # Header row
        ws.append(_DOWNLOAD_HEADERS)
        header_fill = PatternFill("solid", fgColor="2B6CB0")
        header_font = Font(bold=True, color="FFFFFF")
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center")

        # Data rows — alternate shading by team block
        prev_team = None
        shade = False
        shading_fills = [
            PatternFill("solid", fgColor="EBF4FF"),
            PatternFill("solid", fgColor="FFFFFF"),
        ]
        for row in rows:
            ws.append(row)
            team_name = row[2]
            if team_name != prev_team:
                shade = not shade
                prev_team = team_name
            fill = shading_fills[0] if shade else shading_fills[1]
            for cell in ws[ws.max_row]:
                cell.fill = fill

        # Column widths
        col_widths = [7, 7, 22, 20, 22, 12, 13, 15, 14, 8, 8]
        for col_idx, width in enumerate(col_widths, start=1):
            ws.column_dimensions[
                ws.cell(row=1, column=col_idx).column_letter
            ].width = width

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        response = HttpResponse(
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="{filename_base}.xlsx"'
        return response

    # Default: CSV
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename_base}.csv"'
    writer = csv.writer(response)
    writer.writerow(_DOWNLOAD_HEADERS)
    writer.writerows(rows)
    return response


# ---------------------------------------------------------------------------
# Public draft archive (listing of all past/current draft sessions)
# ---------------------------------------------------------------------------


_DRAFT_DIVISION = 3  # Wednesday Draft League


def _get_champion_data_for_sessions(sessions):
    """
    Batch-fetch championship info for all provided DraftSession objects.

    Returns a dict keyed by session.pk:
        {
            'team': Team,
            'draft_team': DraftTeam | None,
            'team_stat': Team_Stat | None,
            'playoff_wins': int,
            'playoff_losses': int,
        }

    Only completed sessions that have a finalized championship matchup with a
    clear winner (non-tied goal count) are included in the result.
    Runs at most 6 queries regardless of how many sessions are provided.
    """
    complete = [s for s in sessions if s.state == DraftSession.STATE_COMPLETE]
    if not complete:
        return {}

    season_ids = [s.season_id for s in complete]
    session_by_season_id = {s.season_id: s for s in complete}

    # 1. Championship matchup for each draft season
    champ_matchups = list(
        MatchUp.objects.filter(
            is_championship=True,
            hometeam__division__division=_DRAFT_DIVISION,
            hometeam__season_id__in=season_ids,
        ).select_related("hometeam", "awayteam")
    )
    if not champ_matchups:
        return {}

    champ_ids = [m.id for m in champ_matchups]

    # 2. Goal counts per team per championship matchup
    goal_rows = (
        Stat.objects.filter(matchup_id__in=champ_ids)
        .values("matchup_id", "team_id")
        .annotate(goals=Sum("goals"))
    )
    goals = {}  # (matchup_id, team_id) -> goals
    for row in goal_rows:
        goals[(row["matchup_id"], row["team_id"])] = row["goals"]

    # 3. Determine winner per session
    winner_by_session_pk = {}  # session.pk -> Team
    for m in champ_matchups:
        season_id = m.hometeam.season_id
        session = session_by_season_id.get(season_id)
        if not session:
            continue
        home_g = goals.get((m.id, m.hometeam_id), 0)
        away_g = goals.get((m.id, m.awayteam_id), 0)
        if home_g > away_g:
            winner_by_session_pk[session.pk] = m.hometeam
        elif away_g > home_g:
            winner_by_session_pk[session.pk] = m.awayteam
        # tied championship → skip (won't happen in a real league)

    if not winner_by_session_pk:
        return {}

    winner_team_ids = [t.id for t in winner_by_session_pk.values()]

    # 4. DraftTeam records for the winners (links captain name + draft team name)
    draft_teams = {
        dt.league_team_id: dt
        for dt in DraftTeam.objects.filter(
            league_team_id__in=winner_team_ids
        ).select_related("captain")
    }

    # 5. Regular-season Team_Stat records
    team_stats = {
        ts.team_id: ts for ts in Team_Stat.objects.filter(team_id__in=winner_team_ids)
    }

    # 6. Playoff records — all postseason matchups for winning teams
    playoff_matchup_rows = list(
        MatchUp.objects.filter(
            Q(hometeam_id__in=winner_team_ids) | Q(awayteam_id__in=winner_team_ids),
            is_postseason=True,
        ).values("id", "hometeam_id", "awayteam_id")
    )

    playoff_records = {}  # team_id -> {'wins': int, 'losses': int}
    if playoff_matchup_rows:
        playoff_ids = [r["id"] for r in playoff_matchup_rows]
        po_goals = {}
        for row in (
            Stat.objects.filter(matchup_id__in=playoff_ids)
            .values("matchup_id", "team_id")
            .annotate(goals=Sum("goals"))
        ):
            po_goals[(row["matchup_id"], row["team_id"])] = row["goals"]

        for m in playoff_matchup_rows:
            for team_id in winner_team_ids:
                if team_id not in (m["hometeam_id"], m["awayteam_id"]):
                    continue
                opp_id = (
                    m["awayteam_id"]
                    if m["hometeam_id"] == team_id
                    else m["hometeam_id"]
                )
                mine = po_goals.get((m["id"], team_id), 0)
                theirs = po_goals.get((m["id"], opp_id), 0)
                rec = playoff_records.setdefault(team_id, {"wins": 0, "losses": 0})
                if mine > theirs:
                    rec["wins"] += 1
                elif theirs > mine:
                    rec["losses"] += 1

    # Assemble final result
    result = {}
    for session_pk, champion_team in winner_by_session_pk.items():
        po = playoff_records.get(champion_team.id, {"wins": 0, "losses": 0})
        result[session_pk] = {
            "team": champion_team,
            "draft_team": draft_teams.get(champion_team.id),
            "team_stat": team_stats.get(champion_team.id),
            "playoff_wins": po["wins"],
            "playoff_losses": po["losses"],
        }
    return result


def _get_session_champion(session):
    """
    Return champion data for a single DraftSession, or None if not available.
    Thin wrapper around the batch helper for single-session use.
    """
    data = _get_champion_data_for_sessions([session])
    return data.get(session.pk)


def draft_sessions_list(request):
    """
    Public listing of all draft sessions, newest first.
    SETUP-state sessions are hidden — the draft becomes visible to fans
    once the commissioner advances to the draw phase.
    """
    sessions = list(
        DraftSession.objects.select_related("season")
        .exclude(state=DraftSession.STATE_SETUP)
        .annotate(pick_count=Count("picks"))
        .order_by("-season__year", "-season__season_type")
    )
    champion_data = _get_champion_data_for_sessions(sessions)
    sessions_with_champ = [(s, champion_data.get(s.pk)) for s in sessions]
    return render(
        request,
        "leagues/draft_archive.html",
        {"sessions_with_champ": sessions_with_champ},
    )
