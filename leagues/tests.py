import datetime

from django.contrib.auth.models import Group, Permission, User
from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse
from django.test import TestCase
from django.test.client import Client
from django.utils.http import urlencode
from unittest import mock

from leagues.forms import MatchUpForm
from leagues import models as league_models
from leagues.models import Division, MatchUp, Player, Season, Stat, Team, Week


class TeamColorChoicesTest(TestCase):
    """Every team_color choice must have a matching static jersey image,
    since the schedule/matchup pages build the image filename directly
    from this value (see homepage_detail_info.html, matchup_detail.html,
    partials/schedule.html)."""

    def test_every_choice_has_a_matching_jersey_image(self):
        for value, _label in Team.TEAM_COLOR_CHOICES:
            filename = f"img/emojis/{value.lower()}_jersey.png"
            self.assertIsNotNone(
                finders.find(filename),
                f"No jersey image found for team_color choice '{value}' "
                f"(expected {filename})",
            )

    def test_invalid_team_color_fails_validation(self):
        team = Team(team_name="Bad Color Team", team_color="Gold", is_active=True)
        with self.assertRaises(ValidationError):
            team.full_clean(
                validate_unique=False, exclude=["division", "season", "team_photo"]
            )

    def test_valid_team_color_passes_validation(self):
        team = Team(team_name="Valid Color Team", team_color="Maroon", is_active=True)
        team.full_clean(
            validate_unique=False, exclude=["division", "season", "team_photo"]
        )


class SeasonYearTest(TestCase):
    """Season.year offers every year from 2000 to next year and defaults to
    this year. Both are worked out when asked, not when the code loads, so
    the migration state doesn't change at New Year. When they were a list and
    a number, 1 Jan 2027 made ``makemigrations --check`` fail in CI, and
    Render deploys nothing while CI is red."""

    class NewYear(datetime.date):
        @classmethod
        def today(cls):
            return cls(2031, 1, 1)

    def test_field_stores_functions_not_values(self):
        _, _, _, kwargs = Season._meta.get_field("year").deconstruct()
        self.assertIs(kwargs["choices"], league_models.year_choices)
        self.assertIs(kwargs["default"], league_models.current_year)

    def test_choices_and_default_follow_the_calendar(self):
        with mock.patch.object(league_models.datetime, "date", self.NewYear):
            choices = league_models.year_choices()
            self.assertEqual(choices[0], (2000, 2000))
            self.assertEqual(choices[-1], (2032, 2032))
            self.assertEqual(league_models.current_year(), 2031)

    def test_no_migration_needed_in_a_later_year(self):
        with mock.patch.object(league_models.datetime, "date", self.NewYear):
            # Exits with status 1 if the models no longer match the migrations.
            call_command("makemigrations", "--check", "--dry-run", verbosity=0)

    def test_new_season_defaults_to_this_year(self):
        self.assertEqual(Season().year, datetime.date.today().year)


class MatchUpValidationTest(TestCase):
    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=datetime.date.today()
        )
        self.away_team = Team.objects.create(
            team_name="Away Team",
            team_color="Blue",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.home_team = Team.objects.create(
            team_name="Home Team",
            team_color="Red",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.away_goalie = Player.objects.create(first_name="Away", last_name="Goalie")
        self.home_goalie = Player.objects.create(first_name="Home", last_name="Goalie")

    def test_sub_needed_with_goalie_raises_error(self):
        matchup = MatchUp(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            away_goalie=self.away_goalie,
            away_goalie_status=2,
            home_goalie_status=3,
        )

        with self.assertRaises(ValidationError) as context:
            matchup.full_clean()

        self.assertIn("away_goalie", context.exception.error_dict)

    def test_sub_needed_without_goalie_is_valid(self):
        matchup = MatchUp(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            away_goalie=None,
            away_goalie_status=2,
            home_goalie_status=3,
        )
        matchup.full_clean()

    def test_unconfirmed_with_goalie_is_valid(self):
        matchup = MatchUp(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            away_goalie=self.away_goalie,
            away_goalie_status=3,
            home_goalie=self.home_goalie,
            home_goalie_status=3,
        )
        matchup.full_clean()

    def test_sub_needed_home_goalie_raises_error(self):
        matchup = MatchUp(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            home_goalie=self.home_goalie,
            home_goalie_status=2,
            away_goalie_status=3,
        )

        with self.assertRaises(ValidationError) as context:
            matchup.full_clean()

        self.assertIn("home_goalie", context.exception.error_dict)

    def test_postseason_with_shootout_winner_is_valid(self):
        # Rare, but allowed: both captains can agree to settle a playoff
        # game in a shootout after an overtime period.
        matchup = MatchUp(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            away_goalie_status=3,
            home_goalie_status=3,
            is_postseason=True,
            shootout_winner_is_home=True,
        )
        matchup.full_clean()  # no error

    def test_regular_season_with_shootout_winner_is_valid(self):
        matchup = MatchUp(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            away_goalie_status=3,
            home_goalie_status=3,
            is_postseason=False,
            shootout_winner_is_home=True,
        )
        matchup.full_clean()


class MatchUpFormTest(TestCase):
    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=datetime.date.today()
        )
        self.away_team = Team.objects.create(
            team_name="Away Team",
            team_color="Blue",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.home_team = Team.objects.create(
            team_name="Home Team",
            team_color="Red",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.away_goalie = Player.objects.create(first_name="Away", last_name="Goalie")
        self.home_goalie = Player.objects.create(first_name="Home", last_name="Goalie")

    def test_sub_needed_with_away_goalie_is_invalid(self):
        form = MatchUpForm(
            data={
                "week": self.week.id,
                "time": "12:00 PM",
                "awayteam": self.away_team.id,
                "hometeam": self.home_team.id,
                "away_goalie": self.away_goalie.id,
                "away_goalie_status": 2,
                "home_goalie_status": 3,
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("away_goalie", form.errors)

    def test_sub_needed_with_home_goalie_is_invalid(self):
        form = MatchUpForm(
            data={
                "week": self.week.id,
                "time": "12:00 PM",
                "awayteam": self.away_team.id,
                "hometeam": self.home_team.id,
                "home_goalie": self.home_goalie.id,
                "home_goalie_status": 2,
                "away_goalie_status": 3,
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("home_goalie", form.errors)

    def test_unconfirmed_with_goalie_keeps_selection(self):
        form = MatchUpForm(
            data={
                "week": self.week.id,
                "time": "12:00 PM",
                "awayteam": self.away_team.id,
                "hometeam": self.home_team.id,
                "away_goalie": self.away_goalie.id,
                "away_goalie_status": 3,
                "home_goalie": self.home_goalie.id,
                "home_goalie_status": 3,
            }
        )
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["away_goalie"], self.away_goalie)
        self.assertEqual(form.cleaned_data["home_goalie"], self.home_goalie)

    def test_confirmed_with_sub_goalie_is_valid(self):
        """Confirmed status with a substitute goalie should be valid."""
        sub_goalie = Player.objects.create(first_name="Sub", last_name="Goalie")
        form = MatchUpForm(
            data={
                "week": self.week.id,
                "time": "12:00 PM",
                "awayteam": self.away_team.id,
                "hometeam": self.home_team.id,
                "away_goalie": sub_goalie.id,
                "away_goalie_status": 1,  # Confirmed
                "home_goalie_status": 3,
            }
        )
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["away_goalie"], sub_goalie)

    def test_sub_needed_without_goalie_is_valid(self):
        """Sub Needed status without a goalie should be valid."""
        form = MatchUpForm(
            data={
                "week": self.week.id,
                "time": "12:00 PM",
                "awayteam": self.away_team.id,
                "hometeam": self.home_team.id,
                "away_goalie": "",
                "away_goalie_status": 2,  # Sub Needed
                "home_goalie_status": 3,
            }
        )
        self.assertTrue(form.is_valid())
        self.assertIsNone(form.cleaned_data["away_goalie"])


class CaptainGoalieUpdateViewTest(TestCase):
    """Tests for the captain goalie update AJAX endpoint."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=datetime.date.today()
        )
        self.away_team = Team.objects.create(
            team_name="Away Team",
            team_color="Blue",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.home_team = Team.objects.create(
            team_name="Home Team",
            team_color="Red",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.goalie = Player.objects.create(first_name="Test", last_name="Goalie")
        self.matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.away_team,
            hometeam=self.home_team,
            away_goalie_status=3,
            home_goalie_status=3,
        )
        self.client = Client()

    def test_update_status_to_sub_needed_clears_goalie(self):
        """Setting status to Sub Needed should clear the goalie field."""
        # First set a goalie
        self.matchup.home_goalie = self.goalie
        self.matchup.home_goalie_status = 1
        self.matchup.save()

        url = reverse(
            "update_goalie_status",
            kwargs={
                "access_code": self.home_team.captain_access_code,
                "matchup_id": self.matchup.id,
            },
        )
        response = self.client.post(
            url,
            {"goalie_id": str(self.goalie.id), "status": "2"},  # Sub Needed
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["status"], 2)
        self.assertEqual(data["goalie_name"], "")  # Should be blank

        # Verify database was updated
        self.matchup.refresh_from_db()
        self.assertIsNone(self.matchup.home_goalie)
        self.assertEqual(self.matchup.home_goalie_status, 2)

    def test_update_status_to_confirmed_with_goalie(self):
        """Setting status to Confirmed with a goalie should work."""
        url = reverse(
            "update_goalie_status",
            kwargs={
                "access_code": self.home_team.captain_access_code,
                "matchup_id": self.matchup.id,
            },
        )
        response = self.client.post(
            url,
            {"goalie_id": str(self.goalie.id), "status": "1"},  # Confirmed
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["status"], 1)
        self.assertIn("Test Goalie", data["goalie_name"])

        # Verify database was updated
        self.matchup.refresh_from_db()
        self.assertEqual(self.matchup.home_goalie, self.goalie)
        self.assertEqual(self.matchup.home_goalie_status, 1)

    def test_update_away_team_goalie(self):
        """Away team captain should be able to update away goalie."""
        url = reverse(
            "update_goalie_status",
            kwargs={
                "access_code": self.away_team.captain_access_code,
                "matchup_id": self.matchup.id,
            },
        )
        response = self.client.post(
            url,
            {"goalie_id": str(self.goalie.id), "status": "1"},
        )
        self.assertEqual(response.status_code, 200)

        self.matchup.refresh_from_db()
        self.assertEqual(self.matchup.away_goalie, self.goalie)
        self.assertEqual(self.matchup.away_goalie_status, 1)

    def test_unauthorized_team_cannot_update(self):
        """A team not in the matchup should not be able to update."""
        other_team = Team.objects.create(
            team_name="Other Team",
            team_color="Green",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        url = reverse(
            "update_goalie_status",
            kwargs={
                "access_code": other_team.captain_access_code,
                "matchup_id": self.matchup.id,
            },
        )
        response = self.client.post(
            url,
            {"goalie_id": str(self.goalie.id), "status": "1"},
        )
        self.assertEqual(response.status_code, 403)

    def test_invalid_status_rejected(self):
        """Invalid status values should be rejected."""
        url = reverse(
            "update_goalie_status",
            kwargs={
                "access_code": self.home_team.captain_access_code,
                "matchup_id": self.matchup.id,
            },
        )
        response = self.client.post(
            url,
            {"goalie_id": str(self.goalie.id), "status": "99"},
        )
        self.assertEqual(response.status_code, 400)


class GoalieStatusBoardViewTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.today = datetime.date.today()
        self.target_date = self.today + datetime.timedelta(days=1)

    def _create_matchup_for_week(
        self, week, team_prefix, away_goalie_status=3, home_goalie_status=3
    ):
        away_team = Team.objects.create(
            team_name=f"{team_prefix} Away",
            team_color="Blue",
            division=week.division,
            season=week.season,
            is_active=True,
        )
        home_team = Team.objects.create(
            team_name=f"{team_prefix} Home",
            team_color="Red",
            division=week.division,
            season=week.season,
            is_active=True,
        )
        return MatchUp.objects.create(
            week=week,
            time=datetime.time(12, 0),
            awayteam=away_team,
            hometeam=home_team,
            away_goalie_status=away_goalie_status,
            home_goalie_status=home_goalie_status,
        )

    def test_includes_same_day_games_from_current_and_non_current_seasons(self):
        division = Division.objects.create(division=2)
        previous_season = Season.objects.create(
            year=self.today.year - 1, season_type=4, is_current_season=False
        )
        current_season = Season.objects.create(
            year=self.today.year, season_type=1, is_current_season=True
        )

        previous_week = Week.objects.create(
            division=division,
            season=previous_season,
            date=self.target_date,
        )
        current_week = Week.objects.create(
            division=division,
            season=current_season,
            date=self.target_date,
        )

        self._create_matchup_for_week(
            previous_week,
            "Championship",
            away_goalie_status=2,
        )
        self._create_matchup_for_week(current_week, "NewSeason")

        response = self.client.get(reverse("goalie_status_board"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Championship Away")
        self.assertContains(response, "NewSeason Away")
        # The sub-needed game from the non-current season should still count.
        self.assertEqual(len(response.context["sub_needed_games"]), 1)

    def test_includes_all_weeks_for_same_date_not_just_first_four_rows(self):
        season = Season.objects.create(
            year=self.today.year, season_type=1, is_current_season=True
        )

        for division_number in [1, 2, 3, 4, 5]:
            division = Division.objects.create(division=division_number)
            week = Week.objects.create(
                division=division,
                season=season,
                date=self.target_date,
            )
            self._create_matchup_for_week(week, f"D{division_number}")

        response = self.client.get(reverse("goalie_status_board"))

        self.assertEqual(response.status_code, 200)
        day_sections = [
            item
            for item in response.context["weeks_data"]
            if item["week"].date == self.target_date
        ]
        self.assertEqual(len(day_sections), 5)
        self.assertContains(response, "D1 Away")
        self.assertContains(response, "D5 Away")


class GoalieDisplayInfoTest(TestCase):
    """Tests for the get_goalie_display_info helper function."""

    def setUp(self):
        from leagues.models import Roster

        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=datetime.date.today()
        )
        self.team = Team.objects.create(
            team_name="Test Team",
            team_color="Blue",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.roster_goalie = Player.objects.create(
            first_name="Roster", last_name="Goalie"
        )
        self.sub_goalie = Player.objects.create(first_name="Sub", last_name="Goalie")
        # Add roster goalie to team roster
        Roster.objects.create(
            player=self.roster_goalie,
            team=self.team,
            position1=4,  # Goalie
            is_substitute=False,
        )
        self.other_team = Team.objects.create(
            team_name="Other Team",
            team_color="Red",
            division=self.division,
            season=self.season,
            is_active=True,
        )

    def test_sub_needed_returns_blank_goalie_name(self):
        """When status is Sub Needed, goalie_name should be blank."""
        from leagues.views import get_goalie_display_info

        matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.team,
            hometeam=self.other_team,
            away_goalie=None,
            away_goalie_status=2,  # Sub Needed
            home_goalie_status=3,
        )
        info = get_goalie_display_info(
            matchup, self.team, "away_goalie", "away_goalie_status"
        )
        self.assertEqual(info["goalie_name"], "")
        self.assertEqual(info["status"], 2)
        self.assertIsNone(info["goalie"])

    def test_unconfirmed_with_no_goalie_shows_roster_goalie(self):
        """When status is Unconfirmed and no goalie set, show roster goalie."""
        from leagues.views import get_goalie_display_info

        matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.team,
            hometeam=self.other_team,
            away_goalie=None,
            away_goalie_status=3,  # Unconfirmed
            home_goalie_status=3,
        )
        info = get_goalie_display_info(
            matchup, self.team, "away_goalie", "away_goalie_status"
        )
        self.assertEqual(info["goalie_name"], "Roster Goalie")
        self.assertEqual(info["goalie"], self.roster_goalie)
        self.assertTrue(info["is_roster_goalie"])
        self.assertFalse(info["is_sub"])

    def test_confirmed_with_sub_shows_sub_info(self):
        """When confirmed with a sub goalie, should show sub info."""
        from leagues.views import get_goalie_display_info

        matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.team,
            hometeam=self.other_team,
            away_goalie=self.sub_goalie,
            away_goalie_status=1,  # Confirmed
            home_goalie_status=3,
        )
        info = get_goalie_display_info(
            matchup, self.team, "away_goalie", "away_goalie_status"
        )
        self.assertEqual(info["goalie_name"], "Sub Goalie")
        self.assertEqual(info["goalie"], self.sub_goalie)
        self.assertTrue(info["is_sub"])
        self.assertFalse(info["is_roster_goalie"])


class PrimaryGoalieTest(TestCase):
    """Tests for primary goalie designation and selection logic."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.team = Team.objects.create(
            team_name="Test Team",
            team_color="Blue",
            division=self.division,
            season=self.season,
            is_active=True,
        )
        self.goalie1 = Player.objects.create(first_name="Primary", last_name="Goalie")
        self.goalie2 = Player.objects.create(first_name="Backup", last_name="Goalie")

    def test_primary_goalie_selected_over_first_goalie(self):
        """Primary goalie should be returned even if not first in queryset."""
        from leagues.models import Roster
        from leagues.views import get_roster_goalie

        # Create first goalie (not primary)
        Roster.objects.create(
            player=self.goalie1,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=False,
        )
        # Create second goalie (primary)
        Roster.objects.create(
            player=self.goalie2,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=True,
        )

        result = get_roster_goalie(self.team)
        self.assertEqual(result, self.goalie2)

    def test_fallback_to_first_goalie_when_no_primary(self):
        """Without a primary goalie, return first non-substitute goalie."""
        from leagues.models import Roster
        from leagues.views import get_roster_goalie

        Roster.objects.create(
            player=self.goalie1,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=False,
        )
        Roster.objects.create(
            player=self.goalie2,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=False,
        )

        result = get_roster_goalie(self.team)
        self.assertIn(result, [self.goalie1, self.goalie2])

    def test_primary_goalie_validation_prevents_duplicate(self):
        """Only one primary goalie allowed per team."""
        from leagues.models import Roster

        Roster.objects.create(
            player=self.goalie1,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=True,
        )
        duplicate = Roster(
            player=self.goalie2,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=True,
        )

        with self.assertRaises(ValidationError) as context:
            duplicate.full_clean()

        self.assertIn("is_primary_goalie", context.exception.error_dict)

    def test_primary_goalie_on_different_teams_allowed(self):
        """Different teams can each have their own primary goalie."""
        from leagues.models import Roster

        other_team = Team.objects.create(
            team_name="Other Team",
            team_color="Red",
            division=self.division,
            season=self.season,
            is_active=True,
        )

        # Primary on first team
        roster1 = Roster(
            player=self.goalie1,
            team=self.team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=True,
        )
        roster1.full_clean()
        roster1.save()

        # Primary on second team (should be allowed)
        roster2 = Roster(
            player=self.goalie2,
            team=other_team,
            position1=4,
            is_substitute=False,
            is_primary_goalie=True,
        )
        roster2.full_clean()  # Should not raise
        roster2.save()

    def test_substitute_goalie_not_returned_as_roster_goalie(self):
        """Substitute goalies should not be returned by get_roster_goalie."""
        from leagues.models import Roster
        from leagues.views import get_roster_goalie

        # Only a substitute goalie on roster
        Roster.objects.create(
            player=self.goalie1,
            team=self.team,
            position1=4,
            is_substitute=True,
            is_primary_goalie=False,
        )

        result = get_roster_goalie(self.team)
        self.assertIsNone(result)

    def test_position2_goalie_selected(self):
        """Goalie with position2=4 should be found."""
        from leagues.models import Roster
        from leagues.views import get_roster_goalie

        Roster.objects.create(
            player=self.goalie1,
            team=self.team,
            position1=1,  # Not goalie
            position2=4,  # Goalie as secondary position
            is_substitute=False,
            is_primary_goalie=True,
        )

        result = get_roster_goalie(self.team)
        self.assertEqual(result, self.goalie1)


class WeekCancellationModelTest(TestCase):
    """Tests for the Week.is_cancelled field."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.today = datetime.date.today()

    def test_is_cancelled_defaults_to_false(self):
        week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        self.assertFalse(week.is_cancelled)

    def test_can_mark_week_as_cancelled(self):
        week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        week.is_cancelled = True
        week.save()
        week.refresh_from_db()
        self.assertTrue(week.is_cancelled)

    def test_can_restore_cancelled_week(self):
        week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        week.is_cancelled = False
        week.save()
        week.refresh_from_db()
        self.assertFalse(week.is_cancelled)

    def test_bulk_update_cancels_all_for_date(self):
        division2 = Division.objects.create(division=2)
        Week.objects.create(division=self.division, season=self.season, date=self.today)
        Week.objects.create(division=division2, season=self.season, date=self.today)
        count = Week.objects.filter(date=self.today).update(is_cancelled=True)
        self.assertEqual(count, 2)
        self.assertEqual(
            Week.objects.filter(date=self.today, is_cancelled=True).count(), 2
        )

    def test_cancelled_flag_persists_across_instances(self):
        week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        reloaded = Week.objects.get(pk=week.pk)
        self.assertTrue(reloaded.is_cancelled)

    def test_uncancelled_week_not_in_cancelled_filter(self):
        Week.objects.create(division=self.division, season=self.season, date=self.today)
        self.assertFalse(
            Week.objects.filter(date=self.today, is_cancelled=True).exists()
        )

    def _make_team(self, name, color):
        return Team.objects.create(
            team_name=name,
            team_color=color,
            division=self.division,
            season=self.season,
            is_active=True,
        )

    def test_cancelling_week_cascades_to_its_games(self):
        """A single Week.is_cancelled toggle cancels every game on it — no
        separate per-game step, regardless of which admin screen made the
        change (this is what MatchUpForm's Week field help text promises)."""
        week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        away = self._make_team("Away", "Blue")
        home = self._make_team("Home", "Red")
        game1 = MatchUp.objects.create(
            week=week, awayteam=away, hometeam=home, time=datetime.time(19, 0)
        )
        game2 = MatchUp.objects.create(
            week=week, awayteam=home, hometeam=away, time=datetime.time(20, 30)
        )

        week.is_cancelled = True
        week.save()

        game1.refresh_from_db()
        game2.refresh_from_db()
        self.assertTrue(game1.is_cancelled)
        self.assertTrue(game2.is_cancelled)

    def test_restoring_week_cascades_to_its_games(self):
        week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        away = self._make_team("Away", "Blue")
        home = self._make_team("Home", "Red")
        game = MatchUp.objects.create(
            week=week,
            awayteam=away,
            hometeam=home,
            time=datetime.time(19, 0),
            is_cancelled=True,
        )

        week.is_cancelled = False
        week.save()

        game.refresh_from_db()
        self.assertFalse(game.is_cancelled)

    def test_saving_week_without_cancellation_change_leaves_games_alone(self):
        """A save that doesn't touch is_cancelled (e.g. fixing the date)
        must not disturb games that were individually cancelled on their
        own — only an actual change to the week's own flag cascades."""
        week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        away = self._make_team("Away", "Blue")
        home = self._make_team("Home", "Red")
        cancelled_game = MatchUp.objects.create(
            week=week,
            awayteam=away,
            hometeam=home,
            time=datetime.time(19, 0),
            is_cancelled=True,
        )

        week.date = self.today + datetime.timedelta(days=7)
        week.save()

        cancelled_game.refresh_from_db()
        self.assertTrue(cancelled_game.is_cancelled)

    def test_creating_a_pre_cancelled_week_does_not_query_for_games(self):
        """Cascade only makes sense once the week has a prior saved state;
        a brand-new week has no games yet, so creation should not attempt
        a comparison against a nonexistent previous value."""
        week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        self.assertTrue(week.is_cancelled)


class WeekAdminQuickCancelViewTest(TestCase):
    """Tests for WeekAdmin quick-cancel views."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")
        self.quick_cancel_permission = Permission.objects.get(
            content_type__app_label="leagues",
            codename="can_quick_cancel_games",
        )

        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division1 = Division.objects.create(division=1)
        self.division2 = Division.objects.create(division=2)
        self.today = datetime.date.today()
        self.week = Week.objects.create(
            division=self.division1, season=self.season, date=self.today
        )

    def _create_quick_cancel_user(self, username):
        user = User.objects.create_user(
            username=username,
            email=f"{username}@test.com",
            password="testpass123",
            is_staff=True,
        )
        group = Group.objects.create(name="Quick Cancel Operators Test Group")
        group.permissions.add(self.quick_cancel_permission)
        user.groups.add(group)
        return user

    def test_quick_cancel_week_toggles_to_cancelled(self):
        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        response = self.client.post(url)
        self.week.refresh_from_db()
        self.assertTrue(self.week.is_cancelled)
        self.assertRedirects(response, reverse("admin:index"))

    def test_quick_cancel_week_cascades_to_its_games(self):
        away = Team.objects.create(
            team_name="Away",
            team_color="Blue",
            division=self.division1,
            season=self.season,
            is_active=True,
        )
        home = Team.objects.create(
            team_name="Home",
            team_color="Red",
            division=self.division1,
            season=self.season,
            is_active=True,
        )
        game = MatchUp.objects.create(
            week=self.week, awayteam=away, hometeam=home, time=datetime.time(19, 0)
        )
        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        self.client.post(url)
        game.refresh_from_db()
        self.assertTrue(game.is_cancelled)

    def test_quick_cancel_week_toggles_back_to_active(self):
        self.week.is_cancelled = True
        self.week.save()
        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        self.client.post(url)
        self.week.refresh_from_db()
        self.assertFalse(self.week.is_cancelled)

    def test_quick_cancel_week_get_redirects_without_change(self):
        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        response = self.client.get(url)
        self.assertRedirects(response, reverse("admin:index"))
        self.week.refresh_from_db()
        self.assertFalse(self.week.is_cancelled)

    def test_quick_cancel_week_requires_login(self):
        self.client.logout()
        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        response = self.client.post(url)
        # Should redirect to login, not succeed
        self.assertNotEqual(response.status_code, 200)
        self.week.refresh_from_db()
        self.assertFalse(self.week.is_cancelled)

    def test_quick_cancel_date_cancels_all_weeks_for_date(self):
        week2 = Week.objects.create(
            division=self.division2, season=self.season, date=self.today
        )
        date_str = self.today.strftime("%Y-%m-%d")
        url = reverse("admin:leagues_week_quick_cancel_date", args=[date_str, 1])
        self.client.post(url)
        self.week.refresh_from_db()
        week2.refresh_from_db()
        self.assertTrue(self.week.is_cancelled)
        self.assertTrue(week2.is_cancelled)

    def test_quick_cancel_date_restores_all_weeks_for_date(self):
        week2 = Week.objects.create(
            division=self.division2,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        self.week.is_cancelled = True
        self.week.save()
        date_str = self.today.strftime("%Y-%m-%d")
        url = reverse("admin:leagues_week_quick_cancel_date", args=[date_str, 0])
        self.client.post(url)
        self.week.refresh_from_db()
        week2.refresh_from_db()
        self.assertFalse(self.week.is_cancelled)
        self.assertFalse(week2.is_cancelled)

    def test_quick_cancel_date_get_redirects_without_change(self):
        date_str = self.today.strftime("%Y-%m-%d")
        url = reverse("admin:leagues_week_quick_cancel_date", args=[date_str, 1])
        response = self.client.get(url)
        self.assertRedirects(response, reverse("admin:index"))
        self.week.refresh_from_db()
        self.assertFalse(self.week.is_cancelled)

    def test_quick_cancel_week_does_not_affect_other_dates(self):
        tomorrow = self.today + datetime.timedelta(days=1)
        other_week = Week.objects.create(
            division=self.division1, season=self.season, date=tomorrow
        )
        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        self.client.post(url)
        other_week.refresh_from_db()
        self.assertFalse(other_week.is_cancelled)

    def test_staff_user_with_quick_cancel_permission_can_toggle(self):
        self.client.logout()
        self._create_quick_cancel_user("qc-user")
        self.client.login(username="qc-user", password="testpass123")

        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        response = self.client.post(url)

        self.week.refresh_from_db()
        self.assertTrue(self.week.is_cancelled)
        self.assertRedirects(response, reverse("admin:index"))

    def test_staff_user_without_quick_cancel_permission_gets_403(self):
        self.client.logout()
        User.objects.create_user(
            username="staff-no-perm",
            email="staff-no-perm@test.com",
            password="testpass123",
            is_staff=True,
        )
        self.client.login(username="staff-no-perm", password="testpass123")

        url = reverse("admin:leagues_week_quick_cancel", args=[self.week.pk])
        response = self.client.post(url)

        self.week.refresh_from_db()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.week.is_cancelled)


class MatchUpQuickCancelTest(TestCase):
    """The admin home page's per-game cancel button changes that game only."""

    def setUp(self):
        self.client = Client()
        admin = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.force_login(admin)
        season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        division = Division.objects.create(division=1)
        self.week = Week.objects.create(
            division=division, season=season, date=datetime.date.today()
        )
        teams = [
            Team.objects.create(
                team_name=f"Team {i}",
                team_color="Red",
                division=division,
                season=season,
                is_active=True,
            )
            for i in range(4)
        ]
        self.early = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(18, 0),
            awayteam=teams[0],
            hometeam=teams[1],
        )
        self.late = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(20, 0),
            awayteam=teams[2],
            hometeam=teams[3],
        )

    def _toggle(self, matchup):
        url = reverse("admin:leagues_matchup_quick_cancel", args=[matchup.pk])
        return self.client.post(url)

    def _refresh(self):
        for obj in (self.week, self.early, self.late):
            obj.refresh_from_db()

    def test_cancelling_the_last_open_game_cancels_the_week(self):
        self._toggle(self.early)
        self._refresh()
        self.assertFalse(self.week.is_cancelled)

        self._toggle(self.late)
        self._refresh()
        self.assertTrue(self.week.is_cancelled)

    def test_restoring_one_game_on_a_cancelled_night_restores_only_that_game(self):
        # Regression: the week went back to "on" through Week.save(), which
        # copies the flag onto every game, so the other game came back too.
        self._toggle(self.early)
        self._toggle(self.late)

        self._toggle(self.early)

        self._refresh()
        self.assertFalse(self.early.is_cancelled)
        self.assertTrue(self.late.is_cancelled)
        self.assertFalse(self.week.is_cancelled)

    def test_restoring_one_game_after_the_whole_week_was_cancelled(self):
        # The week-wide cancel button cancels every game through Week.save().
        self.week.is_cancelled = True
        self.week.save()
        self._refresh()
        self.assertTrue(self.late.is_cancelled)

        self._toggle(self.early)

        self._refresh()
        self.assertFalse(self.early.is_cancelled)
        self.assertTrue(self.late.is_cancelled)
        self.assertFalse(self.week.is_cancelled)


class QuickCancelTemplateTagTest(TestCase):
    """Tests for the quick_cancel_widget template tag logic."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division1 = Division.objects.create(division=1)
        self.division2 = Division.objects.create(division=2)
        self.today = datetime.date.today()

    def _call_tag(self):
        from leagues.templatetags.admin_quick_cancel import quick_cancel_widget

        return quick_cancel_widget({"csrf_token": "testtoken"})

    def test_shows_weeks_within_upcoming_window(self):
        Week.objects.create(
            division=self.division1, season=self.season, date=self.today
        )
        result = self._call_tag()
        self.assertIn(self.today, result["grouped_weeks"])

    def test_excludes_past_weeks(self):
        past_date = self.today - datetime.timedelta(days=1)
        Week.objects.create(division=self.division1, season=self.season, date=past_date)
        result = self._call_tag()
        self.assertNotIn(past_date, result["grouped_weeks"])

    def test_excludes_weeks_beyond_seven_days(self):
        # The window is 7 days, so a game 8 days out should not be shown.
        future_date = self.today + datetime.timedelta(days=8)
        Week.objects.create(
            division=self.division1, season=self.season, date=future_date
        )
        result = self._call_tag()
        self.assertNotIn(future_date, result["grouped_weeks"])

    def test_all_cancelled_true_when_all_weeks_cancelled(self):
        Week.objects.create(
            division=self.division1,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        result = self._call_tag()
        info = result["grouped_weeks"][self.today]
        self.assertTrue(info["all_cancelled"])
        self.assertTrue(info["any_cancelled"])

    def test_all_cancelled_false_when_none_are_cancelled(self):
        Week.objects.create(
            division=self.division1,
            season=self.season,
            date=self.today,
            is_cancelled=False,
        )
        result = self._call_tag()
        info = result["grouped_weeks"][self.today]
        self.assertFalse(info["all_cancelled"])
        self.assertFalse(info["any_cancelled"])

    def test_mixed_state_sets_any_but_not_all_cancelled(self):
        Week.objects.create(
            division=self.division1,
            season=self.season,
            date=self.today,
            is_cancelled=True,
        )
        Week.objects.create(
            division=self.division2,
            season=self.season,
            date=self.today,
            is_cancelled=False,
        )
        result = self._call_tag()
        info = result["grouped_weeks"][self.today]
        self.assertFalse(info["all_cancelled"])
        self.assertTrue(info["any_cancelled"])

    def test_empty_result_when_no_upcoming_weeks(self):
        result = self._call_tag()
        self.assertEqual(result["grouped_weeks"], {})

    def test_today_passed_in_context(self):
        result = self._call_tag()
        self.assertEqual(result["today"], self.today)

    def test_multiple_divisions_grouped_under_same_date(self):
        Week.objects.create(
            division=self.division1, season=self.season, date=self.today
        )
        Week.objects.create(
            division=self.division2, season=self.season, date=self.today
        )
        result = self._call_tag()
        self.assertEqual(len(result["grouped_weeks"][self.today]["divisions"]), 2)


class CreateQuickCancelGroupCommandTest(TestCase):
    def test_command_creates_group_permission_and_user(self):
        call_command(
            "create_quick_cancel_group",
            username="brett",
            password="brettrules",
        )

        group = Group.objects.get(name="Quick Cancel Operators")
        permission = Permission.objects.get(
            content_type__app_label="leagues",
            codename="can_quick_cancel_games",
        )
        self.assertEqual(list(group.permissions.all()), [permission])

        user = User.objects.get(username="brett")
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password("brettrules"))
        self.assertEqual(list(user.groups.all()), [group])
        self.assertEqual(user.user_permissions.count(), 0)

    def test_command_is_idempotent_for_existing_user(self):
        existing = User.objects.create_user(
            username="brett",
            email="old@example.com",
            password="oldpassword",
            is_staff=False,
            is_superuser=True,
        )
        extra_group = Group.objects.create(name="Other Group")
        existing.groups.add(extra_group)

        call_command(
            "create_quick_cancel_group",
            username="brett",
            password="brettrules",
            email="brett@example.com",
        )

        existing.refresh_from_db()
        self.assertTrue(existing.is_staff)
        self.assertFalse(existing.is_superuser)
        self.assertEqual(existing.email, "brett@example.com")
        self.assertTrue(existing.check_password("brettrules"))
        self.assertEqual(existing.groups.count(), 1)
        self.assertEqual(existing.groups.first().name, "Quick Cancel Operators")


class MatchUpAdminDefaultFilterTest(TestCase):
    """Tests for _apply_default_matchup_filters and MatchUpAdmin default timeframe."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")
        # Need a current season so _apply_default_matchup_filters returns a redirect.
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )

    def test_apply_default_filters_default_timeframe_is_upcoming(self):
        from django.test import RequestFactory
        from leagues.admin import _apply_default_matchup_filters

        request = RequestFactory().get("/admin/leagues/matchup/")
        redirect = _apply_default_matchup_filters(request)
        self.assertIsNotNone(redirect)
        self.assertIn("timeframe=upcoming", redirect)

    def test_apply_default_filters_respects_custom_timeframe(self):
        from django.test import RequestFactory
        from leagues.admin import _apply_default_matchup_filters

        request = RequestFactory().get("/admin/leagues/matchup/")
        redirect = _apply_default_matchup_filters(request, default_timeframe="recent")
        self.assertIsNotNone(redirect)
        self.assertIn("timeframe=recent", redirect)

    def test_apply_default_filters_skips_redirect_when_timeframe_already_set(self):
        from django.test import RequestFactory
        from leagues.admin import _apply_default_matchup_filters

        request = RequestFactory().get("/admin/leagues/matchup/?timeframe=all")
        redirect = _apply_default_matchup_filters(request)
        self.assertIsNone(redirect)

    def test_apply_default_filters_still_redirects_when_only_season_ids_set(self):
        """A URL with season_ids but no timeframe must still get the timeframe redirect."""
        from django.test import RequestFactory
        from leagues.admin import _apply_default_matchup_filters

        request = RequestFactory().get("/admin/leagues/matchup/?season_ids=1,2,3")
        redirect = _apply_default_matchup_filters(request)
        self.assertIsNotNone(redirect)
        self.assertIn("timeframe=upcoming", redirect)
        # The existing season selection should be preserved, not overwritten.
        self.assertIn("season_ids=1%2C2%2C3", redirect)

    def test_apply_default_filters_ignores_the_old_current_season_flag(self):
        """The season filter is worked out from the schedule, so clearing the
        old is_current_season flag changes nothing: the redirect still
        selects the season being played."""
        from django.test import RequestFactory
        from leagues.admin import _apply_default_matchup_filters

        Season.objects.filter(is_current_season=True).update(is_current_season=None)
        request = RequestFactory().get("/admin/leagues/matchup/")
        redirect = _apply_default_matchup_filters(request)
        self.assertIsNotNone(redirect)
        self.assertIn("timeframe=upcoming", redirect)
        self.assertIn(f"season_ids={self.season.pk}", redirect)

    def test_matchup_admin_changelist_defaults_to_past(self):
        """MatchUpAdmin changelist should redirect with timeframe=past by default."""
        response = self.client.get(reverse("admin:leagues_matchup_changelist"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("timeframe=past", response["Location"])

    def test_past_filter_excludes_future_games(self):
        from leagues.admin import MatchupTimeframeFilter
        from django.test import RequestFactory
        from unittest.mock import MagicMock

        today = datetime.date.today()
        division = Division.objects.create(division=1)
        week_past = Week.objects.create(
            division=division,
            season=self.season,
            date=today - datetime.timedelta(days=1),
        )
        week_future = Week.objects.create(
            division=division,
            season=self.season,
            date=today + datetime.timedelta(days=1),
        )
        team1 = Team.objects.create(
            team_name="T1",
            team_color="red",
            season=self.season,
            division=division,
            is_active=True,
        )
        team2 = Team.objects.create(
            team_name="T2",
            team_color="blue",
            season=self.season,
            division=division,
            is_active=True,
        )
        past_game = MatchUp.objects.create(
            week=week_past,
            time=datetime.time(12, 0),
            awayteam=team1,
            hometeam=team2,
        )
        future_game = MatchUp.objects.create(
            week=week_future,
            time=datetime.time(12, 0),
            awayteam=team1,
            hometeam=team2,
        )

        request = RequestFactory().get("/admin/leagues/matchup/?timeframe=past")
        f = MatchupTimeframeFilter(request, request.GET.copy(), MatchUp, MagicMock())
        qs = f.queryset(request, MatchUp.objects.all())
        self.assertIn(past_game, qs)
        self.assertNotIn(future_game, qs)

    def test_goalie_status_admin_changelist_defaults_to_upcoming(self):
        """MatchUpGoalieStatusAdmin changelist should still default to upcoming."""
        response = self.client.get(
            reverse("admin:leagues_matchupgoaliestatus_changelist")
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("timeframe=upcoming", response["Location"])


class StatInlineMatchupQuerysetTest(TestCase):
    """Tests for StatInline restricting the matchup FK to the current matchup."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.today = datetime.date.today()
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        self.team1 = Team.objects.create(
            team_name="Team One",
            team_color="red",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="Team Two",
            team_color="blue",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(12, 0),
            awayteam=self.team1,
            hometeam=self.team2,
        )
        self.other_matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(13, 0),
            awayteam=self.team2,
            hometeam=self.team1,
        )

    def _make_inline(self, object_id=None):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from leagues.admin import StatInline
        from leagues.models import Stat

        factory = RequestFactory()
        url = (
            f"/admin/leagues/matchup/{object_id}/change/"
            if object_id
            else "/admin/leagues/matchup/add/"
        )
        request = factory.get(url)
        request.resolver_match = type(
            "ResolverMatch",
            (),
            {"kwargs": {"object_id": str(object_id)} if object_id else {}},
        )()
        inline = StatInline(MatchUp, AdminSite())
        matchup_field = Stat._meta.get_field("matchup")
        return inline.formfield_for_foreignkey(matchup_field, request=request)

    def test_matchup_queryset_contains_only_current_matchup(self):
        field = self._make_inline(object_id=self.matchup.pk)
        qs = field.queryset
        self.assertIn(self.matchup, qs)
        self.assertNotIn(self.other_matchup, qs)
        self.assertEqual(qs.count(), 1)

    def test_matchup_queryset_is_empty_when_no_object_id(self):
        field = self._make_inline(object_id=None)
        self.assertEqual(field.queryset.count(), 0)


class ScheduleManagerViewTest(TestCase):
    """Tests for the schedule manager custom admin view."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division1 = Division.objects.create(division=1)
        self.division2 = Division.objects.create(division=2)
        self.tomorrow = datetime.date.today() + datetime.timedelta(days=1)
        self.week1 = Week.objects.create(
            division=self.division1, season=self.season, date=self.tomorrow
        )
        self.week2 = Week.objects.create(
            division=self.division2, season=self.season, date=self.tomorrow
        )
        self.team1 = Team.objects.create(
            team_name="A",
            team_color="red",
            season=self.season,
            division=self.division1,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="B",
            team_color="blue",
            season=self.season,
            division=self.division1,
            is_active=True,
        )
        self.team3 = Team.objects.create(
            team_name="C",
            team_color="green",
            season=self.season,
            division=self.division2,
            is_active=True,
        )
        self.team4 = Team.objects.create(
            team_name="D",
            team_color="white",
            season=self.season,
            division=self.division2,
            is_active=True,
        )
        self.matchup1 = MatchUp.objects.create(
            week=self.week1,
            time=datetime.time(18, 0),
            awayteam=self.team1,
            hometeam=self.team2,
        )
        self.matchup2 = MatchUp.objects.create(
            week=self.week2,
            time=datetime.time(19, 0),
            awayteam=self.team3,
            hometeam=self.team4,
        )

    def _url(self, **params):
        base = reverse("admin:leagues_matchup_schedule_manager")
        return base + ("?" + urlencode(params) if params else "")

    def test_get_no_filters_shows_prompt(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a filter above")
        self.assertFalse(response.context["has_results"])

    def test_get_division_filter_shows_only_that_division(self):
        response = self.client.get(self._url(division_id=self.division1.pk))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["has_results"])
        dates = response.context["matchups_by_date"]
        games = [g for gs in dates.values() for g in gs]
        pks = [g.pk for g in games]
        self.assertIn(self.matchup1.pk, pks)
        self.assertNotIn(self.matchup2.pk, pks)

    def test_get_date_filter_shows_all_divisions_on_that_date(self):
        response = self.client.get(
            self._url(filter_date=self.tomorrow.strftime("%Y-%m-%d"))
        )
        self.assertEqual(response.status_code, 200)
        dates = response.context["matchups_by_date"]
        games = [g for gs in dates.values() for g in gs]
        pks = [g.pk for g in games]
        self.assertIn(self.matchup1.pk, pks)
        self.assertIn(self.matchup2.pk, pks)

    def test_get_both_filters_narrows_correctly(self):
        response = self.client.get(
            self._url(
                division_id=self.division1.pk,
                filter_date=self.tomorrow.strftime("%Y-%m-%d"),
            )
        )
        dates = response.context["matchups_by_date"]
        games = [g for gs in dates.values() for g in gs]
        pks = [g.pk for g in games]
        self.assertIn(self.matchup1.pk, pks)
        self.assertNotIn(self.matchup2.pk, pks)

    def test_past_games_excluded(self):
        past_week = Week.objects.create(
            division=self.division1,
            season=self.season,
            date=datetime.date.today() - datetime.timedelta(days=1),
        )
        past_game = MatchUp.objects.create(
            week=past_week,
            time=datetime.time(18, 0),
            awayteam=self.team1,
            hometeam=self.team2,
        )
        response = self.client.get(self._url(division_id=self.division1.pk))
        dates = response.context["matchups_by_date"]
        all_pks = [g.pk for gs in dates.values() for g in gs]
        self.assertNotIn(past_game.pk, all_pks)

    def test_cancelled_games_excluded(self):
        cancelled = MatchUp.objects.create(
            week=self.week1,
            time=datetime.time(20, 0),
            awayteam=self.team1,
            hometeam=self.team2,
            is_cancelled=True,
        )
        response = self.client.get(self._url(division_id=self.division1.pk))
        dates = response.context["matchups_by_date"]
        all_pks = [g.pk for gs in dates.values() for g in gs]
        self.assertNotIn(cancelled.pk, all_pks)

    def test_post_updates_time(self):
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": str(self.division1.pk),
            "filter_date": "",
            "matchup_pks": str(self.matchup1.pk),
            f"m_{self.matchup1.pk}_date": self.tomorrow.strftime("%Y-%m-%d"),
            f"m_{self.matchup1.pk}_time": "20:00",
        }
        self.client.post(url, data)
        self.matchup1.refresh_from_db()
        self.assertEqual(self.matchup1.time, datetime.time(20, 0))

    def test_post_updates_date_and_creates_new_week(self):
        new_date = self.tomorrow + datetime.timedelta(days=7)
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": str(self.division1.pk),
            "filter_date": "",
            "matchup_pks": str(self.matchup1.pk),
            f"m_{self.matchup1.pk}_date": new_date.strftime("%Y-%m-%d"),
            f"m_{self.matchup1.pk}_time": self.matchup1.time.strftime("%H:%M"),
        }
        self.client.post(url, data)
        self.matchup1.refresh_from_db()
        self.assertEqual(self.matchup1.week.date, new_date)
        self.assertTrue(
            Week.objects.filter(
                division=self.division1, season=self.season, date=new_date
            ).exists()
        )

    def test_post_reuses_existing_week_when_date_matches(self):
        new_date = self.tomorrow + datetime.timedelta(days=7)
        existing_week = Week.objects.create(
            division=self.division1, season=self.season, date=new_date
        )
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": "",
            "filter_date": "",
            "matchup_pks": str(self.matchup1.pk),
            f"m_{self.matchup1.pk}_date": new_date.strftime("%Y-%m-%d"),
            f"m_{self.matchup1.pk}_time": self.matchup1.time.strftime("%H:%M"),
        }
        self.client.post(url, data)
        self.matchup1.refresh_from_db()
        self.assertEqual(self.matchup1.week_id, existing_week.pk)
        # No duplicate week created
        self.assertEqual(
            Week.objects.filter(
                division=self.division1, season=self.season, date=new_date
            ).count(),
            1,
        )

    def test_post_no_changes_shows_info_message(self):
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": "",
            "filter_date": "",
            "matchup_pks": str(self.matchup1.pk),
            f"m_{self.matchup1.pk}_date": self.tomorrow.strftime("%Y-%m-%d"),
            f"m_{self.matchup1.pk}_time": self.matchup1.time.strftime("%H:%M"),
        }
        response = self.client.post(url, data, follow=True)
        messages_list = list(response.context["messages"])
        self.assertTrue(any("No changes" in str(m) for m in messages_list))

    def test_post_redirects_with_filters_preserved(self):
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": str(self.division1.pk),
            "filter_date": self.tomorrow.strftime("%Y-%m-%d"),
            "matchup_pks": "",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"division_id={self.division1.pk}", response["Location"])
        self.assertIn(self.tomorrow.strftime("%Y-%m-%d"), response["Location"])

    def test_post_adds_new_matchup(self):
        new_date = self.tomorrow + datetime.timedelta(days=14)
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": str(self.division1.pk),
            "filter_date": "",
            "matchup_pks": "",
            "new_row_count": "1",
            "new_0_date": new_date.strftime("%Y-%m-%d"),
            "new_0_time": "18:00",
            "new_0_away": str(self.team1.pk),
            "new_0_home": str(self.team2.pk),
            "new_0_division_id": str(self.division1.pk),
        }
        response = self.client.post(url, data, follow=True)
        self.assertTrue(
            MatchUp.objects.filter(
                awayteam=self.team1,
                hometeam=self.team2,
                week__date=new_date,
                time=datetime.time(18, 0),
            ).exists()
        )
        messages_list = list(response.context["messages"])
        self.assertTrue(any("added" in str(m) for m in messages_list))

    def test_post_adds_and_updates_in_same_request(self):
        new_date = self.tomorrow + datetime.timedelta(days=14)
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": "",
            "filter_date": "",
            "matchup_pks": str(self.matchup1.pk),
            f"m_{self.matchup1.pk}_date": self.tomorrow.strftime("%Y-%m-%d"),
            f"m_{self.matchup1.pk}_time": "20:00",  # changed
            "new_row_count": "1",
            "new_0_date": new_date.strftime("%Y-%m-%d"),
            "new_0_time": "19:00",
            "new_0_away": str(self.team1.pk),
            "new_0_home": str(self.team2.pk),
            "new_0_division_id": str(self.division1.pk),
        }
        response = self.client.post(url, data, follow=True)
        self.matchup1.refresh_from_db()
        self.assertEqual(self.matchup1.time, datetime.time(20, 0))
        self.assertTrue(MatchUp.objects.filter(week__date=new_date).exists())
        messages_list = list(response.context["messages"])
        msg_text = " ".join(str(m) for m in messages_list)
        self.assertIn("added", msg_text)
        self.assertIn("updated", msg_text)

    def test_post_add_skips_incomplete_rows(self):
        url = reverse("admin:leagues_matchup_schedule_manager")
        initial_count = MatchUp.objects.count()
        data = {
            "_save": "1",
            "division_id": "",
            "filter_date": "",
            "matchup_pks": "",
            "new_row_count": "1",
            "new_0_date": self.tomorrow.strftime("%Y-%m-%d"),
            "new_0_time": "18:00",
            # missing away/home/division — should be skipped
        }
        self.client.post(url, data)
        self.assertEqual(MatchUp.objects.count(), initial_count)

    def test_post_add_creates_week_if_needed(self):
        new_date = self.tomorrow + datetime.timedelta(days=21)
        self.assertFalse(
            Week.objects.filter(division=self.division1, date=new_date).exists()
        )
        url = reverse("admin:leagues_matchup_schedule_manager")
        data = {
            "_save": "1",
            "division_id": str(self.division1.pk),
            "filter_date": "",
            "matchup_pks": "",
            "new_row_count": "1",
            "new_0_date": new_date.strftime("%Y-%m-%d"),
            "new_0_time": "18:00",
            "new_0_away": str(self.team1.pk),
            "new_0_home": str(self.team2.pk),
            "new_0_division_id": str(self.division1.pk),
        }
        self.client.post(url, data)
        self.assertTrue(
            Week.objects.filter(division=self.division1, date=new_date).exists()
        )

    def test_team_name_cannot_break_out_of_the_page_script(self):
        # Team names can come from a draft captain's signup name. The team
        # list used to go into the page's script with |safe, so "</script>"
        # in a name ended the block and ran whatever followed.
        self.team1.team_name = "</script><script>alert(1)//"
        self.team1.save()
        response = self.client.get(self._url(division_id=self.division1.pk))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)")
        self.assertContains(response, 'id="sm-teams-by-division"')
        self.assertContains(response, "escHtml(t.name)")

    def test_get_includes_teams_by_division(self):
        response = self.client.get(self._url(division_id=self.division1.pk))
        self.assertIn("teams_by_division", response.context)
        teams_map = response.context["teams_by_division"]
        div_teams = teams_map.get(str(self.division1.pk), [])
        team_ids = [t["id"] for t in div_teams]
        self.assertIn(self.team1.pk, team_ids)
        self.assertIn(self.team2.pk, team_ids)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(self._url(division_id=self.division1.pk))
        self.assertNotEqual(response.status_code, 200)


class MatchUpSaveRedirectTest(TestCase):
    """Tests for MatchUpAdmin save button behaviour."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=datetime.date.today(),
        )
        self.team1 = Team.objects.create(
            team_name="Home",
            team_color="red",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="Away",
            team_color="blue",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(19, 0),
            awayteam=self.team2,
            hometeam=self.team1,
        )

    def _post_save(self, button="_save"):
        url = reverse("admin:leagues_matchup_change", args=[self.matchup.pk])
        data = {
            button: "1",
            "week": self.week.pk,
            "time": "07:00 PM",
            "awayteam": self.team2.pk,
            "hometeam": self.team1.pk,
            "away_goalie_status": 3,
            "home_goalie_status": 3,
            "stat_set-TOTAL_FORMS": "0",
            "stat_set-INITIAL_FORMS": "0",
            "stat_set-MIN_NUM_FORMS": "0",
            "stat_set-MAX_NUM_FORMS": "1000",
        }
        return self.client.post(url, data)

    def test_save_redirects_to_admin_home(self):
        response = self._post_save("_save")
        self.assertRedirects(response, reverse("admin:index"))

    def test_save_and_continue_stays_on_change_page(self):
        response = self._post_save("_continue")
        expected = reverse("admin:leagues_matchup_change", args=[self.matchup.pk])
        self.assertRedirects(response, expected)

    def test_save_and_add_another_button_is_not_shown(self):
        url = reverse("admin:leagues_matchup_change", args=[self.matchup.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "_addanother")


class StatAutofillTeamTest(TestCase):
    """Tests for change_view passing the player→team map used by stat_autofill_team.js."""

    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.today = datetime.date.today()
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        self.team1 = Team.objects.create(
            team_name="Home Team",
            team_color="red",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="Away Team",
            team_color="blue",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(19, 0),
            awayteam=self.team2,
            hometeam=self.team1,
        )
        self.player1 = Player.objects.create(
            first_name="Alice", last_name="Smith", is_active=True
        )
        self.player2 = Player.objects.create(
            first_name="Bob", last_name="Jones", is_active=True
        )
        from leagues.models import Roster

        Roster.objects.create(player=self.player1, team=self.team1, position1=3)
        Roster.objects.create(player=self.player2, team=self.team2, position1=3)

    def _change_url(self):
        return reverse("admin:leagues_matchup_change", args=[self.matchup.pk])

    def test_team_name_cannot_break_out_of_the_page_script(self):
        self.team1.team_name = "</script><script>alert(1)//"
        self.team1.save()
        response = self.client.get(self._change_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)")
        self.assertContains(response, 'id="stat-player-team-map"')
        self.assertContains(response, 'id="stat-prior"')

    def test_add_view_has_no_scoresheet_data(self):
        response = self.client.get(reverse("admin:leagues_matchup_add"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="stat-player-team-map"')

    def test_game_with_no_week_still_defines_an_empty_map(self):
        # stat_autofill_team.js expects statPlayerTeamMap on any saved game.
        self.matchup.week = None
        self.matchup.save()
        response = self.client.get(self._change_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["player_team_map"], {})
        self.assertContains(response, 'id="stat-player-team-map"')

    def test_change_view_includes_player_team_map(self):
        response = self.client.get(self._change_url())
        self.assertEqual(response.status_code, 200)
        self.assertIn("player_team_map", response.context)
        mapping = response.context["player_team_map"]
        self.assertEqual(mapping[str(self.player1.pk)], str(self.team1.pk))
        self.assertEqual(mapping[str(self.player2.pk)], str(self.team2.pk))

    def test_map_excludes_players_not_on_either_roster(self):
        other_player = Player.objects.create(
            first_name="Other", last_name="Guy", is_active=True
        )
        response = self.client.get(self._change_url())
        mapping = response.context["player_team_map"]
        self.assertNotIn(str(other_player.pk), mapping)

    def test_map_contains_both_teams_players(self):
        response = self.client.get(self._change_url())
        mapping = response.context["player_team_map"]
        self.assertIn(str(self.player1.pk), mapping)
        self.assertIn(str(self.player2.pk), mapping)


class StatsEntryWidgetFixture(TestCase):
    """Data and helpers shared by the stats entry widget tests.

    Holds no tests, so a subclass doesn't run them a second time.
    """

    def setUp(self):
        self.season = Season.objects.create(
            standings_from_games=False,
            year=datetime.datetime.now().year,
            season_type=1,
            is_current_season=True,
        )
        self.division = Division.objects.create(division=1)
        self.today = datetime.date.today()
        self.team1 = Team.objects.create(
            team_name="Red Team",
            team_color="red",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="Blue Team",
            team_color="blue",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.player = Player.objects.create(
            first_name="Test",
            last_name="Player",
            is_active=True,
        )

    def _week(self, delta=0, cancelled=False):
        return Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today - datetime.timedelta(days=delta),
            is_cancelled=cancelled,
        )

    def _matchup(self, week, cancelled=False):
        return MatchUp.objects.create(
            week=week,
            time=datetime.time(19, 0),
            awayteam=self.team1,
            hometeam=self.team2,
            is_cancelled=cancelled,
        )

    def _call_widget(self):
        from leagues.templatetags.admin_quick_cancel import stats_entry_widget

        return stats_entry_widget()

    def _add_stat(self, matchup, team, goals=1):
        from leagues.models import Stat

        return Stat.objects.create(
            player=self.player, team=team, matchup=matchup, goals=goals
        )

    def _add_team_stat(self, team, win=0, loss=0, otw=0, otl=0, tie=0):
        from leagues.models import Team_Stat

        return Team_Stat.objects.create(
            team=team,
            division=self.division,
            season=self.season,
            win=win,
            loss=loss,
            otw=otw,
            otl=otl,
            tie=tie,
        )

    def _game_from_ctx(self, ctx, matchup):
        all_games = [
            g
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        return next(g for g in all_games if g.pk == matchup.pk)

    def _add_goalie_stat(self, matchup, team, goals_against):
        from leagues.models import Stat

        return Stat.objects.create(
            player=self.player,
            team=team,
            matchup=matchup,
            goals=0,
            goals_against=goals_against,
        )

    def _postseason_matchup(self, week):
        return MatchUp.objects.create(
            week=week,
            time=datetime.time(20, 0),
            awayteam=self.team1,
            hometeam=self.team2,
            is_postseason=True,
        )


class StatsEntryWidgetTest(StatsEntryWidgetFixture):
    """Tests for the stats_entry_widget templatetag."""

    def test_recent_game_with_no_stats_appears_with_zero_count(self):
        week = self._week(delta=1)
        game = self._matchup(week)
        ctx = self._call_widget()
        all_games = [
            g
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        pks = [g.pk for g in all_games]
        self.assertIn(game.pk, pks)
        match = next(g for g in all_games if g.pk == game.pk)
        self.assertEqual(match.stat_count, 0)

    def test_game_with_stats_shows_correct_count(self):
        from leagues.models import Stat

        week = self._week(delta=1)
        game = self._matchup(week)
        Stat.objects.create(
            player=self.player, team=self.team1, matchup=game, goals=1, assists=0
        )
        Stat.objects.create(
            player=self.player, team=self.team2, matchup=game, goals=0, assists=1
        )
        ctx = self._call_widget()
        all_games = [
            g
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        match = next(g for g in all_games if g.pk == game.pk)
        self.assertEqual(match.stat_count, 2)

    def test_cancelled_matchup_excluded(self):
        week = self._week(delta=1)
        cancelled_game = self._matchup(week, cancelled=True)
        ctx = self._call_widget()
        all_pks = [
            g.pk
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        self.assertNotIn(cancelled_game.pk, all_pks)

    def test_cancelled_week_excluded(self):
        week = self._week(delta=1, cancelled=True)
        game = self._matchup(week)
        ctx = self._call_widget()
        all_pks = [
            g.pk
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        self.assertNotIn(game.pk, all_pks)

    def test_game_older_than_seven_days_excluded(self):
        week = self._week(delta=8)
        old_game = self._matchup(week)
        ctx = self._call_widget()
        all_pks = [
            g.pk
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        self.assertNotIn(old_game.pk, all_pks)

    def test_future_game_excluded(self):
        future_week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=1),
        )
        future_game = self._matchup(future_week)
        ctx = self._call_widget()
        all_pks = [
            g.pk
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        self.assertNotIn(future_game.pk, all_pks)

    def test_all_entered_flag_true_when_all_games_have_stats(self):
        from leagues.models import Stat

        week = self._week(delta=1)
        game = self._matchup(week)
        Stat.objects.create(player=self.player, team=self.team1, matchup=game, goals=1)
        ctx = self._call_widget()
        date_info = ctx["grouped_games"][self.today - datetime.timedelta(days=1)]
        self.assertTrue(date_info["divisions"][0]["all_entered"])

    def test_any_missing_flag_true_when_a_game_lacks_stats(self):
        week = self._week(delta=1)
        self._matchup(week)
        ctx = self._call_widget()
        date_info = ctx["grouped_games"][self.today - datetime.timedelta(days=1)]
        self.assertTrue(date_info["divisions"][0]["any_missing"])

    def test_dates_ordered_most_recent_first(self):
        week_yesterday = self._week(delta=1)
        week_two_days_ago = self._week(delta=2)
        self._matchup(week_yesterday)
        self._matchup(week_two_days_ago)
        ctx = self._call_widget()
        dates = list(ctx["grouped_games"].keys())
        self.assertGreater(dates[0], dates[1])

    def test_games_grouped_by_date(self):
        week_yesterday = self._week(delta=1)
        week_two_days_ago = self._week(delta=2)
        game1 = self._matchup(week_yesterday)
        game2 = self._matchup(week_two_days_ago)
        ctx = self._call_widget()
        yesterday = self.today - datetime.timedelta(days=1)
        two_days_ago = self.today - datetime.timedelta(days=2)
        self.assertIn(yesterday, ctx["grouped_games"])
        self.assertIn(two_days_ago, ctx["grouped_games"])
        yesterday_pks = [
            g.pk
            for d in ctx["grouped_games"][yesterday]["divisions"]
            for g in d["games"]
        ]
        two_days_ago_pks = [
            g.pk
            for d in ctx["grouped_games"][two_days_ago]["divisions"]
            for g in d["games"]
        ]
        self.assertIn(game1.pk, yesterday_pks)
        self.assertNotIn(game2.pk, yesterday_pks)
        self.assertIn(game2.pk, two_days_ago_pks)
        self.assertNotIn(game1.pk, two_days_ago_pks)

    # ------------------------------------------------------------------
    # Outcome-status tests
    # ------------------------------------------------------------------

    def test_no_stats_game_has_outcome_missing_false(self):
        """Games with no Stat rows are not flagged as outcome_missing."""
        week = self._week(delta=1)
        game = self._matchup(week)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertFalse(match.outcome_missing)

    def test_stats_with_matching_team_stat_not_outcome_missing(self):
        """Stats entered AND Team_Stat GP matches → outcome_missing is False."""
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1)
        self._add_stat(game, self.team2)
        # Both teams have GP=1, matching their 1 game with stats.
        self._add_team_stat(self.team1, win=1)
        self._add_team_stat(self.team2, loss=1)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertFalse(match.outcome_missing)

    def test_stats_without_team_stat_is_outcome_missing(self):
        """Stats entered but no Team_Stat record at all → outcome_missing is True."""
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1)
        self._add_stat(game, self.team2)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertTrue(match.outcome_missing)

    def test_stats_with_insufficient_team_stat_gp_is_outcome_missing(self):
        """Stats exist for 2 games but Team_Stat GP=1 → outcome_missing for game 2."""
        week1 = self._week(delta=3)
        week2 = self._week(delta=1)
        game1 = self._matchup(week1)
        game2 = self._matchup(week2)
        self._add_stat(game1, self.team1)
        self._add_stat(game1, self.team2)
        self._add_stat(game2, self.team1)
        self._add_stat(game2, self.team2)
        # Only 1 game recorded in Team_Stat, but 2 games have stats.
        self._add_team_stat(self.team1, win=1)
        self._add_team_stat(self.team2, loss=1)
        ctx = self._call_widget()
        match2 = self._game_from_ctx(ctx, game2)
        self.assertTrue(match2.outcome_missing)

    def test_outcome_needed_flag_on_division(self):
        """Division shows outcome_needed when any game has outcome_missing."""
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1)
        self._add_stat(game, self.team2)
        # No Team_Stat → outcome missing
        ctx = self._call_widget()
        game_date = self.today - datetime.timedelta(days=1)
        div_info = ctx["grouped_games"][game_date]["divisions"][0]
        self.assertTrue(div_info["outcome_needed"])

    def test_outcome_needed_false_when_all_outcomes_entered(self):
        """Division shows outcome_needed=False when all Game Outcomes are recorded."""
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1)
        self._add_stat(game, self.team2)
        self._add_team_stat(self.team1, win=1)
        self._add_team_stat(self.team2, loss=1)
        ctx = self._call_widget()
        game_date = self.today - datetime.timedelta(days=1)
        div_info = ctx["grouped_games"][game_date]["divisions"][0]
        self.assertFalse(div_info["outcome_needed"])

    # ------------------------------------------------------------------
    # Goalie-stats tests
    # ------------------------------------------------------------------

    def test_goalie_missing_when_opponent_scored_but_no_goals_against(self):
        """A team conceded goals but recorded no goals-against → goalie_missing."""
        week = self._week(delta=1)
        game = self._matchup(week)
        # team1 (away) scored 2; team2 (home) recorded no goalie goals-against.
        self._add_stat(game, self.team1, goals=2)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertTrue(match.goalie_missing)

    def test_goalie_not_missing_when_goals_against_recorded(self):
        """Goalie goals-against recorded for every team that conceded → not flagged."""
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1, goals=2)  # away scored 2
        self._add_stat(game, self.team2, goals=3)  # home scored 3
        self._add_goalie_stat(game, self.team2, goals_against=2)  # home goalie
        self._add_goalie_stat(game, self.team1, goals_against=3)  # away goalie
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertFalse(match.goalie_missing)

    def test_shutout_goalie_not_flagged_as_missing(self):
        """A goalie whose team conceded 0 (shutout) is never flagged, even with no row."""
        week = self._week(delta=1)
        game = self._matchup(week)
        # home (team2) scored 2 and conceded 0 (shutout). away conceded 2 and
        # has its goalie row, so only the shutout goalie lacks a row.
        self._add_stat(game, self.team2, goals=2)
        self._add_goalie_stat(game, self.team1, goals_against=2)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertFalse(match.goalie_missing)

    def test_no_stats_game_has_goalie_missing_false(self):
        """Games with no Stat rows are not flagged as goalie_missing."""
        week = self._week(delta=1)
        game = self._matchup(week)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertFalse(match.goalie_missing)

    def test_goalie_needed_flag_on_division(self):
        """Division shows goalie_needed when any game is missing goalie stats."""
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1, goals=2)  # away scored, home has no GA
        ctx = self._call_widget()
        game_date = self.today - datetime.timedelta(days=1)
        div_info = ctx["grouped_games"][game_date]["divisions"][0]
        self.assertTrue(div_info["goalie_needed"])

    def test_widget_renders_mobile_friendly_badge_legend(self):
        """The collapsible legend (works on touch) and hover tooltips both render."""
        from django.template import Context, Template

        week = self._week(delta=1)
        self._matchup(week)
        rendered = Template(
            "{% load admin_quick_cancel %}{% stats_entry_widget %}"
        ).render(Context({}))
        # Collapsible legend — accessible on mobile where hover tooltips don't fire.
        self.assertIn("se-legend", rendered)
        self.assertIn("What do these labels mean?", rendered)
        # Desktop hover tooltips are still present on the status badges.
        self.assertIn("title=", rendered)

    # ------------------------------------------------------------------
    # Postseason tests
    # ------------------------------------------------------------------

    def test_playoff_game_never_flagged_outcome_missing(self):
        """A playoff game has no standings outcome, so it's never outcome_missing."""
        week = self._week(delta=1)
        game = self._postseason_matchup(week)
        self._add_stat(game, self.team1, goals=2)
        self._add_stat(game, self.team2, goals=1)
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertFalse(match.outcome_missing)
        self.assertTrue(match.is_playoff)

    def test_regular_game_not_flagged_when_team_also_has_playoff_game(self):
        """
        Regression: a playoff game with stats must not make the team's regular
        games show 'Outcome Needed'. Playoff games no longer write Team_Stat, so
        counting them among games-with-stats made GP < stat_games season-wide.
        """
        reg_week = self._week(delta=3)
        reg_game = self._matchup(reg_week)
        self._add_stat(reg_game, self.team1, goals=1)
        self._add_stat(reg_game, self.team2, goals=2)
        # Regular outcome fully recorded: GP=1 for both teams.
        self._add_team_stat(self.team1, loss=1)
        self._add_team_stat(self.team2, win=1)

        # Playoff game this season with stats — must not pollute the count.
        post_week = self._week(delta=1)
        post_game = self._postseason_matchup(post_week)
        self._add_stat(post_game, self.team1, goals=3)
        self._add_stat(post_game, self.team2, goals=2)

        ctx = self._call_widget()
        reg_match = self._game_from_ctx(ctx, reg_game)
        self.assertFalse(reg_match.outcome_missing)

    def test_playoff_game_does_not_trigger_division_outcome_needed(self):
        """A division with only a (complete) playoff game shows no Outcome Needed."""
        week = self._week(delta=1)
        game = self._postseason_matchup(week)
        self._add_stat(game, self.team1, goals=2)
        self._add_stat(game, self.team2, goals=1)
        ctx = self._call_widget()
        game_date = self.today - datetime.timedelta(days=1)
        div_info = ctx["grouped_games"][game_date]["divisions"][0]
        self.assertFalse(div_info["outcome_needed"])

    def test_playoff_game_still_flags_missing_goalie_stats(self):
        """The goalie-stats check still applies to playoff games."""
        week = self._week(delta=1)
        game = self._postseason_matchup(week)
        self._add_stat(game, self.team1, goals=2)  # away scored, home has no GA
        ctx = self._call_widget()
        match = self._game_from_ctx(ctx, game)
        self.assertTrue(match.goalie_missing)

    def test_playoff_game_renders_playoff_badge_not_outcome(self):
        """A playoff game shows a Playoff badge, not the misleading 'Outcome' one."""
        from django.template import Context, Template

        week = self._week(delta=1)
        game = self._postseason_matchup(week)
        self._add_stat(game, self.team1, goals=2)
        self._add_stat(game, self.team2, goals=1)
        rendered = Template(
            "{% load admin_quick_cancel %}{% stats_entry_widget %}"
        ).render(Context({}))
        self.assertIn("se-playoff-badge", rendered)
        # The "recorded in the standings" outcome badge must not appear for it.
        self.assertNotIn("This game's result is recorded in the standings.", rendered)


class StatsEntryWidgetOpenStateTest(TestCase):
    """
    Division rows open by default only while player stats are missing.
    Outcome/goalie follow-ups show as badges without auto-expanding, so the
    dashboard stays scannable on a phone after a busy game night.
    """

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=1)
        self.today = datetime.date.today()
        self.team1 = Team.objects.create(
            team_name="Red Team",
            team_color="red",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="Blue Team",
            team_color="blue",
            season=self.season,
            division=self.division,
            is_active=True,
        )
        self.player = Player.objects.create(
            first_name="Test", last_name="Player", is_active=True
        )

    def _week(self, delta=0):
        return Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today - datetime.timedelta(days=delta),
        )

    def _matchup(self, week):
        return MatchUp.objects.create(
            week=week,
            time=datetime.time(19, 0),
            awayteam=self.team1,
            hometeam=self.team2,
        )

    def _add_stat(self, matchup, team, goals=1):
        from leagues.models import Stat

        return Stat.objects.create(
            player=self.player, team=team, matchup=matchup, goals=goals
        )

    def _render(self):
        from django.template import Context, Template

        return Template("{% load admin_quick_cancel %}{% stats_entry_widget %}").render(
            Context({})
        )

    def test_division_open_when_stats_missing(self):
        week = self._week(delta=1)
        self._matchup(week)
        rendered = self._render()
        self.assertIn('<details class="se-division" open>', rendered)

    def test_division_closed_when_only_outcome_needed(self):
        week = self._week(delta=1)
        game = self._matchup(week)
        self._add_stat(game, self.team1, goals=2)
        self._add_stat(game, self.team2, goals=3)
        rendered = self._render()
        # Stats are entered (outcome/goalie badges may show) — stay collapsed.
        self.assertNotIn('<details class="se-division" open>', rendered)
        self.assertIn('<details class="se-division">', rendered)


# ---------------------------------------------------------------------------
# Rescheduling resets goalie statuses (Week.save, MatchUp.save, admin)
# ---------------------------------------------------------------------------


class GoalieResetFixture(TestCase):
    """A week with two games whose goalies are confirmed, one with a sub."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.datetime.now().year, season_type=1, is_current_season=True
        )
        self.division = Division.objects.create(division=2)
        self.today = datetime.date.today()
        self.week = Week.objects.create(
            division=self.division, season=self.season, date=self.today
        )
        self.away = self._make_team("Away", "Blue")
        self.home = self._make_team("Home", "Red")
        self.sub = Player.objects.create(
            first_name="Sam", last_name="Sub", can_play_goalie=True
        )
        self.game1 = MatchUp.objects.create(
            week=self.week,
            awayteam=self.away,
            hometeam=self.home,
            time=datetime.time(19, 0),
            away_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
            home_goalie=self.sub,
            home_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
        )
        self.game2 = MatchUp.objects.create(
            week=self.week,
            awayteam=self.home,
            hometeam=self.away,
            time=datetime.time(20, 30),
            away_goalie_status=MatchUp.GOALIE_STATUS_SUB_NEEDED,
        )

    def _make_team(self, name, color):
        return Team.objects.create(
            team_name=name,
            team_color=color,
            division=self.division,
            season=self.season,
            is_active=True,
        )

    def assertReset(self, game):
        game.refresh_from_db()
        self.assertEqual(game.away_goalie_status, MatchUp.GOALIE_STATUS_UNCONFIRMED)
        self.assertEqual(game.home_goalie_status, MatchUp.GOALIE_STATUS_UNCONFIRMED)
        self.assertIsNone(game.away_goalie)
        self.assertIsNone(game.home_goalie)

    def assertUntouched(self, game):
        game.refresh_from_db()
        self.assertEqual(game.away_goalie_status, MatchUp.GOALIE_STATUS_CONFIRMED)
        self.assertEqual(game.home_goalie_status, MatchUp.GOALIE_STATUS_CONFIRMED)
        self.assertEqual(game.home_goalie, self.sub)


class WeekRescheduleResetsGoalieStatusTest(GoalieResetFixture):
    def test_changing_the_date_resets_every_game_on_the_week(self):
        self.week.date = self.today + datetime.timedelta(days=7)
        self.week.save()
        self.assertReset(self.game1)
        self.assertReset(self.game2)
        self.assertEqual(self.week.rescheduled_from, self.today)
        self.assertEqual(self.week.goalie_statuses_reset, 2)

    def test_count_only_includes_games_that_changed(self):
        MatchUp.objects.create(
            week=self.week,
            awayteam=self.away,
            hometeam=self.home,
            time=datetime.time(21, 0),
        )
        self.week.date = self.today + datetime.timedelta(days=1)
        self.week.save()
        self.assertEqual(self.week.goalie_statuses_reset, 2)

    def test_saving_without_a_date_change_keeps_goalie_statuses(self):
        self.week.is_cancelled = True
        self.week.save()
        self.assertUntouched(self.game1)
        self.assertIsNone(self.week.rescheduled_from)
        self.assertEqual(self.week.goalie_statuses_reset, 0)

    def test_creating_a_week_records_no_reschedule(self):
        week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=14),
        )
        self.assertIsNone(week.rescheduled_from)
        self.assertEqual(week.goalie_statuses_reset, 0)

    def test_games_on_other_weeks_are_left_alone(self):
        other_week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=3),
        )
        other_game = MatchUp.objects.create(
            week=other_week,
            awayteam=self.away,
            hometeam=self.home,
            time=datetime.time(19, 0),
            away_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
            home_goalie=self.sub,
            home_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
        )
        self.week.date = self.today + datetime.timedelta(days=7)
        self.week.save()
        self.assertUntouched(other_game)

    def test_reset_goalie_statuses_helper(self):
        from leagues.models import reset_goalie_statuses

        self.assertEqual(reset_goalie_statuses(MatchUp.objects.all()), 2)
        self.assertReset(self.game1)
        self.assertReset(self.game2)
        # Already reset: nothing to change.
        self.assertEqual(reset_goalie_statuses(MatchUp.objects.all()), 0)
        self.assertEqual(reset_goalie_statuses(MatchUp.objects.none()), 0)


class MatchUpRescheduleResetsGoalieStatusTest(GoalieResetFixture):
    def test_moving_a_game_to_another_date_resets_it(self):
        later = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=7),
        )
        game = MatchUp.objects.get(pk=self.game1.pk)
        game.week = later
        game.save()
        self.assertTrue(game.goalie_status_reset)
        self.assertReset(game)
        # The other game on the original week is untouched.
        self.game2.refresh_from_db()
        self.assertEqual(
            self.game2.away_goalie_status, MatchUp.GOALIE_STATUS_SUB_NEEDED
        )

    def test_moving_a_game_to_a_week_on_the_same_date_keeps_statuses(self):
        other_division = Division.objects.create(division=4)
        same_day = Week.objects.create(
            division=other_division, season=self.season, date=self.today
        )
        game = MatchUp.objects.get(pk=self.game1.pk)
        game.week = same_day
        game.save()
        self.assertFalse(game.goalie_status_reset)
        self.assertUntouched(game)

    def test_saving_a_game_without_moving_it_keeps_statuses(self):
        game = MatchUp.objects.get(pk=self.game1.pk)
        game.time = datetime.time(18, 0)
        game.save()
        self.assertFalse(game.goalie_status_reset)
        self.assertUntouched(game)

    def test_confirming_a_goalie_still_saves(self):
        # The captain page saves status changes with a plain save().
        game = MatchUp.objects.get(pk=self.game2.pk)
        game.away_goalie = self.sub
        game.away_goalie_status = MatchUp.GOALIE_STATUS_CONFIRMED
        game.save()
        game.refresh_from_db()
        self.assertEqual(game.away_goalie, self.sub)
        self.assertEqual(game.away_goalie_status, MatchUp.GOALIE_STATUS_CONFIRMED)

    def test_move_with_update_fields_still_resets(self):
        later = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=7),
        )
        game = MatchUp.objects.get(pk=self.game1.pk)
        game.week = later
        game.save(update_fields=["week"])
        self.assertReset(game)

    def test_instance_not_loaded_from_db_still_detects_a_move(self):
        later = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=7),
        )
        game = MatchUp(
            pk=self.game1.pk,
            week=later,
            awayteam=self.away,
            hometeam=self.home,
            time=datetime.time(19, 0),
            away_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
            home_goalie=self.sub,
            home_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
        )
        game.save()
        self.assertReset(game)

    def test_new_game_keeps_the_statuses_it_was_created_with(self):
        game = MatchUp.objects.create(
            week=self.week,
            awayteam=self.away,
            hometeam=self.home,
            time=datetime.time(21, 0),
            home_goalie=self.sub,
            home_goalie_status=MatchUp.GOALIE_STATUS_CONFIRMED,
        )
        self.assertFalse(game.goalie_status_reset)
        game.refresh_from_db()
        self.assertEqual(game.home_goalie, self.sub)


class WeekAdminRescheduleTest(GoalieResetFixture):
    def setUp(self):
        super().setUp()
        self.client = Client()
        User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")

    def _week_post(self, new_date, inline_rows=0, **extra):
        data = {
            "division": self.division.pk,
            "season": self.season.pk,
            "date": new_date.isoformat(),
            "matchup_set-TOTAL_FORMS": str(inline_rows),
            "matchup_set-INITIAL_FORMS": str(inline_rows),
            "matchup_set-MIN_NUM_FORMS": "0",
            "matchup_set-MAX_NUM_FORMS": "1000",
        }
        data.update(extra)
        return data

    def test_changing_the_date_in_the_admin_resets_and_explains(self):
        new_date = self.today + datetime.timedelta(days=7)
        response = self.client.post(
            reverse("admin:leagues_week_change", args=[self.week.pk]),
            self._week_post(new_date),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertReset(self.game1)
        self.assertReset(self.game2)
        self.assertContains(response, "goalie statuses on 2 games were reset")
        self.assertContains(response, f"to {new_date:%A, %B %-d}")

    def test_edited_inline_row_cannot_bring_back_stale_goalie_values(self):
        # The inline game row was loaded with its goalie confirmed and a sub
        # named. Editing its time in the same save as the date change must
        # not re-save those stale values over the reset.
        new_date = self.today + datetime.timedelta(days=7)
        row = {
            "matchup_set-0-id": str(self.game1.pk),
            "matchup_set-0-week": str(self.week.pk),
            "matchup_set-0-time": "06:00 PM",
            "matchup_set-0-awayteam": str(self.away.pk),
            "matchup_set-0-hometeam": str(self.home.pk),
            "matchup_set-0-away_goalie_status": str(MatchUp.GOALIE_STATUS_CONFIRMED),
            "matchup_set-0-home_goalie": str(self.sub.pk),
            "matchup_set-0-home_goalie_status": str(MatchUp.GOALIE_STATUS_CONFIRMED),
        }
        response = self.client.post(
            reverse("admin:leagues_week_change", args=[self.week.pk]),
            self._week_post(new_date, inline_rows=1, **row),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.game1.refresh_from_db()
        self.assertEqual(self.game1.time, datetime.time(18, 0))
        self.assertReset(self.game1)
        self.assertReset(self.game2)
        self.assertContains(response, "goalie statuses on 2 games were reset")

    def test_saving_without_a_date_change_shows_no_reset_message(self):
        response = self.client.post(
            reverse("admin:leagues_week_change", args=[self.week.pk]),
            self._week_post(self.today),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertUntouched(self.game1)
        self.assertNotContains(response, "were reset to Unconfirmed")

    def test_week_list_action_resets_selected_weeks(self):
        response = self.client.post(
            reverse("admin:leagues_week_changelist")
            + f"?season__id__exact={self.season.pk}",
            {
                "action": "reset_goalie_statuses_action",
                "_selected_action": [str(self.week.pk)],
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertReset(self.game1)
        self.assertReset(self.game2)
        self.assertContains(response, "Reset goalie status to Unconfirmed on 2 games")

    def test_week_list_action_reports_nothing_to_reset(self):
        from leagues.models import reset_goalie_statuses

        reset_goalie_statuses(MatchUp.objects.all())
        response = self.client.post(
            reverse("admin:leagues_week_changelist")
            + f"?season__id__exact={self.season.pk}",
            {
                "action": "reset_goalie_statuses_action",
                "_selected_action": [str(self.week.pk)],
            },
            follow=True,
        )
        self.assertContains(response, "already Unconfirmed with no sub")


class GoalieStatusAdminResetTest(GoalieResetFixture):
    def setUp(self):
        super().setUp()
        self.client = Client()
        User.objects.create_superuser(
            username="admin", email="admin@test.com", password="adminpass123"
        )
        self.client.login(username="admin", password="adminpass123")
        self.url = (
            reverse("admin:leagues_matchupgoaliestatus_changelist") + "?timeframe=all"
        )

    def test_changelist_offers_the_reset_action_and_a_date_drilldown(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="reset_goalie_statuses_action"')
        self.assertContains(response, "Reset goalie status to Unconfirmed")
        # date_hierarchy renders the year of the listed games as a drilldown.
        self.assertContains(response, f"week__date__year={self.today.year}")

    def test_action_resets_only_the_selected_games(self):
        response = self.client.post(
            self.url,
            {
                "action": "reset_goalie_statuses_action",
                "_selected_action": [str(self.game1.pk)],
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertReset(self.game1)
        self.game2.refresh_from_db()
        self.assertEqual(
            self.game2.away_goalie_status, MatchUp.GOALIE_STATUS_SUB_NEEDED
        )
        self.assertContains(response, "Reset goalie status to Unconfirmed on 1 game ")

    def test_moving_a_game_in_the_game_admin_explains_the_reset(self):
        later = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today + datetime.timedelta(days=7),
        )
        response = self.client.post(
            reverse("admin:leagues_matchup_change", args=[self.game1.pk]),
            {
                "week": later.pk,
                "time": "07:00 PM",
                "awayteam": self.away.pk,
                "hometeam": self.home.pk,
                "away_goalie_status": MatchUp.GOALIE_STATUS_CONFIRMED,
                "home_goalie": self.sub.pk,
                "home_goalie_status": MatchUp.GOALIE_STATUS_CONFIRMED,
                "stat_set-TOTAL_FORMS": "0",
                "stat_set-INITIAL_FORMS": "0",
                "stat_set-MIN_NUM_FORMS": "0",
                "stat_set-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertReset(self.game1)
        self.assertContains(response, "This game moved to")
        self.assertContains(response, "reset to Unconfirmed")


class MatchUpTeamsMatchWeekValidationTest(TestCase):
    """A team already carries its division and season, so a game's week
    must agree with its teams. The old data has a few historical exceptions,
    which are left alone unless the game is re-pointed."""

    def setUp(self):
        self.d1 = Division.objects.create(division=1)
        self.d3 = Division.objects.create(division=3)
        self.season = Season.objects.create(year=2026, season_type=3)
        self.home, self.away = (
            Team.objects.create(
                team_name=name,
                team_color="Blue",
                division=self.d1,
                season=self.season,
                is_active=True,
            )
            for name in ("Home", "Away")
        )
        self.right_week = Week.objects.create(
            division=self.d1, season=self.season, date=datetime.date(2026, 10, 26)
        )
        self.wrong_week = Week.objects.create(
            division=self.d3, season=self.season, date=datetime.date(2026, 10, 26)
        )

    def _game(self, week, home=None, away=None):
        return MatchUp(
            week=week,
            hometeam=home or self.home,
            awayteam=away or self.away,
            time=datetime.time(19, 0),
        )

    def test_matching_week_is_fine(self):
        self._game(self.right_week).full_clean()

    def test_new_game_on_the_wrong_division_week_is_refused(self):
        with self.assertRaises(ValidationError) as ctx:
            self._game(self.wrong_week).full_clean()
        message = " ".join(ctx.exception.message_dict["__all__"])
        self.assertIn("Home and Away play in Sunday D1", message)
        self.assertIn("filed under Wednesday Draft League", message)
        self.assertIn("Change the week's division to Sunday D1", message)

    def test_team_cannot_play_itself(self):
        with self.assertRaises(ValidationError) as ctx:
            self._game(self.right_week, away=self.home).full_clean()
        self.assertIn("can't play itself", str(ctx.exception))

    def test_teams_from_different_seasons_are_refused(self):
        old = Season.objects.create(year=2025, season_type=3)
        old_away = Team.objects.create(
            team_name="Away",
            team_color="Red",
            division=self.d1,
            season=old,
            is_active=False,
        )
        with self.assertRaises(ValidationError) as ctx:
            self._game(self.right_week, away=old_away).full_clean()
        self.assertIn("different seasons", str(ctx.exception))

    def test_wrong_season_week_is_refused(self):
        old = Season.objects.create(year=2025, season_type=3)
        old_week = Week.objects.create(
            division=self.d1, season=old, date=datetime.date(2025, 10, 26)
        )
        with self.assertRaises(ValidationError) as ctx:
            self._game(old_week).full_clean()
        self.assertIn("this week belongs to Fall: 2025", str(ctx.exception))

    def test_historical_mismatch_is_left_alone_until_re_pointed(self):
        # 2021: Monday A and B shared one division. Those games still load
        # and save, but moving one to another week triggers the check.
        old = Season.objects.create(year=2021, season_type=3)
        d4, d5 = Division.objects.create(division=4), Division.objects.create(
            division=5
        )
        a, b = (
            Team.objects.create(
                team_name=name,
                team_color="Red",
                division=d5,
                season=old,
                is_active=False,
            )
            for name in ("Mon A", "Mon B")
        )
        shared_week = Week.objects.create(
            division=d4, season=old, date=datetime.date(2021, 9, 13)
        )
        # Monday A has a current-season game, so 2021 is not active for it.
        new_a, new_b = (
            Team.objects.create(
                team_name=name,
                team_color="Red",
                division=d4,
                season=self.season,
                is_active=True,
            )
            for name in ("New A", "New B")
        )
        MatchUp.objects.create(
            week=Week.objects.create(
                division=d4, season=self.season, date=datetime.date(2026, 10, 26)
            ),
            hometeam=new_a,
            awayteam=new_b,
            time=datetime.time(19, 0),
        )
        legacy = MatchUp.objects.create(
            week=shared_week, hometeam=a, awayteam=b, time=datetime.time(19, 0)
        )
        legacy = MatchUp.objects.get(pk=legacy.pk)
        legacy.notes = "edited"
        legacy.full_clean()  # unchanged teams and week: allowed

        other_week = Week.objects.create(
            division=d4, season=old, date=datetime.date(2021, 9, 20)
        )
        legacy.week = other_week
        with self.assertRaises(ValidationError):
            legacy.full_clean()

    def test_mismatch_in_an_active_season_is_caught_even_if_unchanged(self):
        game = MatchUp.objects.create(
            week=self.wrong_week,
            hometeam=self.home,
            awayteam=self.away,
            time=datetime.time(19, 0),
        )
        game = MatchUp.objects.get(pk=game.pk)
        with self.assertRaises(ValidationError):
            game.full_clean()
        self.assertIsNotNone(game._teams_vs_week_problem(force=True))


class RecordsBehindScoresTest(StatsEntryWidgetFixture):
    """The dashboard names every team in a hand-kept season whose typed-in
    record counts fewer games than have scores, however old the games are.

    Regression for the Gold Rush report of Nov 2026: two of the team's
    results were never typed into the Game Outcome section, so goals for and
    against (summed from the player stats) covered six games while the
    record covered four. Nothing flagged it once the games were more than a
    week old.
    """

    def _scored_game(self, days_ago, away_goals=1, home_goals=2, **kwargs):
        game = self._matchup(self._week(delta=days_ago), **kwargs)
        self._add_stat(game, self.team1, goals=away_goals)
        self._add_stat(game, self.team2, goals=home_goals)
        return game

    def _behind(self):
        return self._call_widget()["records_behind"]

    def test_record_short_of_the_scores_is_listed_with_a_fix_link(self):
        self._scored_game(30)
        latest = self._scored_game(20)
        # Only one of the two games was typed into the record.
        self._add_team_stat(self.team1, loss=1)
        self._add_team_stat(self.team2, win=1)

        rows = {row["team"].pk: row for row in self._behind()}
        self.assertEqual(set(rows), {self.team1.pk, self.team2.pk})
        away = rows[self.team1.pk]
        self.assertEqual(away["record"], "0-0-1-0")
        self.assertEqual(away["games_played"], 1)
        self.assertEqual(away["games_with_scores"], 2)
        self.assertEqual(away["missing"], 1)
        self.assertEqual(away["division"], self.division)
        self.assertEqual(away["season"], self.season)
        self.assertEqual(away["fix_url"], f"/admin/leagues/matchup/{latest.pk}/change/")
        self.assertEqual(rows[self.team2.pk]["record"], "1-0-0-0")

    def test_team_with_no_record_row_at_all_is_listed(self):
        self._scored_game(20)
        rows = self._behind()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["record"], "0-0-0-0")
        self.assertEqual(rows[0]["games_played"], 0)
        self.assertEqual(rows[0]["games_with_scores"], 1)

    def test_record_that_matches_the_scores_is_not_listed(self):
        self._scored_game(30)
        self._scored_game(20)
        self._add_team_stat(self.team1, loss=1, otl=1)
        self._add_team_stat(self.team2, win=1, otw=1)
        self.assertEqual(self._behind(), [])

    def test_cancelled_playoff_and_future_games_do_not_count_as_scores(self):
        self._scored_game(30)
        self._scored_game(25, cancelled=True)
        playoff = self._matchup(self._week(delta=15))
        playoff.is_postseason = True
        playoff.save()
        self._add_stat(playoff, self.team1)
        self._add_stat(playoff, self.team2)
        tomorrow = self._matchup(self._week(delta=-1))
        self._add_stat(tomorrow, self.team1)
        self._add_stat(tomorrow, self.team2)
        self._add_team_stat(self.team1, loss=1)
        self._add_team_stat(self.team2, win=1)
        self.assertEqual(self._behind(), [])

    def test_game_on_a_cancelled_week_does_not_count(self):
        game = self._matchup(self._week(delta=20, cancelled=True))
        self._add_stat(game, self.team1)
        self._add_stat(game, self.team2)
        self.assertEqual(self._behind(), [])

    def test_season_no_longer_being_played_is_left_alone(self):
        old_season = Season.objects.create(
            standings_from_games=False, year=self.today.year - 2, season_type=3
        )
        old_week = Week.objects.create(
            division=self.division,
            season=old_season,
            date=self.today - datetime.timedelta(days=700),
        )
        game = MatchUp.objects.create(
            week=old_week,
            time=datetime.time(19, 0),
            awayteam=self.team1,
            hometeam=self.team2,
        )
        self._add_stat(game, self.team1)
        self._add_stat(game, self.team2)
        # This season is the one being played; the old one is history.
        self._matchup(self._week(delta=-7))
        self.assertEqual(self._behind(), [])

    def test_rows_are_sorted_by_division_then_team_name(self):
        other_division = Division.objects.create(division=2)
        zebra = Team.objects.create(
            team_name="Zebras",
            team_color="black",
            season=self.season,
            division=other_division,
            is_active=True,
        )
        ants = Team.objects.create(
            team_name="Ants",
            team_color="red",
            season=self.season,
            division=other_division,
            is_active=True,
        )
        week = Week.objects.create(
            division=other_division,
            season=self.season,
            date=self.today - datetime.timedelta(days=20),
        )
        game = MatchUp.objects.create(
            week=week, time=datetime.time(19, 0), awayteam=zebra, hometeam=ants
        )
        self._add_stat(game, zebra)
        self._add_stat(game, ants)
        self._scored_game(20)
        names = [
            (row["division"].division, row["team"].team_name) for row in self._behind()
        ]
        self.assertEqual(
            names,
            [(1, "Blue Team"), (1, "Red Team"), (2, "Ants"), (2, "Zebras")],
        )

    def test_widget_renders_the_list_with_a_fix_button(self):
        from django.template import Context, Template

        latest = self._scored_game(20)
        self._add_team_stat(self.team1, loss=1, otl=1)  # 2 games typed in
        self._add_team_stat(self.team2)  # none typed in
        html = Template("{% load admin_quick_cancel %}{% stats_entry_widget %}").render(
            Context({"csrf_token": "token"})
        )
        self.assertIn("Records behind the scores", html)
        self.assertIn("Blue Team", html)
        self.assertNotIn("Red Team", html)
        self.assertIn("Record 0-0-0-0 counts 0 games, 1 have scores", html)
        self.assertIn(f'href="/admin/leagues/matchup/{latest.pk}/change/"', html)
        self.assertIn(">Fix record<", html)
        # The lasting fix is offered once per season, not once per team.
        switch_url = f"/admin/leagues/season/{self.season.pk}/switch-to-computed/"
        self.assertEqual(html.count(switch_url), 1)
        self.assertIn("switch Spring", html)

    def test_widget_without_drift_shows_no_section(self):
        from django.template import Context, Template

        html = Template("{% load admin_quick_cancel %}{% stats_entry_widget %}").render(
            Context({"csrf_token": "token"})
        )
        self.assertNotIn("Fix record", html)


class StatsEntryWidgetComputedSeasonTest(TestCase):
    """Dashboard flags for a season whose standings come from game results,
    and the list of older games that still don't count."""

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.date.today().year, season_type=1
        )
        self.division = Division.objects.create(division=1)
        self.today = datetime.date.today()
        self.team1, self.team2 = (
            Team.objects.create(
                team_name=name,
                team_color="red",
                season=self.season,
                division=self.division,
                is_active=True,
            )
            for name in ("Red Team", "Blue Team")
        )
        self.player = Player.objects.create(first_name="Test", last_name="Player")

    def _game(self, days_ago, **kwargs):
        week = Week.objects.create(
            division=self.division,
            season=self.season,
            date=self.today - datetime.timedelta(days=days_ago),
        )
        return MatchUp.objects.create(
            week=week,
            time=datetime.time(19, 0),
            awayteam=self.team1,
            hometeam=self.team2,
            **kwargs,
        )

    def _score(self, game, home, away):
        if home:
            Stat.objects.create(
                player=self.player, team=self.team2, matchup=game, goals=home
            )
        if away:
            Stat.objects.create(
                player=self.player, team=self.team1, matchup=game, goals=away
            )

    def _widget(self):
        from leagues.templatetags.admin_quick_cancel import stats_entry_widget

        return stats_entry_widget({"csrf_token": "token"})

    def _recent(self, ctx, game):
        games = [
            g
            for info in ctx["grouped_games"].values()
            for d in info["divisions"]
            for g in d["games"]
        ]
        return next(g for g in games if g.pk == game.pk)

    def test_decided_game_is_not_flagged(self):
        game = self._game(1)
        self._score(game, 3, 1)
        self.assertFalse(self._recent(self._widget(), game).outcome_missing)

    def test_tied_game_without_shootout_is_flagged(self):
        game = self._game(1)
        self._score(game, 2, 2)
        self.assertTrue(self._recent(self._widget(), game).outcome_missing)

    def test_tied_game_with_shootout_winner_is_not_flagged(self):
        game = self._game(1, shootout_winner_is_home=True)
        self._score(game, 2, 2)
        self.assertFalse(self._recent(self._widget(), game).outcome_missing)

    def test_recent_game_rows_offer_cancel_and_move(self):
        game = self._game(1)
        ctx = self._widget()
        row = self._recent(ctx, game)
        self.assertIn(f"/{game.pk}/", row.cancel_url)
        self.assertIn("schedule", row.reschedule_url)
        self.assertIn(game.week.date.isoformat(), row.reschedule_url)
        self.assertEqual(ctx["csrf_token"], "token")

    def test_older_games_without_stats_stay_listed(self):
        old = self._game(20)
        ctx = self._widget()
        self.assertEqual([g.pk for g in ctx["older_games"]], [old.pk])
        self.assertEqual(ctx["older_games"][0].reason, "No stats entered")
        # Not in the recent list.
        self.assertNotIn(old.week.date, ctx["grouped_games"])

    def test_older_undecided_tie_is_listed(self):
        old = self._game(20)
        self._score(old, 1, 1)
        ctx = self._widget()
        self.assertEqual(
            ctx["older_games"][0].reason, "Tied score, no shootout winner picked"
        )

    def test_computed_season_records_are_never_behind_the_scores(self):
        # The record is rebuilt from the games, so there is nothing to type
        # in and nothing to forget.
        self._score(self._game(20), 3, 1)
        self._score(self._game(10), 2, 4)
        self.assertEqual(self._widget()["records_behind"], [])

    def test_older_decided_cancelled_and_playoff_games_are_not_listed(self):
        decided = self._game(20)
        self._score(decided, 3, 1)
        self._game(21, is_cancelled=True)
        self._game(22, is_postseason=True)
        self.assertEqual(self._widget()["older_games"], [])

    def test_widget_renders_the_older_list_with_actions(self):
        from django.template import Context, Template

        old = self._game(20)
        html = Template("{% load admin_quick_cancel %}{% stats_entry_widget %}").render(
            Context({"csrf_token": "token"})
        )
        self.assertIn("Older games still missing a result", html)
        self.assertIn("No stats entered", html)
        self.assertIn(f"/admin/leagues/matchup/{old.pk}/change/", html)
        self.assertIn(">Cancel<", html)
        self.assertIn(">Move<", html)


class AdminHomePageSurvivesBadDataTest(TestCase):
    """The admin home page is the way into every other admin screen, so no
    row in an odd shape may turn it into a 500.

    Regression for the Nov 2026 outage report: the page returned a 500 and
    locked the admin out of the screens needed to repair the data.
    """

    def setUp(self):
        self.client = Client()
        self.client.force_login(
            User.objects.create_superuser("admin", "a@example.com", "password")
        )
        self.today = datetime.date.today()
        self.season = Season.objects.create(
            year=self.today.year, season_type=3, standings_from_games=False
        )
        self.division = Division.objects.create(division=3)
        self.home, self.away = (
            Team.objects.create(
                team_name=name,
                team_color="Blue",
                division=self.division,
                season=self.season,
                is_active=True,
            )
            for name in ("Home Side", "Away Side")
        )
        self.player = Player.objects.create(first_name="Pat", last_name="Player")

    def _game(self, days_from_today, division="same"):
        week = Week.objects.create(
            division=self.division if division == "same" else division,
            season=self.season,
            date=self.today + datetime.timedelta(days=days_from_today),
        )
        return MatchUp.objects.create(
            week=week, time=datetime.time(19, 0), hometeam=self.home, awayteam=self.away
        )

    def _home_page(self):
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_upcoming_week_without_a_division(self):
        self._game(2, division=None)
        self._game(2)
        html = self._home_page()
        self.assertIn("No division set", html)
        self.assertNotIn("dashboard-section-error", html)

    def test_recent_week_without_a_division(self):
        self._game(-2, division=None)
        self._game(-2)
        html = self._home_page()
        self.assertIn("No division set", html)
        self.assertNotIn("dashboard-section-error", html)

    def test_stat_credited_to_a_team_not_in_the_game(self):
        # A sub's stat filed under a team from another division. That team
        # has no game of its own to fix, so it is not a record to chase, and
        # there must be no link to a game that doesn't exist.
        other_division = Division.objects.create(division=4)
        outsider = Team.objects.create(
            team_name="Outsiders",
            team_color="Red",
            division=other_division,
            season=self.season,
            is_active=True,
        )
        game = self._game(-3)
        for team in (self.home, self.away, outsider):
            Stat.objects.create(matchup=game, team=team, player=self.player, goals=1)
        html = self._home_page()
        self.assertNotIn("Outsiders", html)
        self.assertNotIn("/matchup/None/", html)
        self.assertNotIn("dashboard-section-error", html)

    def test_a_section_that_fails_shows_a_notice_and_the_rest_still_loads(self):
        from unittest.mock import patch

        with (
            patch(
                "leagues.templatetags.admin_quick_cancel._records_behind_scores",
                side_effect=RuntimeError("unexpected data"),
            ),
            self.assertLogs("leagues.templatetags.admin_quick_cancel", "ERROR") as logs,
        ):
            html = self._home_page()
        self.assertIn("dashboard-section-error", html)
        self.assertIn("Enter Stats", html)
        self.assertIn("This section couldn", html)
        # The other section, the tools and the model list are all still there.
        self.assertIn("Quick Game Cancellation", html)
        self.assertIn("Manage Schedule", html)
        self.assertIn(reverse("admin:leagues_matchup_changelist"), html)
        # The traceback is logged so the cause can be found.
        self.assertIn("unexpected data", logs.output[0])

    def test_a_template_error_in_a_section_is_contained_too(self):
        from unittest.mock import patch

        from django.urls import NoReverseMatch

        with (
            patch(
                "leagues.templatetags.admin_quick_cancel.render_to_string",
                side_effect=NoReverseMatch("bad link"),
            ),
            self.assertLogs("leagues.templatetags.admin_quick_cancel", "ERROR"),
        ):
            html = self._home_page()
        # Quick cancel, enter stats and draft signups each fail on their own.
        self.assertEqual(html.count("dashboard-section-error"), 3)
        self.assertIn("Manage Schedule", html)

    def test_a_failing_draft_signups_section_is_contained(self):
        from unittest.mock import patch

        with (
            patch(
                "leagues.templatetags.admin_quick_cancel.signup_tools.season_label",
                side_effect=RuntimeError("unexpected data"),
            ),
            self.assertLogs("leagues.templatetags.admin_quick_cancel", "ERROR"),
        ):
            from leagues.models import DraftSession

            DraftSession.objects.create(
                season=Season.objects.create(year=2031, season_type=1),
                signups_open=True,
            )
            html = self._home_page()
        self.assertEqual(html.count("dashboard-section-error"), 1)
        self.assertIn("Wednesday Draft Signups", html)
        self.assertIn("Enter Stats", html)

    def test_healthy_page_has_no_error_notice(self):
        self._game(-2)
        self._game(2)
        self.assertNotIn("dashboard-section-error", self._home_page())


class DraftSignupsWidgetTest(TestCase):
    """The Wednesday Draft Signups section of the admin home page."""

    def setUp(self):
        from leagues.models import DraftSession

        self.DraftSession = DraftSession
        self.admin_user = User.objects.create_superuser("admin", "a@test.com", "pw")

    def _widget(self):
        from leagues.templatetags.admin_quick_cancel import draft_signups_widget

        return draft_signups_widget({"csrf_token": "testtoken"})

    def _session(self, season_type=1, year=2027, **kwargs):
        season = Season.objects.create(
            year=year, season_type=season_type, is_current_season=False
        )
        return self.DraftSession.objects.create(season=season, **kwargs)

    def _signup(self, session, email, position):
        from leagues.models import SeasonSignup

        return SeasonSignup.objects.create(
            season=session.season,
            first_name="Sam",
            last_name="Signup",
            email=email,
            primary_position=position,
            secondary_position=0,
        )

    def test_no_drafts_offers_to_open_signups(self):
        result = self._widget()
        self.assertEqual(result["state"], "offer")
        self.assertEqual(
            result["start_url"], reverse("admin:leagues_draftsession_start_signups")
        )

    def test_finalized_draft_offers_to_open_signups(self):
        self._session(
            state=self.DraftSession.STATE_COMPLETE,
            finalized_at=datetime.datetime(2027, 3, 1, tzinfo=datetime.timezone.utc),
        )
        self.assertEqual(self._widget()["state"], "offer")

    def test_open_signups_show_counts_and_links(self):
        session = self._session(signups_open=True)
        self._signup(session, "a@test.com", 2)
        self._signup(session, "b@test.com", 4)
        result = self._widget()
        self.assertEqual(result["state"], "open")
        self.assertEqual(result["season_label"], "Spring 2027")
        self.assertEqual(result["signup_count"], 2)
        self.assertEqual(result["goalie_count"], 1)
        self.assertEqual(
            result["close_url"],
            reverse("admin:leagues_draftsession_close_signups", args=[session.pk]),
        )
        self.assertIn(f"season__id__exact={session.season_id}", result["signups_url"])

    def test_open_signups_win_over_a_newer_closed_season(self):
        open_session = self._session(season_type=1, signups_open=True)
        self._session(season_type=3, signups_open=False)
        result = self._widget()
        self.assertEqual(result["state"], "open")
        self.assertIn(str(open_session.pk), result["close_url"])

    def test_closed_before_the_draft_offers_reopen(self):
        session = self._session(signups_open=False)
        result = self._widget()
        self.assertEqual(result["state"], "closed")
        self.assertEqual(
            result["open_url"],
            reverse("admin:leagues_draftsession_open_signups", args=[session.pk]),
        )

    def test_draft_under_way(self):
        self._session(signups_open=False, state=self.DraftSession.STATE_ACTIVE)
        self.assertEqual(self._widget()["state"], "drafting")

    def test_home_page_offer_button(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "Wednesday Draft Signups")
        self.assertContains(response, "Open signups for next season")

    def test_home_page_open_state_has_full_link_and_post_only_close(self):
        session = self._session(signups_open=True)
        self._signup(session, "a@test.com", 4)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "Spring 2027 signups are open.")
        self.assertContains(response, "1 player signed up")
        link = "http://testserver" + reverse("draft_signup", args=[session.season_id])
        self.assertContains(response, f'data-emails="{link}"')
        close_url = reverse(
            "admin:leagues_draftsession_close_signups", args=[session.pk]
        )
        self.assertContains(response, f'<form method="post" action="{close_url}">')
        self.assertNotContains(response, "dashboard-section-error")

    def _waiting(self, session, email, linked_player=None):
        signup = self._signup(session, email, 2)
        signup.is_approved = False
        signup.linked_player = linked_player
        signup.save()
        return signup

    def test_waiting_signups_are_listed_and_left_out_of_the_count(self):
        session = self._session(signups_open=True)
        self._signup(session, "a@test.com", 4)
        known = Player.objects.create(first_name="Sam", last_name="Signup")
        first = self._waiting(session, "w1@test.com")
        self._waiting(session, "w2@test.com", linked_player=known)
        result = self._widget()
        self.assertEqual(result["signup_count"], 1)
        self.assertEqual(result["goalie_count"], 1)
        self.assertEqual(result["waiting_count"], 2)
        self.assertEqual(result["waiting_more"], 0)
        self.assertEqual(
            [row["email"] for row in result["waiting"]], ["w1@test.com", "w2@test.com"]
        )
        self.assertIsNone(result["waiting"][0]["matched_player"])
        self.assertEqual(result["waiting"][1]["matched_player"], known)
        self.assertEqual(
            result["waiting"][0]["approve_url"],
            reverse("admin:leagues_seasonsignup_approve", args=[first.pk]),
        )

    def test_a_flood_of_waiting_signups_is_capped_on_the_home_page(self):
        from leagues.templatetags.admin_quick_cancel import WAITING_SIGNUPS_SHOWN

        session = self._session(signups_open=True)
        for i in range(WAITING_SIGNUPS_SHOWN + 3):
            self._waiting(session, f"w{i}@test.com")
        result = self._widget()
        self.assertEqual(len(result["waiting"]), WAITING_SIGNUPS_SHOWN)
        self.assertEqual(result["waiting_more"], 3)
        self.assertIn("is_approved__exact=0", result["waiting_url"])

    def test_home_page_shows_who_is_waiting_with_post_only_buttons(self):
        session = self._session(signups_open=True)
        signup = self._waiting(session, "w1@test.com")
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "1 new player to approve.")
        self.assertContains(response, "w1@test.com")
        self.assertContains(response, "No earlier record of this name or email.")
        for name in ("approve", "remove_waiting"):
            url = reverse(f"admin:leagues_seasonsignup_{name}", args=[signup.pk])
            self.assertContains(response, f'<form method="post" action="{url}">')
        self.assertNotContains(response, "dashboard-section-error")

    def test_nobody_waiting_shows_no_notice(self):
        self._session(signups_open=True)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:index"))
        self.assertNotContains(response, "to approve.")

    def test_home_page_hides_section_from_staff_who_cannot_manage_drafts(self):
        self._session(signups_open=True)
        staff = User.objects.create_user("helper", "h@test.com", "pw", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Wednesday Draft Signups")
