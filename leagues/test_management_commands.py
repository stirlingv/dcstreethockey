"""Tests for the management commands in leagues/management/commands.

deactivate_inactive_players runs on every Render deploy (build.sh), so it
changes production data without anyone watching. The other commands run by
hand, mostly once a season, and several of them write to the database too.
"""

import csv
import datetime
import os
import shutil
import tempfile
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse

from leagues.models import (
    Division,
    DraftPick,
    DraftRound,
    DraftSession,
    DraftTeam,
    MatchUp,
    Player,
    Roster,
    Season,
    SeasonSignup,
    Team,
    Week,
)

GOALIE = 4
CENTER = 1
DEFENSE = 3


def run(command, *args, **kwargs):
    """Run a management command and return what it printed."""
    out = StringIO()
    call_command(command, *args, stdout=out, stderr=StringIO(), **kwargs)
    return out.getvalue()


class TempFilesMixin:
    def write_csv(self, rows, name="data.csv"):
        """Write rows (lists) to a CSV file that is removed after the test."""
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, name)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows(rows)
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        return path


# ---------------------------------------------------------------------------
# deactivate_inactive_players (runs on every deploy)
# ---------------------------------------------------------------------------


class DeactivateInactivePlayersTest(TestCase):
    """Fixture: division 1 is playing a season that still has an unplayed
    game, which makes it the current season. Older seasons in the same
    division have teams but no games left."""

    def setUp(self):
        self.this_year = datetime.date.today().year
        self.division = Division.objects.create(division=1)
        self.current = self._season(self.this_year)
        home = self._team(self.current, "Current Home")
        away = self._team(self.current, "Current Away")
        week = Week.objects.create(
            division=self.division,
            season=self.current,
            date=datetime.date.today() + datetime.timedelta(days=7),
        )
        MatchUp.objects.create(
            week=week, time=datetime.time(19, 0), hometeam=home, awayteam=away
        )
        self.current_team = home

    def _season(self, year, season_type=1):
        return Season.objects.create(year=year, season_type=season_type)

    def _team(self, season, name=None):
        return Team.objects.create(
            team_name=name or f"Team {season.year}-{season.season_type}",
            team_color="Red",
            division=self.division,
            season=season,
            is_active=True,
        )

    def _player(self, first, last="Player", **kwargs):
        return Player.objects.create(first_name=first, last_name=last, **kwargs)

    def _roster(self, player, year=None, team=None, position1=GOALIE, **kwargs):
        if team is None:
            team = self._team(self._season(year))
        Roster.objects.create(
            player=player, team=team, position1=position1, is_captain=False, **kwargs
        )

    def _active(self, player):
        player.refresh_from_db()
        return player.is_active

    def test_goalie_last_rostered_before_the_cutoff_is_deactivated(self):
        # Default cutoff is three years: a goalie whose last season was four
        # years ago goes inactive.
        goalie = self._player("Old", "Goalie")
        self._roster(goalie, self.this_year - 4)

        out = run("deactivate_inactive_players")

        self.assertFalse(self._active(goalie))
        self.assertIn("Deactivated: Goalie, Old", out)
        self.assertIn(f"last active {self.this_year - 4}", out)

    def test_goalie_rostered_in_the_cutoff_year_is_kept(self):
        # The cutoff year itself still counts as active.
        edge = self._player("Edge", "Goalie")
        self._roster(edge, self.this_year - 3)
        past = self._player("Past", "Goalie")
        self._roster(past, self.this_year - 4)

        run("deactivate_inactive_players")

        self.assertTrue(self._active(edge))
        self.assertFalse(self._active(past))

    def test_latest_roster_decides_not_the_oldest(self):
        goalie = self._player("Long", "Career")
        self._roster(goalie, self.this_year - 10)
        self._roster(goalie, self.this_year - 1)

        run("deactivate_inactive_players")

        self.assertTrue(self._active(goalie))

    def test_goalie_listed_as_second_position_counts_as_a_goalie(self):
        player = self._player("Two", "Way")
        self._roster(player, self.this_year - 5, position1=CENTER, position2=GOALIE)

        run("deactivate_inactive_players")

        self.assertFalse(self._active(player))

    def test_player_on_a_current_season_roster_is_never_deactivated(self):
        # A rain-delayed season can stay current long after its year: it
        # still has an unplayed game, so its players stay active.
        old_division = Division.objects.create(division=2)
        delayed = self._season(self.this_year - 5)
        home = Team.objects.create(
            team_name="Delayed Home",
            team_color="Blue",
            division=old_division,
            season=delayed,
            is_active=True,
        )
        away = Team.objects.create(
            team_name="Delayed Away",
            team_color="Green",
            division=old_division,
            season=delayed,
            is_active=True,
        )
        week = Week.objects.create(
            division=old_division,
            season=delayed,
            date=datetime.date.today() + datetime.timedelta(days=3),
        )
        MatchUp.objects.create(
            week=week, time=datetime.time(19, 0), hometeam=home, awayteam=away
        )
        goalie = self._player("Delayed", "Goalie")
        self._roster(goalie, team=home)

        out = run("deactivate_inactive_players")

        self.assertTrue(self._active(goalie))
        self.assertIn("(protected)", out)

    def test_player_excluded_from_auto_deactivation_is_kept(self):
        goalie = self._player("Keep", "Me", exclude_from_auto_deactivation=True)
        self._roster(goalie, self.this_year - 8)

        out = run("deactivate_inactive_players")

        self.assertTrue(self._active(goalie))
        self.assertIn("1 players are protected from auto-deactivation", out)

    def test_non_goalies_are_left_alone_by_default(self):
        defender = self._player("Old", "Defender")
        self._roster(defender, self.this_year - 6, position1=DEFENSE)

        run("deactivate_inactive_players")

        self.assertTrue(self._active(defender))

    def test_include_non_goalies_covers_every_position(self):
        defender = self._player("Old", "Defender")
        self._roster(defender, self.this_year - 6, position1=DEFENSE)
        recent = self._player("Recent", "Center")
        self._roster(recent, self.this_year - 1, position1=CENTER)

        run("deactivate_inactive_players", "--include-non-goalies")

        self.assertFalse(self._active(defender))
        self.assertTrue(self._active(recent))

    def test_never_rostered_player_only_goes_with_include_non_goalies(self):
        never = self._player("Never", "Rostered")

        run("deactivate_inactive_players")
        self.assertTrue(self._active(never))

        out = run("deactivate_inactive_players", "--include-non-goalies")
        self.assertFalse(self._active(never))
        self.assertIn("never rostered", out)

    def test_dry_run_changes_nothing(self):
        goalie = self._player("Old", "Goalie")
        self._roster(goalie, self.this_year - 4)

        out = run("deactivate_inactive_players", "--dry-run")

        self.assertTrue(self._active(goalie))
        self.assertIn("DRY RUN", out)
        self.assertIn("Would deactivate: Goalie, Old", out)
        self.assertIn("Would deactivate 1 players", out)

    def test_years_option_moves_the_cutoff(self):
        goalie = self._player("Two", "Years")
        self._roster(goalie, self.this_year - 2)

        run("deactivate_inactive_players")
        self.assertTrue(self._active(goalie))

        run("deactivate_inactive_players", "--years", "1")
        self.assertFalse(self._active(goalie))

    def test_already_inactive_players_are_not_touched_or_counted(self):
        goalie = self._player("Gone", "Already", is_active=False)
        self._roster(goalie, self.this_year - 9)

        out = run("deactivate_inactive_players")

        self.assertIn("Deactivated 0 players", out)

    def test_running_twice_deactivates_nothing_new(self):
        goalie = self._player("Old", "Goalie")
        self._roster(goalie, self.this_year - 4)

        run("deactivate_inactive_players")
        out = run("deactivate_inactive_players")

        self.assertIn("Deactivated 0 players", out)


# ---------------------------------------------------------------------------
# create_goalie_group
# ---------------------------------------------------------------------------


class CreateGoalieGroupTest(TestCase):
    EXPECTED = {
        "view_matchupgoaliestatus",
        "change_matchupgoaliestatus",
        "view_team",
        "view_player",
        "add_player",
        "view_roster",
        "add_roster",
    }

    def test_no_user_creates_group_with_goalie_permissions(self):
        out = run("create_goalie_group", "--no-user")

        group = Group.objects.get(name="Goalie Managers")
        self.assertEqual(
            set(group.permissions.values_list("codename", flat=True)), self.EXPECTED
        )
        self.assertIn("Created group", out)
        self.assertNotIn("Permission not found", out)

    def test_creates_staff_user_in_the_group(self):
        run(
            "create_goalie_group",
            "--username",
            "goaliemgr",
            "--password",
            "s3cret-pass",
            "--email",
            "gm@example.com",
        )

        user = User.objects.get(username="goaliemgr")
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password("s3cret-pass"))
        self.assertEqual(user.email, "gm@example.com")
        self.assertTrue(user.groups.filter(name="Goalie Managers").exists())

    def test_rerun_updates_password_and_keeps_one_group(self):
        run("create_goalie_group", "--username", "gm", "--password", "first")
        out = run("create_goalie_group", "--username", "gm", "--password", "second")

        self.assertEqual(Group.objects.filter(name="Goalie Managers").count(), 1)
        self.assertTrue(User.objects.get(username="gm").check_password("second"))
        self.assertIn("Group exists", out)

    def test_rerun_restores_permissions_removed_by_hand(self):
        run("create_goalie_group", "--no-user")
        group = Group.objects.get(name="Goalie Managers")
        group.permissions.clear()

        run("create_goalie_group", "--no-user")

        self.assertEqual(group.permissions.count(), len(self.EXPECTED))

    def test_username_is_required_without_no_user(self):
        with self.assertRaisesMessage(CommandError, "--username is required"):
            run("create_goalie_group")

    def test_prompts_for_password_and_refuses_an_empty_one(self):
        with patch(
            "leagues.management.commands.create_goalie_group.getpass",
            return_value="",
        ):
            with self.assertRaisesMessage(CommandError, "Password cannot be empty"):
                run("create_goalie_group", "--username", "gm")
        self.assertFalse(User.objects.filter(username="gm").exists())

    def test_prompted_password_is_used(self):
        with patch(
            "leagues.management.commands.create_goalie_group.getpass",
            return_value="typed-in",
        ):
            run("create_goalie_group", "--username", "gm")
        self.assertTrue(User.objects.get(username="gm").check_password("typed-in"))


# ---------------------------------------------------------------------------
# list_captain_urls
# ---------------------------------------------------------------------------


class ListCaptainUrlsTest(TestCase):
    def setUp(self):
        self.season = Season.objects.create(year=2026, season_type=3)
        self.division = Division.objects.create(division=1)
        self.home = self._team("Home Team")
        self.away = self._team("Away Team")
        self.idle = self._team("Idle Team")
        self.retired = self._team("Retired Team", is_active=False)
        future = Week.objects.create(
            division=self.division,
            season=self.season,
            date=datetime.date.today() + datetime.timedelta(days=2),
        )
        MatchUp.objects.create(
            week=future,
            time=datetime.time(19, 0),
            hometeam=self.home,
            awayteam=self.away,
        )
        past = Week.objects.create(
            division=self.division,
            season=self.season,
            date=datetime.date.today() - datetime.timedelta(days=5),
        )
        MatchUp.objects.create(
            week=past,
            time=datetime.time(19, 0),
            hometeam=self.idle,
            awayteam=self.retired,
        )

    def _team(self, name, is_active=True):
        return Team.objects.create(
            team_name=name,
            team_color="Red",
            division=self.division,
            season=self.season,
            is_active=is_active,
        )

    def test_lists_only_active_teams_with_upcoming_games(self):
        out = run("list_captain_urls")

        self.assertIn("Home Team", out)
        self.assertIn("Away Team", out)
        self.assertNotIn("Idle Team", out)
        self.assertNotIn("Retired Team", out)
        self.assertIn("Total: 2 teams", out)

    def test_all_lists_every_active_team(self):
        out = run("list_captain_urls", "--all")

        self.assertIn("Idle Team", out)
        self.assertNotIn("Retired Team", out)
        self.assertIn("Total: 3 teams", out)

    def test_url_matches_the_captain_page_route(self):
        # The command builds the URL by hand; it must stay in step with the
        # route captains actually open.
        out = run("list_captain_urls", "--base-url", "https://example.org/")

        path = reverse("captain_goalie_update", args=[self.home.captain_access_code])
        self.assertIn(f"https://example.org{path}", out)


# ---------------------------------------------------------------------------
# find_duplicate_players
# ---------------------------------------------------------------------------


class FindDuplicatePlayersTest(TestCase):
    def _player(self, first, last, **kwargs):
        return Player.objects.create(first_name=first, last_name=last, **kwargs)

    def test_reports_no_duplicates(self):
        self._player("Ann", "Able")
        self._player("Ben", "Baker")

        self.assertIn("No potential duplicates found", run("find_duplicate_players"))

    def test_exact_name_match_is_reported(self):
        first = self._player("Sam", "Jones")
        second = self._player("sam ", "Jones")

        out = run("find_duplicate_players")

        self.assertIn("[EXACT MATCH] Jones", out)
        self.assertIn(f"ID {first.id}", out)
        self.assertIn(f"ID {second.id}", out)

    def test_nickname_match_is_reported(self):
        self._player("Michael", "Smith")
        self._player("Mike", "Smith")
        self._player("Zed", "Smith")

        out = run("find_duplicate_players")

        self.assertIn("[NICKNAME MATCH] Smith", out)
        self.assertNotIn("Zed", out)

    def test_last_name_filter(self):
        self._player("Mike", "Smith")
        self._player("Michael", "Smith")
        self._player("Bob", "Brown")
        self._player("Robert", "Brown")

        out = run("find_duplicate_players", "--last-name", "brown")

        self.assertIn("Brown", out)
        self.assertNotIn("Smith", out)

    def test_show_rosters_lists_the_seasons_played(self):
        division = Division.objects.create(division=1)
        season = Season.objects.create(year=2024, season_type=2)
        team = Team.objects.create(
            team_name="Rostered Team",
            team_color="Red",
            division=division,
            season=season,
            is_active=True,
        )
        player = self._player("Dave", "Lee")
        self._player("David", "Lee")
        Roster.objects.create(player=player, team=team, position1=1, is_captain=False)

        out = run("find_duplicate_players", "--show-rosters")

        self.assertIn("1 roster entries", out)
        self.assertIn("2024", out)
        self.assertIn("Rostered Team", out)

    def test_writes_nothing(self):
        self._player("Mike", "Smith")
        self._player("Michael", "Smith")

        run("find_duplicate_players")

        self.assertEqual(Player.objects.count(), 2)


# ---------------------------------------------------------------------------
# import_draft_signups
# ---------------------------------------------------------------------------

SIGNUP_HEADER = [
    "Timestamp",
    "Email Address",
    "What's your FIRST name?",
    "What's your Last name?",
    "Primary Position",
    "Secondary Position",
    "Do you want to captain this Season? ",
    "Notes for the season such as out for travel, etc beyond a random week or 2 that most miss. ",
]
YES = "Yes for sure please so I control who I play with"
OVERDUE = "I can as I'm overdue to captain/help out"
LAST_RESORT = "Only if you can't find 8"
NOPE = "Nope, lazy or don't know enough"


def signup_row(
    first,
    last,
    email,
    stamp="03/01/2026 10:00:00",
    primary="Center",
    secondary="Wing",
    captain=NOPE,
    notes="",
):
    return [stamp, email, first, last, primary, secondary, captain, notes]


class ImportDraftSignupsTest(TempFilesMixin, TestCase):
    def setUp(self):
        self.season = Season.objects.create(year=2027, season_type=1)

    def _import(self, rows, *args):
        path = self.write_csv([SIGNUP_HEADER] + rows)
        return run(
            "import_draft_signups",
            "--csv",
            path,
            "--season-id",
            str(self.season.pk),
            *args,
        )

    def test_creates_signups_session_rounds_and_captains(self):
        rows = [
            signup_row("Late", "Yes", "late@x.com", "03/05/2026 09:00:00", captain=YES),
            signup_row(
                "Early", "Yes", "early@x.com", "03/01/2026 09:00:00", captain=YES
            ),
            signup_row("Over", "Due", "over@x.com", captain=OVERDUE),
            signup_row("Last", "Resort", "last@x.com", captain=LAST_RESORT),
            signup_row("No", "Thanks", "no@x.com", primary="Goalie"),
        ]

        self._import(
            rows, "--num-teams", "3", "--num-rounds", "4", "--random-round", "2"
        )

        self.assertEqual(self.season.signups.count(), 5)
        session = DraftSession.objects.get(season=self.season)
        self.assertEqual(session.state, DraftSession.STATE_SETUP)
        self.assertEqual((session.num_teams, session.num_rounds), (3, 4))
        orders = dict(session.rounds.values_list("round_number", "order_type"))
        self.assertEqual(
            orders,
            {
                1: DraftRound.ORDER_SNAKE,
                2: DraftRound.ORDER_RANDOMIZED,
                3: DraftRound.ORDER_SNAKE,
                4: DraftRound.ORDER_SNAKE,
            },
        )
        # Captains: "yes" tier first, earliest signup first, then "overdue".
        captains = list(
            DraftTeam.objects.filter(session=session)
            .order_by("pk")
            .values_list("captain__email", flat=True)
        )
        self.assertEqual(captains, ["early@x.com", "late@x.com", "over@x.com"])

    def test_keeps_the_original_submission_time(self):
        self._import([signup_row("A", "B", "a@x.com", "02/14/2026 18:30:00")])

        signup = SeasonSignup.objects.get(email="a@x.com")
        self.assertEqual((signup.submitted_at.month, signup.submitted_at.day), (2, 14))

    def test_maps_positions_and_cleans_full_name_in_first_name(self):
        self._import(
            [
                signup_row(
                    "David Gerber",
                    "Gerber",
                    "DG@X.com",
                    primary="Goalie",
                    secondary="I only do one thing, period!",
                    notes="  away in May ",
                )
            ]
        )

        signup = SeasonSignup.objects.get()
        self.assertEqual((signup.first_name, signup.last_name), ("David", "Gerber"))
        self.assertEqual(signup.email, "dg@x.com")
        self.assertEqual(signup.primary_position, SeasonSignup.POSITION_GOALIE)
        self.assertEqual(signup.secondary_position, SeasonSignup.POSITION_ONE_THING)
        self.assertEqual(signup.notes, "away in May")

    def test_skips_blank_rows_and_existing_emails(self):
        SeasonSignup.objects.create(
            season=self.season,
            first_name="Already",
            last_name="Here",
            email="here@x.com",
            primary_position=1,
            secondary_position=2,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        rows = [
            signup_row("Already", "Here", "here@x.com"),
            ["", "", "", "", "", "", "", ""],
            signup_row("New", "Person", "new@x.com"),
        ]

        out = self._import(rows)

        self.assertEqual(self.season.signups.count(), 2)
        self.assertIn("1 existing signup(s) skipped", out)

    def test_warns_when_there_are_too_few_willing_captains(self):
        out = self._import(
            [signup_row("Only", "One", "one@x.com", captain=YES)], "--num-teams", "4"
        )

        self.assertIn("Only 1 willing captains found for 4 teams", out)
        self.assertEqual(DraftTeam.objects.count(), 1)

    def test_dry_run_writes_nothing(self):
        out = self._import([signup_row("A", "B", "a@x.com", captain=YES)], "--dry-run")

        self.assertIn("DRY RUN", out)
        self.assertIn("Would-be captains", out)
        self.assertFalse(SeasonSignup.objects.exists())
        self.assertFalse(DraftSession.objects.exists())

    def test_refuses_a_season_that_already_has_a_draft(self):
        DraftSession.objects.create(season=self.season)
        with self.assertRaisesMessage(CommandError, "already exists"):
            self._import([signup_row("A", "B", "a@x.com")])

    def test_unknown_position_stops_the_import_and_writes_nothing(self):
        rows = [
            signup_row("Good", "Row", "good@x.com"),
            signup_row("Bad", "Row", "bad@x.com", primary="Striker"),
        ]
        with self.assertRaisesMessage(CommandError, "Unknown primary position"):
            self._import(rows)
        self.assertFalse(SeasonSignup.objects.exists())
        self.assertFalse(DraftSession.objects.exists())

    def test_unknown_captain_answer_is_an_error(self):
        with self.assertRaisesMessage(CommandError, "Unknown captain interest"):
            self._import([signup_row("A", "B", "a@x.com", captain="Maybe?")])

    def test_missing_season_or_file_is_an_error(self):
        with self.assertRaisesMessage(CommandError, "Season 999999 not found"):
            run("import_draft_signups", "--season-id", "999999", "--csv", "x.csv")
        with self.assertRaisesMessage(CommandError, "CSV file not found"):
            run(
                "import_draft_signups",
                "--season-id",
                str(self.season.pk),
                "--csv",
                "/nonexistent/file.csv",
            )


# ---------------------------------------------------------------------------
# link_draft_players
# ---------------------------------------------------------------------------


class LinkDraftPlayersTest(TestCase):
    def setUp(self):
        self.wednesday = Division.objects.create(division=3)
        self.sunday = Division.objects.create(division=1)
        self.season = Season.objects.create(year=2027, season_type=1)
        DraftSession.objects.create(season=self.season)
        old = Season.objects.create(year=2025, season_type=1)
        self.wed_team = Team.objects.create(
            team_name="Old Wednesday",
            team_color="Red",
            division=self.wednesday,
            season=old,
            is_active=False,
        )
        self.sun_team = Team.objects.create(
            team_name="Old Sunday",
            team_color="Blue",
            division=self.sunday,
            season=old,
            is_active=False,
        )

    def _signup(self, first, last, email, **kwargs):
        return SeasonSignup.objects.create(
            season=self.season,
            first_name=first,
            last_name=last,
            email=email,
            primary_position=1,
            secondary_position=2,
            captain_interest=SeasonSignup.CAPTAIN_NO,
            **kwargs,
        )

    def _player(self, first, last, email=None, team=None):
        player = Player.objects.create(first_name=first, last_name=last, email=email)
        if team:
            Roster.objects.create(
                player=player, team=team, position1=1, is_captain=False
            )
        return player

    def test_email_match_links_and_marks_wednesday_regulars_returning(self):
        regular = self._player("Wed", "Regular", "wed@x.com", team=self.wed_team)
        other = self._player("Sun", "Only", "sun@x.com", team=self.sun_team)
        s1 = self._signup("Wed", "Regular", "WED@x.com")
        s2 = self._signup("Sunny", "Only", "sun@x.com")

        run("link_draft_players")

        s1.refresh_from_db()
        s2.refresh_from_db()
        self.assertEqual(s1.linked_player, regular)
        self.assertTrue(s1.is_returning)
        self.assertEqual(s2.linked_player, other)
        self.assertFalse(s2.is_returning)

    def test_name_match_when_email_changed(self):
        player = self._player("Pat", "Moved", "old@x.com", team=self.wed_team)
        signup = self._signup("pat", "MOVED", "new@x.com")

        out = run("link_draft_players")

        signup.refresh_from_db()
        self.assertEqual(signup.linked_player, player)
        self.assertIn("email changed", out)

    def test_ambiguous_name_is_left_for_the_admin(self):
        # Player names are unique, so two records can only differ in case.
        self._player("Chris", "Twin")
        self._player("chris", "twin")
        signup = self._signup("Chris", "Twin", "chris@x.com")

        out = run("link_draft_players")

        signup.refresh_from_db()
        self.assertIsNone(signup.linked_player)
        self.assertIn("1 ambiguous name match(es)", out)

    def test_new_player_left_unlinked_unless_create_players(self):
        signup = self._signup("Brand", "New", "brand@x.com")

        run("link_draft_players")
        signup.refresh_from_db()
        self.assertIsNone(signup.linked_player)

        run("link_draft_players", "--create-players")
        signup.refresh_from_db()
        self.assertEqual(signup.linked_player.email, "brand@x.com")
        self.assertFalse(signup.is_returning)

    def test_dry_run_writes_nothing(self):
        self._player("Wed", "Regular", "wed@x.com", team=self.wed_team)
        signup = self._signup("Wed", "Regular", "wed@x.com")
        self._signup("Brand", "New", "brand@x.com")

        out = run("link_draft_players", "--dry-run", "--create-players")

        signup.refresh_from_db()
        self.assertIsNone(signup.linked_player)
        self.assertEqual(Player.objects.count(), 1)
        self.assertIn("DRY RUN", out)

    def test_already_linked_signups_are_kept_unless_force(self):
        right = self._player("Re", "Linked", "re@x.com")
        wrong = self._player("Someone", "Else")
        signup = self._signup("Re", "Linked", "re@x.com", linked_player=wrong)

        self.assertIn("Nothing to do", run("link_draft_players"))
        signup.refresh_from_db()
        self.assertEqual(signup.linked_player, wrong)

        run("link_draft_players", "--force")
        signup.refresh_from_db()
        self.assertEqual(signup.linked_player, right)

    def test_defaults_to_the_newest_season_with_a_draft(self):
        older = Season.objects.create(year=2026, season_type=1)
        DraftSession.objects.create(season=older)

        out = run("link_draft_players")

        self.assertIn(f"pk={self.season.pk}", out)

    def test_season_errors(self):
        with self.assertRaisesMessage(CommandError, "Season 999999 not found"):
            run("link_draft_players", "--season-id", "999999")
        DraftSession.objects.all().delete()
        with self.assertRaisesMessage(CommandError, "No season with a DraftSession"):
            run("link_draft_players")


# ---------------------------------------------------------------------------
# import_draft_results
# ---------------------------------------------------------------------------


class ImportDraftResultsTest(TempFilesMixin, TestCase):
    """A two-team, two-round board. Captains are listed by first name."""

    def setUp(self):
        self.season = Season.objects.create(year=2025, season_type=3)
        # "Alex" and "Blair" captain. Alex is a unique first name; Blair is
        # shared, so that captain header stays unmatched.
        self.alex = Player.objects.create(first_name="Alex", last_name="Cap")
        self.blair1 = Player.objects.create(first_name="Blair", last_name="One")
        Player.objects.create(first_name="Blair", last_name="Two")
        self.by_email = Player.objects.create(
            first_name="Sean", last_name="O'Neill", email="sean@x.com"
        )
        self.by_name = Player.objects.create(first_name="Dana", last_name="Diaz")
        self.board = self.write_csv(
            [
                ["", "Alex", "Blair"],
                ["", "meta", "meta"],
                ["Captain:", "", ""],
                ["1", "Cap, Alex", "One, Blair"],
                ["2", "ONeill, Sean", "diaz, dana"],
                ["", "schedule row", "ignored"],
                ["3", "Unknown, Newbie", ""],
            ],
            "board.csv",
        )
        self.registration = self.write_csv(
            [
                [
                    "Timestamp",
                    "Email Address",
                    "What's your FIRST name?",
                    "What's your Last name?",
                ],
                ["1/1/2025", "SEAN@x.com", "Sean", "ONeill"],
                ["1/1/2025", "newbie@x.com", "Newbie", "Unknown"],
            ],
            "registration.csv",
        )

    def _import(self, *args):
        return run(
            "import_draft_results",
            "--csv",
            self.board,
            "--season-id",
            str(self.season.pk),
            *args,
        )

    def test_imports_a_complete_session_with_picks(self):
        out = self._import("--roster-csv", self.registration, "--random-round", "2")

        session = DraftSession.objects.get(season=self.season)
        self.assertEqual(session.state, DraftSession.STATE_COMPLETE)
        self.assertIsNotNone(session.finalized_at)
        self.assertEqual((session.num_teams, session.num_rounds), (2, 3))
        self.assertEqual(
            session.rounds.get(round_number=2).order_type,
            DraftRound.ORDER_RANDOMIZED,
        )
        self.assertEqual(
            sorted(session.teams.values_list("team_name", "draft_position")),
            [("Alex's Team", 1), ("Blair's Team", 2)],
        )
        # The unknown player has no Player record, so only four picks.
        self.assertEqual(session.picks.count(), 4)
        self.assertIn("1 not found", out)

        sean = DraftPick.objects.get(
            session=session, signup__linked_player=self.by_email
        )
        self.assertEqual((sean.round_number, sean.team.team_name), (2, "Alex's Team"))
        dana = DraftPick.objects.get(
            session=session, signup__linked_player=self.by_name
        )
        self.assertEqual(dana.team.team_name, "Blair's Team")

    def test_captain_picks_are_flagged(self):
        self._import()

        session = DraftSession.objects.get(season=self.season)
        flagged = set(
            session.picks.filter(is_auto_captain=True).values_list(
                "signup__linked_player__first_name", flat=True
            )
        )
        # Alex matched by first name; Blair's header was ambiguous and falls
        # back to the first-name prefix check.
        self.assertEqual(flagged, {"Alex", "Blair"})

    def test_email_from_registration_beats_a_name_mismatch(self):
        # Without the registration file "ONeill" doesn't match "O'Neill".
        self._import()
        session = DraftSession.objects.get(season=self.season)
        self.assertFalse(
            session.picks.filter(signup__linked_player=self.by_email).exists()
        )

    def test_create_players_adds_the_unknown_player_with_their_email(self):
        self._import("--roster-csv", self.registration, "--create-players")

        newbie = Player.objects.get(first_name="Newbie", last_name="Unknown")
        self.assertEqual(newbie.email, "newbie@x.com")
        session = DraftSession.objects.get(season=self.season)
        self.assertEqual(session.picks.count(), 5)

    def test_dry_run_writes_nothing(self):
        players_before = Player.objects.count()

        out = self._import(
            "--roster-csv", self.registration, "--create-players", "--dry-run"
        )

        self.assertIn("DRY RUN complete", out)
        self.assertFalse(DraftSession.objects.exists())
        self.assertFalse(SeasonSignup.objects.exists())
        self.assertEqual(Player.objects.count(), players_before)

    def test_refuses_a_season_that_already_has_a_draft(self):
        DraftSession.objects.create(season=self.season)
        with self.assertRaisesMessage(CommandError, "already exists"):
            self._import()

    def test_bad_files_are_errors(self):
        with self.assertRaisesMessage(CommandError, "Draft board CSV not found"):
            run(
                "import_draft_results",
                "--csv",
                "/nonexistent.csv",
                "--season-id",
                str(self.season.pk),
            )
        with self.assertRaisesMessage(CommandError, "Roster CSV not found"):
            self._import("--roster-csv", "/nonexistent.csv")
        no_picks = self.write_csv([["", "Alex"], ["schedule", "x"]], "empty.csv")
        with self.assertRaisesMessage(CommandError, "No pick rows found"):
            run(
                "import_draft_results",
                "--csv",
                no_picks,
                "--season-id",
                str(self.season.pk),
            )
        with self.assertRaisesMessage(CommandError, "Season 999999 not found"):
            run("import_draft_results", "--csv", self.board, "--season-id", "999999")


# ---------------------------------------------------------------------------
# seed_draft_test (local test data)
# ---------------------------------------------------------------------------


class SeedDraftTestCommandTest(TestCase):
    def test_seeds_a_draft_in_the_2099_test_season(self):
        run("seed_draft_test")

        season = Season.objects.get(year=2099, season_type=1)
        session = DraftSession.objects.get(season=season)
        self.assertEqual(session.state, DraftSession.STATE_SETUP)
        self.assertGreater(season.signups.count(), 0)
        self.assertGreater(session.teams.count(), 0)

    def test_second_run_without_reset_changes_nothing(self):
        run("seed_draft_test")
        signups = SeasonSignup.objects.count()

        out = run("seed_draft_test")

        self.assertIn("Use --reset", out)
        self.assertEqual(SeasonSignup.objects.count(), signups)
        self.assertEqual(DraftSession.objects.filter(season__year=2099).count(), 1)

    def test_reset_leaves_real_seasons_alone(self):
        real = Season.objects.create(year=2026, season_type=1)
        real_player = Player.objects.create(first_name="Real", last_name="Person")
        SeasonSignup.objects.create(
            season=real,
            first_name="Real",
            last_name="Person",
            email="real@x.com",
            primary_position=1,
            secondary_position=2,
            captain_interest=SeasonSignup.CAPTAIN_NO,
            linked_player=real_player,
        )
        run("seed_draft_test")

        run("seed_draft_test", "--reset")

        self.assertTrue(Player.objects.filter(pk=real_player.pk).exists())
        self.assertTrue(real.signups.exists())
        self.assertEqual(DraftSession.objects.filter(season__year=2099).count(), 1)

    def test_completed_finishes_the_draft_and_makes_2099_current(self):
        other = Season.objects.create(year=2026, season_type=1, is_current_season=True)

        run("seed_draft_test", "--completed")

        session = DraftSession.objects.get(season__year=2099)
        self.assertEqual(session.state, DraftSession.STATE_COMPLETE)
        self.assertGreater(session.picks.count(), 0)
        other.refresh_from_db()
        self.assertFalse(other.is_current_season)
        self.assertTrue(session.season.is_current_season)
