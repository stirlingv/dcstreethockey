"""Tests for admin actions and pages that had no tests: building the
Wednesday teams and rosters from a finished draft, swapping two draft picks,
and cancelling or restoring a single game from the admin home page."""

import datetime

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase
from django.urls import reverse

from leagues.models import (
    Division,
    DraftPick,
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


class AdminClientMixin:
    def log_in_superuser(self):
        self.admin = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="pw"
        )
        self.client.force_login(self.admin)

    def run_action(self, model, action, objects):
        url = reverse(f"admin:leagues_{model}_changelist")
        return self.client.post(
            url,
            {"action": action, "_selected_action": [o.pk for o in objects]},
            follow=True,
        )

    def messages_text(self, response):
        return [str(m) for m in response.context["messages"]]


class DraftFixtureMixin:
    def make_signup(self, season, first, last, primary=1, secondary=2, **kwargs):
        return SeasonSignup.objects.create(
            season=season,
            first_name=first,
            last_name=last,
            email=f"{first.lower()}@example.com",
            primary_position=primary,
            secondary_position=secondary,
            captain_interest=SeasonSignup.CAPTAIN_NO,
            **kwargs,
        )

    def make_pick(self, session, team, signup, round_number, pick_number=0):
        return DraftPick.objects.create(
            session=session,
            team=team,
            signup=signup,
            round_number=round_number,
            pick_number=pick_number,
        )


# ---------------------------------------------------------------------------
# DraftSession: "Create Django teams & rosters from completed draft"
# ---------------------------------------------------------------------------


class CreateRostersFromDraftActionTest(AdminClientMixin, DraftFixtureMixin, TestCase):
    def setUp(self):
        self.log_in_superuser()
        self.wednesday = Division.objects.create(division=3)
        self.season = Season.objects.create(year=2027, season_type=1)
        self.session = DraftSession.objects.create(
            season=self.season, state=DraftSession.STATE_COMPLETE, num_teams=2
        )
        # Team A: captain (linked player) and an unlinked newcomer who plays
        # goalie and nothing else.
        self.known = Player.objects.create(first_name="Known", last_name="Captain")
        cap_a = self.make_signup(
            self.season, "Known", "Captain", primary=1, linked_player=self.known
        )
        self.newbie = self.make_signup(
            self.season,
            "New",
            "Goalie",
            primary=SeasonSignup.POSITION_GOALIE,
            secondary=SeasonSignup.POSITION_ONE_THING,
        )
        self.team_a = DraftTeam.objects.create(
            session=self.session, captain=cap_a, team_name="Team A", draft_position=1
        )
        self.make_pick(self.session, self.team_a, cap_a, 1)
        self.make_pick(self.session, self.team_a, self.newbie, 2)
        # Team B: captain is a defender with a wing second position.
        cap_b = self.make_signup(self.season, "Bee", "Captain", primary=3, secondary=2)
        self.team_b = DraftTeam.objects.create(
            session=self.session, captain=cap_b, team_name="Team B", draft_position=2
        )
        self.make_pick(self.session, self.team_b, cap_b, 1, pick_number=1)

    def _run(self, session=None):
        return self.run_action(
            "draftsession", "create_rosters_from_draft", [session or self.session]
        )

    def test_creates_a_wednesday_team_per_draft_team(self):
        self._run()

        teams = Team.objects.filter(season=self.season)
        self.assertEqual(
            sorted(teams.values_list("team_name", flat=True)), ["Team A", "Team B"]
        )
        for team in teams:
            self.assertEqual(team.division, self.wednesday)
            self.assertTrue(team.is_active)

    def test_rosters_carry_positions_and_the_captain(self):
        self._run()

        team_a = Team.objects.get(team_name="Team A", season=self.season)
        captain = Roster.objects.get(team=team_a, player=self.known)
        self.assertTrue(captain.is_captain)
        self.assertEqual((captain.position1, captain.position2), (1, 2))

        team_b = Team.objects.get(team_name="Team B", season=self.season)
        defender = Roster.objects.get(team=team_b)
        self.assertEqual((defender.position1, defender.position2), (3, 2))
        self.assertTrue(defender.is_captain)

    def test_unlinked_signup_gets_a_new_player_and_a_link(self):
        response = self._run()

        player = Player.objects.get(first_name="New", last_name="Goalie")
        self.assertEqual(player.email, "new@example.com")
        self.newbie.refresh_from_db()
        self.assertEqual(self.newbie.linked_player, player)
        goalie = Roster.objects.get(player=player)
        self.assertEqual(goalie.position1, 4)
        self.assertIsNone(goalie.position2)
        self.assertTrue(goalie.is_primary_goalie)
        self.assertFalse(goalie.is_captain)
        # Team B's captain wasn't linked either, so two players are new.
        self.assertIn(
            "Done: 2 team(s) created, 2 new player(s) created, "
            "0 roster entries already existed.",
            self.messages_text(response),
        )

    def test_unlinked_signup_reuses_a_player_with_the_same_name(self):
        existing = Player.objects.create(first_name="new", last_name="goalie")

        self._run()

        self.newbie.refresh_from_db()
        self.assertEqual(self.newbie.linked_player, existing)
        self.assertEqual(Player.objects.filter(last_name__iexact="goalie").count(), 1)

    def test_running_twice_adds_no_duplicate_rosters(self):
        self._run()
        response = self._run()

        self.assertEqual(Team.objects.filter(season=self.season).count(), 2)
        self.assertEqual(Roster.objects.count(), 3)
        self.assertIn(
            "3 roster entries already existed.", self.messages_text(response)[0]
        )

    def test_incomplete_draft_is_skipped(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save()

        response = self._run()

        self.assertFalse(Team.objects.filter(season=self.season).exists())
        self.assertTrue(
            any("is not complete" in m for m in self.messages_text(response))
        )

    def test_missing_wednesday_division_stops_the_action(self):
        self.wednesday.delete()

        response = self._run()

        self.assertFalse(Team.objects.exists())
        self.assertIn(
            "Wednesday Draft League division not found.", self.messages_text(response)
        )


# ---------------------------------------------------------------------------
# DraftPick: "Swap players between two selected picks"
# ---------------------------------------------------------------------------


class SwapPicksActionTest(AdminClientMixin, DraftFixtureMixin, TestCase):
    def setUp(self):
        self.log_in_superuser()
        season = Season.objects.create(year=2027, season_type=1)
        self.session = DraftSession.objects.create(season=season, num_teams=2)
        cap_a = self.make_signup(season, "Ann", "Alpha")
        cap_b = self.make_signup(season, "Bo", "Beta")
        self.team_a = DraftTeam.objects.create(
            session=self.session, captain=cap_a, team_name="Alphas"
        )
        self.team_b = DraftTeam.objects.create(
            session=self.session, captain=cap_b, team_name="Betas"
        )
        self.pick_a = self.make_pick(
            self.session, self.team_a, self.make_signup(season, "Cal", "Cee"), 2
        )
        self.pick_b = self.make_pick(
            self.session, self.team_b, self.make_signup(season, "Dee", "Dee"), 2, 1
        )

    def test_swaps_teams_and_records_the_trade(self):
        response = self.run_action(
            "draftpick", "swap_picks", [self.pick_a, self.pick_b]
        )

        self.pick_a.refresh_from_db()
        self.pick_b.refresh_from_db()
        self.assertEqual(self.pick_a.team, self.team_b)
        self.assertEqual(self.pick_b.team, self.team_a)
        self.assertTrue(self.pick_a.traded and self.pick_b.traded)
        self.assertEqual(self.pick_a.trade_note, "Traded with Dee Dee (Betas)")
        self.assertEqual(self.pick_b.trade_note, "Traded with Cal Cee (Alphas)")
        self.assertTrue(
            any(m.startswith("Swapped:") for m in self.messages_text(response))
        )

    def test_needs_exactly_two_picks(self):
        response = self.run_action("draftpick", "swap_picks", [self.pick_a])

        self.pick_a.refresh_from_db()
        self.assertEqual(self.pick_a.team, self.team_a)
        self.assertIn("Select exactly 2 picks to swap.", self.messages_text(response))

    def test_refuses_picks_from_different_drafts(self):
        other_season = Season.objects.create(year=2026, season_type=1)
        other_session = DraftSession.objects.create(season=other_season)
        cap = self.make_signup(other_season, "Eve", "Echo")
        other_team = DraftTeam.objects.create(
            session=other_session, captain=cap, team_name="Echoes"
        )
        other_pick = self.make_pick(other_session, other_team, cap, 1)

        response = self.run_action("draftpick", "swap_picks", [self.pick_a, other_pick])

        self.pick_a.refresh_from_db()
        self.assertEqual(self.pick_a.team, self.team_a)
        self.assertFalse(self.pick_a.traded)
        self.assertIn(
            "Both picks must be from the same draft session.",
            self.messages_text(response),
        )


# ---------------------------------------------------------------------------
# Admin home: cancel or restore one game
# ---------------------------------------------------------------------------


class QuickCancelMatchupViewTest(AdminClientMixin, TestCase):
    def setUp(self):
        self.log_in_superuser()
        season = Season.objects.create(year=2027, season_type=1)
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
        return self.client.post(
            reverse("admin:leagues_matchup_quick_cancel", args=[matchup.pk]),
            follow=True,
        )

    def _refresh(self):
        for obj in (self.week, self.early, self.late):
            obj.refresh_from_db()

    def test_cancelling_one_game_leaves_the_night_on(self):
        response = self._toggle(self.early)

        self._refresh()
        self.assertTrue(self.early.is_cancelled)
        self.assertFalse(self.late.is_cancelled)
        self.assertFalse(self.week.is_cancelled)
        [message] = self.messages_text(response)
        self.assertTrue(message.startswith("Team 0"))
        self.assertTrue(message.endswith("at 06:00 PM has been cancelled."))

    def test_cancelling_every_game_cancels_the_week(self):
        self._toggle(self.early)
        self._toggle(self.late)

        self._refresh()
        self.assertTrue(self.week.is_cancelled)
        self.assertTrue(self.early.is_cancelled and self.late.is_cancelled)

    def test_toggling_again_restores_the_game(self):
        self._toggle(self.early)
        response = self._toggle(self.early)

        self._refresh()
        self.assertFalse(self.early.is_cancelled)
        [message] = self.messages_text(response)
        self.assertTrue(message.endswith("at 06:00 PM has been restored."))

    def test_get_changes_nothing(self):
        response = self.client.get(
            reverse("admin:leagues_matchup_quick_cancel", args=[self.early.pk])
        )

        self.assertRedirects(response, reverse("admin:index"))
        self.early.refresh_from_db()
        self.assertFalse(self.early.is_cancelled)

    def test_staff_without_the_quick_cancel_permission_is_refused(self):
        staff = User.objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)

        response = self.client.post(
            reverse("admin:leagues_matchup_quick_cancel", args=[self.early.pk])
        )

        self.assertEqual(response.status_code, 403)
        self.early.refresh_from_db()
        self.assertFalse(self.early.is_cancelled)

    def test_quick_cancel_operator_can_cancel(self):
        operator = User.objects.create_user("op", password="pw", is_staff=True)
        group = Group.objects.create(name="Operators")
        group.permissions.add(
            Permission.objects.get(
                content_type__app_label="leagues", codename="can_quick_cancel_games"
            )
        )
        operator.groups.add(group)
        self.client.force_login(operator)

        self._toggle(self.early)

        self.early.refresh_from_db()
        self.assertTrue(self.early.is_cancelled)
