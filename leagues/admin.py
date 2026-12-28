# leagues/admin.py
import csv

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import SimpleListFilter
from django.db import models, transaction
from django.db.models import Count, Q, Prefetch, Sum
from django.utils.http import urlencode
from django.utils.html import format_html
from django.utils import timezone
from django.urls import reverse, path
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponse, HttpResponseRedirect
from django.core.cache import cache
from django.core.exceptions import PermissionDenied

from dal import autocomplete
from .filters import (
    SignupSeasonFilter,
    BackupGoalieFilter,
    CaptainInterestMultiFilter,
    _default_signup_season_id,
)
from .forms import MatchUpForm, TeamStatForm
from leagues.results import (
    recompute_team_stats,
    standings_from_games,
    standings_recompute_deferred,
    tied_without_shootout_message,
)
from leagues.templatetags.helpers import team_record
from leagues.seasons import (
    active_season_ids,
    current_season,
    current_season_for_division,
    current_seasons,
    newest_active_season,
    newest_season,
    season_for_new_week,
)
from .fields import TwelveHourTimeField
from .widgets import Time12HourWidget
from leagues.models import (
    Division,
    Player,
    Team,
    Roster,
    Team_Stat,
    Week,
    MatchUp,
    MatchUpGoalieStatus,
    Stat,
    Ref,
    Season,
    HomePage,
    TeamPhoto,
    PlayerPhoto,
    PendingPlayerPhoto,
    PendingTeamPhoto,
    SeasonSignup,
    DraftSession,
    DraftTeam,
    DraftRound,
    DraftPick,
    GoalieStatusChange,
    GoalieSubOffer,
    reset_goalie_statuses,
)
from leagues.goalie_board import confirm_offer, link_offer_player
from leagues import signups as signup_tools
import logging
from datetime import timedelta, date

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom AdminSite — collapses draft models into a single "Setup Draft" entry
# on the admin home page, separate from the league management models.
# ---------------------------------------------------------------------------
_DRAFT_OBJECT_NAMES = frozenset({"DraftSession", "SeasonSignup", "DraftPick"})


class _DCHockeyAdminSite(admin.AdminSite):
    def each_context(self, request):
        context = super().each_context(request)
        context["pending_photo_count"] = PendingPlayerPhoto.objects.count()
        context["pending_team_photo_count"] = PendingTeamPhoto.objects.count()
        return context

    def get_app_list(self, request, app_label=None):
        app_list = super().get_app_list(request, app_label)

        # Only reorganize the full index page, not app-specific views
        if app_label is not None:
            return app_list

        leagues_app = next((a for a in app_list if a["app_label"] == "leagues"), None)
        if leagues_app is None:
            return app_list

        league_models = [
            m
            for m in leagues_app["models"]
            if m["object_name"] not in _DRAFT_OBJECT_NAMES
        ]
        leagues_app["models"] = league_models
        leagues_app["name"] = "League Management"

        draft_app = {
            "name": "Wednesday Draft",
            "app_label": "wednesday_draft",
            "app_url": "/admin/leagues/draftsession/draft-setup/",
            "has_module_perms": True,
            "models": [
                {
                    "name": "Setup Draft",
                    "object_name": "DraftSetup",
                    "perms": {
                        "add": False,
                        "change": True,
                        "delete": False,
                        "view": True,
                    },
                    "admin_url": "/admin/leagues/draftsession/draft-setup/",
                    "add_url": None,
                }
            ],
        }
        leagues_idx = app_list.index(leagues_app)
        app_list.insert(leagues_idx, draft_app)
        return app_list


def get_current_season():
    """The season being played right now, worked out from the schedule."""
    return current_season()


class SeasonMultiFilter(SimpleListFilter):
    title = "Season"
    parameter_name = "season_ids"
    template = "admin/season_multiselect_filter.html"

    def __init__(self, request, params, model, model_admin):
        super().__init__(request, params, model, model_admin)
        self.request = request
        self.model_admin = model_admin

    def lookups(self, request, model_admin):
        seasons = Season.objects.order_by("-year", "-season_type")
        return [
            (str(season.id), f"{season.year} {season.get_season_type_display()}")
            for season in seasons
        ]

    def _selected_ids(self):
        if not self.value():
            return set()
        return {value for value in self.value().split(",") if value}

    def queryset(self, request, queryset):
        selected = self._selected_ids()
        if selected:
            return queryset.filter(week__season_id__in=selected)
        return queryset

    def choices(self, changelist):
        selected = self._selected_ids()
        base_query_string = changelist.get_query_string(remove=[self.parameter_name])
        options = [
            {"value": value, "display": label, "selected": value in selected}
            for value, label in self.lookups(self.request, self.model_admin)
        ]
        return [
            {
                "base_query_string": base_query_string,
                "options": options,
                "selected_ids": ",".join(sorted(selected)),
            }
        ]


def get_current_season_for_division(division_id):
    """The season this division is playing right now, from its schedule."""
    return current_season_for_division(division_id)


class RosterInlineForm(forms.ModelForm):
    class Meta:
        model = Roster
        fields = "__all__"
        widgets = {"player": autocomplete.ModelSelect2(url="player-autocomplete")}


class RosterInline(admin.TabularInline):
    model = Roster
    form = RosterInlineForm
    extra = 1
    fields = [
        "player",
        "position1",
        "position2",
        "player_number",
        "is_captain",
        "is_substitute",
        "is_primary_goalie",
    ]


class TeamStatInline(admin.TabularInline):
    """The team's season record. Division and season are the team's own, so
    they are never asked for; the row is created automatically when the team
    is saved. For seasons whose standings are computed from game results the
    whole row is read-only."""

    model = Team_Stat
    extra = 0
    max_num = 1
    verbose_name = "season record"
    verbose_name_plural = "Season record"
    readonly_fields = ["goals_from_stat_records"]
    _record_fields = ["win", "otw", "loss", "otl", "tie", "goals_for", "goals_against"]
    fields = _record_fields + ["goals_from_stat_records"]

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        if obj is not None and standings_from_games(obj.season):
            return self._record_fields + ["goals_from_stat_records"]
        return self.readonly_fields

    def goals_from_stat_records(self, obj):
        total, delta = _stat_record_goals(obj)
        if total is None:
            return "—"
        if delta == 0:
            return format_html('<span style="color:#2e7d32;">✓ {}</span>', total)
        return format_html(
            '<span style="color:#92400e;">⚠ {} ({} vs GF)</span>',
            total,
            f"{-delta:+d}",
        )

    goals_from_stat_records.short_description = "Stat records GF"


class GoalieListFilter(SimpleListFilter):
    title = "Goalie"
    parameter_name = "is_goalie"

    def lookups(self, request, model_admin):
        return (("yes", "Goalies"),)

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(
                Q(roster__position1=4)
                | Q(roster__position2=4)
                | Q(can_play_goalie=True)
            ).distinct()
        return queryset


class MatchupTimeframeFilter(SimpleListFilter):
    title = "Timeframe"
    parameter_name = "timeframe"

    def lookups(self, request, model_admin):
        return (
            ("all", "All"),
            ("upcoming", "Upcoming"),
            ("past", "Past 30 days"),
            ("recent", "Last 30 days (past + upcoming)"),
        )

    def queryset(self, request, queryset):
        today = timezone.localdate()
        if self.value() == "all":
            return queryset
        if self.value() == "upcoming":
            return queryset.filter(week__date__gte=today)
        if self.value() == "past":
            return queryset.filter(
                week__date__lte=today,
                week__date__gte=today - timedelta(days=30),
            )
        if self.value() == "recent":
            return queryset.filter(week__date__gte=today - timedelta(days=30))
        return queryset


def _get_team_roster_goalie(team, prefetched_roster=None):
    """
    Get the primary goalie for a team.
    Priority: is_primary_goalie=True > first non-substitute goalie

    If prefetched_roster is provided, use it to avoid extra queries.
    """
    if not team:
        return None

    from django.db.models import Q

    # Use prefetched roster if available
    if prefetched_roster is not None:
        # Filter the prefetched list in Python (no DB query)
        goalies = [
            r
            for r in prefetched_roster
            if (r.position1 == 4 or r.position2 == 4) and not r.is_substitute
        ]
        # First look for primary goalie
        for roster in goalies:
            if roster.is_primary_goalie:
                return roster.player
        # Fallback to first goalie
        return goalies[0].player if goalies else None

    # Fallback to DB query if no prefetch (for non-list views)
    # First, try to find a primary goalie
    primary_roster = (
        Roster.objects.filter(
            team=team,
            is_primary_goalie=True,
            is_substitute=False,
        )
        .filter(Q(position1=4) | Q(position2=4))
        .select_related("player")
        .first()
    )
    if primary_roster:
        return primary_roster.player

    # Fallback: first non-substitute goalie
    roster_entry = (
        Roster.objects.filter(team=team, is_substitute=False)
        .filter(Q(position1=4) | Q(position2=4))
        .select_related("player")
        .first()
    )
    return roster_entry.player if roster_entry else None


def _stat_record_goals(obj):
    """
    Return (total, delta) for a Team_Stat record where:
      total = sum of Stat.goals rows matching this team/season/division
      delta = obj.goals_for - total  (positive means GF was set higher than Stat records)
    Returns (None, None) for unsaved objects.
    """
    if not obj.pk:
        return None, None
    total = (
        Stat.objects.filter(
            team=obj.team,
            matchup__week__season=obj.season,
            matchup__week__division=obj.division,
        ).aggregate(total=Sum("goals"))["total"]
        or 0
    )
    return total, obj.goals_for - total


def _games_have_winners(season):
    """True for seasons from 2022 on, when ties were abolished: overtime or
    a shootout decides every game. Earlier seasons kept their ties."""
    return not (season and season.year and season.year < 2022)


def _record_summary(season, team_stat):
    """What the game page shows as a team's season record, written the same
    way as everywhere else on the site (see ``team_record``)."""
    year = season.year if season else None
    if team_stat is None:
        return {"text": team_record(year, 0, 0), "gf": 0, "ga": 0, "gp": 0}
    return {
        "text": team_record(
            year,
            team_stat.win,
            team_stat.loss,
            otw=team_stat.otw,
            otl=team_stat.otl,
            ties=team_stat.tie,
        ),
        "gf": team_stat.goals_for,
        "ga": team_stat.goals_against,
        "gp": team_stat.win
        + team_stat.otw
        + team_stat.loss
        + team_stat.otl
        + team_stat.tie,
    }


def _apply_default_matchup_filters(request, default_timeframe="upcoming"):
    # Only skip the redirect when the user has already chosen a timeframe.
    # Having season_ids without a timeframe still needs a redirect so the
    # date filter is applied (otherwise future games surface at the top
    # when ordering is descending).
    if request.GET.get("timeframe"):
        return None
    query = request.GET.copy()
    query["timeframe"] = default_timeframe
    # Only inject default season_ids if the user hasn't already selected
    # seasons; preserves an explicit season choice made in the sidebar.
    if not query.get("season_ids"):
        season_ids = sorted(active_season_ids())
        if season_ids:
            query["season_ids"] = ",".join(str(pk) for pk in season_ids)
    return f"{request.path}?{query.urlencode()}"


class PlayerActiveFilter(SimpleListFilter):
    title = "Active Status"
    parameter_name = "is_active"

    def lookups(self, request, model_admin):
        return (
            ("yes", "Active"),
            ("no", "Inactive"),
            ("protected", "Protected from auto-deactivation"),
        )

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(is_active=True)
        if self.value() == "no":
            return queryset.filter(is_active=False)
        if self.value() == "protected":
            return queryset.filter(exclude_from_auto_deactivation=True)
        return queryset


class PlayerAdmin(admin.ModelAdmin):
    search_fields = ["last_name", "first_name"]
    list_select_related = ("player_photo",)
    list_filter = [GoalieListFilter, PlayerActiveFilter]
    list_display = [
        "__str__",
        "is_active",
        "can_play_goalie",
        "exclude_from_auto_deactivation",
    ]
    list_editable = ["is_active", "can_play_goalie", "exclude_from_auto_deactivation"]


def _named_sub_goalies(match):
    """
    {player_id: team_id} for a goalie named on this game (on the goalie status
    page, or by confirming a sub offer) who isn't on either team's regular
    roster. They get a row in the scoresheet's goalie table, so their goals
    against is typed straight in instead of being looked up in the subs
    section.
    """
    named = [
        (match.home_goalie_id, match.hometeam_id),
        (match.away_goalie_id, match.awayteam_id),
    ]
    named = [(pid, tid) for pid, tid in named if pid and tid]
    if not named:
        return {}
    regulars = set(
        Roster.objects.filter(
            team__in=[match.hometeam_id, match.awayteam_id],
            is_substitute=False,
            player_id__in=[pid for pid, _ in named],
        ).values_list("player_id", flat=True)
    )
    subs = {}
    for player_id, team_id in named:
        if player_id not in regulars:
            subs.setdefault(player_id, team_id)
    return subs


def _scoresheet_team_by_player(match):
    """{player_id: team_id} for everyone entered in the scoresheet grid: both
    regular rosters, plus any sub goalie named on the game."""
    team_by_player = {
        r["player_id"]: r["team_id"]
        for r in Roster.objects.filter(
            team__in=[match.hometeam_id, match.awayteam_id],
            is_substitute=False,
            player__isnull=False,
        ).values("player_id", "team_id")
    }
    for player_id, team_id in _named_sub_goalies(match).items():
        team_by_player.setdefault(player_id, team_id)
    return team_by_player


class StatInlineFormSet(forms.BaseInlineFormSet):
    """
    Rejects stats for players who have a row in the scoresheet grid: either
    team's regular roster, and a sub goalie named on the game. The grid saves
    after this section and used to overwrite their rows here without any
    warning.
    """

    def clean(self):
        super().clean()
        match = self.instance
        team_ids = [t for t in (match.hometeam_id, match.awayteam_id) if t]
        if not team_ids:
            return
        roster_team = {
            player_id: team_name
            for player_id, team_name in Roster.objects.filter(
                team_id__in=team_ids, is_substitute=False, player__isnull=False
            ).values_list("player_id", "team__team_name")
        }
        sub_goalies = _named_sub_goalies(match)
        problems = []
        for form in self.forms:
            data = getattr(form, "cleaned_data", None) or {}
            player = data.get("player")
            if data.get("DELETE") or player is None or player.id not in roster_team:
                continue
            problems.append(
                f"{player.first_name} {player.last_name} is on the "
                f"{roster_team[player.id]} roster, so their stats go in the "
                "scoresheet above. Remove them here and enter their stats there."
            )
        for form in self.forms:
            data = getattr(form, "cleaned_data", None) or {}
            player = data.get("player")
            if data.get("DELETE") or player is None or player.id not in sub_goalies:
                continue
            problems.append(
                f"{player.first_name} {player.last_name} is this game's sub "
                "goalie, so their stats go in the goalie row of the scoresheet "
                "above. Remove them here and enter their stats there."
            )
        if problems:
            raise forms.ValidationError(problems)


class StatInline(admin.TabularInline):
    model = Stat
    formset = StatInlineFormSet
    extra = 1
    verbose_name = "sub / other player stat"
    verbose_name_plural = "Subs & other players (not on either roster)"
    # Nearly every row here is a sub goalie, so the goalie numbers come first,
    # in the same order as the goalie rows of the scoresheet above.
    fields = ["player", "team", "goals_against", "empty_net", "goals", "assists"]

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        match_id = request.resolver_match.kwargs.get("object_id")
        if match_id:
            qs = qs.filter(matchup_id=match_id)
            # Rostered (non-substitute) players and a sub goalie named on the
            # game are edited via the scoresheet grid on the change form; the
            # inline only handles other subs and players on neither roster.
            try:
                match = MatchUp.objects.get(id=match_id)
                qs = qs.exclude(player_id__in=list(_scoresheet_team_by_player(match)))
            except MatchUp.DoesNotExist:
                pass
        return qs

    def formfield_for_foreignkey(self, db_field, request=None, **kwargs):
        match_id = request.resolver_match.kwargs.get("object_id")
        if db_field.name == "player" and match_id:
            try:
                match = MatchUp.objects.select_related("hometeam", "awayteam").get(
                    id=match_id
                )
                # Players on either roster for the two teams
                rostered_players = Player.objects.filter(
                    roster__team__in=[match.hometeam, match.awayteam]
                )
                # All active players who are a goalie in any roster, or flagged as
                # able to play goalie (e.g. occasional fill-ins not rostered at 4)
                goalie_players = Player.objects.filter(
                    Q(roster__position1=4)
                    | Q(roster__position2=4)
                    | Q(can_play_goalie=True),
                    is_active=True,
                )
                # Union of both querysets
                kwargs["queryset"] = (rostered_players | goalie_players).distinct()
            except MatchUp.DoesNotExist:
                kwargs["queryset"] = Player.objects.none()
        elif db_field.name == "team" and match_id:
            try:
                match = MatchUp.objects.select_related("hometeam", "awayteam").get(
                    id=match_id
                )
                kwargs["queryset"] = Team.objects.filter(
                    id__in=[match.hometeam.id, match.awayteam.id]
                )
            except MatchUp.DoesNotExist:
                kwargs["queryset"] = Team.objects.none()
        elif db_field.name == "matchup":
            # When editing an existing MatchUp, restrict the inline's matchup
            # dropdown to just this matchup so it doesn't load every game ever.
            if match_id:
                kwargs["queryset"] = MatchUp.objects.filter(id=match_id)
            else:
                kwargs["queryset"] = MatchUp.objects.none()
        return super().formfield_for_foreignkey(db_field, request=request, **kwargs)

    # This method is called when saving each inline form
    def save_new(self, form, commit=True):
        stat = super().save_new(form, commit=False)
        player = stat.player
        team = stat.team
        season = team.season
        # Check if player is already on the roster for this team/season
        if not Roster.objects.filter(
            player=player, team=team, team__season=season
        ).exists():
            # You may want to let the admin choose position, but here we default to Goalie (4)
            Roster.objects.create(
                player=player,
                team=team,
                position1=4,  # Default to Goalie; adjust as needed
                is_substitute=True,
            )
        if commit:
            stat.save()
        return stat


class MatchUpAdmin(admin.ModelAdmin):
    """Admin for managing game logistics: times, dates, teams, refs, and stats."""

    form = MatchUpForm
    list_select_related = (
        "hometeam",
        "hometeam__season",
        "awayteam",
        "awayteam__season",
        "week",
        "week__season",
        "ref1",
        "ref2",
    )
    inlines = [
        StatInline,
    ]
    list_filter = (
        MatchupTimeframeFilter,
        "week__division",
        SeasonMultiFilter,
    )
    search_fields = [
        "awayteam__team_name",
        "hometeam__team_name",
    ]
    list_display = [
        "week",
        "formatted_time",
        "awayteam",
        "hometeam",
        "ref1",
        "ref2",
        "is_postseason",
    ]
    list_display_links = ["week", "formatted_time"]
    ordering = ["-week__date", "-time"]
    list_per_page = 50

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "week",
                    "time",
                    "awayteam",
                    "hometeam",
                    "ref1",
                    "ref2",
                    "notes",
                    "is_postseason",
                    "is_championship",
                )
            },
        ),
    )

    formfield_overrides = {
        models.TimeField: {
            "form_class": TwelveHourTimeField,
            "widget": Time12HourWidget,
        },
    }

    def formatted_time(self, obj):
        if obj.time:
            try:
                return obj.time.strftime("%I:%M %p")
            except ValueError:
                return obj.time
        return None

    formatted_time.short_description = "Time"
    formatted_time.admin_order_field = "time"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        division_id = request.GET.get("week__division__exact")

        if division_id and not request.GET.get("season_ids"):
            current_season_instance = get_current_season_for_division(division_id)
            if current_season_instance:
                qs = qs.filter(week__season=current_season_instance)
        return qs

    def formfield_for_foreignkey(self, db_field, request=None, **kwargs):
        if db_field.name in ["hometeam", "awayteam"]:
            kwargs["queryset"] = Team.objects.filter(is_active=True).select_related(
                "division", "season"
            )
        elif db_field.name == "week":
            matchup_id = request.resolver_match.kwargs.get("object_id")
            week_qs = None
            if matchup_id:
                try:
                    matchup = MatchUp.objects.select_related(
                        "week__season", "hometeam__division"
                    ).get(id=matchup_id)
                    # The game's own week is always offered, even when it is
                    # filed under another division, so the field never shows
                    # blank and the wrong-division banner can explain it.
                    if matchup.week_id:
                        week_qs = Week.objects.filter(
                            Q(
                                division=matchup.hometeam.division,
                                season=matchup.week.season,
                            )
                            | Q(pk=matchup.week_id)
                        )
                    # A game on no week falls through to the weeks of the
                    # seasons in play, so one can be picked.
                except MatchUp.DoesNotExist:
                    logger.warning("Could not find the matchup to filter weeks.")
            if week_qs is None:
                # Adding a game: only the seasons being played or set up,
                # not every week since 2005.
                week_qs = Week.objects.filter(season_id__in=active_season_ids())
            kwargs["queryset"] = week_qs.select_related("season", "division").order_by(
                "-date", "division__division"
            )
        return super().formfield_for_foreignkey(db_field, request=request, **kwargs)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        if (
            obj is None
            or obj.week_id is None
            or not _games_have_winners(obj.week.season)
        ):
            return form_class
        model_admin = self

        class GameResultForm(form_class):
            """Refuses a tied score with no shootout winner: since 2022 every
            game, playoffs included, is decided in overtime or a shootout, so
            a tie is an entry error whichever way the season's standings are
            kept."""

            def clean(self):
                cleaned = super().clean()
                home_goals, away_goals, any_stats = model_admin._posted_goals(
                    request, obj
                )
                shootout = request.POST.get("shootout_winner_is_home", "")
                if (
                    any_stats
                    and home_goals == away_goals
                    and shootout
                    not in (
                        "true",
                        "false",
                    )
                ):
                    raise forms.ValidationError(
                        tied_without_shootout_message(
                            obj.hometeam.team_name,
                            obj.awayteam.team_name,
                            home_goals,
                            away_goals,
                        )
                    )
                return cleaned

        return GameResultForm

    def _posted_goals(self, request, match):
        """(home goals, away goals, any stats at all) as they will stand after
        this save: the scoresheet grid, the sub rows, and any existing stat
        rows neither of those covers."""
        post = request.POST
        totals = {match.hometeam_id: 0, match.awayteam_id: 0}
        any_stats = False
        covered = set()

        def _int(raw):
            try:
                return max(int((raw or "").strip()), 0)
            except ValueError:
                return 0

        raw_ids = post.get("ss-player-ids", "")
        if raw_ids:
            team_by_player = _scoresheet_team_by_player(match)
            for raw in raw_ids.split(","):
                if not raw.strip().isdigit():
                    continue
                pid = int(raw)
                covered.add(pid)
                team_id = team_by_player.get(pid)
                if team_id not in totals:
                    continue
                cells = [
                    post.get(f"ss-{pid}-{f}", "").strip() for f in self._SHEET_FIELDS
                ]
                if any(cells):
                    any_stats = True
                totals[team_id] += _int(post.get(f"ss-{pid}-goals"))

        try:
            total_forms = int(post.get("stat_set-TOTAL_FORMS", "0") or 0)
        except ValueError:
            total_forms = 0
        for i in range(total_forms):
            prefix = f"stat_set-{i}-"
            player = (post.get(prefix + "player") or "").strip()
            if player.isdigit():
                covered.add(int(player))
            if post.get(prefix + "DELETE") or not player:
                continue
            any_stats = True
            team = (post.get(prefix + "team") or "").strip()
            team_id = int(team) if team.isdigit() else None
            if team_id in totals:
                totals[team_id] += _int(post.get(prefix + "goals"))

        for row in Stat.objects.filter(matchup=match).exclude(player_id__in=covered):
            any_stats = True
            if row.team_id in totals:
                totals[row.team_id] += row.goals or 0

        return totals[match.hometeam_id], totals[match.awayteam_id], any_stats

    def render_change_list(self, request, *args, **kwargs):
        extra_context = kwargs.get("extra_context", {})
        recent_seasons = Season.objects.order_by("-year", "-season_type")[:5]
        extra_context["recent_seasons"] = recent_seasons
        kwargs["extra_context"] = extra_context
        return super().render_change_list(request, *args, **kwargs)

    # "Save and add another" creates a blank new matchup, which is never the
    # right action here (matchups are created via WeekAdmin). Remove it so the
    # only choices are "Save" (done → home) and "Save and continue editing".
    show_save_and_add_another = False

    def save_model(self, request, obj, form, change):
        # shootout_winner_is_home is excluded from MatchUpForm and processed here
        # directly from POST so the admin template can label radios with team names.
        raw = request.POST.get("shootout_winner_is_home", "")
        if raw == "true":
            obj.shootout_winner_is_home = True
        elif raw == "false":
            obj.shootout_winner_is_home = False
        else:
            obj.shootout_winner_is_home = None
        # The OT box is rendered in the Game Outcome section, not the form.
        obj.went_to_overtime = (
            bool(request.POST.get("went_to_overtime"))
            or obj.shootout_winner_is_home is not None
        )
        super().save_model(request, obj, form, change)
        if getattr(obj, "goalie_status_reset", False):
            messages.info(
                request,
                f"This game moved to {obj.week.date:%A, %B %-d}, so its goalie "
                "statuses were reset to Unconfirmed and any sub was cleared. "
                "Captains will need to confirm their goalies again.",
            )

    def changelist_view(self, request, extra_context=None):
        redirect_url = _apply_default_matchup_filters(request, default_timeframe="past")
        if redirect_url:
            return redirect(redirect_url)
        return super().changelist_view(request, extra_context=extra_context)

    def response_post_save_change(self, request, obj):
        """After a plain 'Save', return to the admin home where the stats entry
        widget and quick-cancel widget live — not the matchup changelist."""
        return HttpResponseRedirect(reverse("admin:index"))

    @staticmethod
    def next_game_to_enter(match):
        """The next game on the same night still without stats: the one in
        this division first, then any other division that night. Scores are
        entered in one sitting the day after, from paper, so each save goes
        straight to the next sheet in the pile."""
        if not match.week_id:
            return None
        pending = (
            MatchUp.objects.filter(week__date=match.week.date, is_cancelled=False)
            .exclude(pk=match.pk)
            .annotate(stat_count=Count("stat"))
            .filter(stat_count=0)
            .order_by("time", "pk")
        )
        return (
            pending.filter(week_id=match.week_id).first()
            or pending.order_by("week__division__division", "time", "pk").first()
        )

    def response_change(self, request, obj):
        if "_save_next" in request.POST:
            next_game = self.next_game_to_enter(obj)
            if next_game is None:
                messages.success(
                    request,
                    f"Saved. Every game on {obj.week.date:%A, %B %-d} has its "
                    "stats entered.",
                )
                return HttpResponseRedirect(reverse("admin:index"))
            messages.success(
                request,
                f"Saved {obj.awayteam.team_name} at {obj.hometeam.team_name}. "
                f"Next: {next_game.awayteam.team_name} at "
                f"{next_game.hometeam.team_name}.",
            )
            return HttpResponseRedirect(
                reverse("admin:leagues_matchup_change", args=[next_game.pk])
            )
        return super().response_change(request, obj)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        try:
            match = MatchUp.objects.select_related(
                "hometeam",
                "awayteam",
                "home_goalie",
                "away_goalie",
                "week__division",
                "week__season",
            ).get(pk=object_id)
            if match.week is None:
                # Not on any week yet: show the plain form so one can be
                # picked. The scoresheet and records need a week to exist.
                raise MatchUp.DoesNotExist

            roster_entries = Roster.objects.filter(
                team__in=[match.hometeam_id, match.awayteam_id]
            ).values("player_id", "team_id")
            player_team_map = {
                str(r["player_id"]): str(r["team_id"]) for r in roster_entries
            }
            extra_context["player_team_map"] = player_team_map

            home_stat = Team_Stat.objects.filter(
                team=match.hometeam,
                division=match.week.division,
                season=match.week.season,
            ).first()
            away_stat = Team_Stat.objects.filter(
                team=match.awayteam,
                division=match.week.division,
                season=match.week.season,
            ).first()

            # The teams carry their own division and season, so a week that
            # disagrees means the records below won't match and the result
            # would land in the wrong standings. Say so, with a one-click fix.
            extra_context["week_problem"] = match._teams_vs_week_problem(force=True)

            derived = standings_from_games(match.week.season)
            extra_context["standings_from_games"] = derived
            if request.method == "POST":
                went_to_overtime = bool(request.POST.get("went_to_overtime"))
            else:
                went_to_overtime = match.went_to_overtime
            extra_context["went_to_overtime"] = went_to_overtime
            if derived:
                home_stat_form = away_stat_form = None
            else:
                show_tie = not _games_have_winners(match.week.season)
                if request.method == "POST":
                    home_stat_form = TeamStatForm(
                        request.POST,
                        instance=home_stat,
                        prefix="home_stat",
                        show_tie=show_tie,
                    )
                    away_stat_form = TeamStatForm(
                        request.POST,
                        instance=away_stat,
                        prefix="away_stat",
                        show_tie=show_tie,
                    )
                    if home_stat_form.is_valid() and away_stat_form.is_valid():
                        request._home_stat_form = home_stat_form
                        request._away_stat_form = away_stat_form
                        request._matchup_for_stat = match
                else:
                    home_stat_form = TeamStatForm(
                        instance=home_stat, prefix="home_stat", show_tie=show_tie
                    )
                    away_stat_form = TeamStatForm(
                        instance=away_stat, prefix="away_stat", show_tie=show_tie
                    )
                extra_context["switch_url"] = reverse(
                    "admin:leagues_season_switch_to_computed",
                    args=[match.week.season_id],
                )

            # The season records shown at the bottom of the page. Computed
            # seasons show them read-only; hand-kept seasons show GF/GA
            # read-only (they are summed from player stats on save).
            extra_context["home_record"] = _record_summary(match.week.season, home_stat)
            extra_context["away_record"] = _record_summary(match.week.season, away_stat)
            extra_context["home_stat_form"] = home_stat_form
            extra_context["away_stat_form"] = away_stat_form
            extra_context["home_team_name"] = match.hometeam.team_name
            extra_context["away_team_name"] = match.awayteam.team_name
            extra_context["home_team_id"] = match.hometeam.pk
            extra_context["away_team_id"] = match.awayteam.pk
            extra_context["is_postseason"] = match.is_postseason
            extra_context["shootout_winner_is_home"] = match.shootout_winner_is_home

            # Prior GF/GA for each team: totals from all of the team's games
            # this season/division EXCEPT tonight's matchup. The live GF/GA
            # suggestion in the admin adds tonight's player-stat goals (read
            # from the form) on top of these.
            #
            # GA must sum the goals scored by *every* opponent across the
            # team's games — not tonight's opponent's season total — so a
            # multi-team division computes the right number.
            def _prior_gf_ga(team):
                # Regular-season games only — playoff goals never feed the
                # GF/GA shown in standings (matches the save_related recompute).
                prior_matchup_ids = (
                    MatchUp.objects.filter(
                        Q(hometeam=team) | Q(awayteam=team),
                        week__season=match.week.season,
                        week__division=match.week.division,
                    )
                    .exclude(pk=match.pk)
                    .exclude(is_postseason=True)
                    .values_list("pk", flat=True)
                )
                gf = (
                    Stat.objects.filter(
                        matchup_id__in=prior_matchup_ids, team=team
                    ).aggregate(total=Sum("goals"))["total"]
                    or 0
                )
                ga = (
                    Stat.objects.filter(matchup_id__in=prior_matchup_ids)
                    .exclude(team=team)
                    .aggregate(total=Sum("goals"))["total"]
                    or 0
                )
                return gf, ga

            home_prior_gf, home_prior_ga = _prior_gf_ga(match.hometeam)
            away_prior_gf, away_prior_ga = _prior_gf_ga(match.awayteam)
            extra_context["stat_prior"] = {
                "home_gf": home_prior_gf,
                "home_ga": home_prior_ga,
                "away_gf": away_prior_gf,
                "away_ga": away_prior_ga,
            }

            # Scoresheet grid: both rosters with existing stats prefilled.
            # Rostered players are entered here (the roster IS the form);
            # the Stat inline below only handles subs / unrostered players.
            existing_stats = {}
            for stat_row in Stat.objects.filter(matchup=match).order_by("pk"):
                existing_stats.setdefault(stat_row.player_id, stat_row)

            # When a save fails validation and the form is shown again, keep
            # what the admin typed instead of reverting to the saved stats.
            resubmitted = request.method == "POST" and "ss-player-ids" in request.POST

            def _cell(stat_row, player_id, field):
                if resubmitted:
                    return request.POST.get(f"ss-{player_id}-{field}", "")
                return getattr(stat_row, field) if stat_row else ""

            sub_goalies = _named_sub_goalies(match)

            def _sheet_rows(team, named_goalie):
                rows = []
                roster_qs = (
                    Roster.objects.filter(team=team, is_substitute=False)
                    .select_related("player")
                    .order_by("player__last_name", "player__first_name")
                )
                for entry in roster_qs:
                    if not entry.player_id:
                        continue
                    stat_row = existing_stats.get(entry.player_id)
                    # A regular who was named as this game's goalie (a wing
                    # filling in, say) moves down to the goalie rows so their
                    # goals against can be typed.
                    is_goalie = 4 in (entry.position1, entry.position2) or (
                        named_goalie is not None and named_goalie.pk == entry.player_id
                    )
                    rows.append(
                        {
                            "player_id": entry.player_id,
                            "name": (
                                f"{entry.player.first_name} "
                                f"{entry.player.last_name}"
                            ),
                            "is_goalie": is_goalie,
                            "is_captain": entry.is_captain,
                            **{
                                field: _cell(stat_row, entry.player_id, field)
                                for field in self._SHEET_FIELDS
                            },
                        }
                    )
                # A sub goalie named on the game gets a goalie row too, so
                # nobody has to find them in the subs section below.
                if (
                    named_goalie is not None
                    and sub_goalies.get(named_goalie.pk) == team.pk
                ):
                    stat_row = existing_stats.get(named_goalie.pk)
                    rows.append(
                        {
                            "player_id": named_goalie.pk,
                            "name": (
                                f"{named_goalie.first_name} "
                                f"{named_goalie.last_name}"
                            ),
                            "is_goalie": True,
                            "is_captain": False,
                            "is_sub": True,
                            **{
                                field: _cell(stat_row, named_goalie.pk, field)
                                for field in self._SHEET_FIELDS
                            },
                        }
                    )
                # Split like a paper scoresheet: players up top, goalies
                # at the bottom with their own GA/EN columns.
                return {
                    "players": [r for r in rows if not r["is_goalie"]],
                    "goalies": [r for r in rows if r["is_goalie"]],
                }

            away_rows = _sheet_rows(match.awayteam, match.away_goalie)
            home_rows = _sheet_rows(match.hometeam, match.home_goalie)
            extra_context["scoresheet"] = {
                "away": {"team": match.awayteam, **away_rows},
                "home": {"team": match.hometeam, **home_rows},
            }
            extra_context["scoresheet_player_ids"] = ",".join(
                str(r["player_id"])
                for side in (away_rows, home_rows)
                for r in side["players"] + side["goalies"]
            )

        except MatchUp.DoesNotExist:
            extra_context["player_team_map"] = {}
        return super().change_view(
            request, object_id, form_url=form_url, extra_context=extra_context
        )

    # Scoresheet-grid fields are named ss-<player_id>-<field>. Blank means
    # "no stat row" (deletes an existing row); an explicit 0 is a real value,
    # which is how a goalie shutout (0 GA) gets recorded as a played game.
    _SHEET_FIELDS = ("goals", "assists", "goals_against", "empty_net")

    def _process_scoresheet(self, request, match):
        raw_ids = request.POST.get("ss-player-ids", "")
        if not raw_ids:
            return
        player_ids = [int(pid) for pid in raw_ids.split(",") if pid.strip().isdigit()]
        if not player_ids:
            return

        team_by_player = _scoresheet_team_by_player(match)
        sub_goalies = _named_sub_goalies(match)

        def _parse(pid, field):
            raw = request.POST.get(f"ss-{pid}-{field}", "").strip()
            if raw == "":
                return None
            try:
                return max(int(raw), 0)
            except ValueError:
                return None

        for pid in player_ids:
            team_id = team_by_player.get(pid)
            if team_id is None:
                continue
            values = {f: _parse(pid, f) for f in self._SHEET_FIELDS}
            existing = list(
                Stat.objects.filter(matchup=match, player_id=pid).order_by("pk")
            )
            if all(v is None for v in values.values()):
                if existing:
                    Stat.objects.filter(matchup=match, player_id=pid).delete()
                continue
            stat = existing[0] if existing else Stat(matchup=match, player_id=pid)
            stat.team_id = team_id
            stat.goals = values["goals"] or 0
            stat.assists = values["assists"] or 0
            stat.goals_against = values["goals_against"] or 0
            stat.empty_net = values["empty_net"] or 0
            stat.save()
            # Same as a sub entered in the section below: playing for the team
            # puts them on its roster as a substitute goalie.
            if (
                pid in sub_goalies
                and not Roster.objects.filter(player_id=pid, team_id=team_id).exists()
            ):
                Roster.objects.create(
                    player_id=pid, team_id=team_id, position1=4, is_substitute=True
                )
            # Collapse accidental duplicate rows into the one we just saved.
            for dup in existing[1:]:
                dup.delete()

    def save_related(self, request, form, formsets, change):
        # One standings rebuild per save instead of one per stat row.
        with standings_recompute_deferred():
            self._save_related(request, form, formsets, change)

    def _save_related(self, request, form, formsets, change):
        match = getattr(request, "_matchup_for_stat", None)
        season = match.week.season if match else None
        division = match.week.division if match else None

        # Postseason games never affect the regular-season standings record:
        # no win/loss, and their goals are excluded from GF/GA. Standings exist
        # to seed the playoffs, so playoff results must not feed back into them.
        # Read from the just-saved instance so toggling postseason in this same
        # save is respected (save_model runs before save_related).
        is_postseason = bool(match and match.is_postseason)
        saved_match = getattr(form, "instance", None)
        if saved_match is not None and hasattr(saved_match, "is_postseason"):
            is_postseason = bool(saved_match.is_postseason)

        # Capture which teams already have stats BEFORE the inline save runs.
        # super().save_related() processes deletions, so querying afterwards
        # would return an empty set for teams whose stats were just deleted,
        # causing GF/GA to silently keep their old values.
        had_stats = {}
        if match and not is_postseason:
            for team in [match.hometeam, match.awayteam]:
                had_stats[team.pk] = (
                    Stat.objects.filter(
                        team=team,
                        matchup__week__season=season,
                        matchup__week__division=division,
                    )
                    .exclude(matchup__is_postseason=True)
                    .exists()
                )

        super().save_related(request, form, formsets, change)

        # Apply scoresheet-grid entries (rostered players) after the inline
        # save and BEFORE the Team_Stat GF/GA recompute below, so tonight's
        # grid entries are included in the totals.
        saved = getattr(form, "instance", None)
        if saved is not None and saved.pk:
            self._process_scoresheet(request, saved)

        # Skip the Team_Stat write entirely for postseason games.
        if not match or is_postseason:
            return
        for attr, team in [
            ("_home_stat_form", match.hometeam),
            ("_away_stat_form", match.awayteam),
        ]:
            stat_form = getattr(request, attr, None)
            if not (stat_form and stat_form.is_valid()):
                continue
            team_stat = stat_form.save(commit=False)
            if not team_stat.pk:
                team_stat.team = team
                team_stat.division = division
                team_stat.season = season
            team_stat.save()
            # Regular-season goals only — playoff goals never count toward the
            # GF/GA shown in standings.
            stat_qs = Stat.objects.filter(
                team=team,
                matchup__week__season=season,
                matchup__week__division=division,
            ).exclude(matchup__is_postseason=True)
            # Recompute GF/GA whenever stats exist now OR existed before this
            # save. The second condition handles full deletions: without it,
            # removing all stat rows would leave GF/GA at their previous values.
            if stat_qs.exists() or had_stats.get(team.pk, False):
                gf = stat_qs.aggregate(total=Sum("goals"))["total"] or 0
                team_matchup_ids = (
                    MatchUp.objects.filter(
                        Q(hometeam=team) | Q(awayteam=team),
                        week__season=season,
                        week__division=division,
                    )
                    .exclude(is_postseason=True)
                    .values_list("pk", flat=True)
                )
                ga = (
                    Stat.objects.filter(matchup_id__in=team_matchup_ids)
                    .exclude(team=team)
                    .aggregate(total=Sum("goals"))["total"]
                    or 0
                )
                team_stat.goals_for = gf
                team_stat.goals_against = ga
                team_stat.save(update_fields=["goals_for", "goals_against"])

    class Media:
        js = ("admin/js/stat_autofill_team.js",)

    def fix_week_division_view(self, request, matchup_id):
        """Move a game whose week is filed under the wrong division onto a
        week in the teams' own division (the one-click fix for the banner on
        the game page)."""
        match = get_object_or_404(
            MatchUp.objects.select_related(
                "week__division", "week__season", "hometeam__division", "awayteam"
            ),
            pk=matchup_id,
        )
        change_url = reverse("admin:leagues_matchup_change", args=[match.pk])
        if request.method != "POST":
            return redirect(change_url)
        home, away, week = match.hometeam, match.awayteam, match.week
        if home.division_id != away.division_id:
            messages.error(
                request,
                f"{home.team_name} and {away.team_name} are in different "
                "divisions, so there is no single division to move this game to. "
                "Change one of the teams instead.",
            )
            return redirect(change_url)
        if home.division_id == week.division_id:
            messages.info(request, "This game is already on the right week.")
            return redirect(change_url)

        to_move = MatchUp.objects.filter(
            week=week, hometeam__division_id=home.division_id
        )
        with transaction.atomic():
            target = (
                Week.objects.filter(
                    date=week.date, season=week.season, division=home.division
                )
                .exclude(pk=week.pk)
                .first()
            )
            others_remain = (
                MatchUp.objects.filter(week=week)
                .exclude(pk__in=to_move.values_list("pk", flat=True))
                .exists()
            )
            if target is None and not others_remain:
                # Every game on the week belongs to the teams' division, so
                # the week itself was simply filed wrongly.
                old_division = week.division
                week.division = home.division
                week.save()
                target = week
            else:
                old_division = week.division
                if target is None:
                    target = Week.objects.create(
                        date=week.date, season=week.season, division=home.division
                    )
                to_move.update(week=target)
                if not MatchUp.objects.filter(week=week).exists():
                    week.delete()
        # update() skips the per-game signals, so refresh both standings.
        recompute_team_stats(target.season_id, old_division.pk)
        recompute_team_stats(target.season_id, target.division_id)
        messages.success(
            request,
            f"Moved the {week.date:%A, %B %-d} games for {home.division} from "
            f"{old_division} to {home.division}. The records below now match.",
        )
        return redirect(change_url)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:matchup_id>/fix-week-division/",
                self.admin_site.admin_view(self.fix_week_division_view),
                name="leagues_matchup_fix_week_division",
            ),
            path(
                "schedule/",
                self.admin_site.admin_view(self.schedule_manager_view),
                name="leagues_matchup_schedule_manager",
            ),
        ]
        return custom_urls + urls

    def schedule_manager_view(self, request):
        import datetime as dt
        from collections import defaultdict as _defaultdict

        today = date.today()

        # ------------------------------------------------------------------ #
        # POST — save edits + create new matchups                             #
        # ------------------------------------------------------------------ #
        if request.method == "POST":
            division_id = request.POST.get("division_id", "")
            filter_date = request.POST.get("filter_date", "")
            updated = 0
            added = 0

            # --- Update existing matchups ---
            pks_raw = request.POST.get("matchup_pks", "")
            matchup_pks = [int(pk) for pk in pks_raw.split(",") if pk.strip().isdigit()]
            for matchup in MatchUp.objects.filter(pk__in=matchup_pks).select_related(
                "week__division", "week__season"
            ):
                new_date_str = request.POST.get(f"m_{matchup.pk}_date", "")
                new_time_str = request.POST.get(f"m_{matchup.pk}_time", "")
                changed = False

                if new_date_str:
                    try:
                        new_date_val = dt.datetime.strptime(
                            new_date_str, "%Y-%m-%d"
                        ).date()
                    except ValueError:
                        continue
                    if new_date_val != matchup.week.date:
                        week, _ = Week.objects.get_or_create(
                            division=matchup.week.division,
                            season=matchup.week.season,
                            date=new_date_val,
                            defaults={"is_cancelled": False},
                        )
                        matchup.week = week
                        changed = True

                if new_time_str:
                    try:
                        new_time_val = dt.datetime.strptime(
                            new_time_str, "%H:%M"
                        ).time()
                    except ValueError:
                        continue
                    if new_time_val != matchup.time:
                        matchup.time = new_time_val
                        changed = True

                if changed:
                    matchup.save()
                    updated += 1

            # --- Create new matchups ---
            new_row_count = int(request.POST.get("new_row_count", 0) or 0)
            for i in range(new_row_count):
                date_str = request.POST.get(f"new_{i}_date", "").strip()
                time_str = request.POST.get(f"new_{i}_time", "").strip()
                away_id = request.POST.get(f"new_{i}_away", "").strip()
                home_id = request.POST.get(f"new_{i}_home", "").strip()
                div_id = (
                    request.POST.get(f"new_{i}_division_id", "").strip() or division_id
                )
                if not all([date_str, time_str, away_id, home_id, div_id]):
                    continue
                try:
                    new_date_val = dt.datetime.strptime(date_str, "%Y-%m-%d").date()
                    new_time_val = dt.datetime.strptime(time_str, "%H:%M").time()
                    away_team = Team.objects.get(pk=int(away_id))
                    home_team = Team.objects.get(pk=int(home_id))
                    division_obj = Division.objects.get(pk=int(div_id))
                except (ValueError, Team.DoesNotExist, Division.DoesNotExist):
                    continue
                # The teams already know their division and season, so the
                # week is filed where they play rather than where the page's
                # dropdown happened to be left.
                division_obj = home_team.division or division_obj
                season = home_team.season or away_team.season or newest_season()
                if not season:
                    continue
                week, _ = Week.objects.get_or_create(
                    division=division_obj,
                    season=season,
                    date=new_date_val,
                    defaults={"is_cancelled": False},
                )
                MatchUp.objects.create(
                    week=week,
                    time=new_time_val,
                    awayteam=away_team,
                    hometeam=home_team,
                )
                added += 1

            # Build result message
            parts = []
            if added:
                parts.append(f"{added} game{'s' if added != 1 else ''} added")
            if updated:
                parts.append(f"{updated} game{'s' if updated != 1 else ''} updated")
            if parts:
                messages.success(request, ", ".join(parts).capitalize() + ".")
            else:
                messages.info(request, "No changes were made.")

            params = {}
            if division_id:
                params["division_id"] = division_id
            if filter_date:
                params["filter_date"] = filter_date
            redirect_url = reverse("admin:leagues_matchup_schedule_manager")
            if params:
                redirect_url += "?" + urlencode(params)
            return HttpResponseRedirect(redirect_url)

        # ------------------------------------------------------------------ #
        # GET — render filter + table                                          #
        # ------------------------------------------------------------------ #
        division_id = request.GET.get("division_id", "")
        filter_date = request.GET.get("filter_date", "")

        all_divisions = (
            Division.objects.filter(week__date__gte=today)
            .distinct()
            .order_by("division")
        )

        matchups_by_date = {}
        matchup_pks_str = ""

        if division_id or filter_date:
            qs = (
                MatchUp.objects.filter(week__date__gte=today, is_cancelled=False)
                .select_related(
                    "hometeam", "awayteam", "week__division", "week__season"
                )
                .order_by("week__date", "time")
            )
            if division_id:
                qs = qs.filter(week__division_id=division_id)
            if filter_date:
                qs = qs.filter(week__date=filter_date)

            for m in qs:
                matchups_by_date.setdefault(m.week.date, []).append(m)
            matchup_pks_str = ",".join(
                str(m.pk) for games in matchups_by_date.values() for m in games
            )

        # Teams grouped by division — used by JS to populate add-row dropdowns
        teams_by_div = _defaultdict(list)
        for team in (
            Team.objects.filter(is_active=True)
            .select_related("division")
            .order_by("team_name")
        ):
            if team.division_id:
                teams_by_div[str(team.division_id)].append(
                    {"id": team.pk, "name": team.team_name}
                )

        context = {
            **self.admin_site.each_context(request),
            "title": "Manage Schedule",
            "all_divisions": all_divisions,
            "division_id": division_id,
            "filter_date": filter_date,
            "matchups_by_date": matchups_by_date,
            "matchup_pks_str": matchup_pks_str,
            "has_filters": bool(division_id or filter_date),
            "has_results": bool(matchups_by_date),
            "teams_by_division": dict(teams_by_div),
            "division_names": {str(d.pk): str(d) for d in all_divisions},
            "opts": self.model._meta,
        }
        return render(request, "admin/leagues/matchup/schedule_manager.html", context)

    def lookup_allowed(self, lookup, value):
        if lookup in {"season_ids", "timeframe"}:
            return True
        return super().lookup_allowed(lookup, value)


class GoalieSubOfferInline(admin.TabularInline):
    """Volunteers from the public board, shown on a game's goalie status page."""

    model = GoalieSubOffer
    extra = 0
    fields = ("name", "phone", "note", "status", "created_at")
    readonly_fields = ("name", "phone", "note", "created_at")
    verbose_name = "volunteer from the board"
    verbose_name_plural = (
        "Volunteers from the board (confirm one to name them as goalie)"
    )

    def has_add_permission(self, request, obj=None):
        return False


class MatchUpGoalieStatusAdmin(admin.ModelAdmin):
    """
    Dedicated admin for managing goalie statuses.
    Optimized for quick goalie assignment and status updates.
    """

    list_select_related = (
        "hometeam",
        "hometeam__season",
        "awayteam",
        "awayteam__season",
        "week",
        "week__season",
        "away_goalie",
        "home_goalie",
    )
    list_filter = (
        MatchupTimeframeFilter,
        "week__division",
        SeasonMultiFilter,
        "away_goalie_status",
        "home_goalie_status",
    )
    search_fields = [
        "awayteam__team_name",
        "hometeam__team_name",
        "away_goalie__first_name",
        "away_goalie__last_name",
        "home_goalie__first_name",
        "home_goalie__last_name",
    ]
    list_display = [
        "week",
        "formatted_time",
        "awayteam",
        "away_goalie",
        "away_goalie_status",
        "hometeam",
        "home_goalie",
        "home_goalie_status",
    ]
    list_editable = [
        "away_goalie",
        "away_goalie_status",
        "home_goalie",
        "home_goalie_status",
    ]
    list_display_links = ["week", "formatted_time"]
    ordering = ["week__date", "time"]
    list_per_page = 50
    # Lets an admin narrow the list to one game day, then reset or edit it.
    date_hierarchy = "week__date"
    actions = ["reset_goalie_statuses_action"]
    inlines = [GoalieSubOfferInline]

    def save_formset(self, request, form, formset, change):
        """Setting a volunteer to Confirmed names them as the goalie."""
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for offer in instances:
            if (
                isinstance(offer, GoalieSubOffer)
                and offer.status == GoalieSubOffer.STATUS_CONFIRMED
                and offer.confirmed_at is None
            ):
                offer.status = GoalieSubOffer.STATUS_OFFERED
                offer.save()
                confirm_offer(
                    offer,
                    reported_by=request.user.get_username(),
                    source=GoalieStatusChange.SOURCE_ADMIN,
                )
            else:
                offer.save()
        formset.save_m2m()

    @admin.action(description="Reset goalie status to Unconfirmed (clears subs)")
    def reset_goalie_statuses_action(self, request, queryset):
        reset = reset_goalie_statuses(queryset)
        if reset:
            messages.success(
                request,
                f"Reset goalie status to Unconfirmed on {reset} "
                f"game{'s' if reset != 1 else ''} and cleared any subs. "
                "Captains will need to confirm their goalies again.",
            )
        else:
            messages.info(
                request, "The selected games were already Unconfirmed with no sub."
            )

    fieldsets = (
        (
            "Match Info (Read Only)",
            {
                "fields": ("week", "time", "awayteam", "hometeam"),
                "classes": ("collapse",),
            },
        ),
        (
            "Away Team Goalie",
            {
                "fields": ("away_goalie", "away_goalie_status"),
            },
        ),
        (
            "Home Team Goalie",
            {
                "fields": ("home_goalie", "home_goalie_status"),
            },
        ),
    )

    def get_readonly_fields(self, request, obj=None):
        # Make match info read-only since this admin is just for goalie status
        return ["week", "time", "awayteam", "hometeam"]

    def has_add_permission(self, request):
        # Don't allow adding matchups from this admin - use main MatchUp admin
        return False

    def has_delete_permission(self, request, obj=None):
        # Don't allow deleting matchups from this admin
        return False

    def away_goalie_status_display(self, obj):
        status_colors = {1: "green", 2: "red", 3: "orange"}
        status = obj.away_goalie_status
        color = status_colors.get(status, "gray")
        label = obj.get_away_goalie_status_display()
        return format_html('<span style="color: {};">{}</span>', color, label)

    away_goalie_status_display.short_description = "Away Goalie"
    away_goalie_status_display.admin_order_field = "away_goalie_status"

    def home_goalie_status_display(self, obj):
        status_colors = {1: "green", 2: "red", 3: "orange"}
        status = obj.home_goalie_status
        color = status_colors.get(status, "gray")
        label = obj.get_home_goalie_status_display()
        return format_html('<span style="color: {};">{}</span>', color, label)

    home_goalie_status_display.short_description = "Home Goalie"
    home_goalie_status_display.admin_order_field = "home_goalie_status"

    def formatted_time(self, obj):
        if obj.time:
            try:
                return obj.time.strftime("%I:%M %p")
            except ValueError:
                return obj.time
        return None

    formatted_time.short_description = "Time"
    formatted_time.admin_order_field = "time"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        division_id = request.GET.get("week__division__exact")

        if division_id and not request.GET.get("season_ids"):
            current_season_instance = get_current_season_for_division(division_id)
            if current_season_instance:
                qs = qs.filter(week__season=current_season_instance)

        goalie_roster = Prefetch(
            "roster_set",
            queryset=Roster.objects.filter(
                Q(position1=4) | Q(position2=4), is_substitute=False
            ).select_related("player"),
        )
        qs = qs.prefetch_related(
            Prefetch("awayteam__roster_set", queryset=goalie_roster.queryset),
            Prefetch("hometeam__roster_set", queryset=goalie_roster.queryset),
        )
        return qs

    def _get_goalie_queryset(self):
        """Get the filtered queryset of goalies for dropdown fields."""
        from datetime import date

        current_year = date.today().year
        recent_years = [current_year, current_year - 1, current_year - 2]

        # Use a subquery approach for better performance
        goalie_player_ids = Roster.objects.filter(
            Q(position1=4) | Q(position2=4)
        ).values_list("player_id", flat=True)

        return (
            Player.objects.filter(Q(id__in=goalie_player_ids) | Q(can_play_goalie=True))
            .filter(Q(is_active=True) | Q(roster__team__season__year__in=recent_years))
            .distinct()
            .order_by("last_name", "first_name")
        )

    def get_changelist_form(self, request, **kwargs):
        # Cache goalie choices on the request to avoid re-querying
        if not hasattr(request, "_goalie_choices_cache"):
            goalie_qs = self._get_goalie_queryset()
            # Evaluate queryset once and cache as list of tuples
            request._goalie_choices_cache = [("", "---------")] + [
                (p.pk, str(p)) for p in goalie_qs
            ]

        goalie_choices = request._goalie_choices_cache
        list_editable_fields = list(self.list_editable)

        class MatchUpGoalieForm(forms.ModelForm):
            away_goalie = forms.ChoiceField(
                choices=goalie_choices,
                required=False,
                label="Away Goalie",
            )
            home_goalie = forms.ChoiceField(
                choices=goalie_choices,
                required=False,
                label="Home Goalie",
            )

            class Meta:
                model = MatchUpGoalieStatus
                fields = list_editable_fields

            def clean_away_goalie(self):
                value = self.cleaned_data.get("away_goalie")
                if value == "" or value is None:
                    return None
                return Player.objects.get(pk=value)

            def clean_home_goalie(self):
                value = self.cleaned_data.get("home_goalie")
                if value == "" or value is None:
                    return None
                return Player.objects.get(pk=value)

        return MatchUpGoalieForm

    def formfield_for_foreignkey(self, db_field, request=None, **kwargs):
        if db_field.name in ["away_goalie", "home_goalie"]:
            kwargs["queryset"] = self._get_goalie_queryset()
        return super().formfield_for_foreignkey(db_field, request=request, **kwargs)

    def get_changelist_formset(self, request, **kwargs):
        from django.forms.models import BaseModelFormSet

        class MatchUpGoalieFormSet(BaseModelFormSet):
            def _construct_form(self, i, **form_kwargs):
                form = super()._construct_form(i, **form_kwargs)
                instance = getattr(form, "instance", None)
                if not instance:
                    return form
                away_roster_goalie = None
                home_roster_goalie = None
                # Use prefetched roster data to avoid N+1 queries
                if instance.awayteam_id:
                    prefetched_away = getattr(
                        instance.awayteam, "_prefetched_objects_cache", {}
                    ).get("roster_set")
                    if prefetched_away is not None:
                        away_roster_goalie = _get_team_roster_goalie(
                            instance.awayteam, prefetched_roster=list(prefetched_away)
                        )
                    else:
                        away_roster_goalie = _get_team_roster_goalie(instance.awayteam)
                    form.fields["away_goalie"].widget.attrs["data-roster-goalie-id"] = (
                        str(away_roster_goalie.pk) if away_roster_goalie else ""
                    )
                if instance.hometeam_id:
                    prefetched_home = getattr(
                        instance.hometeam, "_prefetched_objects_cache", {}
                    ).get("roster_set")
                    if prefetched_home is not None:
                        home_roster_goalie = _get_team_roster_goalie(
                            instance.hometeam, prefetched_roster=list(prefetched_home)
                        )
                    else:
                        home_roster_goalie = _get_team_roster_goalie(instance.hometeam)
                    form.fields["home_goalie"].widget.attrs["data-roster-goalie-id"] = (
                        str(home_roster_goalie.pk) if home_roster_goalie else ""
                    )

                # Set initial values for ChoiceField (needs to be pk, not object)
                if instance.away_goalie_id:
                    form.initial["away_goalie"] = instance.away_goalie_id
                elif (
                    instance.away_goalie_status == 3
                    and instance.awayteam_id
                    and away_roster_goalie
                ):
                    form.initial["away_goalie"] = away_roster_goalie.pk

                if instance.home_goalie_id:
                    form.initial["home_goalie"] = instance.home_goalie_id
                elif (
                    instance.home_goalie_status == 3
                    and instance.hometeam_id
                    and home_roster_goalie
                ):
                    form.initial["home_goalie"] = home_roster_goalie.pk

                return form

        kwargs["formset"] = MatchUpGoalieFormSet
        return super().get_changelist_formset(request, **kwargs)

    class Media:
        js = ("admin/js/goalie_status_admin.js",)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "add-goalie-sub/",
                self.admin_site.admin_view(self.add_goalie_sub_view),
                name="leagues_matchupgoaliestatus_add_goalie_sub",
            ),
        ]
        return custom_urls + urls

    def add_goalie_sub_view(self, request):
        """Custom view to add a new goalie sub (Player + Roster entry)."""
        from .models import Team

        class AddGoalieSubForm(forms.Form):
            first_name = forms.CharField(max_length=100)
            last_name = forms.CharField(max_length=100)
            team = forms.ModelChoiceField(
                queryset=Team.objects.filter(is_active=True).select_related(
                    "division", "season"
                ),
                required=True,
                help_text="Team to add the goalie sub to",
            )
            email = forms.EmailField(required=False)

        if request.method == "POST":
            form = AddGoalieSubForm(request.POST)
            if form.is_valid():
                # Create the player
                player = Player.objects.create(
                    first_name=form.cleaned_data["first_name"],
                    last_name=form.cleaned_data["last_name"],
                    email=form.cleaned_data["email"] or None,
                    is_active=True,
                )
                # Create roster entry as substitute goalie
                team = form.cleaned_data["team"]
                Roster.objects.create(
                    player=player,
                    team=team,
                    position1=4,  # Goalie position
                    is_substitute=True,
                )
                messages.success(
                    request,
                    f"Successfully added {player.first_name} {player.last_name} as a goalie sub for {team}.",
                )
                # Redirect back to goalie status list with preserved filters
                redirect_url = reverse("admin:leagues_matchupgoaliestatus_changelist")
                if request.GET.get("_popup"):
                    return render(
                        request,
                        "admin/leagues/matchupgoaliestatus/add_goalie_sub_done.html",
                        {"player": player},
                    )
                return HttpResponseRedirect(redirect_url)
        else:
            form = AddGoalieSubForm()

        context = {
            **self.admin_site.each_context(request),
            "title": "Add Goalie Sub",
            "form": form,
            "opts": self.model._meta,
            "is_popup": request.GET.get("_popup"),
        }
        return render(
            request, "admin/leagues/matchupgoaliestatus/add_goalie_sub.html", context
        )

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["add_goalie_sub_url"] = reverse(
            "admin:leagues_matchupgoaliestatus_add_goalie_sub"
        )
        redirect_url = _apply_default_matchup_filters(request)
        if redirect_url:
            return redirect(redirect_url)
        return super().changelist_view(request, extra_context=extra_context)

    def render_change_list(self, request, *args, **kwargs):
        extra_context = kwargs.get("extra_context", {})
        recent_seasons = Season.objects.order_by("-year", "-season_type")[:5]
        extra_context["recent_seasons"] = recent_seasons
        kwargs["extra_context"] = extra_context
        return super().render_change_list(request, *args, **kwargs)

    def lookup_allowed(self, lookup, value):
        if lookup in {"season_ids", "timeframe"}:
            return True
        return super().lookup_allowed(lookup, value)


class WeekGamesFormSet(forms.BaseInlineFormSet):
    """Every game on a week must be between teams of one division and one
    season, so the week can take both from them."""

    def clean(self):
        super().clean()
        divisions, seasons = {}, {}
        for form in self.forms:
            data = getattr(form, "cleaned_data", None) or {}
            if data.get("DELETE"):
                continue
            for team in (data.get("hometeam"), data.get("awayteam")):
                if team is None:
                    continue
                divisions.setdefault(team.division_id, team)
                seasons.setdefault(team.season_id, team)
        problems = []
        if len(divisions) > 1:
            names = " and ".join(
                f"{t.team_name} ({t.division})" for t in divisions.values()
            )
            problems.append(
                f"These games mix divisions: {names}. A week holds one "
                "division's games, so make a separate week for the other division."
            )
        if len(seasons) > 1:
            names = " and ".join(
                f"{t.team_name} ({t.season})" for t in seasons.values()
            )
            problems.append(
                f"These games mix seasons: {names}. Pick teams from one season."
            )
        if problems:
            raise forms.ValidationError(problems)


class MatchUpInline(admin.TabularInline):
    model = MatchUp
    form = MatchUpForm
    formset = WeekGamesFormSet
    extra = 4
    raw_id_fields = ["awayteam", "hometeam"]

    formfield_overrides = {
        models.TimeField: {
            "form_class": TwelveHourTimeField,
            "widget": Time12HourWidget,
        },
    }

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        # Get the week_id from the URL parameters
        week_id = request.resolver_match.kwargs.get("object_id")
        if week_id:
            qs = qs.filter(week_id=week_id)
        else:
            current_season = get_current_season()
            if current_season:
                qs = qs.filter(week__season=current_season)
        logger.debug(f"MatchUpInline queryset: {qs.query}")
        return qs


class WeekAdminForm(forms.ModelForm):
    """Season is optional: it is taken from the teams in the week's games."""

    class Meta:
        model = Week
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["season"].required = False
        self.fields["season"].help_text = (
            "Leave blank: the season comes from the teams in the games below "
            "(or the newest season with teams in this division)."
        )


class WeekAdmin(admin.ModelAdmin):
    form = WeekAdminForm
    list_select_related = (
        "division",
        "season",
    )
    inlines = [
        MatchUpInline,
    ]

    @staticmethod
    def _season_from_posted_games(request):
        """The season of the first team in the posted inline games."""
        post = request.POST
        try:
            total = int(post.get("matchup_set-TOTAL_FORMS", "0") or 0)
        except ValueError:
            return None
        for i in range(total):
            prefix = f"matchup_set-{i}-"
            if post.get(prefix + "DELETE"):
                continue
            for field in ("hometeam", "awayteam"):
                raw = (post.get(prefix + field) or "").strip()
                if raw.isdigit():
                    season = (
                        Team.objects.filter(pk=int(raw))
                        .exclude(season__isnull=True)
                        .values_list("season", flat=True)
                        .first()
                    )
                    if season:
                        return Season.objects.get(pk=season)
        return None

    def save_model(self, request, obj, form, change):
        if obj.season_id is None:
            obj.season = self._season_from_posted_games(request) or season_for_new_week(
                obj.division_id
            )
        super().save_model(request, obj, form, change)

    list_display = ["__str__", "is_cancelled"]
    list_editable = ["is_cancelled"]
    list_display_links = ["__str__"]
    list_filter = ["division", "season", "is_cancelled"]

    actions = ["show_all_seasons", "reset_goalie_statuses_action"]

    def show_all_seasons(self, request, queryset):
        return queryset

    show_all_seasons.short_description = "Show All Seasons"

    @admin.action(
        description="Reset goalie statuses to Unconfirmed for these weeks' games"
    )
    def reset_goalie_statuses_action(self, request, queryset):
        reset = reset_goalie_statuses(MatchUp.objects.filter(week__in=queryset))
        if reset:
            messages.success(
                request,
                f"Reset goalie status to Unconfirmed on {reset} "
                f"game{'s' if reset != 1 else ''} and cleared any subs. "
                "Captains will need to confirm their goalies again.",
            )
        else:
            messages.info(request, "Those games were already Unconfirmed with no sub.")

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        week = form.instance
        if getattr(week, "rescheduled_from", None) is None:
            return
        # Week.save() already reset the games, but an edited inline row is
        # saved afterwards with the goalie values it was loaded with, so
        # apply the reset once more now that every inline has been saved.
        reset = max(week.reset_goalie_statuses(), week.goalie_statuses_reset)
        if reset:
            messages.info(
                request,
                f"Games moved from {week.rescheduled_from:%A, %B %-d} to "
                f"{week.date:%A, %B %-d}: goalie statuses on {reset} "
                f"game{'s' if reset != 1 else ''} were reset to Unconfirmed and "
                "any subs were cleared. Captains will need to confirm their "
                "goalies again.",
            )

    def changelist_view(self, request, extra_context=None):
        if not request.GET.get("season__id__exact"):
            season = newest_active_season()
            if season:
                query_string = urlencode({"season__id__exact": season.id})
                url = f"{request.path}?{query_string}"
                return redirect(url)
        return super().changelist_view(request, extra_context=extra_context)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        season_id = request.GET.get("season__id__exact")
        if season_id:
            qs = qs.filter(season_id=season_id)
        return qs

    def render_change_list(self, request, *args, **kwargs):
        extra_context = kwargs.get("extra_context", {})
        recent_seasons = Season.objects.order_by("-year", "-season_type")[:5]
        extra_context["recent_seasons"] = recent_seasons
        kwargs["extra_context"] = extra_context
        return super().render_change_list(request, *args, **kwargs)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "quick-cancel-week/<int:week_id>/",
                self.admin_site.admin_view(self.quick_cancel_week_view),
                name="leagues_week_quick_cancel",
            ),
            path(
                "quick-cancel-date/<str:date_str>/<int:cancelled>/",
                self.admin_site.admin_view(self.quick_cancel_date_view),
                name="leagues_week_quick_cancel_date",
            ),
            path(
                "quick-cancel-matchup/<int:matchup_id>/",
                self.admin_site.admin_view(self.quick_cancel_matchup_view),
                name="leagues_matchup_quick_cancel",
            ),
        ]
        return custom_urls + urls

    def has_quick_cancel_permission(self, request):
        return request.user.has_perm("leagues.can_quick_cancel_games")

    def quick_cancel_week_view(self, request, week_id):
        """Cancel or restore all games for a single Week.

        Week.save() cascades is_cancelled to every MatchUp on the week.
        """
        if not self.has_quick_cancel_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return redirect(reverse("admin:index"))
        week = Week.objects.select_related("division").get(pk=week_id)
        week.is_cancelled = not week.is_cancelled
        week.save()
        status = "cancelled" if week.is_cancelled else "restored"
        messages.success(
            request,
            f"{week.division} on {week.date:%A, %B %-d} has been {status}.",
        )
        return redirect(reverse("admin:index"))

    def quick_cancel_date_view(self, request, date_str, cancelled):
        """Cancel or restore all games on a given date across all divisions."""
        if not self.has_quick_cancel_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return redirect(reverse("admin:index"))
        target_date = date.fromisoformat(date_str)
        updated = Week.objects.filter(date=target_date).update(
            is_cancelled=bool(cancelled)
        )
        MatchUp.objects.filter(week__date=target_date).update(
            is_cancelled=bool(cancelled)
        )
        cache.delete("cancelled_games_ctx")
        action = "cancelled" if cancelled else "restored"
        messages.success(
            request,
            f"All {updated} division(s) on {target_date:%A, %B %-d} have been {action}.",
        )
        return redirect(reverse("admin:index"))

    def quick_cancel_matchup_view(self, request, matchup_id):
        """Toggle is_cancelled on a single MatchUp. Syncs Week.is_cancelled."""
        if not self.has_quick_cancel_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return redirect(reverse("admin:index"))
        matchup = MatchUp.objects.select_related(
            "week__division", "hometeam", "awayteam"
        ).get(pk=matchup_id)
        matchup.is_cancelled = not matchup.is_cancelled
        matchup.save()
        # Keep Week.is_cancelled in sync: True only when every game is cancelled.
        # Update the flag directly rather than through Week.save(), which
        # copies a change in is_cancelled onto every game on the week: restoring
        # one game on a fully cancelled night used to restore them all.
        week = matchup.week
        all_cancelled = not MatchUp.objects.filter(
            week=week, is_cancelled=False
        ).exists()
        Week.objects.filter(pk=week.pk).update(is_cancelled=all_cancelled)
        cache.delete("cancelled_games_ctx")
        status = "cancelled" if matchup.is_cancelled else "restored"
        messages.success(
            request,
            f"{matchup.awayteam} vs {matchup.hometeam} at "
            f"{matchup.time:%I:%M %p} has been {status}.",
        )
        return redirect(reverse("admin:index"))


class TeamAdmin(admin.ModelAdmin):
    inlines = [TeamStatInline, RosterInline]
    list_filter = ["is_active", "division", "season"]
    search_fields = ["team_name"]
    save_as = True
    raw_id_fields = ["division", "season"]

    def get_changeform_initial_data(self, request):
        """A new team is almost always for the newest season and active."""
        initial = super().get_changeform_initial_data(request)
        newest = newest_season()
        if newest is not None and not initial.get("season"):
            initial["season"] = newest.pk
        initial.setdefault("is_active", True)
        return initial

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if obj.division_id and obj.season_id:
            Team_Stat.objects.get_or_create(
                team=obj,
                division=obj.division,
                season=obj.season,
            )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.select_related("division", "season")


class SeasonAdmin(admin.ModelAdmin):
    """The current season is worked out from the schedule, so the old
    "is current season" checkbox is hidden; the list shows which divisions
    are playing each season instead."""

    list_filter = ("year",)
    list_display = ("__str__", "playing_now", "standings_source")
    exclude = ("is_current_season", "standings_from_games")
    readonly_fields = ("standings",)

    def changelist_view(self, request, extra_context=None):
        self._playing_now = {season.pk: [] for season in Season.objects.all()}
        for division, season in current_seasons().items():
            name = dict(Division.DIVISION_TYPE).get(division, str(division))
            self._playing_now.setdefault(season.pk, []).append(name)
        return super().changelist_view(request, extra_context=extra_context)

    @admin.display(description="Playing now")
    def playing_now(self, obj):
        names = getattr(self, "_playing_now", {}).get(obj.pk) or []
        return ", ".join(names) if names else "—"

    @staticmethod
    def _switch_url(obj):
        return reverse("admin:leagues_season_switch_to_computed", args=[obj.pk])

    @admin.display(description="Standings", boolean=False)
    def standings_source(self, obj):
        if obj.standings_from_games:
            return "From game results"
        return format_html(
            'Entered by hand &middot; <a href="{}">Switch to game results</a>',
            self._switch_url(obj),
        )

    @admin.display(description="Standings")
    def standings(self, obj):
        """How this season's records are kept, with the way to change it."""
        if obj.standings_from_games or not obj.pk:
            return (
                "From game results: each team's record is worked out from the "
                "score, overtime and shootout of its games."
            )
        return format_html(
            "Entered by hand: W, OTW, L and OTL are typed on each game. "
            '<a class="button" href="{}" style="margin-left:8px;">'
            "Switch to game results&hellip;</a>",
            self._switch_url(obj),
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:season_id>/switch-to-computed/",
                self.admin_site.admin_view(self.switch_to_computed_view),
                name="leagues_season_switch_to_computed",
            ),
        ]
        return custom_urls + urls

    def switch_to_computed_view(self, request, season_id):
        """Show what each team's record would be if it came from the games,
        next to what was typed in, and switch the season over on POST."""
        from leagues import standings_switch

        season = get_object_or_404(Season, pk=season_id)
        if not self.has_change_permission(request, season):
            raise PermissionDenied
        change_url = reverse("admin:leagues_season_change", args=[season.pk])

        if request.method == "POST":
            if season.standings_from_games:
                messages.info(
                    request, f"{season} already takes its standings from game results."
                )
                return redirect(change_url)
            if request.POST.get("action") == "mark_overtime":
                # Tick boxes on the preview: mark the chosen games as decided
                # in overtime without opening each one.
                marked = standings_switch.mark_overtime(
                    season, request.POST.getlist("overtime_game")
                )
                if marked:
                    messages.success(
                        request,
                        f"{marked} game{'s' if marked != 1 else ''} marked as "
                        "decided in overtime.",
                    )
                else:
                    messages.info(request, "No games were ticked.")
                return redirect(request.path)
            divisions = standings_switch.switch(season)
            names = ", ".join(str(d) for d in divisions) or "no divisions"
            messages.success(
                request,
                f"{season} now takes its standings from game results. Records "
                f"rebuilt for {names}. From now on, saving a game's stats "
                "updates the standings by itself.",
            )
            return redirect(change_url)

        context = {
            **self.admin_site.each_context(request),
            "title": f"Switch {season} to standings from game results",
            "season": season,
            "change_url": change_url,
            "already_computed": season.standings_from_games,
            "opts": self.model._meta,
        }
        if not season.standings_from_games:
            divisions = standings_switch.preview(season)
            context.update(
                {
                    "divisions": divisions,
                    "ot_to_mark": sum(d["ot_to_mark"] for d in divisions),
                    "changed": sum(d["changed"] for d in divisions),
                    "undecided": sum(len(d["undecided"]) for d in divisions),
                }
            )
        return render(request, "admin/leagues/season/switch_to_computed.html", context)


@admin.register(Ref)
class RefAdmin(admin.ModelAdmin):
    pass


@admin.register(HomePage)
class HomePageAdmin(admin.ModelAdmin):
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.wed_champ_photo:
            print(f"Uploaded file path: {obj.wed_champ_photo.name}")
            print(f"Storage backend: {obj.wed_champ_photo.storage}")


@admin.register(TeamPhoto)
class TeamPhotoAdmin(admin.ModelAdmin):
    pass


@admin.register(PlayerPhoto)
class PlayerPhotoAdmin(admin.ModelAdmin):
    pass


@admin.action(description="Approve selected photos and make them live")
def approve_pending_photos(modeladmin, request, queryset):
    approved = 0
    for pending in queryset.select_related("player"):
        old_live_photo = pending.player.player_photo
        live_photo = PlayerPhoto.objects.create(photo=pending.photo.name)
        pending.player.player_photo = live_photo
        pending.player.save()
        pending.delete()
        # Clean up the previous live photo (file + record) now that it's replaced.
        if old_live_photo:
            old_live_photo.photo.delete(save=False)
            old_live_photo.delete()
        approved += 1
    modeladmin.message_user(
        request,
        f"{approved} photo(s) approved and now live.",
        messages.SUCCESS,
    )


@admin.action(description="Reject selected photos and delete from storage")
def reject_pending_photos(modeladmin, request, queryset):
    rejected = 0
    for pending in queryset:
        pending.photo.delete(save=False)
        pending.delete()
        rejected += 1
    modeladmin.message_user(
        request,
        f"{rejected} photo(s) rejected and deleted.",
        messages.SUCCESS,
    )


@admin.register(PendingPlayerPhoto)
class PendingPlayerPhotoAdmin(admin.ModelAdmin):
    list_display = [
        "player",
        "photo_preview",
        "submitter_email",
        "submitted_at",
        "row_actions",
    ]
    list_filter = []
    readonly_fields = [
        "player",
        "submitted_at",
        "photo_preview_large",
        "submitter_email",
        "submitter_note",
    ]
    actions = [approve_pending_photos, reject_pending_photos]

    class Media:
        js = ("admin/js/pending_photo_modal.js",)

    # ------------------------------------------------------------------
    # Custom URLs: single-item approve / reject
    # ------------------------------------------------------------------

    def get_urls(self):
        custom = [
            path(
                "<int:pk>/approve/",
                self.admin_site.admin_view(self.approve_single_view),
                name="leagues_pendingplayerphoto_approve_single",
            ),
            path(
                "<int:pk>/reject/",
                self.admin_site.admin_view(self.reject_single_view),
                name="leagues_pendingplayerphoto_reject_single",
            ),
        ]
        return custom + super().get_urls()

    def approve_single_view(self, request, pk):
        pending = get_object_or_404(PendingPlayerPhoto, pk=pk)
        player = pending.player
        old_live_photo = player.player_photo
        live_photo = PlayerPhoto.objects.create(photo=pending.photo.name)
        player.player_photo = live_photo
        player.save()
        pending.delete()
        if old_live_photo:
            old_live_photo.photo.delete(save=False)
            old_live_photo.delete()
        self.message_user(
            request,
            f"Photo for {player} approved and now live.",
            messages.SUCCESS,
        )
        return redirect(reverse("admin:leagues_pendingplayerphoto_changelist"))

    def reject_single_view(self, request, pk):
        pending = get_object_or_404(PendingPlayerPhoto, pk=pk)
        player_name = str(pending.player)
        pending.photo.delete(save=False)
        pending.delete()
        self.message_user(
            request,
            f"Photo for {player_name} rejected and deleted.",
            messages.SUCCESS,
        )
        return redirect(reverse("admin:leagues_pendingplayerphoto_changelist"))

    # ------------------------------------------------------------------
    # List display columns
    # ------------------------------------------------------------------

    def photo_preview(self, obj):
        if obj.photo:
            return format_html(
                '<img src="{}" data-photo-url="{}" '
                'style="height:48px;width:48px;object-fit:cover;border-radius:50%;'
                'cursor:zoom-in;" title="Click to enlarge">',
                obj.photo.url,
                obj.photo.url,
            )
        return "—"

    photo_preview.short_description = "Preview"

    def photo_preview_large(self, obj):
        if obj.photo:
            return format_html(
                '<img src="{}" data-photo-url="{}" '
                'style="max-height:240px;max-width:240px;border-radius:4px;'
                'cursor:zoom-in;" title="Click to enlarge">',
                obj.photo.url,
                obj.photo.url,
            )
        return "—"

    photo_preview_large.short_description = "Photo"

    def row_actions(self, obj):
        approve_url = reverse(
            "admin:leagues_pendingplayerphoto_approve_single", args=[obj.pk]
        )
        reject_url = reverse(
            "admin:leagues_pendingplayerphoto_reject_single", args=[obj.pk]
        )
        return format_html(
            '<a href="{}" style="display:inline-block;padding:5px 12px;background:#2e7d32;'
            "color:#fff;border-radius:3px;font-size:12px;font-weight:600;"
            'text-decoration:none;margin-right:6px;">Approve</a>'
            '<a href="{}" style="display:inline-block;padding:5px 12px;background:#c62828;'
            "color:#fff;border-radius:3px;font-size:12px;font-weight:600;"
            'text-decoration:none;" '
            "onclick=\"return confirm('Permanently delete this photo?')\">Reject</a>",
            approve_url,
            reject_url,
        )

    row_actions.short_description = ""


# ---------------------------------------------------------------------------
# Pending team photo approval
# ---------------------------------------------------------------------------


@admin.action(description="Approve selected photos and make them live")
def approve_pending_team_photos(modeladmin, request, queryset):
    approved = 0
    for pending in queryset.select_related("team"):
        old_live_photo = pending.team.team_photo
        live_photo = TeamPhoto.objects.create(photo=pending.photo.name)
        pending.team.team_photo = live_photo
        pending.team.save()
        pending.delete()
        if old_live_photo:
            old_live_photo.photo.delete(save=False)
            old_live_photo.delete()
        approved += 1
    modeladmin.message_user(
        request,
        f"{approved} team photo(s) approved and now live.",
        messages.SUCCESS,
    )


@admin.action(description="Reject selected photos and delete from storage")
def reject_pending_team_photos(modeladmin, request, queryset):
    rejected = 0
    for pending in queryset:
        pending.photo.delete(save=False)
        pending.delete()
        rejected += 1
    modeladmin.message_user(
        request,
        f"{rejected} team photo(s) rejected and deleted.",
        messages.SUCCESS,
    )


@admin.register(PendingTeamPhoto)
class PendingTeamPhotoAdmin(admin.ModelAdmin):
    list_display = [
        "team",
        "photo_preview",
        "submitter_email",
        "submitted_at",
        "row_actions",
    ]
    list_filter = []
    readonly_fields = [
        "team",
        "submitted_at",
        "photo_preview_large",
        "submitter_email",
        "submitter_note",
    ]
    actions = [approve_pending_team_photos, reject_pending_team_photos]

    class Media:
        js = ("admin/js/pending_photo_modal.js",)

    def get_urls(self):
        custom = [
            path(
                "<int:pk>/approve/",
                self.admin_site.admin_view(self.approve_single_view),
                name="leagues_pendingteamphoto_approve_single",
            ),
            path(
                "<int:pk>/reject/",
                self.admin_site.admin_view(self.reject_single_view),
                name="leagues_pendingteamphoto_reject_single",
            ),
        ]
        return custom + super().get_urls()

    def approve_single_view(self, request, pk):
        pending = get_object_or_404(PendingTeamPhoto, pk=pk)
        team = pending.team
        old_live_photo = team.team_photo
        live_photo = TeamPhoto.objects.create(photo=pending.photo.name)
        team.team_photo = live_photo
        team.save()
        pending.delete()
        if old_live_photo:
            old_live_photo.photo.delete(save=False)
            old_live_photo.delete()
        self.message_user(
            request,
            f"Photo for {team} approved and now live.",
            messages.SUCCESS,
        )
        return redirect(reverse("admin:leagues_pendingteamphoto_changelist"))

    def reject_single_view(self, request, pk):
        pending = get_object_or_404(PendingTeamPhoto, pk=pk)
        team_name = str(pending.team)
        pending.photo.delete(save=False)
        pending.delete()
        self.message_user(
            request,
            f"Photo for {team_name} rejected and deleted.",
            messages.SUCCESS,
        )
        return redirect(reverse("admin:leagues_pendingteamphoto_changelist"))

    def photo_preview(self, obj):
        if obj.photo:
            return format_html(
                '<img src="{}" data-photo-url="{}" '
                'style="height:48px;width:48px;object-fit:cover;border-radius:4px;'
                'cursor:zoom-in;" title="Click to enlarge">',
                obj.photo.url,
                obj.photo.url,
            )
        return "—"

    photo_preview.short_description = "Preview"

    def photo_preview_large(self, obj):
        if obj.photo:
            return format_html(
                '<img src="{}" data-photo-url="{}" '
                'style="max-height:240px;max-width:240px;border-radius:4px;'
                'cursor:zoom-in;" title="Click to enlarge">',
                obj.photo.url,
                obj.photo.url,
            )
        return "—"

    photo_preview_large.short_description = "Photo"

    def row_actions(self, obj):
        approve_url = reverse(
            "admin:leagues_pendingteamphoto_approve_single", args=[obj.pk]
        )
        reject_url = reverse(
            "admin:leagues_pendingteamphoto_reject_single", args=[obj.pk]
        )
        return format_html(
            '<a href="{}" style="display:inline-block;padding:5px 12px;background:#2e7d32;'
            "color:#fff;border-radius:3px;font-size:12px;font-weight:600;"
            'text-decoration:none;margin-right:6px;">Approve</a>'
            '<a href="{}" style="display:inline-block;padding:5px 12px;background:#c62828;'
            "color:#fff;border-radius:3px;font-size:12px;font-weight:600;"
            'text-decoration:none;" '
            "onclick=\"return confirm('Permanently delete this photo?')\">Reject</a>",
            approve_url,
            reject_url,
        )

    row_actions.short_description = ""


class TeamStatAdmin(admin.ModelAdmin):
    readonly_fields = ["goals_from_stat_records"]
    list_display = ["__str__", "win", "loss", "tie", "goals_for", "goals_against"]
    list_filter = ["season", "division"]
    fieldsets = [
        (None, {"fields": ["team", "division", "season"]}),
        ("Win/Loss Record", {"fields": ["win", "otw", "loss", "otl", "tie"]}),
        (
            "Goals",
            {"fields": ["goals_for", "goals_against", "goals_from_stat_records"]},
        ),
    ]

    def goals_from_stat_records(self, obj):
        total, delta = _stat_record_goals(obj)
        if total is None:
            return "—"
        if delta == 0:
            return format_html(
                '<span style="color:#2e7d32;">✓ {} (matches GF)</span>', total
            )
        return format_html(
            '<span style="color:#92400e;">⚠ {} ({} vs GF — check for manual entries)</span>',
            total,
            f"{-delta:+d}",
        )

    goals_from_stat_records.short_description = "Goals from Stat records"


class StatAdmin(admin.ModelAdmin):
    """
    Standalone Stat admin. Day-to-day stat entry should happen on the
    MatchUp change form (guarded, roster-filtered); this changelist exists
    for auditing and one-off corrections, so it gets search, filters, and
    autocomplete instead of full-table dropdowns.
    """

    list_display = ["player", "team", "game", "goals", "assists", "goals_against"]
    list_select_related = ("player", "team", "matchup__week")
    list_filter = [
        "team__division",
        ("team__season", admin.RelatedOnlyFieldListFilter),
    ]
    search_fields = [
        "player__first_name",
        "player__last_name",
        "team__team_name",
    ]
    autocomplete_fields = ["player", "team", "matchup"]
    list_per_page = 50

    def game(self, obj):
        if obj.matchup_id and obj.matchup.week_id:
            return obj.matchup.week.date
        return None

    game.short_description = "Game date"
    game.admin_order_field = "matchup__week__date"


class RosterAdmin(admin.ModelAdmin):
    list_display = [
        "player",
        "team",
        "position1",
        "position2",
        "is_captain",
        "is_primary_goalie",
        "is_substitute",
        "player_number",
    ]
    list_select_related = ("player", "team__season")
    list_filter = [
        "team__division",
        ("team__season", admin.RelatedOnlyFieldListFilter),
        "is_captain",
        "is_substitute",
    ]
    search_fields = [
        "player__first_name",
        "player__last_name",
        "team__team_name",
    ]
    autocomplete_fields = ["player", "team"]
    list_per_page = 100


admin.site.register(Player, PlayerAdmin)
admin.site.register(Team, TeamAdmin)
admin.site.register(Week, WeekAdmin)
admin.site.register(Season, SeasonAdmin)
admin.site.register(Division)
admin.site.register(Roster, RosterAdmin)
admin.site.register(Team_Stat, TeamStatAdmin)
admin.site.register(MatchUp, MatchUpAdmin)
admin.site.register(MatchUpGoalieStatus, MatchUpGoalieStatusAdmin)
admin.site.register(Stat, StatAdmin)


# ===========================================================================
# Wednesday Draft League – Admin
# ===========================================================================


@admin.register(SeasonSignup)
class SeasonSignupAdmin(admin.ModelAdmin):
    list_display = (
        "last_name",
        "first_name",
        "email",
        "cell_phone",
        "tshirt_size",
        "season",
        "primary_position",
        "secondary_position",
        "captain_interest_short",
        "confirmed_captain",
        "is_returning",
        "linked_player",
        "is_approved",
        "submitted_at",
    )
    list_filter = (
        SignupSeasonFilter,
        "is_approved",
        "primary_position",
        BackupGoalieFilter,
        CaptainInterestMultiFilter,
        "is_returning",
        "tshirt_size",
    )
    search_fields = ("first_name", "last_name", "email", "cell_phone")
    autocomplete_fields = ("linked_player",)
    readonly_fields = ("submitted_at",)
    list_editable = ("is_returning", "linked_player", "confirmed_captain")
    ordering = ("season", "last_name", "first_name")

    fieldsets = (
        (
            "Player Info",
            {
                "fields": (
                    "season",
                    "first_name",
                    "last_name",
                    "email",
                    "cell_phone",
                    "tshirt_size",
                ),
            },
        ),
        (
            "Positions",
            {
                "fields": ("primary_position", "secondary_position"),
            },
        ),
        (
            "Availability & Interest",
            {
                "fields": ("captain_interest", "notes"),
            },
        ),
        (
            "Commissioner",
            {
                "fields": (
                    "is_approved",
                    "is_returning",
                    "linked_player",
                    "confirmed_captain",
                    "submitted_at",
                ),
                "description": "These fields are set by the commissioner, not the player.",
            },
        ),
    )

    def captain_interest_short(self, obj):
        labels = {
            SeasonSignup.CAPTAIN_YES: "Yes",
            SeasonSignup.CAPTAIN_OVERDUE: "Overdue",
            SeasonSignup.CAPTAIN_LAST_RESORT: "Last resort",
            SeasonSignup.CAPTAIN_NO: "No",
        }
        return labels.get(obj.captain_interest, "—")

    captain_interest_short.short_description = "Captain?"

    def save_model(self, request, obj, form, change):
        if change and "confirmed_captain" in form.changed_data:
            self._sync_confirmed_captain(request, obj)
        super().save_model(request, obj, form, change)

    def _sync_confirmed_captain(self, request, obj):
        """
        Translate a toggle of the confirmed_captain checkbox into a DraftTeam
        create/delete, right from the signup list — the alternative is the
        Draft Session's separate "Set Up Teams" page.

        DraftTeam stays the source of truth: this reverts `obj.confirmed_captain`
        back to reality (rather than trusting the submitted value) whenever the
        toggle can't be honored, e.g. positions already drawn.
        """
        session = DraftSession.objects.filter(season_id=obj.season_id).first()

        if not session:
            obj.confirmed_captain = False
            self.message_user(
                request,
                f"{obj.full_name}: no draft session yet for {obj.season} — "
                "captain not set.",
                messages.WARNING,
            )
            return

        if session.state != DraftSession.STATE_SETUP:
            obj.confirmed_captain = session.teams.filter(captain=obj).exists()
            self.message_user(
                request,
                f"{obj.full_name}: positions already drawn for {session.season} — "
                "edit teams directly on the draft session instead.",
                messages.WARNING,
            )
            return

        if obj.confirmed_captain:
            _create_draft_teams_for_captains(session, [obj])
        else:
            session.teams.filter(captain=obj).delete()

    actions = ["approve_signups", "export_roster_csv", "copy_emails"]

    @admin.action(description="Approve selected signups")
    def approve_signups(self, request, queryset):
        waiting = list(queryset.filter(is_approved=False).select_related("season"))
        queryset.filter(is_approved=False).update(is_approved=True)
        self._refresh_boards({signup.season_id for signup in waiting})
        count = len(waiting)
        self.message_user(
            request,
            f"{count} signup{'' if count == 1 else 's'} approved."
            if count
            else "Those signups were already approved.",
            messages.SUCCESS if count else messages.INFO,
        )

    def _refresh_boards(self, season_ids):
        """Show newly approved players on any draft board that's open."""
        from leagues.draft_views import _broadcast_state_change

        for session in DraftSession.objects.filter(season_id__in=season_ids):
            try:
                _broadcast_state_change(session)
            except Exception:  # a board refresh must never block an approval
                logger.exception("Could not refresh the draft board")

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<int:pk>/approve/",
                self.admin_site.admin_view(self.approve_view),
                name="leagues_seasonsignup_approve",
            ),
            path(
                "<int:pk>/remove-waiting/",
                self.admin_site.admin_view(self.remove_waiting_view),
                name="leagues_seasonsignup_remove_waiting",
            ),
        ]
        return custom + urls

    def _waiting_signup_action(self, request, pk, approve):
        """Approve or remove one signup that is waiting for approval, from
        the buttons on the admin home page. POST only."""
        from django.http import HttpResponseNotAllowed
        from django.utils.http import url_has_allowed_host_and_scheme

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        signup = get_object_or_404(SeasonSignup, pk=pk)
        allowed = (
            self.has_change_permission(request, signup)
            if approve
            else self.has_delete_permission(request, signup)
        )
        if not allowed:
            raise PermissionDenied

        name = signup.full_name
        if signup.is_approved:
            # Removing is only ever one click for someone still waiting. An
            # approved signup is deleted from its own page, with a
            # confirmation step.
            self.message_user(
                request,
                f"{name} is already approved."
                if approve
                else f"{name} is already approved, so wasn't removed. Delete "
                "an approved signup from the Season Signups list.",
                messages.INFO if approve else messages.WARNING,
            )
        elif approve:
            signup.is_approved = True
            signup.save(update_fields=["is_approved"])
            self._refresh_boards({signup.season_id})
            self.message_user(
                request,
                f"{name} is approved and now shows on the draft board.",
                messages.SUCCESS,
            )
        else:
            signup.delete()
            self.message_user(
                request, f"{name}'s signup was removed.", messages.SUCCESS
            )

        next_url = request.POST.get("next", "")
        if not url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}
        ):
            next_url = reverse("admin:index")
        return redirect(next_url)

    def approve_view(self, request, pk):
        return self._waiting_signup_action(request, pk, True)

    def remove_waiting_view(self, request, pk):
        return self._waiting_signup_action(request, pk, False)

    @admin.action(description="Copy email addresses")
    def copy_emails(self, request, queryset):
        from django.template.response import TemplateResponse

        emails = list(
            queryset.exclude(email="")
            .order_by("last_name", "first_name")
            .values_list("email", flat=True)
        )
        context = {
            **self.admin_site.each_context(request),
            "title": "Copy Email Addresses",
            "emails": emails,
            "emails_joined": ", ".join(emails),
            "count": len(emails),
            "changelist_url": reverse("admin:leagues_seasonsignup_changelist"),
        }
        return TemplateResponse(
            request, "admin/leagues/seasonsignup/copy_emails.html", context
        )

    @admin.action(description="Export selected to CSV (names & positions)")
    def export_roster_csv(self, request, queryset):
        """
        Export a shareable player list: names and positions only.

        Contact details (email, phone) and t-shirt sizes are deliberately
        left out so the file can be handed around freely.  Those stay in
        the admin, where access is already controlled.
        """
        queryset = queryset.select_related("season").order_by(
            "season", "last_name", "first_name"
        )

        seasons = {s.season_id for s in queryset}
        if len(seasons) == 1 and queryset:
            stem = str(queryset[0].season).replace(":", "").replace(" ", "-").lower()
            filename = f"draft-signups-{stem}.csv"
        else:
            filename = "draft-signups.csv"

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        writer = csv.writer(response)
        writer.writerow(
            ["Last Name", "First Name", "Primary", "Secondary", "Goalie", "Season"]
        )

        for signup in queryset:
            if signup.primary_position == SeasonSignup.POSITION_GOALIE:
                goalie = "YES"
            elif signup.secondary_position == SeasonSignup.POSITION_GOALIE:
                goalie = "Can fill in"
            else:
                goalie = ""

            # "I only do one thing, period!" means no real secondary position
            if signup.secondary_position == SeasonSignup.POSITION_ONE_THING:
                secondary = "—"
            else:
                secondary = signup.get_secondary_position_display()

            writer.writerow(
                [
                    signup.last_name,
                    signup.first_name,
                    signup.get_primary_position_display(),
                    secondary,
                    goalie,
                    str(signup.season),
                ]
            )

        return response

    def changelist_view(self, request, extra_context=None):
        from django.contrib import messages as _messages
        from django.db.models import Count

        signups = SeasonSignup.objects.all()
        season_filter = request.GET.get("season__id__exact")
        if season_filter and season_filter.isdigit():
            # Season filter applied → only flag duplicates in that season
            signups = signups.filter(season_id=season_filter)
        elif season_filter == "all":
            # Viewing every season → skip seasons whose draft is already
            # finalized, so stale duplicates from past seasons don't nag
            signups = signups.exclude(season__draft_session__finalized_at__isnull=False)
        else:
            # No parameter means the list is showing the defaulted season,
            # so scope the warning to match what's actually on screen.
            default_season_id = _default_signup_season_id()
            if default_season_id:
                signups = signups.filter(season_id=default_season_id)
            else:
                signups = signups.exclude(
                    season__draft_session__finalized_at__isnull=False
                )

        waiting = signups.filter(is_approved=False).count()
        if waiting and request.GET.get("is_approved__exact") != "0":
            query = request.GET.copy()
            query["is_approved__exact"] = "0"
            self.message_user(
                request,
                format_html(
                    "{} new signup{} waiting for approval. They stay off the "
                    'draft board until approved. <a href="?{}">Show {}</a>, '
                    "tick them, and choose \u201cApprove selected "
                    "signups\u201d.",
                    waiting,
                    " is" if waiting == 1 else "s are",
                    query.urlencode(),
                    "it" if waiting == 1 else "them",
                ),
                _messages.WARNING,
            )

        duplicates = (
            signups.values("season_id", "first_name", "last_name")
            .annotate(count=Count("id"))
            .filter(count__gt=1)
            .order_by("last_name", "first_name")
        )
        if duplicates.exists():
            names = ", ".join(
                f"{d['first_name']} {d['last_name']}" for d in duplicates[:10]
            )
            if duplicates.count() > 10:
                names += f" + {duplicates.count() - 10} more"
            _messages.warning(
                request,
                f"Potential duplicate signups (same name, different email): {names}. "
                "Review and merge before running the draw.",
            )

        # Season-wide summary panel: always reflects the season scoped above
        # (never the position/captain/t-shirt filters below it), so it reads
        # like a fixed "responses so far" dashboard rather than a number that
        # moves as the commissioner drills into the table.
        season_qs = {"season__id__exact": season_filter} if season_filter else {}

        def _filtered_url(**params):
            query = {**season_qs, **params}
            base = reverse("admin:leagues_seasonsignup_changelist")
            return f"{base}?{urlencode(query)}" if query else base

        captain_counts = {
            row["captain_interest"]: row["count"]
            for row in signups.values("captain_interest").annotate(count=Count("id"))
        }
        not_answered = captain_counts.pop(None, 0)
        captain_breakdown = [
            {
                "label": label,
                "count": captain_counts.get(value, 0),
                "url": _filtered_url(captain_interest_ids=str(value)),
            }
            for value, label in SeasonSignup.CAPTAIN_INTEREST_CHOICES
        ]

        primary_goalie_count = signups.filter(
            primary_position=SeasonSignup.POSITION_GOALIE
        ).count()
        backup_goalie_count = (
            signups.filter(secondary_position=SeasonSignup.POSITION_GOALIE)
            .exclude(primary_position=SeasonSignup.POSITION_GOALIE)
            .count()
        )

        extra_context = extra_context or {}
        extra_context["signup_summary"] = {
            "total": signups.count(),
            "total_url": _filtered_url(),
            "captain_breakdown": captain_breakdown,
            "not_answered": not_answered,
            "primary_goalie_count": primary_goalie_count,
            "primary_goalie_url": _filtered_url(
                primary_position__exact=SeasonSignup.POSITION_GOALIE
            ),
            "backup_goalie_count": backup_goalie_count,
            "backup_goalie_url": _filtered_url(backup_goalie="yes"),
        }
        return super().changelist_view(request, extra_context=extra_context)


class DraftRoundInline(admin.TabularInline):
    model = DraftRound
    extra = 0
    fields = ("round_number", "order_type")
    ordering = ("round_number",)


class DraftTeamInline(admin.TabularInline):
    model = DraftTeam
    extra = 0
    fields = (
        "captain",
        "team_name",
        "draft_position",
        "captain_draft_round",
        "captain_token_display",
    )
    readonly_fields = ("captain_token_display",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "captain":
            session_pk = request.resolver_match.kwargs.get("object_id")
            if session_pk:
                try:
                    session = DraftSession.objects.select_related("season").get(
                        pk=session_pk
                    )
                    kwargs["queryset"] = SeasonSignup.objects.filter(
                        season=session.season
                    ).order_by("last_name", "first_name")
                except DraftSession.DoesNotExist:
                    kwargs["queryset"] = SeasonSignup.objects.none()
            else:
                kwargs["queryset"] = SeasonSignup.objects.none()
        return super().formfield_for_foreignkey(db_field, request=request, **kwargs)

    def captain_token_display(self, obj):
        if not obj.pk:
            return "—"
        return format_html(
            '<a href="/draft/{}/captain/{}/" target="_blank">Captain link</a>',
            obj.session_id,
            obj.captain_token,
        )

    captain_token_display.short_description = "Captain URL"


def _position_for_signup(signup):
    """Map SeasonSignup primary_position to Roster.POSITION_TYPE int."""
    mapping = {
        SeasonSignup.POSITION_CENTER: 1,
        SeasonSignup.POSITION_WING: 2,
        SeasonSignup.POSITION_DEFENSE: 3,
        SeasonSignup.POSITION_GOALIE: 4,
    }
    return mapping.get(signup.primary_position, 2)  # default Wing


def _secondary_position_for_signup(signup):
    """Map SeasonSignup secondary_position to Roster.POSITION_TYPE int (or None)."""
    if signup.secondary_position == SeasonSignup.POSITION_ONE_THING:
        return None
    mapping = {
        SeasonSignup.POSITION_CENTER: 1,
        SeasonSignup.POSITION_WING: 2,
        SeasonSignup.POSITION_DEFENSE: 3,
        SeasonSignup.POSITION_GOALIE: 4,
    }
    return mapping.get(signup.secondary_position)


def _today():
    return timezone.localdate()


def _expected_draft_season():
    return signup_tools.expected_next_draft_season(_today())


def _next_draft_season():
    """The (season_type, year) to open signups for: the season most of the
    next Wednesday season's games will be played in. See
    leagues.signups.expected_next_draft_season."""
    expected = _expected_draft_season()
    return expected["season_type"], expected["year"]


def _season_name(season_type, year):
    return signup_tools.season_name(season_type, year)


def _unusual_season_reasons(season_type, year):
    """Why opening signups for this season deserves a second look: it isn't
    the season the schedule points to. Empty when it is.

    Opening "Winter 2027" when the next draft was the Spring one happened
    once, and the draft and its signups had to be moved afterwards.
    """
    expected = _expected_draft_season()
    if (season_type, year) == (expected["season_type"], expected["year"]):
        return []
    return [
        signup_tools.expected_season_reason(expected),
        f"That makes it {_season_name(expected['season_type'], expected['year'])}, "
        f"not {_season_name(season_type, year)}.",
    ]


def _create_draft_teams_for_captains(session, signups):
    """
    Create a DraftTeam for each signup not already a captain of `session`,
    then resize num_teams/num_rounds to match the new team count.

    Shared by DraftSessionAdmin's "Set Up Teams" page and SeasonSignupAdmin's
    checkbox so the two entry points stay in sync. Returns
    (created_count, advisory_or_None) — advisory is None when the session
    still has zero teams (nothing to resize against).
    """
    from leagues.draft_views import _draft_advisory

    created = 0
    for signup in signups:
        _, was_created = DraftTeam.objects.get_or_create(
            session=session, captain=signup
        )
        if was_created:
            created += 1
            SeasonSignup.objects.filter(pk=signup.pk).update(confirmed_captain=True)

    advisory = None
    if session.teams.count():
        session.num_teams = session.teams.count()
        session.save(update_fields=["num_teams"])
        advisory = _draft_advisory(session)
        session.num_rounds = advisory["recommended_rounds"]
        session.save(update_fields=["num_rounds"])

    return created, advisory


@admin.register(DraftSession)
class DraftSessionAdmin(admin.ModelAdmin):
    actions = ["create_rosters_from_draft"]

    @admin.action(description="Create Django teams & rosters from completed draft")
    def create_rosters_from_draft(self, request, queryset):
        from django.db import transaction

        wed_division = Division.objects.filter(division=3).first()
        if not wed_division:
            self.message_user(
                request, "Wednesday Draft League division not found.", messages.ERROR
            )
            return

        created_teams = 0
        created_players = 0
        skipped = 0

        for session in queryset:
            if session.state != DraftSession.STATE_COMPLETE:
                self.message_user(
                    request,
                    f"Draft for {session.season} is not complete — skipped.",
                    messages.WARNING,
                )
                continue

            with transaction.atomic():
                for draft_team in session.teams.prefetch_related(
                    "draft_picks__signup"
                ).all():
                    # Create or find the Player record for the captain
                    captain_signup = draft_team.captain

                    # Create Team object
                    team, _ = Team.objects.get_or_create(
                        team_name=draft_team.team_name,
                        season=session.season,
                        defaults={
                            "division": wed_division,
                            "team_color": "",
                            "is_active": True,
                        },
                    )
                    created_teams += 1

                    # A team has one primary goalie: the first goalie drafted,
                    # unless the team already has one from an earlier run.
                    primary_goalie_id = (
                        Roster.objects.filter(team=team, is_primary_goalie=True)
                        .values_list("player_id", flat=True)
                        .first()
                    )

                    # Picks come in draft order (DraftPick.Meta.ordering).
                    for pick in draft_team.draft_picks.all():
                        signup = pick.signup

                        # Get or create the Player record
                        if signup.linked_player:
                            player = signup.linked_player
                        else:
                            player, p_created = Player.objects.get_or_create(
                                first_name__iexact=signup.first_name,
                                last_name__iexact=signup.last_name,
                                defaults={
                                    "first_name": signup.first_name,
                                    "last_name": signup.last_name,
                                    "email": signup.email,
                                    "is_active": True,
                                },
                            )
                            if p_created:
                                created_players += 1
                            # Update the signup to link this player
                            SeasonSignup.objects.filter(pk=signup.pk).update(
                                linked_player=player
                            )

                        pos1 = _position_for_signup(signup)
                        pos2 = _secondary_position_for_signup(signup)
                        is_captain = signup.pk == captain_signup.pk
                        is_primary_goalie = pos1 == 4 and primary_goalie_id in (
                            None,
                            player.pk,
                        )
                        if is_primary_goalie:
                            primary_goalie_id = player.pk

                        roster_entry, r_created = Roster.objects.update_or_create(
                            player=player,
                            team=team,
                            defaults={
                                "position1": pos1,
                                "position2": pos2,
                                "is_captain": is_captain,
                                "is_substitute": False,
                                "is_primary_goalie": is_primary_goalie,
                            },
                        )
                        if not r_created:
                            skipped += 1

        self.message_user(
            request,
            f"Done: {created_teams} team(s) created, {created_players} new player(s) created, {skipped} roster entries already existed.",
            messages.SUCCESS,
        )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "draft-setup/",
                self.admin_site.admin_view(self.draft_setup_hub),
                name="leagues_draftsession_draft_setup_hub",
            ),
            path(
                "draft-setup/start-signups/",
                self.admin_site.admin_view(self.start_signups_view),
                name="leagues_draftsession_start_signups",
            ),
            path(
                "draft-setup/<int:pk>/open-signups/",
                self.admin_site.admin_view(self.open_signups_view),
                name="leagues_draftsession_open_signups",
            ),
            path(
                "draft-setup/<int:pk>/close-signups/",
                self.admin_site.admin_view(self.close_signups_view),
                name="leagues_draftsession_close_signups",
            ),
            path(
                "draft-setup/<int:pk>/invite-emails/",
                self.admin_site.admin_view(self.invite_emails_view),
                name="leagues_draftsession_invite_emails",
            ),
            path(
                "<int:pk>/setup-teams/",
                self.admin_site.admin_view(self.setup_teams_view),
                name="leagues_draftsession_setup_teams",
            ),
        ]
        return custom + urls

    def setup_teams_view(self, request, pk):
        """
        Build the draft's team slots from signups who volunteered to captain.

        Creating a DraftTeam per captain by hand is the last manual step
        before draft night, so this offers the volunteers as a checklist and
        sets num_teams / num_rounds to match in one go.

        Only available in SETUP: once positions are drawn, adding a team
        would invalidate the pick order.
        """
        from django.template.response import TemplateResponse

        session = get_object_or_404(DraftSession, pk=pk)

        if session.state != DraftSession.STATE_SETUP:
            self.message_user(
                request,
                "Teams can only be set up before positions are drawn. "
                "Add or remove teams from the Teams section below instead.",
                messages.WARNING,
            )
            return redirect(
                reverse("admin:leagues_draftsession_change", args=[session.pk])
            )

        existing_captain_ids = set(session.teams.values_list("captain_id", flat=True))

        if request.method == "POST":
            chosen_ids = request.POST.getlist("captains")
            chosen = (
                signup_tools.approved(session.season.signups)
                .filter(pk__in=chosen_ids)
                .exclude(pk__in=existing_captain_ids)
            )

            created, advisory = _create_draft_teams_for_captains(session, chosen)

            if advisory is None:
                self.message_user(
                    request,
                    "No captains selected — nothing to set up.",
                    messages.WARNING,
                )
                return redirect(
                    reverse("admin:leagues_draftsession_setup_teams", args=[session.pk])
                )

            self.message_user(
                request,
                f"{created} team(s) created. Draft set to {session.num_teams} "
                f"teams x {session.num_rounds} rounds for "
                f"{advisory['total_signups']} signups.",
                messages.SUCCESS,
            )
            return redirect(
                reverse("admin:leagues_draftsession_change", args=[session.pk])
            )

        signups = list(
            signup_tools.approved(session.season.signups)
            .exclude(captain_interest=SeasonSignup.CAPTAIN_NO)
            .order_by("captain_interest", "last_name", "first_name")
        )
        # Yes / overdue are pre-checked; "only if you can't find 8" is offered
        # but left unchecked so it stays a deliberate choice.
        preselected = {SeasonSignup.CAPTAIN_YES, SeasonSignup.CAPTAIN_OVERDUE}
        candidates = [
            {
                "signup": s,
                "interest": s.get_captain_interest_display(),
                "already_added": s.pk in existing_captain_ids,
                "preselected": s.captain_interest in preselected,
            }
            for s in signups
        ]
        pending_emails = ", ".join(
            s.email for s in signups if s.pk not in existing_captain_ids if s.email
        )
        confirmed_emails = ", ".join(
            s.email for s in signups if s.pk in existing_captain_ids if s.email
        )

        context = {
            **self.admin_site.each_context(request),
            "title": f"Set Up Teams from Captains — {session.season}",
            "session": session,
            "candidates": candidates,
            "existing_count": len(existing_captain_ids),
            "total_signups": signup_tools.approved(session.season.signups).count(),
            "pending_emails": pending_emails,
            "confirmed_emails": confirmed_emails,
        }
        return TemplateResponse(request, "admin/leagues/setup_teams.html", context)

    def start_signups_view(self, request):
        """
        One-step "open signups for the next season" flow.

        Creates the Season (if needed) and its DraftSession with signups
        open, then hands back the public signup link.  Deliberately leaves
        `is_current_season` alone: flipping it mid-playoffs would swap the
        standings and schedule pages over to a season with no games yet.
        """
        from django.template.response import TemplateResponse

        suggested_type, suggested_year = _next_draft_season()

        if request.method == "POST":
            try:
                season_type = int(request.POST.get("season_type", ""))
                year = int(request.POST.get("year", ""))
            except (TypeError, ValueError):
                self.message_user(
                    request, "Please choose a valid season and year.", messages.ERROR
                )
                return redirect(reverse("admin:leagues_draftsession_start_signups"))

            # An unusual pick gets one "are you sure?" before anything is
            # created. Reopening a draft that already exists never does.
            already_a_draft = DraftSession.objects.filter(
                season__season_type=season_type, season__year=year
            ).exists()
            reasons = (
                []
                if already_a_draft or request.POST.get("confirm") == "1"
                else _unusual_season_reasons(season_type, year)
            )
            if reasons:
                return TemplateResponse(
                    request,
                    "admin/leagues/start_signups.html",
                    {
                        **self._start_signups_context(request),
                        "confirm": {
                            "season_type": season_type,
                            "year": year,
                            "name": _season_name(season_type, year),
                            "reasons": reasons,
                        },
                    },
                )

            season, season_created = Season.objects.get_or_create(
                season_type=season_type,
                year=year,
                defaults={"is_current_season": False},
            )

            existing = DraftSession.objects.filter(season=season).first()
            if existing:
                if not existing.signups_open:
                    signup_tools.set_signups_open(existing, True)
                    note = "Signups reopened for the existing draft session."
                else:
                    note = "This season already has an open draft session."
                self.message_user(
                    request,
                    format_html(
                        '{} Signup link: <a href="{}" target="_blank">{}</a>',
                        note,
                        signup_tools.signup_path(season),
                        request.build_absolute_uri(signup_tools.signup_path(season)),
                    ),
                    messages.WARNING,
                )
                return redirect(
                    reverse("admin:leagues_draftsession_change", args=[existing.pk])
                )

            session = DraftSession.objects.create(
                season=season,
                signups_open=True,
                state=DraftSession.STATE_SETUP,
            )
            signup_tools.clear_menu_cache()
            signup_path = signup_tools.signup_path(season)
            self.message_user(
                request,
                format_html(
                    "Signups are open for {}{}. The link and a ready-made "
                    "announcement are below: "
                    '<a href="{}" target="_blank"><strong>{}</strong></a>',
                    season,
                    "" if season_created else " (existing season reused)",
                    signup_path,
                    request.build_absolute_uri(signup_path),
                ),
                messages.SUCCESS,
            )
            return redirect(
                reverse("admin:leagues_draftsession_change", args=[session.pk])
            )

        return TemplateResponse(
            request,
            "admin/leagues/start_signups.html",
            self._start_signups_context(request),
        )

    def _start_signups_context(self, request):
        suggested_type, suggested_year = _next_draft_season()
        latest = (
            DraftSession.objects.select_related("season")
            .order_by("-season__year", "-season__season_type")
            .first()
        )
        this_year = timezone.now().year
        return {
            **self.admin_site.each_context(request),
            "title": "Open Signups for the Next Season",
            "season_type_choices": Season.SEASON_TYPE,
            "year_choices": range(this_year - 1, this_year + 3),
            "suggested_type": suggested_type,
            "suggested_year": suggested_year,
            "suggested_name": _season_name(suggested_type, suggested_year),
            "suggested_reason": signup_tools.expected_season_reason(
                _expected_draft_season()
            ),
            "latest_session": latest,
            # A draft that hasn't been finalized is almost always the one
            # the commissioner is looking for, not a reason to open another.
            "unfinished": (
                {
                    "name": signup_tools.season_label(latest.season),
                    "signups_open": latest.signups_open,
                    "url": reverse(
                        "admin:leagues_draftsession_change", args=[latest.pk]
                    ),
                }
                if latest is not None and latest.finalized_at is None
                else None
            ),
        }

    def _toggle_signups(self, request, pk, is_open):
        """Open or close a draft's signup form. POST only, so a link, a
        crawler or a chat app's link preview can never flip it."""
        from django.http import HttpResponseNotAllowed
        from django.utils.http import url_has_allowed_host_and_scheme

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        session = get_object_or_404(
            DraftSession.objects.select_related("season"), pk=pk
        )
        if not self.has_change_permission(request, session):
            raise PermissionDenied

        label = signup_tools.season_label(session.season)
        if is_open and session.state != DraftSession.STATE_SETUP:
            self.message_user(
                request,
                f"The {label} draft has already started, so signups can't be "
                "reopened. Add a late signup from the commissioner board "
                "instead.",
                messages.ERROR,
            )
        elif session.signups_open == is_open:
            self.message_user(
                request,
                f"{label} signups are already {'open' if is_open else 'closed'}.",
                messages.INFO,
            )
        else:
            signup_tools.set_signups_open(session, is_open)
            if is_open:
                text = f"{label} signups are open again."
            else:
                text = (
                    f"{label} signups are closed. The public form now says "
                    "signups are closed. You can reopen them any time before "
                    "the draft."
                )
            self.message_user(request, text, messages.SUCCESS)

        next_url = request.POST.get("next", "")
        if not url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}
        ):
            next_url = reverse("admin:index")
        return redirect(next_url)

    def open_signups_view(self, request, pk):
        return self._toggle_signups(request, pk, True)

    def close_signups_view(self, request, pk):
        return self._toggle_signups(request, pk, False)

    def invite_emails_view(self, request, pk):
        """Email addresses of last season's players who haven't signed up for
        this one yet, ready to paste into an email."""
        from django.template.response import TemplateResponse

        session = get_object_or_404(
            DraftSession.objects.select_related("season"), pk=pk
        )
        previous, emails = signup_tools.emails_still_to_sign_up(session.season)
        label = signup_tools.season_label(session.season)
        if previous is None:
            title = "Copy Last Season's Emails"
            intro = "Nothing to copy yet."
            empty_message = (
                "There is no earlier draft season with signups to copy from."
            )
        else:
            previous_label = signup_tools.season_label(previous)
            title = f"{previous_label} players who haven't signed up for {label}"
            count = len(emails)
            intro = (
                f"{count} email address{'' if count == 1 else 'es'}. Anyone "
                f"who has already signed up for {label} is left out, so this "
                "list is safe to reuse for a reminder."
            )
            empty_message = (
                f"Everyone who signed up for {previous_label} has already "
                f"signed up for {label}."
            )
        context = {
            **self.admin_site.each_context(request),
            "title": title,
            "emails": emails,
            "emails_joined": ", ".join(emails),
            "count": len(emails),
            "intro": intro,
            "empty_message": empty_message,
            "changelist_url": reverse(
                "admin:leagues_draftsession_change", args=[session.pk]
            ),
            "back_label": f"Back to the {label} draft",
        }
        return TemplateResponse(
            request, "admin/leagues/seasonsignup/copy_emails.html", context
        )

    change_form_template = "admin/leagues/draftsession/change_form.html"

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        session = (
            DraftSession.objects.select_related("season").filter(pk=object_id).first()
        )
        # The panel is about collecting signups, so it goes away once the
        # draw has closed them for good.
        if session is not None and session.state == DraftSession.STATE_SETUP:
            extra_context["signup_share"] = self._signup_share(request, session)
        return super().change_view(request, object_id, form_url, extra_context)

    def _signup_share(self, request, session):
        season = session.season
        url = request.build_absolute_uri(signup_tools.signup_path(season))
        previous = signup_tools.previous_draft_season(season)
        return {
            "session": session,
            "season_label": signup_tools.season_label(season),
            "is_open": session.signups_open,
            "url": url,
            "announcement": signup_tools.signup_announcement(season, url),
            "signup_count": signup_tools.approved(season.signups).count(),
            "waiting_count": signup_tools.pending(season.signups).count(),
            "signups_url": "{}?season__id__exact={}".format(
                reverse("admin:leagues_seasonsignup_changelist"), season.pk
            ),
            "previous_label": (signup_tools.season_label(previous) if previous else ""),
            "invite_emails_url": reverse(
                "admin:leagues_draftsession_invite_emails", args=[session.pk]
            ),
            "open_url": reverse(
                "admin:leagues_draftsession_open_signups", args=[session.pk]
            ),
            "close_url": reverse(
                "admin:leagues_draftsession_close_signups", args=[session.pk]
            ),
            "next_url": reverse("admin:leagues_draftsession_change", args=[session.pk]),
        }

    def draft_setup_hub(self, request):
        from django.template.response import TemplateResponse

        context = {
            **self.admin_site.each_context(request),
            "title": "Wednesday Draft Setup",
            "draft_sections": [
                {
                    "name": "Draft Sessions",
                    "description": (
                        "Create and configure draft sessions, "
                        "rounds, and team captains."
                    ),
                    "changelist_url": reverse("admin:leagues_draftsession_changelist"),
                    "add_url": reverse("admin:leagues_draftsession_add"),
                    "count": DraftSession.objects.count(),
                },
                {
                    "name": "Season Signups",
                    "description": "View and manage player signups for the draft.",
                    "changelist_url": reverse("admin:leagues_seasonsignup_changelist"),
                    "add_url": reverse("admin:leagues_seasonsignup_add"),
                    "count": SeasonSignup.objects.count(),
                },
                {
                    "name": "Draft Picks",
                    "description": (
                        "View completed picks, manage trades, "
                        "and correct draft errors."
                    ),
                    "changelist_url": reverse("admin:leagues_draftpick_changelist"),
                    "add_url": None,
                    "count": DraftPick.objects.count(),
                },
            ],
        }
        return TemplateResponse(request, "admin/leagues/draft_setup.html", context)

    list_display = (
        "season",
        "state",
        "num_teams",
        "num_rounds",
        "signups_open",
        "signup_count",
        "board_links",
    )
    list_filter = ("state", "signups_open")
    readonly_fields = (
        "commissioner_token",
        "created_at",
        "setup_teams_action",
        "commissioner_url",
        "spectator_url",
        "signup_url",
        "captain_portal_url",
    )
    inlines = [DraftRoundInline, DraftTeamInline]

    fieldsets = (
        (
            "Season & State",
            {
                "fields": ("season", "state", "signups_open"),
            },
        ),
        (
            "Draft Configuration",
            {
                "fields": ("setup_teams_action", "num_teams", "num_rounds"),
                "description": (
                    "Set these before starting the draft. "
                    "Rounds are configured in the Rounds section below."
                ),
            },
        ),
        (
            "URLs",
            {
                "fields": (
                    "signup_url",
                    "captain_portal_url",
                    "spectator_url",
                    "commissioner_url",
                ),
                "description": "Share these links with participants.",
                "classes": ("collapse",),
            },
        ),
        (
            "System",
            {
                "fields": ("commissioner_token", "created_at"),
                "classes": ("collapse",),
            },
        ),
    )

    def signup_count(self, obj):
        count = signup_tools.approved(obj.season.signups).count()
        url = "{}?season__id__exact={}".format(
            reverse("admin:leagues_seasonsignup_changelist"), obj.season_id
        )
        return format_html('<a href="{}">{}</a>', url, count)

    signup_count.short_description = "Signups"

    def setup_teams_action(self, obj):
        if not obj.pk:
            return "Save the session first, then set up teams from captains."
        if obj.state != DraftSession.STATE_SETUP:
            return "Only available before positions are drawn."
        url = reverse("admin:leagues_draftsession_setup_teams", args=[obj.pk])
        return format_html(
            '<a class="button" href="{}" style="background:#2f855a;">'
            "Set Up Teams from Captains</a>"
            '<p class="help" style="margin-top:6px;">Creates a team for each '
            "signup who volunteered to captain, and sets the team and round "
            "counts to match.</p>",
            url,
        )

    setup_teams_action.short_description = "Quick setup"

    def commissioner_url(self, obj):
        if not obj.pk:
            return "—"
        url = f"/draft/{obj.pk}/commissioner/{obj.commissioner_token}/"
        return format_html('<a href="{}" target="_blank">{}</a>', url, url)

    commissioner_url.short_description = "Commissioner URL"

    def spectator_url(self, obj):
        if not obj.pk:
            return "—"
        url = f"/draft/{obj.pk}/"
        return format_html('<a href="{}" target="_blank">{}</a>', url, url)

    spectator_url.short_description = "Spectator URL"

    def signup_url(self, obj):
        if not obj.pk:
            return "—"
        url = f"/draft/signup/{obj.season_id}/"
        return format_html('<a href="{}" target="_blank">{}</a>', url, url)

    signup_url.short_description = "Signup Form URL"

    def captain_portal_url(self, obj):
        if not obj.pk:
            return "—"
        url = f"/draft/{obj.pk}/captains/"
        return format_html('<a href="{}" target="_blank">{}</a>', url, url)

    captain_portal_url.short_description = (
        "Captain Portal URL (share with all captains)"
    )

    def board_links(self, obj):
        if not obj.pk:
            return "—"
        return format_html(
            '<a href="/draft/{}/" target="_blank">Board</a> | '
            '<a href="/draft/{}/commissioner/{}/" target="_blank">Commissioner</a> | '
            '<a href="/draft/{}/captains/" target="_blank">Captains</a>',
            obj.pk,
            obj.pk,
            obj.commissioner_token,
            obj.pk,
        )

    board_links.short_description = "Links"

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        old_season_id = form.initial.get("season") if change else None
        if old_season_id and old_season_id != obj.season_id:
            moved = signup_tools.move_draft_to_season(obj, old_season_id)
            self.message_user(
                request,
                f"This draft is now {signup_tools.season_label(obj.season)}. "
                f"{moved} signup{'' if moved == 1 else 's'} moved with it, and "
                "signup links that were already sent out still work.",
                messages.SUCCESS,
            )
        # Auto-create DraftRound entries when num_rounds is set/changed
        if obj.num_rounds > 0:
            existing_rounds = set(obj.rounds.values_list("round_number", flat=True))
            for r in range(1, obj.num_rounds + 1):
                if r not in existing_rounds:
                    DraftRound.objects.create(
                        session=obj,
                        round_number=r,
                        order_type=DraftRound.ORDER_SNAKE,
                    )
            # Remove rounds beyond num_rounds if reduced
            obj.rounds.filter(round_number__gt=obj.num_rounds).delete()

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        if formset.model is not DraftTeam:
            return

        # Mirror SeasonSignupAdmin's checkbox: whichever screen last touched
        # DraftTeam (add/remove/reassign a captain here, or the checkbox
        # there) is reconciled into the other so neither goes stale.
        session = form.instance
        captain_ids = set(session.teams.values_list("captain_id", flat=True))
        SeasonSignup.objects.filter(season=session.season, pk__in=captain_ids).update(
            confirmed_captain=True
        )
        SeasonSignup.objects.filter(season=session.season).exclude(
            pk__in=captain_ids
        ).update(confirmed_captain=False)


@admin.register(DraftPick)
class DraftPickAdmin(admin.ModelAdmin):
    list_display = (
        "session",
        "round_number",
        "pick_number",
        "team",
        "signup",
        "is_auto_captain",
        "traded",
        "trade_note",
        "picked_at",
    )
    list_filter = ("session", "round_number", "is_auto_captain", "traded")
    search_fields = ("signup__first_name", "signup__last_name", "team__team_name")
    ordering = ("session", "round_number", "pick_number")
    readonly_fields = ("picked_at",)
    list_editable = ("team", "traded", "trade_note")
    actions = ["swap_picks"]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("session", "team__captain", "signup")
        )

    @admin.action(description="Swap players between two selected picks")
    def swap_picks(self, request, queryset):
        picks = list(queryset)
        if len(picks) != 2:
            self.message_user(
                request, "Select exactly 2 picks to swap.", messages.WARNING
            )
            return

        pick_a, pick_b = picks
        if pick_a.session_id != pick_b.session_id:
            self.message_user(
                request,
                "Both picks must be from the same draft session.",
                messages.ERROR,
            )
            return

        # Swap teams
        team_a, team_b = pick_a.team, pick_b.team
        note = f"Traded with {pick_b.signup.full_name} ({team_b.team_name})"
        note_b = f"Traded with {pick_a.signup.full_name} ({team_a.team_name})"

        pick_a.team = team_b
        pick_a.traded = True
        pick_a.trade_note = note
        pick_a.save()

        pick_b.team = team_a
        pick_b.traded = True
        pick_b.trade_note = note_b
        pick_b.save()

        self.message_user(
            request,
            f"Swapped: {pick_a.signup.full_name} → {team_b.team_name} and "
            f"{pick_b.signup.full_name} → {team_a.team_name}.",
            messages.SUCCESS,
        )


# Swap the admin site class so get_app_list reorganizes the index page.
# All existing admin.site.register() / @admin.register() calls remain valid —
# we're changing the class of the existing singleton, not creating a new one.
admin.site.__class__ = _DCHockeyAdminSite


@admin.register(GoalieSubOffer)
class GoalieSubOfferAdmin(admin.ModelAdmin):
    """Goalies who volunteered on the public board."""

    list_display = ("created_at", "game", "team", "name", "phone", "status")
    list_filter = ("status", "team__division")
    date_hierarchy = "matchup__week__date"
    search_fields = ("name", "phone", "team__team_name")
    raw_id_fields = ("matchup", "team", "player")
    readonly_fields = ("created_at", "confirmed_at", "ip_address")
    list_select_related = ("matchup__week", "team")
    actions = ["confirm_offers"]

    @admin.display(description="Game", ordering="matchup__week__date")
    def game(self, obj):
        return f"{obj.matchup.week.date:%a %b %-d} {obj.matchup.time:%-I:%M %p}"

    def save_model(self, request, obj, form, change):
        """Linking a confirmed volunteer to a player names them as goalie."""
        super().save_model(request, obj, form, change)
        if "player" in form.changed_data and link_offer_player(obj):
            messages.info(
                request, f"{obj.player} is now named as goalie for that game."
            )

    @admin.action(description="Confirm as goalie for their game")
    def confirm_offers(self, request, queryset):
        confirmed = 0
        for offer in queryset.filter(status=GoalieSubOffer.STATUS_OFFERED):
            confirm_offer(
                offer,
                reported_by=request.user.get_username(),
                source=GoalieStatusChange.SOURCE_ADMIN,
            )
            confirmed += 1
        messages.success(
            request,
            f"Confirmed {confirmed} volunteer{'s' if confirmed != 1 else ''} as goalie.",
        )


@admin.register(GoalieStatusChange)
class GoalieStatusChangeAdmin(admin.ModelAdmin):
    """Who changed a goalie status from the board or captain page, and when."""

    list_display = (
        "created_at",
        "matchup",
        "team",
        "status",
        "goalie",
        "reported_by",
        "source",
    )
    list_select_related = ("matchup__week", "team", "goalie", "reported_by_player")
    list_filter = ("source", "status", "team__division")
    date_hierarchy = "created_at"
    search_fields = ("reported_by", "team__team_name", "note")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
