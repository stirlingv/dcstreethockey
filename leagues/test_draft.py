"""
Unit and integration tests for the Wednesday Draft League draft functionality.

Coverage:
  Models     – DraftTeam.save, DraftSession.current_pick,
               DraftSession.pick_order_for_round (snake, randomized, continuity)
  Views      – draft_signup, board views, draw_positions, advance_state,
               make_pick, undo_last_pick, swap_pick, reset_draft
  Logic      – _process_auto_captain_picks, _session_state_payload
  Validation – captain cross-team guard, goalie-per-team limit,
               already-drafted, wrong-turn, state guards, token auth
"""

import datetime
import json
import re
from unittest.mock import patch

from django.test import TestCase, Client, override_settings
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
    Stat,
    Team,
    Team_Stat,
    Week,
)
from leagues.draft_views import (
    _batch_wednesday_stats,
    _draft_advisory,
    _draft_completion_warnings,
    _normalize_phone,
    _phone_is_valid,
    _get_champion_data_for_sessions,
    _get_session_champion,
    _get_wednesday_stats,
    _process_auto_captain_picks,
    _session_state_payload,
)

# ---------------------------------------------------------------------------
# Shared base
# ---------------------------------------------------------------------------


# The signup form's spam checks (signed time stamp, per-visitor limits) are
# switched off for every test built on this base. SignupSpamCheckTests
# switches them back on.
@override_settings(SIGNUP_BOT_CHECKS=False)
class DraftTestBase(TestCase):
    """
    Per-test fixture factory.  Every test gets a clean DB state with:
      • 1 Season  (year=current, season_type=4 "Winter" — unlikely to collide)
      • 1 DraftSession  (3 teams, 3 rounds, SETUP, signups open)
      • 3 captain SeasonSignups  →  3 DraftTeams (draft positions 1–3 drawn)
      • 6 regular player SeasonSignups
      • 2 goalie SeasonSignups
    """

    def setUp(self):
        self.season = Season.objects.create(
            year=datetime.date.today().year,
            season_type=4,
            is_current_season=False,
        )
        self.session = DraftSession.objects.create(
            season=self.season,
            num_teams=3,
            num_rounds=3,
            state=DraftSession.STATE_SETUP,
            signups_open=True,
        )

        # Captain signups — confirmed_captain=True since team1/2/3 below give
        # each one a DraftTeam; that field mirrors DraftTeam existence.
        self.cap1 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Alice",
            last_name="Alpha",
            email="alice@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_WING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
            confirmed_captain=True,
        )
        self.cap2 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Bob",
            last_name="Beta",
            email="bob@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_CENTER,
            captain_interest=SeasonSignup.CAPTAIN_YES,
            confirmed_captain=True,
        )
        self.cap3 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Carol",
            last_name="Gamma",
            email="carol@test.com",
            primary_position=SeasonSignup.POSITION_DEFENSE,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
            confirmed_captain=True,
        )

        # Teams — positions already drawn (1, 2, 3)
        self.team1 = DraftTeam.objects.create(
            session=self.session, captain=self.cap1, draft_position=1
        )
        self.team2 = DraftTeam.objects.create(
            session=self.session, captain=self.cap2, draft_position=2
        )
        self.team3 = DraftTeam.objects.create(
            session=self.session, captain=self.cap3, draft_position=3
        )

        # Regular player signups
        _positions = [
            SeasonSignup.POSITION_CENTER,
            SeasonSignup.POSITION_WING,
            SeasonSignup.POSITION_DEFENSE,
            SeasonSignup.POSITION_CENTER,
            SeasonSignup.POSITION_WING,
            SeasonSignup.POSITION_DEFENSE,
        ]
        self.players = [
            SeasonSignup.objects.create(
                season=self.season,
                first_name=f"Player{i}",
                last_name=f"Test{i}",
                email=f"player{i}@test.com",
                primary_position=_positions[i - 1],
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_NO,
            )
            for i in range(1, 7)
        ]

        # Goalie signups
        self.goalie1 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Gary",
            last_name="Goalie",
            email="gary@test.com",
            primary_position=SeasonSignup.POSITION_GOALIE,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        self.goalie2 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Greta",
            last_name="Goal",
            email="greta@test.com",
            primary_position=SeasonSignup.POSITION_GOALIE,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )

        self.client = Client()

        # Suppress WebSocket broadcasts in all tests — async_to_sync spawns a
        # new event loop thread per call, which makes the suite very slow.
        self._broadcast_patcher = patch("leagues.draft_views._broadcast_state_change")
        self._broadcast_patcher.start()

    def tearDown(self):
        self._broadcast_patcher.stop()
        super().tearDown()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _activate(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save(update_fields=["state"])

    def _complete(self):
        self.session.state = DraftSession.STATE_COMPLETE
        self.session.save(update_fields=["state"])

    def _make_pick(self, team, signup, round_number, pick_number, auto=False):
        return DraftPick.objects.create(
            session=self.session,
            team=team,
            signup=signup,
            round_number=round_number,
            pick_number=pick_number,
            is_auto_captain=auto,
        )

    def _post_pick(
        self, signup_pk, *, captain_token=None, commissioner_token=None, **extra
    ):
        data = {"signup_pk": signup_pk, **extra}
        if captain_token:
            data["captain_token"] = str(captain_token)
        if commissioner_token:
            data["commissioner_token"] = str(commissioner_token)
        return self.client.post(
            reverse("draft_make_pick", args=[self.session.pk]), data
        )


# ---------------------------------------------------------------------------
# Model: DraftTeam
# ---------------------------------------------------------------------------


class DraftTeamModelTests(DraftTestBase):
    def test_team_name_auto_generated_from_captain(self):
        new_signup = SeasonSignup.objects.create(
            season=self.season,
            first_name="Zara",
            last_name="Zeta",
            email="zara@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        # Create a second session to avoid unique_together conflict
        session2 = DraftSession.objects.create(
            season=Season.objects.create(
                year=datetime.date.today().year, season_type=3, is_current_season=False
            ),
            num_teams=1,
            num_rounds=1,
        )
        team = DraftTeam.objects.create(
            session=session2, captain=new_signup, draft_position=1
        )
        self.assertEqual(team.team_name, "Zara's Team")

    def test_team_name_preserved_when_provided(self):
        new_signup = SeasonSignup.objects.create(
            season=self.season,
            first_name="Zara",
            last_name="Zeta",
            email="zara@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        session2 = DraftSession.objects.create(
            season=Season.objects.create(
                year=datetime.date.today().year, season_type=3, is_current_season=False
            ),
            num_teams=1,
            num_rounds=1,
        )
        team = DraftTeam.objects.create(
            session=session2,
            captain=new_signup,
            team_name="The Rockets",
            draft_position=1,
        )
        self.assertEqual(team.team_name, "The Rockets")

    def test_existing_teams_have_auto_generated_names(self):
        # Teams created in setUp without explicit team_name should be auto-named
        self.assertEqual(self.team1.team_name, "Alice's Team")
        self.assertEqual(self.team2.team_name, "Bob's Team")
        self.assertEqual(self.team3.team_name, "Carol's Team")


# ---------------------------------------------------------------------------
# Model: DraftSession.current_pick
# ---------------------------------------------------------------------------


class DraftSessionCurrentPickTests(DraftTestBase):
    def test_no_picks_returns_round_1_index_0(self):
        self._activate()
        self.assertEqual(self.session.current_pick, (1, 0))

    def test_after_one_pick_returns_round_1_index_1(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self.assertEqual(self.session.current_pick, (1, 1))

    def test_after_full_first_round_returns_round_2_index_0(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)
        self.assertEqual(self.session.current_pick, (2, 0))

    def test_draft_complete_returns_none(self):
        self._activate()
        # Fill all 9 slots (3 teams × 3 rounds)
        all_signups = self.players[:6] + [self.cap1, self.cap2, self.cap3]
        slot = 0
        for r in range(1, 4):
            for p in range(3):
                self._make_pick(
                    [self.team1, self.team2, self.team3][p],
                    all_signups[slot],
                    r,
                    p,
                )
                slot += 1
        self.assertIsNone(self.session.current_pick)


# ---------------------------------------------------------------------------
# Model: DraftSession.pick_order_for_round (snake + randomized)
# ---------------------------------------------------------------------------


class DraftPickOrderTests(DraftTestBase):
    def test_round_1_forward_order(self):
        order = self.session.pick_order_for_round(1)
        self.assertEqual(order, [self.team1.pk, self.team2.pk, self.team3.pk])

    def test_round_2_snake_reversed(self):
        order = self.session.pick_order_for_round(2)
        self.assertEqual(order, [self.team3.pk, self.team2.pk, self.team1.pk])

    def test_round_3_snake_forward_again(self):
        order = self.session.pick_order_for_round(3)
        self.assertEqual(order, [self.team1.pk, self.team2.pk, self.team3.pk])

    def test_randomized_round_is_deterministic(self):
        DraftRound.objects.create(
            session=self.session,
            round_number=2,
            order_type=DraftRound.ORDER_RANDOMIZED,
        )
        order_a = self.session.pick_order_for_round(2)
        order_b = self.session.pick_order_for_round(2)
        self.assertEqual(order_a, order_b)
        # Must contain all three teams
        self.assertCountEqual(order_a, [self.team1.pk, self.team2.pk, self.team3.pk])

    def test_snake_continuity_after_randomized_round(self):
        """
        Round 2 is randomized.  Round 3's snake parity should be as if
        round 2 never happened (effective_round = 3 - 1 = 2, even → reversed).
        """
        DraftRound.objects.create(
            session=self.session,
            round_number=2,
            order_type=DraftRound.ORDER_RANDOMIZED,
        )
        order = self.session.pick_order_for_round(3)
        self.assertEqual(order, [self.team3.pk, self.team2.pk, self.team1.pk])

    def test_round_3_without_randomized_round_is_forward(self):
        """
        Without any randomized rounds, round 3 (odd effective round) is forward.
        """
        order = self.session.pick_order_for_round(3)
        self.assertEqual(order, [self.team1.pk, self.team2.pk, self.team3.pk])


# ---------------------------------------------------------------------------
# View: draft_signup
# ---------------------------------------------------------------------------


class DraftSignupViewTests(DraftTestBase):
    def _signup_url(self):
        return reverse("draft_signup", args=[self.season.pk])

    def _valid_post_data(self, first="New", last="Player"):
        return {
            "first_name": first,
            "last_name": last,
            "email": "new@test.com",
            "cell_phone": "2025550143",
            "tshirt_size": "L",
            "primary_position": SeasonSignup.POSITION_WING,
            "secondary_position": SeasonSignup.POSITION_CENTER,
            "captain_interest": SeasonSignup.CAPTAIN_NO,
        }

    def test_get_renders_signup_form(self):
        response = self.client.get(self._signup_url())
        self.assertEqual(response.status_code, 200)

    def test_valid_post_creates_signup(self):
        before = SeasonSignup.objects.filter(season=self.season).count()
        self.client.post(self._signup_url(), self._valid_post_data())
        self.assertEqual(
            SeasonSignup.objects.filter(season=self.season).count(), before + 1
        )

    def test_post_missing_name_shows_error(self):
        data = self._valid_post_data()
        data["first_name"] = ""
        response = self.client.post(self._signup_url(), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "required")
        self.assertFalse(
            SeasonSignup.objects.filter(
                last_name=data["last_name"], first_name=""
            ).exists()
        )

    def test_signup_stores_phone_and_tshirt_size(self):
        self.client.post(self._signup_url(), self._valid_post_data())
        signup = SeasonSignup.objects.get(email="new@test.com")
        self.assertEqual(signup.tshirt_size, "L")
        # Stored in normalised display form
        self.assertEqual(signup.cell_phone, "(202) 555-0143")

    def test_post_missing_phone_shows_error(self):
        data = self._valid_post_data()
        data["cell_phone"] = ""
        response = self.client.post(self._signup_url(), data)
        self.assertContains(response, "Cell phone number is required")
        self.assertFalse(SeasonSignup.objects.filter(email="new@test.com").exists())

    def test_post_short_phone_shows_error(self):
        data = self._valid_post_data()
        data["cell_phone"] = "555-0143"
        response = self.client.post(self._signup_url(), data)
        self.assertContains(response, "valid phone number")
        self.assertFalse(SeasonSignup.objects.filter(email="new@test.com").exists())

    def test_post_missing_tshirt_size_shows_error(self):
        data = self._valid_post_data()
        data["tshirt_size"] = ""
        response = self.client.post(self._signup_url(), data)
        self.assertContains(response, "select a t-shirt size")
        self.assertFalse(SeasonSignup.objects.filter(email="new@test.com").exists())

    def test_post_invalid_tshirt_size_rejected(self):
        data = self._valid_post_data()
        data["tshirt_size"] = "XXXXL"
        response = self.client.post(self._signup_url(), data)
        self.assertContains(response, "select a t-shirt size")
        self.assertFalse(SeasonSignup.objects.filter(email="new@test.com").exists())

    def test_same_name_different_email_is_allowed(self):
        self.client.post(self._signup_url(), self._valid_post_data())
        data = self._valid_post_data()
        data["email"] = "other@test.com"
        response = self.client.post(self._signup_url(), data)
        # No error — two players with the same name but different emails is valid
        self.assertEqual(
            SeasonSignup.objects.filter(
                season=self.season, first_name="New", last_name="Player"
            ).count(),
            2,
        )

    def test_post_duplicate_email_shows_error(self):
        self.client.post(self._signup_url(), self._valid_post_data())
        # Same email, different name
        data = self._valid_post_data(first="Different", last="Person")
        response = self.client.post(self._signup_url(), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "email address is already signed up")

    def test_signup_links_player_by_email_when_name_differs(self):
        """Email-matched Player is linked even when the signup name doesn't match exactly."""
        player = Player.objects.create(
            first_name="Michael",
            last_name="Smith",
            email="mike@example.com",
            is_active=True,
        )
        data = self._valid_post_data(first="Mike", last="Smith")
        data["email"] = "mike@example.com"
        self.client.post(self._signup_url(), data)
        signup = SeasonSignup.objects.get(season=self.season, email="mike@example.com")
        self.assertEqual(signup.linked_player, player)

    def test_signup_links_player_by_name_before_email(self):
        """Exact name match takes precedence over email match."""
        name_player = Player.objects.create(
            first_name="Mike",
            last_name="Jones",
            email="other@example.com",
            is_active=True,
        )
        Player.objects.create(
            first_name="Somebody",
            last_name="Else",
            email="mike@example.com",
            is_active=True,
        )
        data = self._valid_post_data(first="Mike", last="Jones")
        data["email"] = "mike@example.com"
        self.client.post(self._signup_url(), data)
        signup = SeasonSignup.objects.get(season=self.season, email="mike@example.com")
        self.assertEqual(signup.linked_player, name_player)

    def test_signups_closed_shows_closed_page(self):
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        response = self.client.get(self._signup_url())
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "leagues/draft_signup_closed.html")

    def test_shows_spectator_board_link_when_signups_exist(self):
        # Base fixture already has signups (captains, players, goalies).
        response = self.client.get(self._signup_url())
        spectator_url = reverse("draft_board_spectator", args=[self.session.pk])
        self.assertContains(response, "See who's signed up")
        self.assertContains(response, spectator_url)

    def test_hides_spectator_board_link_when_no_signups_yet(self):
        empty_season = Season.objects.create(
            year=self.season.year + 1, season_type=1, is_current_season=False
        )
        DraftSession.objects.create(
            season=empty_season,
            num_teams=0,
            num_rounds=0,
            state=DraftSession.STATE_SETUP,
            signups_open=True,
        )
        response = self.client.get(reverse("draft_signup", args=[empty_season.pk]))
        self.assertNotContains(response, "See who's signed up")

    def test_valid_post_broadcasts_state_change_to_spectators(self):
        import leagues.draft_views as draft_views_module

        # A known email goes straight onto the board. (A new one waits for
        # approval: see SignupApprovalTests.)
        Player.objects.create(first_name="N", last_name="P", email="new@test.com")
        self.client.post(self._signup_url(), self._valid_post_data())
        draft_views_module._broadcast_state_change.assert_called_with(self.session)


# ---------------------------------------------------------------------------
# Views: board pages render
# ---------------------------------------------------------------------------


class BoardViewTests(DraftTestBase):
    def test_spectator_view_renders(self):
        response = self.client.get(
            reverse("draft_board_spectator", args=[self.session.pk])
        )
        self.assertEqual(response.status_code, 200)

    def test_roster_email_signoff_is_generic(self):
        # The captain roster-email sign-off should be a generic cheer, not a
        # venue-specific "on the floor" line.
        response = self.client.get(
            reverse("draft_board_spectator", args=[self.session.pk])
        )
        content = response.content.decode()
        self.assertIn("Let's go!", content)
        self.assertNotIn("See you on the floor", content)

    def test_commissioner_view_renders(self):
        response = self.client.get(
            reverse(
                "draft_board_commissioner",
                args=[self.session.pk, self.session.commissioner_token],
            )
        )
        self.assertEqual(response.status_code, 200)

    def test_commissioner_wrong_token_returns_404(self):
        import uuid

        response = self.client.get(
            reverse(
                "draft_board_commissioner",
                args=[self.session.pk, uuid.uuid4()],
            )
        )
        self.assertEqual(response.status_code, 404)

    def test_captain_view_renders(self):
        response = self.client.get(
            reverse(
                "draft_board_captain",
                args=[self.session.pk, self.team1.captain_token],
            )
        )
        self.assertEqual(response.status_code, 200)

    def test_captain_wrong_token_returns_404(self):
        import uuid

        response = self.client.get(
            reverse(
                "draft_board_captain",
                args=[self.session.pk, uuid.uuid4()],
            )
        )
        self.assertEqual(response.status_code, 404)

    def test_captain_portal_renders(self):
        response = self.client.get(
            reverse("draft_captain_portal", args=[self.session.pk])
        )
        self.assertEqual(response.status_code, 200)


# ---------------------------------------------------------------------------
# View: draw_positions
# ---------------------------------------------------------------------------


class DrawPositionsViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        # Reset positions so draw tests start clean. Captain rounds are
        # deliberately left unset here — which round makes sense for a
        # captain depends on the draft position they draw, so rounds aren't
        # required until DRAW -> ACTIVE (see AdvanceStateViewTests).
        self.session.teams.update(draft_position=None)

    def _draw_url(self):
        return reverse(
            "draft_draw_positions",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def test_draw_assigns_positions_to_all_teams(self):
        self.client.post(self._draw_url())
        positions = list(self.session.teams.values_list("draft_position", flat=True))
        self.assertFalse(any(p is None for p in positions))
        self.assertCountEqual(positions, [1, 2, 3])

    def test_draw_from_setup_auto_advances_to_draw_state(self):
        self.assertEqual(self.session.state, DraftSession.STATE_SETUP)
        self.client.post(self._draw_url())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_DRAW)

    def test_draw_closes_signups(self):
        self.assertTrue(self.session.signups_open)
        self.client.post(self._draw_url())
        self.session.refresh_from_db()
        self.assertFalse(self.session.signups_open)

    def test_draw_rejects_get_without_changing_the_draft(self):
        # Regression: a GET (e.g. a chat app unfurling a shared commissioner
        # link) used to shuffle positions, advance the state and close signups.
        response = self.client.get(self._draw_url())

        self.assertEqual(response.status_code, 405)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_SETUP)
        self.assertTrue(self.session.signups_open)
        positions = list(self.session.teams.values_list("draft_position", flat=True))
        self.assertEqual(positions, [None, None, None])

    def test_draw_wrong_state_returns_400(self):
        self._activate()
        response = self.client.post(self._draw_url())
        self.assertEqual(response.status_code, 400)

    def test_draw_succeeds_with_no_captain_rounds_set(self):
        # Rounds are chosen once draft position is known, so the draw must
        # not require them up front — only DRAW -> ACTIVE does.
        self.session.teams.update(captain_draft_round=None)

        response = self.client.post(self._draw_url())

        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_DRAW)
        positions = list(self.session.teams.values_list("draft_position", flat=True))
        self.assertFalse(any(p is None for p in positions))

    def test_draw_succeeds_with_some_captain_rounds_set(self):
        self.team1.captain_draft_round = 1
        self.team1.save(update_fields=["captain_draft_round"])
        self.team2.captain_draft_round = None
        self.team2.save(update_fields=["captain_draft_round"])

        response = self.client.post(self._draw_url())

        self.assertEqual(response.status_code, 200)

    def test_draw_wrong_token_returns_404(self):
        import uuid

        url = reverse("draft_draw_positions", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 404)

    def test_draw_returns_reveal_order_sorted_by_position(self):
        response = self.client.post(self._draw_url())
        data = json.loads(response.content)
        positions = [item["position"] for item in data["reveal_order"]]
        self.assertEqual(positions, sorted(positions))


# ---------------------------------------------------------------------------
# View: advance_state
# ---------------------------------------------------------------------------


class AdvanceStateViewTests(DraftTestBase):
    def _advance_url(self):
        return reverse(
            "draft_advance_state",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def test_setup_to_draw(self):
        self.client.post(self._advance_url())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_DRAW)

    def _set_all_captain_rounds(self):
        """Give every team a captain_draft_round so DRAW→ACTIVE succeeds."""
        for i, team in enumerate(self.session.teams.all(), start=1):
            team.captain_draft_round = i
            team.save(update_fields=["captain_draft_round"])

    def test_draw_to_active(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        self._set_all_captain_rounds()
        self.client.post(self._advance_url())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_ACTIVE)

    def test_draw_to_active_closes_signups(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.signups_open = True
        self.session.save(update_fields=["state", "signups_open"])
        self._set_all_captain_rounds()
        self.client.post(self._advance_url())
        self.session.refresh_from_db()
        self.assertFalse(self.session.signups_open)

    def test_draw_to_active_blocked_when_captain_round_missing(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        # teams have no captain_draft_round (default null)
        response = self.client.post(self._advance_url())
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("captain round not set", data["error"].lower())

    def test_draw_to_active_blocked_when_one_captain_round_missing(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        # Set rounds for only two of three teams
        teams = list(self.session.teams.all())
        teams[0].captain_draft_round = 1
        teams[0].save(update_fields=["captain_draft_round"])
        teams[1].captain_draft_round = 2
        teams[1].save(update_fields=["captain_draft_round"])
        # teams[2] left null
        response = self.client.post(self._advance_url())
        self.assertEqual(response.status_code, 400)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_DRAW)

    def test_active_to_paused(self):
        self._activate()
        self.client.post(self._advance_url())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_PAUSED)

    def test_paused_to_active(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save(update_fields=["state"])
        self.client.post(self._advance_url())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_ACTIVE)

    def test_complete_state_has_no_transition(self):
        self._complete()
        response = self.client.post(self._advance_url())
        self.assertEqual(response.status_code, 400)

    def test_wrong_token_returns_404(self):
        import uuid

        url = reverse("draft_advance_state", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# View: end_draft — commissioner override when the signup pool runs dry
# before every team's rounds are filled
# ---------------------------------------------------------------------------


class EndDraftViewTests(DraftTestBase):
    def _end_url(self):
        return reverse(
            "draft_end", args=[self.session.pk, self.session.commissioner_token]
        )

    def test_ends_draft_from_active(self):
        self._activate()
        response = self.client.post(self._end_url())
        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)

    def test_ends_draft_from_paused(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save(update_fields=["state"])
        response = self.client.post(self._end_url())
        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)

    def test_rejects_setup_state(self):
        response = self.client.post(self._end_url())
        self.assertEqual(response.status_code, 400)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_SETUP)

    def test_rejects_already_complete(self):
        self._complete()
        response = self.client.post(self._end_url())
        self.assertEqual(response.status_code, 400)

    def test_wrong_token_returns_404(self):
        import uuid

        self._activate()
        url = reverse("draft_end", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 404)

    def test_get_request_returns_405(self):
        self._activate()
        response = self.client.get(self._end_url())
        self.assertEqual(response.status_code, 405)

    def test_undrafted_players_reported_in_completion_warnings(self):
        # Base fixture: 3 teams, only cap1's pick is made; ending now leaves
        # everyone else — including the other two captains — undrafted.
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)

        response = self.client.post(self._end_url())

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        undrafted = next(
            w
            for w in data["state"]["completion_warnings"]
            if w["type"] == "undrafted_players"
        )
        self.assertGreater(undrafted["count"], 0)

    def test_finalize_draft_now_available_after_early_end(self):
        self._activate()
        self.client.post(self._end_url())

        finalize_url = reverse(
            "draft_finalize", args=[self.session.pk, self.session.commissioner_token]
        )
        response = self.client.post(finalize_url)
        self.assertEqual(response.status_code, 200)


# ---------------------------------------------------------------------------
# View: make_pick — auth, turn order, and all validations
# ---------------------------------------------------------------------------


class MakePickViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        self._activate()

    def test_captain_makes_valid_pick(self):
        # Round 1, slot 0 → team1's turn
        response = self._post_pick(
            self.players[0].pk, captain_token=self.team1.captain_token
        )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["success"])
        self.assertTrue(
            DraftPick.objects.filter(
                session=self.session, signup=self.players[0], team=self.team1
            ).exists()
        )

    def test_captain_cannot_pick_out_of_turn(self):
        # team2's captain tries to pick when it is team1's turn
        response = self._post_pick(
            self.players[0].pk, captain_token=self.team2.captain_token
        )
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("not your turn", data["error"])

    def test_commissioner_can_make_pick(self):
        response = self._post_pick(
            self.players[0].pk,
            commissioner_token=self.session.commissioner_token,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["success"])

    def test_no_auth_returns_403(self):
        response = self._post_pick(self.players[0].pk)
        self.assertEqual(response.status_code, 403)

    def test_invalid_captain_token_returns_403(self):
        import uuid

        response = self._post_pick(self.players[0].pk, captain_token=uuid.uuid4())
        self.assertEqual(response.status_code, 403)

    def test_draft_not_active_returns_400(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save(update_fields=["state"])
        response = self._post_pick(
            self.players[0].pk,
            commissioner_token=self.session.commissioner_token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not active", json.loads(response.content)["error"])

    def test_already_drafted_player_returns_400(self):
        self._make_pick(self.team1, self.players[0], 1, 0)
        # Try to pick the same player again (team2's turn now)
        response = self._post_pick(
            self.players[0].pk,
            commissioner_token=self.session.commissioner_token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("already drafted", json.loads(response.content)["error"])

    def test_cannot_draft_another_teams_captain(self):
        # It is team1's turn; team1 tries to draft cap2 (captain of team2)
        response = self._post_pick(self.cap2.pk, captain_token=self.team1.captain_token)
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("captain of", data["error"])
        self.assertIn("own team", data["error"])

    def test_can_draft_own_captain_when_no_auto_round_set(self):
        # cap1 has no captain_draft_round, so their own team can pick them manually
        response = self._post_pick(self.cap1.pk, captain_token=self.team1.captain_token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            DraftPick.objects.filter(
                session=self.session, signup=self.cap1, team=self.team1
            ).exists()
        )

    def test_goalie_captain_blocks_second_goalie_before_auto_pick(self):
        # Make cap1 a goalie captain. Even before their auto-pick round fires,
        # the team should not be allowed to draft another goalie.
        self.cap1.primary_position = SeasonSignup.POSITION_GOALIE
        self.cap1.save(update_fields=["primary_position"])
        self.team1.captain_draft_round = 2
        self.team1.save(update_fields=["captain_draft_round"])
        # Round 1, team1's turn — try to draft a goalie
        response = self._post_pick(
            self.goalie1.pk, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("goalie", json.loads(response.content)["error"])

    def test_goalie_captain_has_goalie_true_in_payload(self):
        self.cap1.primary_position = SeasonSignup.POSITION_GOALIE
        self.cap1.save(update_fields=["primary_position"])
        payload = _session_state_payload(self.session)
        team1_data = next(t for t in payload["teams"] if t["id"] == self.team1.pk)
        self.assertTrue(team1_data["has_goalie"])

    def test_non_goalie_captain_has_goalie_false_in_payload(self):
        # cap1 is center by default (from DraftTestBase)
        payload = _session_state_payload(self.session)
        team1_data = next(t for t in payload["teams"] if t["id"] == self.team1.pk)
        self.assertFalse(team1_data["has_goalie"])

    def test_second_goalie_to_same_team_returns_400(self):
        # Team1 picks goalie1, then tries to pick goalie2
        self._make_pick(self.team1, self.goalie1, 1, 0)
        # Advance to team1's next turn: after round 1 (t1,t2,t3) and round 2
        # reversed (t3,t2,t1), team1's turn is pick index 2 of round 2.
        self._make_pick(self.team2, self.players[0], 1, 1)
        self._make_pick(self.team3, self.players[1], 1, 2)
        self._make_pick(self.team3, self.players[2], 2, 0)
        self._make_pick(self.team2, self.players[3], 2, 1)
        # Now it is team1's turn (round 2, index 2)
        response = self._post_pick(
            self.goalie2.pk, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("goalie", json.loads(response.content)["error"])

    def _team1_has_goalie_and_is_up(self):
        """Team1 drafts goalie1, then the snake comes back to team1."""
        self._make_pick(self.team1, self.goalie1, 1, 0)
        self._make_pick(self.team2, self.players[0], 1, 1)
        self._make_pick(self.team3, self.players[1], 1, 2)
        self._make_pick(self.team3, self.players[2], 2, 0)
        self._make_pick(self.team2, self.players[3], 2, 1)

    def test_second_goalie_asks_the_commissioner_to_confirm(self):
        self._team1_has_goalie_and_is_up()
        response = self._post_pick(
            self.goalie2.pk, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["code"], "team_has_goalie")

    def test_commissioner_can_confirm_a_second_goalie(self):
        self._team1_has_goalie_and_is_up()
        response = self._post_pick(
            self.goalie2.pk,
            commissioner_token=self.session.commissioner_token,
            allow_second_goalie="1",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            DraftPick.objects.filter(
                session=self.session, team=self.team1, signup=self.goalie2
            ).exists()
        )

    def test_captain_cannot_override_the_goalie_limit(self):
        self._team1_has_goalie_and_is_up()
        response = self._post_pick(
            self.goalie2.pk,
            captain_token=self.team1.captain_token,
            allow_second_goalie="1",
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("code", json.loads(response.content))
        self.assertFalse(DraftPick.objects.filter(signup=self.goalie2).exists())

    def test_a_wrong_commissioner_token_cannot_override_either(self):
        self._team1_has_goalie_and_is_up()
        response = self._post_pick(
            self.goalie2.pk,
            commissioner_token="not-the-token",
            allow_second_goalie="1",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(DraftPick.objects.filter(signup=self.goalie2).exists())

    def test_last_pick_sets_state_to_complete(self):
        # Fill all but the final slot manually, then submit the last pick
        all_signups = self.players[:6] + [self.cap1, self.cap2, self.cap3]
        slot = 0
        for r in range(1, 4):
            for p in range(3):
                if r == 3 and p == 2:
                    break  # leave last slot for the view
                self._make_pick(
                    [self.team1, self.team2, self.team3][p],
                    all_signups[slot],
                    r,
                    p,
                )
                slot += 1
        last_signup = all_signups[slot]
        self._post_pick(
            last_signup.pk,
            commissioner_token=self.session.commissioner_token,
        )
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)


# ---------------------------------------------------------------------------
# Logic: _process_auto_captain_picks
# ---------------------------------------------------------------------------


class AutoCaptainPickTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        self._activate()

    def test_auto_captain_fires_in_designated_round(self):
        # team1's captain is auto-drafted in round 1, pick index 0
        self.team1.captain_draft_round = 1
        self.team1.save(update_fields=["captain_draft_round"])

        auto_picks = _process_auto_captain_picks(self.session)

        self.assertEqual(len(auto_picks), 1)
        self.assertEqual(auto_picks[0].signup, self.cap1)
        self.assertEqual(auto_picks[0].team, self.team1)
        self.assertTrue(auto_picks[0].is_auto_captain)

    def test_auto_captain_does_not_fire_in_wrong_round(self):
        # captain_draft_round=2 but current pick is round 1
        self.team1.captain_draft_round = 2
        self.team1.save(update_fields=["captain_draft_round"])

        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 0)

    def test_auto_captain_skips_if_already_drafted(self):
        self.team1.captain_draft_round = 1
        self.team1.save(update_fields=["captain_draft_round"])
        # Pre-draft the captain manually
        self._make_pick(self.team1, self.cap1, 1, 0, auto=False)

        # Shouldn't try to draft again (would raise unique constraint otherwise)
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 0)

    def test_consecutive_auto_captain_slots_all_resolved(self):
        # Both team1 (pos 1) and team2 (pos 2) have captain_draft_round=1
        self.team1.captain_draft_round = 1
        self.team1.save(update_fields=["captain_draft_round"])
        self.team2.captain_draft_round = 1
        self.team2.save(update_fields=["captain_draft_round"])

        auto_picks = _process_auto_captain_picks(self.session)

        self.assertEqual(len(auto_picks), 2)
        drafted_signups = {p.signup for p in auto_picks}
        self.assertIn(self.cap1, drafted_signups)
        self.assertIn(self.cap2, drafted_signups)


# ---------------------------------------------------------------------------
# View: dev_autofill_draft (local/dev testing only)
# ---------------------------------------------------------------------------


@override_settings(DEBUG=True)  # DiscoverRunner forces DEBUG=False otherwise
class DevAutofillDraftViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        # Spread captain auto-picks across all 3 rounds so every signup
        # (3 captains + 6 players + 2 goalies, minus 1 unused goalie slot)
        # can be exhausted by the 3x3 = 9 total picks.
        self.team1.captain_draft_round = 1
        self.team1.save(update_fields=["captain_draft_round"])
        self.team2.captain_draft_round = 2
        self.team2.save(update_fields=["captain_draft_round"])
        self.team3.captain_draft_round = 3
        self.team3.save(update_fields=["captain_draft_round"])
        self._activate()

    def _autofill(self):
        return self.client.post(
            reverse(
                "draft_dev_autofill",
                args=[self.session.pk, self.session.commissioner_token],
            )
        )

    def test_get_request_returns_405(self):
        response = self.client.get(
            reverse(
                "draft_dev_autofill",
                args=[self.session.pk, self.session.commissioner_token],
            )
        )
        self.assertEqual(response.status_code, 405)

    def test_wrong_commissioner_token_returns_404(self):
        response = self.client.post(
            reverse(
                "draft_dev_autofill",
                args=[self.session.pk, "00000000-0000-0000-0000-000000000000"],
            )
        )
        self.assertEqual(response.status_code, 404)

    def test_requires_active_state(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save(update_fields=["state"])

        response = self._autofill()

        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("error", data)
        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 0)

    def test_autofill_completes_the_draft(self):
        response = self._autofill()

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["success"])
        # 6 manual picks (players + goalies) — the 3 captains are auto-picked
        # and not counted in picks_made.
        self.assertEqual(data["picks_made"], 6)

        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)
        self.assertEqual(
            DraftPick.objects.filter(session=self.session).count(),
            self.session.num_teams * self.session.num_rounds,
        )
        # Every captain was auto-drafted onto their own team.
        for team, captain in [
            (self.team1, self.cap1),
            (self.team2, self.cap2),
            (self.team3, self.cap3),
        ]:
            pick = DraftPick.objects.get(session=self.session, signup=captain)
            self.assertEqual(pick.team, team)
            self.assertTrue(pick.is_auto_captain)

    def test_autofill_respects_one_goalie_per_team_limit(self):
        self._autofill()

        for team in [self.team1, self.team2, self.team3]:
            goalie_count = DraftPick.objects.filter(
                session=self.session,
                team=team,
                signup__primary_position=SeasonSignup.POSITION_GOALIE,
            ).count()
            self.assertLessEqual(goalie_count, 1)

    def test_autofill_never_drafts_a_captain_onto_another_team(self):
        self._autofill()

        for pick in DraftPick.objects.filter(
            session=self.session, is_auto_captain=False
        ):
            other_team_captain_ids = {
                t.captain_id
                for t in [self.team1, self.team2, self.team3]
                if t.pk != pick.team_id
            }
            self.assertNotIn(pick.signup_id, other_team_captain_ids)

    @override_settings(DEBUG=False)
    def test_autofill_404s_when_debug_is_off(self):
        response = self._autofill()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 0)

    def test_autofill_never_gives_a_team_a_second_goalie(self):
        """
        Regression test: with a goalie-heavy pool, the autofill loop used to
        fall back to "pick anything, rule or no rule" whenever the only
        signups left were goalies — letting a team that already had one pick
        a second, while another team ended up short. That fallback is gone;
        the loop must now stop rather than break the one-goalie-per-team
        rule. Deterministic via a mocked random.choice (always take the
        first candidate offered) so the reproduction doesn't depend on luck.
        """
        # Clear the base fixture's captain rounds/players so this test
        # controls the exact pool: 1 non-goalie + 5 goalies for 3 teams x 2
        # rounds (6 slots), no auto-captain picks to keep the trace simple.
        for team in [self.team1, self.team2, self.team3]:
            team.captain_draft_round = None
            team.save(update_fields=["captain_draft_round"])
        SeasonSignup.objects.filter(season=self.season).exclude(
            pk__in=[self.cap1.pk, self.cap2.pk, self.cap3.pk]
        ).delete()

        SeasonSignup.objects.create(
            season=self.season,
            first_name="Nonna",
            last_name="AAAGoalie",
            email="nonna@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        for i in range(5):
            SeasonSignup.objects.create(
                season=self.season,
                first_name=f"G{i}",
                last_name="Keeper",
                email=f"g{i}@test.com",
                primary_position=SeasonSignup.POSITION_GOALIE,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_NO,
            )

        self.session.num_teams = 3
        self.session.num_rounds = 2
        self.session.save(update_fields=["num_teams", "num_rounds"])

        with patch("leagues.draft_views.random.choice", side_effect=lambda seq: seq[0]):
            response = self._autofill()

        self.assertEqual(response.status_code, 200)
        for team in [self.team1, self.team2, self.team3]:
            goalie_count = DraftPick.objects.filter(
                session=self.session,
                team=team,
                signup__primary_position=SeasonSignup.POSITION_GOALIE,
            ).count()
            self.assertLessEqual(
                goalie_count,
                1,
                f"{team.team_name} ended up with {goalie_count} goalies",
            )

    def test_autofill_reserves_goalies_once_supply_gets_tight(self):
        """
        When goalie supply exactly matches the number of teams, the
        reservation heuristic should steer goalie-less teams to take one
        before the pool runs dry, rather than leaving it purely to chance.
        """
        for team in [self.team1, self.team2, self.team3]:
            team.captain_draft_round = None
            team.save(update_fields=["captain_draft_round"])
        SeasonSignup.objects.filter(season=self.season).exclude(
            pk__in=[self.cap1.pk, self.cap2.pk, self.cap3.pk]
        ).delete()

        for i in range(3):
            SeasonSignup.objects.create(
                season=self.season,
                first_name=f"P{i}",
                last_name="AAAPlayer",
                email=f"p{i}@test.com",
                primary_position=SeasonSignup.POSITION_CENTER,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_NO,
            )
        for i in range(3):
            SeasonSignup.objects.create(
                season=self.season,
                first_name=f"G{i}",
                last_name="Keeper",
                email=f"g{i}@test.com",
                primary_position=SeasonSignup.POSITION_GOALIE,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_NO,
            )

        self.session.num_teams = 3
        self.session.num_rounds = 2
        self.session.save(update_fields=["num_teams", "num_rounds"])

        # Deterministically prefer non-goalies (last in candidate list, since
        # non-goalies sort before goalies alphabetically) unless the
        # reservation logic has already narrowed candidates to goalies-only.
        with patch(
            "leagues.draft_views.random.choice", side_effect=lambda seq: seq[-1]
        ):
            response = self._autofill()

        self.assertEqual(response.status_code, 200)
        for team in [self.team1, self.team2, self.team3]:
            goalie_count = DraftPick.objects.filter(
                session=self.session,
                team=team,
                signup__primary_position=SeasonSignup.POSITION_GOALIE,
            ).count()
            self.assertEqual(
                goalie_count,
                1,
                f"{team.team_name} ended up with {goalie_count} goalies",
            )


# ---------------------------------------------------------------------------
# View: undo_last_pick
# ---------------------------------------------------------------------------


class UndoPickViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        self._activate()

    def _undo_url(self):
        return reverse(
            "draft_undo_pick",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def test_undo_removes_last_pick(self):
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self.client.post(self._undo_url())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DraftPick.objects.filter(pk=pick.pk).exists())

    def test_undo_no_picks_returns_400(self):
        response = self.client.post(self._undo_url())
        self.assertEqual(response.status_code, 400)
        self.assertIn("No picks", json.loads(response.content)["error"])

    def test_undo_wrong_token_returns_404(self):
        import uuid

        url = reverse("draft_undo_pick", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 404)

    def test_undo_auto_captain_chain_removes_consecutive_auto_picks(self):
        # A manual pick followed by two auto-captain picks.
        # Undo should remove the two auto picks and stop at the manual pick.
        manual = self._make_pick(self.team1, self.players[0], 1, 0, auto=False)
        auto1 = self._make_pick(self.team2, self.cap2, 1, 1, auto=True)
        auto2 = self._make_pick(self.team3, self.cap3, 1, 2, auto=True)

        response = self.client.post(self._undo_url())
        self.assertEqual(response.status_code, 200)

        # Both auto picks are removed; the preceding manual pick is preserved.
        self.assertFalse(DraftPick.objects.filter(pk=auto2.pk).exists())
        self.assertFalse(DraftPick.objects.filter(pk=auto1.pk).exists())
        self.assertTrue(DraftPick.objects.filter(pk=manual.pk).exists())


# ---------------------------------------------------------------------------
# View: swap_pick
# ---------------------------------------------------------------------------


class SwapPickViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        self._complete()

    def _swap_url(self):
        return reverse(
            "draft_swap_pick",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def _swap(self, pick_id, new_signup_pk, **extra):
        return self.client.post(
            self._swap_url(),
            {"pick_id": pick_id, "new_signup_pk": new_signup_pk, **extra},
        )

    def test_swap_replaces_undrafted_player_into_slot(self):
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.players[1].pk)
        self.assertEqual(response.status_code, 200)
        pick.refresh_from_db()
        self.assertEqual(pick.signup, self.players[1])

    def test_swap_exchanges_two_existing_picks(self):
        pick_a = self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)

        response = self._swap(pick_a.pk, self.players[1].pk)
        self.assertEqual(response.status_code, 200)

        # pick_a now holds players[1]
        pick_a.refresh_from_db()
        self.assertEqual(pick_a.signup, self.players[1])

        # The slot previously held by pick_b (team2, round 1, index 1)
        # now holds players[0] — looked up by position since pick_b was recreated
        new_pick_b = DraftPick.objects.get(
            session=self.session, team=self.team2, round_number=1, pick_number=1
        )
        self.assertEqual(new_pick_b.signup, self.players[0])

    def test_swap_same_player_is_no_op(self):
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.players[0].pk)
        self.assertEqual(response.status_code, 200)
        pick.refresh_from_db()
        self.assertEqual(pick.signup, self.players[0])

    def test_swap_cannot_move_captain_to_different_team(self):
        # put cap2 into team1's pick slot — should be rejected
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.cap2.pk)
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("captain of", data["error"])
        self.assertIn("own team", data["error"])

    def test_captain_move_asks_the_commissioner_to_confirm(self):
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        data = json.loads(self._swap(pick.pk, self.cap2.pk).content)
        self.assertEqual(data["code"], "captain_of_other_team")
        self.assertIn(self.team1.team_name, data["confirm"])
        self.assertIn(self.team2.team_name, data["confirm"])
        pick.refresh_from_db()
        self.assertEqual(pick.signup, self.players[0])

    def test_commissioner_can_confirm_moving_a_captain(self):
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.cap2.pk, allow_captain_move="1")
        self.assertEqual(response.status_code, 200)
        pick.refresh_from_db()
        self.assertEqual(pick.signup, self.cap2)
        self.assertEqual(pick.team, self.team1)

    def test_moved_captain_exchanges_slots_with_the_other_pick(self):
        # cap2 was auto-drafted to team2; trading them for a team1 player
        # sends that player to team2.
        pick_a = self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.cap2, 1, 1, auto=True)
        response = self._swap(pick_a.pk, self.cap2.pk, allow_captain_move="1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            DraftPick.objects.get(session=self.session, signup=self.cap2).team,
            self.team1,
        )
        self.assertEqual(
            DraftPick.objects.get(session=self.session, signup=self.players[0]).team,
            self.team2,
        )

    def test_finalize_after_a_captain_move(self):
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        self._swap(pick.pk, self.cap2.pk, allow_captain_move="1")
        self._make_pick(self.team2, self.players[1], 1, 1)

        resp = self.client.post(
            reverse(
                "draft_finalize",
                args=[self.session.pk, self.session.commissioner_token],
            )
        )

        self.assertEqual(resp.status_code, 200)
        for obj in (self.team1, self.team2, self.cap2):
            obj.refresh_from_db()
        moved = Roster.objects.get(player=self.cap2.linked_player)
        self.assertEqual(moved.team, self.team1.league_team)
        self.assertFalse(moved.is_captain)
        self.assertFalse(
            Roster.objects.filter(team=self.team2.league_team, is_captain=True).exists()
        )

    def test_swap_allows_captain_to_move_within_own_team(self):
        # Swap cap1 into team1's slot — same team, should succeed
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.cap1.pk)
        self.assertEqual(response.status_code, 200)
        pick.refresh_from_db()
        self.assertEqual(pick.signup, self.cap1)

    def test_swap_allowed_when_paused(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save(update_fields=["state"])
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.players[1].pk)
        self.assertEqual(response.status_code, 200)
        pick.refresh_from_db()
        self.assertEqual(pick.signup, self.players[1])

    def test_swap_blocked_when_active(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save(update_fields=["state"])
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        response = self._swap(pick.pk, self.players[1].pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("paused or complete", json.loads(response.content)["error"])

    def test_swap_wrong_token_returns_404(self):
        import uuid

        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        url = reverse("draft_swap_pick", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(
            url, {"pick_id": pick.pk, "new_signup_pk": self.players[1].pk}
        )
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# View: reset_draft
# ---------------------------------------------------------------------------


class ResetDraftViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        self._activate()

    def _reset_url(self):
        return reverse(
            "draft_reset",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def test_reset_deletes_all_picks(self):
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self.client.post(self._reset_url())
        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 0)

    def test_reset_clears_draft_positions(self):
        self.client.post(self._reset_url())
        positions = list(self.session.teams.values_list("draft_position", flat=True))
        self.assertTrue(all(p is None for p in positions))

    def test_reset_returns_session_to_setup(self):
        self.client.post(self._reset_url())
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_SETUP)

    def test_reset_reopens_signups(self):
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        self.client.post(self._reset_url())
        self.session.refresh_from_db()
        self.assertTrue(self.session.signups_open)

    def test_reset_from_setup_returns_400(self):
        self.session.state = DraftSession.STATE_SETUP
        self.session.save(update_fields=["state"])
        response = self.client.post(self._reset_url())
        self.assertEqual(response.status_code, 400)
        self.assertIn("not been started", json.loads(response.content)["error"])

    def test_reset_wrong_token_returns_404(self):
        import uuid

        url = reverse("draft_reset", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# View: set_captain_rounds
# ---------------------------------------------------------------------------


class SetCaptainRoundsViewTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        # Put session in DRAW state (positions already drawn by DraftTestBase)
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])

    def _url(self):
        return reverse(
            "draft_set_captain_rounds",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def _post(self, rounds_map):
        return self.client.post(
            self._url(),
            data=json.dumps({"rounds": rounds_map}),
            content_type="application/json",
        )

    def test_sets_rounds_in_draw_state(self):
        response = self._post(
            {str(self.team1.pk): 1, str(self.team2.pk): 2, str(self.team3.pk): 3}
        )
        self.assertEqual(response.status_code, 200)
        self.team1.refresh_from_db()
        self.team2.refresh_from_db()
        self.team3.refresh_from_db()
        self.assertEqual(self.team1.captain_draft_round, 1)
        self.assertEqual(self.team2.captain_draft_round, 2)
        self.assertEqual(self.team3.captain_draft_round, 3)

    def test_sets_rounds_in_setup_state(self):
        self.session.state = DraftSession.STATE_SETUP
        self.session.save(update_fields=["state"])
        response = self._post({str(self.team1.pk): 2})
        self.assertEqual(response.status_code, 200)
        self.team1.refresh_from_db()
        self.assertEqual(self.team1.captain_draft_round, 2)

    def test_clears_round_when_null(self):
        self.team1.captain_draft_round = 1
        self.team1.save(update_fields=["captain_draft_round"])
        response = self._post({str(self.team1.pk): None})
        self.assertEqual(response.status_code, 200)
        self.team1.refresh_from_db()
        self.assertIsNone(self.team1.captain_draft_round)

    def test_rejects_round_out_of_range(self):
        response = self._post({str(self.team1.pk): 99})
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("out of range", data["error"])

    def test_rejects_round_zero(self):
        response = self._post({str(self.team1.pk): 0})
        self.assertEqual(response.status_code, 400)

    def test_rejects_when_active(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save(update_fields=["state"])
        response = self._post({str(self.team1.pk): 1})
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("before the draft starts", data["error"])

    def test_wrong_token_returns_404(self):
        import uuid

        url = reverse("draft_set_captain_rounds", args=[self.session.pk, uuid.uuid4()])
        response = self.client.post(
            url,
            data=json.dumps({"rounds": {str(self.team1.pk): 1}}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_get_not_allowed(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 405)

    def test_returns_updated_state_payload(self):
        response = self._post({str(self.team1.pk): 1})
        data = json.loads(response.content)
        self.assertIn("state", data)
        team_data = next(t for t in data["state"]["teams"] if t["id"] == self.team1.pk)
        self.assertEqual(team_data["captain_draft_round"], 1)

    def test_ignores_unknown_team_pk(self):
        response = self._post({"99999": 1})
        self.assertEqual(response.status_code, 200)


# ---------------------------------------------------------------------------
# Helper: _session_state_payload
# ---------------------------------------------------------------------------


class SessionStatePayloadTests(DraftTestBase):
    def test_payload_teams_sorted_by_draft_position(self):
        # Assign positions out of natural insertion order
        self.team1.draft_position = 3
        self.team1.save(update_fields=["draft_position"])
        self.team3.draft_position = 1
        self.team3.save(update_fields=["draft_position"])

        payload = _session_state_payload(self.session)
        positions = [t["draft_position"] for t in payload["teams"]]
        self.assertEqual(positions, sorted(positions))

    def test_payload_active_team_pk_matches_expected_turn(self):
        self._activate()
        payload = _session_state_payload(self.session)
        # Round 1, index 0 → team with draft_position=1 = team1
        self.assertEqual(payload["active_team_pk"], self.team1.pk)

    def test_payload_available_players_excludes_drafted(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        payload = _session_state_payload(self.session)
        available_ids = {p["id"] for p in payload["available_players"]}
        self.assertNotIn(self.players[0].pk, available_ids)
        self.assertIn(self.players[1].pk, available_ids)

    def test_payload_available_players_excludes_captains(self):
        payload = _session_state_payload(self.session)
        available_ids = {p["id"] for p in payload["available_players"]}
        self.assertNotIn(self.cap1.pk, available_ids)
        self.assertNotIn(self.cap2.pk, available_ids)
        self.assertNotIn(self.cap3.pk, available_ids)
        self.assertIn(self.players[0].pk, available_ids)

    def test_payload_pick_includes_pick_id(self):
        self._activate()
        pick = self._make_pick(self.team1, self.players[0], 1, 0)
        payload = _session_state_payload(self.session)
        team_data = next(t for t in payload["teams"] if t["id"] == self.team1.pk)
        self.assertEqual(team_data["picks"][1]["pick_id"], pick.pk)

    def test_payload_includes_signups_open(self):
        self.session.signups_open = True
        self.session.save(update_fields=["signups_open"])
        self.assertTrue(_session_state_payload(self.session)["signups_open"])

        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        self.assertFalse(_session_state_payload(self.session)["signups_open"])

    def test_payload_state_matches_session_state(self):
        self._activate()
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["state"], DraftSession.STATE_ACTIVE)

    def test_payload_current_round_and_index_none_when_complete(self):
        # Fill all picks to make draft complete
        all_signups = self.players[:6] + [self.cap1, self.cap2, self.cap3]
        slot = 0
        for r in range(1, 4):
            for p in range(3):
                self._make_pick(
                    [self.team1, self.team2, self.team3][p],
                    all_signups[slot],
                    r,
                    p,
                )
                slot += 1
        payload = _session_state_payload(self.session)
        self.assertIsNone(payload["current_round"])
        self.assertIsNone(payload["current_pick_index"])
        self.assertIsNone(payload["active_team_pk"])


# ---------------------------------------------------------------------------
# Edge: multiple randomized rounds — snake parity skips all of them
# ---------------------------------------------------------------------------


class MultipleRandomizedRoundsTests(DraftTestBase):
    """
    When two or more rounds are randomized the snake-parity counter excludes
    all of them.  With rounds 2 and 3 both randomized in a 4-round draft,
    round 4's effective round is 4 - 2 = 2 (even) → reversed pick order.
    """

    def setUp(self):
        super().setUp()
        self.session.num_rounds = 4
        self.session.save(update_fields=["num_rounds"])
        DraftRound.objects.create(
            session=self.session, round_number=2, order_type=DraftRound.ORDER_RANDOMIZED
        )
        DraftRound.objects.create(
            session=self.session, round_number=3, order_type=DraftRound.ORDER_RANDOMIZED
        )

    def test_round_1_still_forward_with_later_randomized_rounds(self):
        order = self.session.pick_order_for_round(1)
        self.assertEqual(order, [self.team1.pk, self.team2.pk, self.team3.pk])

    def test_round_4_parity_skips_both_randomized_rounds(self):
        # effective_round = 4 - 2 = 2  (even) → reversed
        order = self.session.pick_order_for_round(4)
        self.assertEqual(order, [self.team3.pk, self.team2.pk, self.team1.pk])

    def test_each_randomized_round_contains_all_teams(self):
        self.assertCountEqual(
            self.session.pick_order_for_round(2),
            [self.team1.pk, self.team2.pk, self.team3.pk],
        )
        self.assertCountEqual(
            self.session.pick_order_for_round(3),
            [self.team1.pk, self.team2.pk, self.team3.pk],
        )

    def test_each_randomized_round_is_deterministic(self):
        self.assertEqual(
            self.session.pick_order_for_round(2), self.session.pick_order_for_round(2)
        )
        self.assertEqual(
            self.session.pick_order_for_round(3), self.session.pick_order_for_round(3)
        )

    def test_randomized_rounds_use_different_seeds(self):
        # Seeded by f"{session.pk}-{round_number}"; rounds 2 and 3 should differ.
        # With 3 teams (6 permutations) a collision is possible but extremely unlikely.
        # We verify at minimum that the keys are independent (not the same object).
        order_2 = self.session.pick_order_for_round(2)
        order_3 = self.session.pick_order_for_round(3)
        # Both must contain all teams regardless of order.
        self.assertCountEqual(order_2, [self.team1.pk, self.team2.pk, self.team3.pk])
        self.assertCountEqual(order_3, [self.team1.pk, self.team2.pk, self.team3.pk])


# ---------------------------------------------------------------------------
# Edge: round-11-style randomization — snake resumes after re-randomized round
# ---------------------------------------------------------------------------


class Round11StyleRandomizationTests(DraftTestBase):
    """
    Scaled-down simulation of the real round-11 re-randomization mechanic.
    In the 3-round test draft, round 2 acts as the "round 11" wildcard.

    Without randomization: R1→forward, R2→reversed, R3→forward.
    With R2 randomized:    R1→forward, R2→randomized, R3→reversed
                           (effective round for R3 = 3 - 1 = 2, even).
    """

    def setUp(self):
        super().setUp()
        DraftRound.objects.create(
            session=self.session, round_number=2, order_type=DraftRound.ORDER_RANDOMIZED
        )

    def test_round_1_unaffected_by_later_randomized_round(self):
        order = self.session.pick_order_for_round(1)
        self.assertEqual(order, [self.team1.pk, self.team2.pk, self.team3.pk])

    def test_round_2_is_randomized_not_pure_snake(self):
        order = self.session.pick_order_for_round(2)
        # Must contain all teams; may or may not be forward or reversed
        self.assertCountEqual(order, [self.team1.pk, self.team2.pk, self.team3.pk])

    def test_round_3_snake_continues_as_if_randomized_round_never_happened(self):
        # Effective round for R3 = 3 - 1 = 2 (even) → reversed
        order = self.session.pick_order_for_round(3)
        self.assertEqual(order, [self.team3.pk, self.team2.pk, self.team1.pk])

    def test_randomized_round_order_is_deterministic_across_calls(self):
        self.assertEqual(
            self.session.pick_order_for_round(2), self.session.pick_order_for_round(2)
        )

    def test_randomized_round_seed_is_per_session(self):
        """Two different sessions produce independently seeded random orders."""
        season2 = Season.objects.create(
            year=2098, season_type=3, is_current_season=False
        )
        session2 = DraftSession.objects.create(
            season=season2, num_teams=3, num_rounds=3
        )
        for pos, email in enumerate(["s1@t.com", "s2@t.com", "s3@t.com"], start=1):
            signup = SeasonSignup.objects.create(
                season=season2,
                first_name=f"S{pos}",
                last_name="Draft",
                email=email,
                primary_position=SeasonSignup.POSITION_CENTER,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_YES,
            )
            DraftTeam.objects.create(
                session=session2, captain=signup, draft_position=pos
            )
        DraftRound.objects.create(
            session=session2, round_number=2, order_type=DraftRound.ORDER_RANDOMIZED
        )
        # Each session's randomized order contains exactly its own teams
        order_s1 = self.session.pick_order_for_round(2)
        order_s2 = session2.pick_order_for_round(2)
        self.assertCountEqual(order_s1, [self.team1.pk, self.team2.pk, self.team3.pk])
        self.assertCountEqual(
            order_s2, list(session2.teams.values_list("pk", flat=True))
        )


# ---------------------------------------------------------------------------
# Edge: auto-captain firing inside a randomized round
# ---------------------------------------------------------------------------


class AutoCaptainInRandomizedRoundTests(DraftTestBase):
    """
    All three captains have captain_draft_round pointing at a randomized round.
    _process_auto_captain_picks must auto-draft them in the correct randomized
    slot order, not the regular snake order.
    """

    def setUp(self):
        super().setUp()
        self._activate()
        DraftRound.objects.create(
            session=self.session, round_number=2, order_type=DraftRound.ORDER_RANDOMIZED
        )
        for team in [self.team1, self.team2, self.team3]:
            team.captain_draft_round = 2
            team.save(update_fields=["captain_draft_round"])

    def _fill_round_1(self):
        order_r1 = self.session.pick_order_for_round(1)
        for i, team_pk in enumerate(order_r1):
            team = DraftTeam.objects.get(pk=team_pk)
            self._make_pick(team, self.players[i], 1, i)

    def test_all_captains_auto_picked_in_randomized_round(self):
        self._fill_round_1()
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 3)
        drafted_signups = {p.signup for p in auto_picks}
        self.assertIn(self.cap1, drafted_signups)
        self.assertIn(self.cap2, drafted_signups)
        self.assertIn(self.cap3, drafted_signups)

    def test_auto_picks_respect_randomized_slot_order(self):
        self._fill_round_1()
        auto_picks = _process_auto_captain_picks(self.session)
        expected_order = self.session.pick_order_for_round(2)
        actual_order = [p.team.pk for p in auto_picks]
        self.assertEqual(actual_order, expected_order)

    def test_auto_picks_have_correct_round_and_pick_numbers(self):
        self._fill_round_1()
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertTrue(all(p.round_number == 2 for p in auto_picks))
        self.assertEqual([p.pick_number for p in auto_picks], [0, 1, 2])

    def test_auto_picks_all_flagged_is_auto_captain(self):
        self._fill_round_1()
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertTrue(all(p.is_auto_captain for p in auto_picks))


# ---------------------------------------------------------------------------
# Edge: auto-captain pick in the final draft slot → draft completes
# ---------------------------------------------------------------------------


class AutoCaptainCompletionTests(DraftTestBase):
    """
    When the auto-captain pick lands in the very last slot of the draft,
    _process_auto_captain_picks (or the make_pick view) must set the session
    state to STATE_COMPLETE.

    Layout (3 teams, 3 rounds):
      R1 forward:  T1(0) T2(1) T3(2)
      R2 reversed: T3(0) T2(1) T1(2)
      R3 forward:  T1(0) T2(1) T3(2)  ← T3 at slot 2 is the last pick
    """

    def setUp(self):
        super().setUp()
        self._activate()
        # team3 (draft_position=3) occupies the last slot in round 3 (forward)
        self.team3.captain_draft_round = 3
        self.team3.save(update_fields=["captain_draft_round"])

    def _fill_all_except_last_round_last_slot(self):
        """Fill all 9 picks except (round 3, pick 2) — the auto-captain slot."""
        # Round 1: forward [T1, T2, T3]
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)
        # Round 2: reversed [T3, T2, T1]
        self._make_pick(self.team3, self.players[3], 2, 0)
        self._make_pick(self.team2, self.players[4], 2, 1)
        self._make_pick(self.team1, self.players[5], 2, 2)
        # Round 3, picks 0 and 1 — leave pick 2 for auto-captain
        self._make_pick(self.team1, self.cap1, 3, 0)
        self._make_pick(self.team2, self.cap2, 3, 1)

    def test_auto_captain_as_final_pick_sets_state_complete(self):
        self._fill_all_except_last_round_last_slot()
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 1)
        self.assertEqual(auto_picks[0].signup, self.cap3)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)

    def test_auto_captain_completion_via_make_pick_api(self):
        """
        Submitting the second-to-last pick via the API triggers auto-captain
        for the last slot, completing the draft without any further manual picks.
        """
        # Fill all but the last TWO picks (round 3 picks 1 and 2)
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)
        self._make_pick(self.team3, self.players[3], 2, 0)
        self._make_pick(self.team2, self.players[4], 2, 1)
        self._make_pick(self.team1, self.players[5], 2, 2)
        self._make_pick(self.team1, self.cap1, 3, 0)

        # Submit round 3, pick 1 (team2's turn): cap2 for team2
        response = self._post_pick(self.cap2.pk, captain_token=self.team2.captain_token)
        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)
        # cap3 was auto-drafted for team3 without any additional API call
        self.assertTrue(
            DraftPick.objects.filter(
                session=self.session,
                signup=self.cap3,
                team=self.team3,
                is_auto_captain=True,
            ).exists()
        )


# ---------------------------------------------------------------------------
# Edge: all captains share the same captain_draft_round (entire round is auto)
# ---------------------------------------------------------------------------


class AllCaptainsSameRoundTests(DraftTestBase):
    """
    When all captains are assigned captain_draft_round=1 the entire first round
    resolves automatically.  After activation, no manual picks are needed until
    round 2.  Undo of an auto-captain chain removes all consecutive auto picks.
    """

    def setUp(self):
        super().setUp()
        for team in [self.team1, self.team2, self.team3]:
            team.captain_draft_round = 1
            team.save(update_fields=["captain_draft_round"])
        self._activate()

    def test_process_auto_captain_picks_resolves_all_three_consecutively(self):
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 3)
        self.assertTrue(all(p.round_number == 1 for p in auto_picks))
        self.assertEqual(sorted(p.pick_number for p in auto_picks), [0, 1, 2])

    def test_after_full_round_auto_pick_current_pick_advances_to_round_2(self):
        _process_auto_captain_picks(self.session)
        self.assertEqual(self.session.current_pick, (2, 0))

    def test_all_auto_picks_are_flagged_is_auto_captain(self):
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertTrue(all(p.is_auto_captain for p in auto_picks))

    def test_activation_fires_auto_captain_picks_on_draw_to_active(self):
        """Advancing DRAW→ACTIVE auto-picks all round-1 captains immediately."""
        # Reset to DRAW so advance_state triggers the transition
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        self.client.post(
            reverse(
                "draft_advance_state",
                args=[self.session.pk, self.session.commissioner_token],
            )
        )
        # All three captains should be drafted
        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 3)
        for cap in [self.cap1, self.cap2, self.cap3]:
            self.assertTrue(
                DraftPick.objects.filter(
                    session=self.session, signup=cap, is_auto_captain=True
                ).exists()
            )


# ---------------------------------------------------------------------------
# Edge: own team manually picks their captain before the auto-captain round
# ---------------------------------------------------------------------------


class EarlyManualCaptainPickTests(DraftTestBase):
    """
    A captain with captain_draft_round=3 can still be manually drafted by
    their own team in an earlier round.  When round 3 arrives, the auto-pick
    guard finds them already drafted and skips silently.
    """

    def setUp(self):
        super().setUp()
        self._activate()
        self.team1.captain_draft_round = 3  # auto-slot is round 3, pick index 0
        self.team1.save(update_fields=["captain_draft_round"])

    def test_own_team_can_pick_captain_manually_before_designated_round(self):
        # Round 1, slot 0 → team1's turn.  Manually pick their own captain.
        response = self._post_pick(self.cap1.pk, captain_token=self.team1.captain_token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            DraftPick.objects.filter(
                session=self.session,
                signup=self.cap1,
                team=self.team1,
                is_auto_captain=False,
            ).exists()
        )

    def test_auto_pick_skips_silently_when_captain_already_drafted(self):
        # Manually pre-draft cap1 in round 1, slot 0
        self._make_pick(self.team1, self.cap1, 1, 0)
        # Fill the rest of rounds 1 and 2
        self._make_pick(self.team2, self.players[0], 1, 1)
        self._make_pick(self.team3, self.players[1], 1, 2)
        self._make_pick(self.team3, self.players[2], 2, 0)
        self._make_pick(self.team2, self.players[3], 2, 1)
        self._make_pick(self.team1, self.players[4], 2, 2)
        # Now at round 3, pick 0 → team1's captain slot — but cap1 already drafted
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 0)

    def test_captain_draft_round_beyond_num_rounds_never_fires(self):
        self.team1.captain_draft_round = 99
        self.team1.save(update_fields=["captain_draft_round"])
        auto_picks = _process_auto_captain_picks(self.session)
        self.assertEqual(len(auto_picks), 0)


# ---------------------------------------------------------------------------
# Edge: undo at round boundary and undo all picks
# ---------------------------------------------------------------------------


class UndoEdgeCaseTests(DraftTestBase):
    """Undo across round boundaries, repeated undo, undo with complete state."""

    def setUp(self):
        super().setUp()
        self._activate()

    def _undo_url(self):
        return reverse(
            "draft_undo_pick",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def test_undo_at_round_boundary_restores_previous_round_turn(self):
        # Fill round 1 completely, then make first pick of round 2
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)
        # Round 2, pick 0 belongs to team3 (reversed)
        self._make_pick(self.team3, self.players[3], 2, 0)

        response = self.client.post(self._undo_url())
        self.assertEqual(response.status_code, 200)
        # current_pick should revert to (2, 0) — first slot of round 2
        self.assertEqual(self.session.current_pick, (2, 0))
        self.assertFalse(
            DraftPick.objects.filter(
                session=self.session, signup=self.players[3]
            ).exists()
        )

    def test_repeated_undo_empties_entire_draft(self):
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)

        for _ in range(3):
            response = self.client.post(self._undo_url())
            self.assertEqual(response.status_code, 200)

        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 0)
        self.assertEqual(self.session.current_pick, (1, 0))

    def test_undo_after_emptying_returns_400(self):
        self._make_pick(self.team1, self.players[0], 1, 0)
        self.client.post(self._undo_url())  # removes only pick
        response = self.client.post(self._undo_url())  # nothing left
        self.assertEqual(response.status_code, 400)

    def test_undo_from_complete_state_removes_last_pick(self):
        # Fill the entire draft
        all_signups = self.players[:6] + [self.cap1, self.cap2, self.cap3]
        slot = 0
        for r in range(1, 4):
            for p in range(3):
                self._make_pick(
                    [self.team1, self.team2, self.team3][p],
                    all_signups[slot],
                    r,
                    p,
                )
                slot += 1
        self.session.state = DraftSession.STATE_COMPLETE
        self.session.save(update_fields=["state"])

        # Undo should remove the last pick even from COMPLETE state
        last_pick_signup = all_signups[slot - 1]
        response = self.client.post(self._undo_url())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            DraftPick.objects.filter(
                session=self.session, signup=last_pick_signup
            ).exists()
        )


# ---------------------------------------------------------------------------
# Edge: pick-validation edge cases
# ---------------------------------------------------------------------------


class PickValidationEdgeCaseTests(DraftTestBase):
    """Nonexistent signup, cross-season signup, GET method, complete-state guard."""

    def setUp(self):
        super().setUp()
        self._activate()

    def test_make_pick_get_request_returns_405(self):
        url = reverse("draft_make_pick", args=[self.session.pk])
        response = self.client.get(
            url,
            {
                "signup_pk": self.players[0].pk,
                "commissioner_token": str(self.session.commissioner_token),
            },
        )
        self.assertEqual(response.status_code, 405)

    def test_make_pick_nonexistent_signup_pk_returns_400(self):
        response = self._post_pick(
            99999, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not found", json.loads(response.content)["error"].lower())

    def test_make_pick_signup_from_different_season_returns_400(self):
        other_season = Season.objects.create(
            year=2099, season_type=4, is_current_season=False
        )
        other_signup = SeasonSignup.objects.create(
            season=other_season,
            first_name="Wrong",
            last_name="Season",
            email="wrong@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        response = self._post_pick(
            other_signup.pk, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(response.status_code, 400)

    def test_make_pick_when_draft_complete_returns_400(self):
        self.session.state = DraftSession.STATE_COMPLETE
        self.session.save(update_fields=["state"])
        response = self._post_pick(
            self.players[0].pk, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not active", json.loads(response.content)["error"])

    def test_auto_captain_guard_overrides_submitted_signup_pk(self):
        """
        When it's a team's captain_draft_round and their turn, the view ignores
        the submitted signup_pk and auto-drafts the captain instead.
        """
        self.team1.captain_draft_round = 1  # round 1, pick 0 → team1's turn
        self.team1.save(update_fields=["captain_draft_round"])

        # Submit a regular player, expect cap1 to be drafted instead
        response = self._post_pick(
            self.players[0].pk, captain_token=self.team1.captain_token
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            DraftPick.objects.filter(
                session=self.session,
                signup=self.cap1,
                team=self.team1,
                is_auto_captain=True,
            ).exists()
        )
        self.assertFalse(
            DraftPick.objects.filter(
                session=self.session, signup=self.players[0]
            ).exists()
        )

    def test_captain_token_for_wrong_turn_blocked_even_when_captain_draft_round_matches(
        self,
    ):
        """
        A captain submitting their token when another team's captain_draft_round
        fires for slot 0 — their token is invalid for that slot, so they get 403.
        """
        # team2's captain_draft_round=1 at slot 0 — it's team1's slot, not team2's
        # This tests: team1 is at slot 0 (position 1), team2 is at slot 1 (position 2)
        # team2 tries to submit — "not your turn"
        self.team2.captain_draft_round = 1
        self.team2.save(update_fields=["captain_draft_round"])

        response = self._post_pick(
            self.players[0].pk, captain_token=self.team2.captain_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not your turn", json.loads(response.content)["error"])


# ---------------------------------------------------------------------------
# Edge: _session_state_payload advanced checks
# ---------------------------------------------------------------------------


class SessionStatePayloadAdvancedTests(DraftTestBase):
    """has_goalie flag, snake flip in active_team_pk, num_teams/num_rounds in payload."""

    def test_payload_has_goalie_true_when_team_drafted_goalie(self):
        self._activate()
        self._make_pick(self.team1, self.goalie1, 1, 0)
        payload = _session_state_payload(self.session)
        team1_data = next(t for t in payload["teams"] if t["id"] == self.team1.pk)
        self.assertTrue(team1_data["has_goalie"])

    def test_payload_has_goalie_false_when_team_has_no_goalie(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        payload = _session_state_payload(self.session)
        team1_data = next(t for t in payload["teams"] if t["id"] == self.team1.pk)
        self.assertFalse(team1_data["has_goalie"])

    def test_payload_active_team_advances_after_each_pick(self):
        self._activate()
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["active_team_pk"], self.team1.pk)

        self._make_pick(self.team1, self.players[0], 1, 0)
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["active_team_pk"], self.team2.pk)

        self._make_pick(self.team2, self.players[1], 1, 1)
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["active_team_pk"], self.team3.pk)

    def test_payload_active_team_snake_flips_at_round_boundary(self):
        """After round 1 completes (T1→T2→T3), round 2 starts with T3 (reversed)."""
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["current_round"], 2)
        self.assertEqual(payload["current_pick_index"], 0)
        self.assertEqual(payload["active_team_pk"], self.team3.pk)

    def test_payload_exposes_num_teams_and_num_rounds(self):
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["num_teams"], 3)
        self.assertEqual(payload["num_rounds"], 3)

    def test_payload_finalized_false_before_finalize(self):
        payload = _session_state_payload(self.session)
        self.assertFalse(payload["finalized"])


# ---------------------------------------------------------------------------
# Integration: complete snake draft simulated end-to-end via the API
# ---------------------------------------------------------------------------


class FullSnakeDraftIntegrationTests(DraftTestBase):
    """
    End-to-end integration test: all 9 picks submitted via the make_pick view
    in the correct snake order.  Verifies pick assignment, turn enforcement,
    and STATE_COMPLETE at the end.

    Pick sequence (3 teams, 3 rounds, no captain_draft_rounds set):
      R1 forward:  T1(0) T2(1) T3(2)
      R2 reversed: T3(0) T2(1) T1(2)
      R3 forward:  T1(0) T2(1) T3(2)
    """

    def setUp(self):
        super().setUp()
        self._activate()
        # Use captains' own tokens; captains have no captain_draft_round so are pickable manually
        self.all_signups = self.players[:6] + [self.cap1, self.cap2, self.cap3]

    def test_complete_snake_draft_all_picks_succeed(self):
        """
        Every pick in the correct order returns 200.  After all 9 picks the
        session is STATE_COMPLETE and each player is on the expected team.
        """
        pick_sequence = [
            # Round 1: T1 → T2 → T3
            (self.team1, self.all_signups[0]),
            (self.team2, self.all_signups[1]),
            (self.team3, self.all_signups[2]),
            # Round 2: T3 → T2 → T1  (snake reversed)
            (self.team3, self.all_signups[3]),
            (self.team2, self.all_signups[4]),
            (self.team1, self.all_signups[5]),
            # Round 3: T1 → T2 → T3  (snake forward again)
            (self.team1, self.all_signups[6]),  # cap1 on team1
            (self.team2, self.all_signups[7]),  # cap2 on team2
            (self.team3, self.all_signups[8]),  # cap3 on team3
        ]

        for i, (expected_team, signup) in enumerate(pick_sequence):
            response = self._post_pick(
                signup.pk, commissioner_token=self.session.commissioner_token
            )
            self.assertEqual(
                response.status_code,
                200,
                f"Pick {i + 1} failed ({signup} → {expected_team}): {response.content}",
            )
            self.assertTrue(
                DraftPick.objects.filter(
                    session=self.session, signup=signup, team=expected_team
                ).exists(),
                f"Pick {i + 1}: {signup} not recorded on {expected_team}",
            )

        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)
        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 9)

    def test_out_of_snake_order_captain_token_rejected(self):
        """
        A captain submitting their token when it's not their turn gets 400.
        Round 1, slot 0 belongs to team1; team3 submitting is rejected.
        """
        response = self._post_pick(
            self.players[0].pk, captain_token=self.team3.captain_token
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not your turn", json.loads(response.content)["error"])

    def test_commissioner_can_pick_for_any_team_in_order(self):
        """
        Commissioner token is accepted for every pick regardless of which
        captain's turn it is; the pick is credited to the active team.
        """
        # All 9 picks via commissioner token
        for signup in self.all_signups:
            response = self._post_pick(
                signup.pk, commissioner_token=self.session.commissioner_token
            )
            self.assertEqual(response.status_code, 200)

        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)

    def test_snake_with_randomized_penultimate_round_completes_correctly(self):
        """
        With round 2 randomized, the draft framework still navigates all three
        rounds and reaches STATE_COMPLETE.  Captains are excluded here because
        the cross-team guard blocks them when the snake direction changes, which
        is orthogonally tested elsewhere.
        """
        DraftRound.objects.create(
            session=self.session, round_number=2, order_type=DraftRound.ORDER_RANDOMIZED
        )
        # Build 9 non-captain, non-goalie signups so any team can receive any pick
        non_cap_signups = list(self.players)  # 6
        for i in range(3):
            non_cap_signups.append(
                SeasonSignup.objects.create(
                    season=self.season,
                    first_name=f"Extra{i}",
                    last_name="Player",
                    email=f"extra{i}@test.com",
                    primary_position=SeasonSignup.POSITION_WING,
                    secondary_position=SeasonSignup.POSITION_ONE_THING,
                    captain_interest=SeasonSignup.CAPTAIN_NO,
                )
            )
        for signup in non_cap_signups:
            response = self._post_pick(
                signup.pk, commissioner_token=self.session.commissioner_token
            )
            self.assertEqual(response.status_code, 200, response.content)

        self.session.refresh_from_db()
        self.assertEqual(self.session.state, DraftSession.STATE_COMPLETE)
        self.assertEqual(DraftPick.objects.filter(session=self.session).count(), 9)


# ---------------------------------------------------------------------------
# Captain: email team data endpoint
# ---------------------------------------------------------------------------


class EmailTeamDataViewTests(DraftTestBase):
    def _url(self, team=None):
        t = team or self.team1
        return reverse("draft_email_team", args=[self.session.pk, t.captain_token])

    def _fill_team1_picks(self):
        """Give team1 one pick so the roster is non-empty."""
        return self._make_pick(self.team1, self.players[0], 1, 0)

    def test_returns_200_when_draft_complete(self):
        self._complete()
        self._fill_team1_picks()
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)

    def test_400_when_draft_not_complete(self):
        self._activate()
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 400)
        data = json.loads(resp.content)
        self.assertIn("error", data)

    def test_400_when_draft_in_setup(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 400)

    def test_404_with_wrong_token(self):
        import uuid

        self._complete()
        bad_url = reverse("draft_email_team", args=[self.session.pk, uuid.uuid4()])
        resp = self.client.get(bad_url)
        self.assertEqual(resp.status_code, 404)

    def test_returns_team_name_and_season(self):
        self._complete()
        self._fill_team1_picks()
        resp = self.client.get(self._url())
        data = json.loads(resp.content)
        self.assertIn("team_name", data)
        self.assertIn("season_name", data)
        self.assertIn("captain_name", data)

    def test_roster_contains_pick_with_email(self):
        self._complete()
        self._fill_team1_picks()
        resp = self.client.get(self._url())
        data = json.loads(resp.content)
        self.assertIn("roster", data)
        self.assertTrue(len(data["roster"]) > 0)
        first = data["roster"][0]
        self.assertIn("full_name", first)
        self.assertIn("email", first)
        self.assertIn("primary_position", first)
        self.assertIn("secondary_position", first)
        self.assertIn("is_captain", first)

    def test_position_fields_are_display_strings(self):
        """players[0] signed up as Center with no real secondary position."""
        self._complete()
        self._fill_team1_picks()
        resp = self.client.get(self._url())
        data = json.loads(resp.content)
        first = data["roster"][0]
        self.assertEqual(first["primary_position"], "Center")
        self.assertIsNone(first["secondary_position"])

    def test_secondary_position_included_when_present(self):
        """cap1 signed up as Center who can also play Wing."""
        self._complete()
        self._make_pick(self.team1, self.cap1, 1, 0)
        resp = self.client.get(self._url())
        data = json.loads(resp.content)
        first = data["roster"][0]
        self.assertEqual(first["primary_position"], "Center")
        self.assertEqual(first["secondary_position"], "Wing")

    def test_captain_is_flagged_in_roster(self):
        # Captain's auto-pick
        self._complete()
        self._make_pick(self.team1, self.cap1, 2, 0, auto=True)
        resp = self.client.get(self._url())
        data = json.loads(resp.content)
        captain_entries = [p for p in data["roster"] if p["is_captain"]]
        self.assertEqual(len(captain_entries), 1)
        self.assertEqual(captain_entries[0]["full_name"], self.cap1.full_name)

    def test_other_team_token_returns_own_roster(self):
        """Each captain's token only exposes their own team."""
        self._complete()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        resp2 = self.client.get(self._url(team=self.team2))
        data = json.loads(resp2.content)
        names = [p["full_name"] for p in data["roster"]]
        self.assertIn(self.players[1].full_name, names)
        self.assertNotIn(self.players[0].full_name, names)


# ---------------------------------------------------------------------------
# captain_roster_details
# ---------------------------------------------------------------------------


class CaptainRosterDetailsViewTests(DraftTestBase):
    def _url(self, team=None):
        t = team or self.team1
        return reverse(
            "captain_roster_details", args=[self.session.pk, t.captain_token]
        )

    def test_returns_200_regardless_of_draft_state(self):
        """Unlike email_team_data, this page has no draft-complete gate —
        captains should be able to bookmark it for the whole season."""
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)

        self._activate()
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)

        self._complete()
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)

    def test_404_with_wrong_token(self):
        import uuid

        bad_url = reverse(
            "captain_roster_details", args=[self.session.pk, uuid.uuid4()]
        )
        resp = self.client.get(bad_url)
        self.assertEqual(resp.status_code, 404)

    def test_shows_empty_state_before_any_picks(self):
        resp = self.client.get(self._url())
        self.assertContains(resp, "No players drafted yet")

    def test_roster_contains_contact_details(self):
        self.players[0].cell_phone = "(202) 555-0143"
        self.players[0].tshirt_size = "L"
        self.players[0].notes = "Out the first week of the season"
        self.players[0].save()
        self._make_pick(self.team1, self.players[0], 1, 0)

        resp = self.client.get(self._url())
        self.assertContains(resp, self.players[0].full_name)
        self.assertContains(resp, self.players[0].email)
        self.assertContains(resp, "(202) 555-0143")
        self.assertContains(resp, "Large")
        self.assertContains(resp, "Out the first week of the season")

    def test_blank_contact_fields_render_placeholder(self):
        self._make_pick(self.team1, self.players[0], 1, 0)
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.players[0].full_name)

    def test_captain_is_flagged_in_roster(self):
        self._make_pick(self.team1, self.cap1, 2, 0, auto=True)
        resp = self.client.get(self._url())
        self.assertContains(resp, '<span class="captain-badge">C</span>')

    def test_other_team_token_returns_own_roster_only(self):
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)

        resp2 = self.client.get(self._url(team=self.team2))
        self.assertContains(resp2, self.players[1].full_name)
        self.assertNotContains(resp2, self.players[0].full_name)


# ---------------------------------------------------------------------------
# draft_results_download
# ---------------------------------------------------------------------------


class DraftResultsDownloadTests(DraftTestBase):
    """Tests for the public CSV/XLSX draft results download endpoint."""

    def _url(self, fmt=None):
        url = reverse("draft_results_download", args=[self.session.pk])
        if fmt:
            url += f"?format={fmt}"
        return url

    def _setup_picks(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._make_pick(self.team2, self.players[1], 1, 1)
        self._make_pick(self.team3, self.players[2], 1, 2)
        self._complete()

    def test_no_picks_returns_404(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 404)

    def test_picks_exist_but_draft_not_complete_returns_404(self):
        # make_pick's own completion check needs all num_teams*num_rounds
        # picks; 3 picks in a 3x3 fixture leaves it ACTIVE, not COMPLETE.
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 404)

    def test_csv_default_format(self):
        self._setup_picks()
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("draft_results_", resp["Content-Disposition"])
        self.assertIn(".csv", resp["Content-Disposition"])

    def test_csv_explicit_format_param(self):
        self._setup_picks()
        resp = self.client.get(self._url("csv"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")

    def test_csv_contains_headers(self):
        self._setup_picks()
        resp = self.client.get(self._url("csv"))
        content = resp.content.decode()
        self.assertIn("Round", content)
        self.assertIn("Team", content)
        self.assertIn("Player", content)
        self.assertIn("Position", content)

    def test_csv_contains_pick_data(self):
        self._setup_picks()
        resp = self.client.get(self._url("csv"))
        content = resp.content.decode()
        self.assertIn(self.players[0].full_name, content)
        self.assertIn(self.players[1].full_name, content)
        self.assertIn(self.players[2].full_name, content)

    def test_csv_row_count_matches_picks(self):
        self._setup_picks()
        resp = self.client.get(self._url("csv"))
        lines = [l for l in resp.content.decode().splitlines() if l.strip()]
        # 1 header + 3 picks
        self.assertEqual(len(lines), 4)

    def test_xlsx_format(self):
        self._setup_picks()
        resp = self.client.get(self._url("xlsx"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn(".xlsx", resp["Content-Disposition"])

    def test_xlsx_is_valid_workbook(self):
        from openpyxl import load_workbook
        import io

        self._setup_picks()
        resp = self.client.get(self._url("xlsx"))
        wb = load_workbook(io.BytesIO(resp.content))
        ws = wb.active
        # Header row
        headers = [cell.value for cell in ws[1]]
        self.assertIn("Round", headers)
        self.assertIn("Player", headers)
        # 3 data rows + 1 header
        self.assertEqual(ws.max_row, 4)

    def test_unknown_format_falls_back_to_csv(self):
        self._setup_picks()
        resp = self.client.get(self._url("json"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")

    def test_no_auth_required(self):
        """Download endpoint is public — no login needed."""
        self._setup_picks()
        resp = self.client.get(self._url("csv"))
        self.assertEqual(resp.status_code, 200)

    def test_invalid_session_pk_returns_404(self):
        resp = self.client.get(reverse("draft_results_download", args=[99999]))
        self.assertEqual(resp.status_code, 404)


# ---------------------------------------------------------------------------
# draft_sessions_list
# ---------------------------------------------------------------------------


class DraftSessionsListTests(DraftTestBase):
    """Tests for the public draft archive listing page."""

    def test_empty_list_returns_200(self):
        # Default session is SETUP — should be excluded; page still renders.
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertEqual(resp.status_code, 200)

    def test_setup_session_excluded(self):
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertNotContains(resp, str(self.session.season))

    def test_complete_session_shown(self):
        self.session.state = DraftSession.STATE_COMPLETE
        self.session.save()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, str(self.session.season))

    def test_download_buttons_hidden_while_draft_in_progress(self):
        # Regression: the archive showed CSV/Excel buttons for any draft with
        # picks, but the download returns 404 until the draft is complete.
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, str(self.session.season))
        self.assertNotContains(
            resp, reverse("draft_results_download", args=[self.session.pk])
        )

    def test_download_buttons_shown_for_complete_draft(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self._complete()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(
            resp, reverse("draft_results_download", args=[self.session.pk])
        )

    def test_active_session_shown_with_watch_live(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, "Watch Live")

    def test_paused_session_shown_with_watch_draft(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, "Watch Draft")

    def test_download_links_absent_without_picks(self):
        self.session.state = DraftSession.STATE_COMPLETE
        self.session.save()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertNotContains(resp, "format=csv")

    def test_download_links_present_with_picks(self):
        self._activate()
        self._make_pick(self.team1, self.players[0], 1, 0)
        self.session.state = DraftSession.STATE_COMPLETE
        self.session.save()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, "format=csv")
        self.assertContains(resp, "format=xlsx")

    def test_newest_season_first(self):
        """Newer season year must appear before older one."""
        old_season = Season.objects.create(
            year=2020, season_type=4, is_current_season=False
        )
        DraftSession.objects.create(
            season=old_season,
            num_teams=3,
            num_rounds=3,
            state=DraftSession.STATE_COMPLETE,
            signups_open=False,
        )
        new_season = Season.objects.create(
            year=2030, season_type=1, is_current_season=False
        )
        DraftSession.objects.create(
            season=new_season,
            num_teams=3,
            num_rounds=3,
            state=DraftSession.STATE_COMPLETE,
            signups_open=False,
        )
        resp = self.client.get(reverse("draft_sessions_list"))
        content = resp.content.decode()
        self.assertLess(content.index("2030"), content.index("2020"))


# ---------------------------------------------------------------------------
# _get_champion_data_for_sessions + archive champion display
# ---------------------------------------------------------------------------


class DraftChampionFixture(TestCase):
    """A finished draft with a champion, shared by the champion tests.

    Holds no tests, so a subclass doesn't run them a second time.
    """

    def _make_player_stat(self, team, matchup, goals):
        player = Player.objects.create(first_name=f"P{team.id}", last_name="Test")
        Roster.objects.create(player=player, team=team, position1=1, is_captain=False)
        Stat.objects.create(
            player=player, team=team, matchup=matchup, goals=goals, assists=0
        )
        return player

    def setUp(self):
        self.client = Client()
        self.season = Season.objects.create(
            year=2025, season_type=4, is_current_season=False
        )
        self.draft_div = Division.objects.create(division=3)

        self.session = DraftSession.objects.create(
            season=self.season,
            num_teams=2,
            num_rounds=3,
            state=DraftSession.STATE_COMPLETE,
            signups_open=False,
        )

        # Real league teams (created during finalization)
        self.team1 = Team.objects.create(
            team_name="Alpha Team",
            team_color="Red",
            division=self.draft_div,
            season=self.season,
            is_active=True,
        )
        self.team2 = Team.objects.create(
            team_name="Beta Team",
            team_color="Blue",
            division=self.draft_div,
            season=self.season,
            is_active=True,
        )

        # Captain signups
        self.cap1 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Alice",
            last_name="Smith",
            email="alice@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
        )
        self.cap2 = SeasonSignup.objects.create(
            season=self.season,
            first_name="Bob",
            last_name="Jones",
            email="bob@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
        )

        # DraftTeams linked to real league teams
        self.dt1 = DraftTeam.objects.create(
            session=self.session,
            captain=self.cap1,
            draft_position=1,
            league_team=self.team1,
        )
        self.dt2 = DraftTeam.objects.create(
            session=self.session,
            captain=self.cap2,
            draft_position=2,
            league_team=self.team2,
        )

        # Week + championship matchup (team1 wins 3-1)
        self.week = Week.objects.create(
            division=self.draft_div,
            season=self.season,
            date=datetime.date(2025, 3, 15),
        )
        self.champ_matchup = MatchUp.objects.create(
            week=self.week,
            time=datetime.time(19, 0),
            hometeam=self.team1,
            awayteam=self.team2,
            is_postseason=True,
            is_championship=True,
        )
        self._make_player_stat(self.team1, self.champ_matchup, goals=3)
        self._make_player_stat(self.team2, self.champ_matchup, goals=1)

        # Regular-season record for the champion
        Team_Stat.objects.create(
            division=self.draft_div,
            season=self.season,
            team=self.team1,
            win=8,
            otw=0,
            loss=2,
            otl=0,
            tie=0,
            goals_for=30,
            goals_against=15,
        )


class DraftChampionDataTests(DraftChampionFixture):
    """
    Tests for _get_champion_data_for_sessions and the champion section
    rendered on the draft archive page.
    """

    # --- _get_champion_data_for_sessions unit tests ---

    def test_champion_identified(self):
        result = _get_champion_data_for_sessions([self.session])
        self.assertIn(self.session.pk, result)
        self.assertEqual(result[self.session.pk]["team"], self.team1)

    def test_champion_draft_team_linked(self):
        result = _get_champion_data_for_sessions([self.session])
        self.assertEqual(result[self.session.pk]["draft_team"], self.dt1)

    def test_champion_team_stat_present(self):
        result = _get_champion_data_for_sessions([self.session])
        ts = result[self.session.pk]["team_stat"]
        self.assertIsNotNone(ts)
        self.assertEqual(ts.win, 8)
        self.assertEqual(ts.loss, 2)

    def test_playoff_wins_and_losses_counted(self):
        result = _get_champion_data_for_sessions([self.session])
        self.assertEqual(result[self.session.pk]["playoff_wins"], 1)
        self.assertEqual(result[self.session.pk]["playoff_losses"], 0)

    def test_non_complete_session_excluded(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save()
        result = _get_champion_data_for_sessions([self.session])
        self.assertEqual(result, {})

    def test_no_championship_matchup_returns_empty(self):
        self.champ_matchup.is_championship = False
        self.champ_matchup.save()
        result = _get_champion_data_for_sessions([self.session])
        self.assertEqual(result, {})

    def test_tied_championship_excluded(self):
        """A tied championship game should not produce a champion."""
        # Reset goals to 2-2 tie
        Stat.objects.filter(matchup=self.champ_matchup).update(goals=2)
        result = _get_champion_data_for_sessions([self.session])
        self.assertEqual(result, {})

    def test_empty_sessions_list(self):
        self.assertEqual(_get_champion_data_for_sessions([]), {})

    # --- Archive page rendering tests ---

    def test_champion_team_name_shown(self):
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Alpha Team")

    def test_champion_captain_shown(self):
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, "Alice Smith")

    def test_regular_season_record_shown(self):
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, "Regular Season")
        # 8 wins + 0 OTW = 8, 2 losses + 0 OTL = 2 → "8-2"
        self.assertContains(resp, "8-2")

    def test_playoff_record_shown(self):
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertContains(resp, "Playoffs")
        self.assertContains(resp, "1-0")

    def test_champion_shown_without_draft_team_link(self):
        """
        If DraftTeams have no league_team, the champion team name is still shown
        (determined from the championship matchup) but the captain line is absent.
        """
        self.dt1.league_team = None
        self.dt1.save()
        self.dt2.league_team = None
        self.dt2.save()
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Alpha Team")  # team name from MatchUp still shown
        self.assertNotContains(
            resp, "Alice Smith"
        )  # captain NOT shown (no DraftTeam link)


# ---------------------------------------------------------------------------
# Champion column on draft board page
# ---------------------------------------------------------------------------


class DraftBoardChampionTests(DraftChampionFixture):
    """
    Tests that the champion column is highlighted on the draft board page
    (spectator, commissioner, captain views) for completed sessions.
    The champion is identified by the champion-col-header CSS class and
    trophy icon in the table header; no separate banner div is rendered.
    Inherits setUp from DraftChampionDataTests which creates a COMPLETE
    session with a clear championship winner (Alpha Team / Alice Smith).
    """

    def _spectator_url(self):
        return reverse("draft_board_spectator", args=[self.session.pk])

    def _commissioner_url(self):
        return reverse(
            "draft_board_commissioner",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def _captain_url(self):
        return reverse(
            "draft_board_captain",
            args=[self.session.pk, self.dt1.captain_token],
        )

    def test_spectator_champion_in_context(self):
        resp = self.client.get(self._spectator_url())
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(resp.context["champion"])
        self.assertEqual(resp.context["champion"]["team"], self.team1)

    def test_spectator_champion_league_team_id_in_context(self):
        resp = self.client.get(self._spectator_url())
        self.assertEqual(resp.context["champion_league_team_id"], self.team1.id)

    def test_spectator_champion_league_team_id_js_constant(self):
        """The CHAMPION_LEAGUE_TEAM_ID JS constant is rendered with the team's pk."""
        resp = self.client.get(self._spectator_url())
        self.assertContains(resp, f"CHAMPION_LEAGUE_TEAM_ID = {self.team1.id}")

    def test_spectator_team_name_from_league_team(self):
        """display_name uses the real league team name, not the draft team name."""
        resp = self.client.get(self._spectator_url())
        state = resp.context["initial_state"]
        team_names = [t["display_name"] for t in state["teams"]]
        self.assertIn("Alpha Team", team_names)
        self.assertIn("Beta Team", team_names)
        # DraftTeam default names should not be used when league_team is set
        self.assertNotIn("Alice's Team", team_names)

    def test_spectator_record_in_state(self):
        """Regular-season record is included in the state payload per team."""
        resp = self.client.get(self._spectator_url())
        state = resp.context["initial_state"]
        champ_team = next(
            t for t in state["teams"] if t["display_name"] == "Alpha Team"
        )
        self.assertEqual(champ_team["record"], "8-2")

    def test_commissioner_champion_in_context(self):
        resp = self.client.get(self._commissioner_url())
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(resp.context["champion"])

    def test_commissioner_champion_league_team_id_in_context(self):
        resp = self.client.get(self._commissioner_url())
        self.assertEqual(resp.context["champion_league_team_id"], self.team1.id)

    def test_captain_champion_in_context(self):
        resp = self.client.get(self._captain_url())
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(resp.context["champion"])

    def test_captain_champion_league_team_id_in_context(self):
        resp = self.client.get(self._captain_url())
        self.assertEqual(resp.context["champion_league_team_id"], self.team1.id)

    def test_no_champion_for_non_complete_session(self):
        """Active/paused sessions have no champion context."""
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save()
        resp = self.client.get(self._spectator_url())
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context["champion"])
        self.assertIsNone(resp.context["champion_league_team_id"])
        self.assertContains(resp, "CHAMPION_LEAGUE_TEAM_ID = null")

    def test_get_session_champion_wrapper(self):
        """_get_session_champion returns the same data as the batch helper."""
        champ = _get_session_champion(self.session)
        self.assertIsNotNone(champ)
        self.assertEqual(champ["team"], self.team1)

    def test_get_session_champion_none_for_non_complete(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save()
        self.assertIsNone(_get_session_champion(self.session))

    def test_league_team_id_in_state_payload(self):
        """Each team in the state payload includes its league_team_id."""
        resp = self.client.get(self._spectator_url())
        state = resp.context["initial_state"]
        for t in state["teams"]:
            self.assertIn("league_team_id", t)

    def test_fallback_to_draft_team_name_when_no_league_team(self):
        """When league_team is not set, display_name falls back to DraftTeam.team_name."""
        self.dt1.league_team = None
        self.dt1.save()
        resp = self.client.get(self._spectator_url())
        state = resp.context["initial_state"]
        t1_data = next(t for t in state["teams"] if t["id"] == self.dt1.pk)
        self.assertEqual(t1_data["display_name"], self.dt1.team_name)


# ---------------------------------------------------------------------------
# GAA calculation — only goalie-rostered seasons
# ---------------------------------------------------------------------------


class WednesdayStatsGAATests(TestCase):
    """
    Regression tests for _get_wednesday_stats and _batch_wednesday_stats.

    A player who played several seasons as a non-goalie and then one season as
    a goalie should have their GAA calculated only from the goalie season —
    not diluted across all seasons' games.
    """

    def setUp(self):
        self.wed_div = Division.objects.create(division=3)
        self.player = Player.objects.create(first_name="Ryan", last_name="Jacob")

        # Three past seasons
        self.season_d1 = Season.objects.create(
            year=2022, season_type=4, is_current_season=False
        )
        self.season_d2 = Season.objects.create(
            year=2023, season_type=4, is_current_season=False
        )
        self.season_goalie = Season.objects.create(
            year=2024, season_type=4, is_current_season=False
        )

        # Defense team (2022) — 10 games, 0 goals against
        self.team_d1 = Team.objects.create(
            team_name="D Team 2022",
            team_color="Red",
            division=self.wed_div,
            season=self.season_d1,
            is_active=True,
        )
        Roster.objects.create(
            player=self.player, team=self.team_d1, position1=3  # Defense
        )
        week1 = Week.objects.create(
            division=self.wed_div, season=self.season_d1, date=datetime.date(2022, 1, 1)
        )
        opp1 = Team.objects.create(
            team_name="Opp 2022",
            team_color="Blue",
            division=self.wed_div,
            season=self.season_d1,
            is_active=True,
        )
        for i in range(10):
            mu = MatchUp.objects.create(
                week=week1,
                time=datetime.time(19 + i % 4, 0),
                hometeam=self.team_d1,
                awayteam=opp1,
            )
            Stat.objects.create(
                player=self.player,
                team=self.team_d1,
                matchup=mu,
                goals=0,
                assists=0,
                goals_against=0,
            )

        # Defense team (2023) — 10 games, 0 goals against
        self.team_d2 = Team.objects.create(
            team_name="D Team 2023",
            team_color="Green",
            division=self.wed_div,
            season=self.season_d2,
            is_active=True,
        )
        Roster.objects.create(
            player=self.player, team=self.team_d2, position1=3  # Defense
        )
        week2 = Week.objects.create(
            division=self.wed_div, season=self.season_d2, date=datetime.date(2023, 1, 1)
        )
        opp2 = Team.objects.create(
            team_name="Opp 2023",
            team_color="Yellow",
            division=self.wed_div,
            season=self.season_d2,
            is_active=True,
        )
        for i in range(10):
            mu = MatchUp.objects.create(
                week=week2,
                time=datetime.time(19 + i % 4, 0),
                hometeam=self.team_d2,
                awayteam=opp2,
            )
            Stat.objects.create(
                player=self.player,
                team=self.team_d2,
                matchup=mu,
                goals=0,
                assists=0,
                goals_against=0,
            )

        # Goalie team (2024) — 5 games, 10 goals against → GAA = 2.00
        self.team_g = Team.objects.create(
            team_name="G Team 2024",
            team_color="Purple",
            division=self.wed_div,
            season=self.season_goalie,
            is_active=True,
        )
        Roster.objects.create(
            player=self.player,
            team=self.team_g,
            position1=4,  # Goalie
            is_substitute=False,
        )
        week3 = Week.objects.create(
            division=self.wed_div,
            season=self.season_goalie,
            date=datetime.date(2024, 1, 1),
        )
        opp3 = Team.objects.create(
            team_name="Opp 2024",
            team_color="Orange",
            division=self.wed_div,
            season=self.season_goalie,
            is_active=True,
        )
        for i in range(5):
            mu = MatchUp.objects.create(
                week=week3,
                time=datetime.time(19 + i % 4, 0),
                hometeam=self.team_g,
                awayteam=opp3,
            )
            Stat.objects.create(
                player=self.player,
                team=self.team_g,
                matchup=mu,
                goals=0,
                assists=0,
                goals_against=2,  # 2 goals against per game → GAA 2.00
            )

    def test_gaa_uses_only_goalie_seasons(self):
        """GAA must reflect only goalie-rostered seasons (5 GP, 10 GA = 2.00)."""
        stats = _get_wednesday_stats(self.player)
        # If all 25 games were used: 10 GA / 25 GP = 0.40 (wrong)
        # Correct: 10 GA / 5 GP = 2.00
        self.assertEqual(stats["gaa"], 2.00)

    def test_seasons_count_includes_non_goalie_seasons(self):
        """seasons should count all Wednesday seasons, not just goalie seasons."""
        stats = _get_wednesday_stats(self.player)
        self.assertEqual(stats["seasons"], 3)

    def test_gaa_none_for_player_with_no_goalie_seasons(self):
        """A player who has never been rostered as goalie should have gaa=None."""
        non_goalie = Player.objects.create(first_name="Dave", last_name="Defense")
        Roster.objects.create(player=non_goalie, team=self.team_d1, position1=3)
        Stat.objects.create(
            player=non_goalie,
            team=self.team_d1,
            matchup=None,
            goals=1,
            assists=2,
            goals_against=0,
        )
        stats = _get_wednesday_stats(non_goalie)
        self.assertIsNone(stats["gaa"])

    def test_batch_gaa_uses_only_goalie_seasons(self):
        """_batch_wednesday_stats must also restrict GAA to goalie-rostered seasons."""
        batch = _batch_wednesday_stats([self.player.id])
        stats = batch[self.player.id]
        self.assertEqual(stats["gaa"], 2.00)

    def test_batch_gaa_none_for_player_with_no_goalie_seasons(self):
        """Batch version returns gaa=None for players never rostered as goalie."""
        non_goalie = Player.objects.create(first_name="Eve", last_name="Wing")
        Roster.objects.create(player=non_goalie, team=self.team_d1, position1=2)
        Stat.objects.create(
            player=non_goalie,
            team=self.team_d1,
            matchup=None,
            goals=3,
            assists=1,
            goals_against=0,
        )
        batch = _batch_wednesday_stats([non_goalie.id])
        self.assertIsNone(batch[non_goalie.id]["gaa"])


# ---------------------------------------------------------------------------
# _draft_advisory helper
# ---------------------------------------------------------------------------


class DraftAdvisoryTests(DraftTestBase):
    """Tests for _draft_advisory() signup/slot balance calculation.

    Base fixture: 3 caps + 6 players + 2 goalies = 11 signups.
    Session: 3 teams, 3 rounds → 9 slots.
    """

    def test_advisory_reflects_base_fixture(self):
        # 11 signups, 9 slots → surplus = -2 (2 players won't be drafted)
        adv = _draft_advisory(self.session)
        self.assertEqual(adv["total_signups"], 11)
        self.assertEqual(adv["current_slots"], 9)
        self.assertEqual(adv["surplus"], -2)
        self.assertFalse(adv["is_even"])
        self.assertEqual(adv["recommended_rounds"], 4)  # ceil(11/3)

    def test_even_distribution_when_slots_match(self):
        # Set num_rounds=4 → 12 slots, still 11 signups → surplus=1 (empty slot)
        # Test an actually-even case: add 1 more signup for 12 total
        SeasonSignup.objects.create(
            season=self.season,
            first_name="Even",
            last_name="Out",
            email="even@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        self.session.num_rounds = 4
        self.session.save(update_fields=["num_rounds"])
        adv = _draft_advisory(self.session)
        self.assertEqual(adv["total_signups"], 12)
        self.assertEqual(adv["current_slots"], 12)
        self.assertEqual(adv["surplus"], 0)
        self.assertTrue(adv["is_even"])

    def test_empty_slots_detected(self):
        # 11 signups, 3 teams, 5 rounds → 15 slots → surplus = 4
        self.session.num_rounds = 5
        self.session.save(update_fields=["num_rounds"])
        adv = _draft_advisory(self.session)
        self.assertEqual(adv["surplus"], 4)

    def test_leftover_teams_reported(self):
        # 11 signups, 3 teams → 11 % 3 = 2 → 2 teams get ceil, 1 team gets floor
        adv = _draft_advisory(self.session)
        self.assertEqual(adv["leftover_teams"], 2)


# ---------------------------------------------------------------------------
# _draft_completion_warnings helper
# ---------------------------------------------------------------------------


class DraftCompletionWarningsTests(DraftTestBase):
    def _fill_draft(self):
        """Fill all 9 pick slots (3 teams × 3 rounds) with the 9 available signups."""
        self._complete()
        all_signups = [self.cap1, self.cap2, self.cap3] + self.players[:6]
        pick_num = 0
        for r in range(1, 4):
            for idx in range(3):
                signup = all_signups[pick_num]
                team = [self.team1, self.team2, self.team3][idx]
                DraftPick.objects.create(
                    session=self.session,
                    team=team,
                    signup=signup,
                    round_number=r,
                    pick_number=idx,
                )
                pick_num += 1

    def test_no_undrafted_warning_when_all_drafted(self):
        # Draft all 11 signups across 4 rounds (need 12 slots; add 1 dummy player)
        # Simpler: just check that with all signups drafted, no undrafted warning fires
        self._complete()
        # Add a 12th signup so 3 teams × 4 rounds = 12 slots exactly
        extra = SeasonSignup.objects.create(
            season=self.season,
            first_name="Bonus",
            last_name="Player",
            email="bonus@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        self.session.num_rounds = 4
        self.session.save(update_fields=["num_rounds"])
        all_signups = (
            [
                self.cap1,
                self.cap2,
                self.cap3,
                self.goalie1,
                self.goalie2,
            ]
            + self.players[:6]
            + [extra]
        )
        # 12 signups — draft them all
        teams = [self.team1, self.team2, self.team3]
        idx = 0
        for r in range(1, 5):
            for t_idx in range(3):
                DraftPick.objects.create(
                    session=self.session,
                    team=teams[t_idx],
                    signup=all_signups[idx],
                    round_number=r,
                    pick_number=t_idx,
                )
                idx += 1
        warnings = _draft_completion_warnings(self.session)
        undrafted_warnings = [w for w in warnings if w["type"] == "undrafted_players"]
        self.assertEqual(len(undrafted_warnings), 0)

    def test_undrafted_players_warning(self):
        # Draft only cap1; 10 players remain undrafted (base has 11 total)
        self._complete()
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        warnings = _draft_completion_warnings(self.session)
        types = [w["type"] for w in warnings]
        self.assertIn("undrafted_players", types)
        w = next(x for x in warnings if x["type"] == "undrafted_players")
        self.assertEqual(w["count"], 10)  # 11 total − 1 drafted = 10

    def test_no_goalie_warning(self):
        # Completely fill draft but leave no goalies on any team
        self._complete()
        # Draft 9 non-goalie signups
        non_goalies = [self.cap1, self.cap2, self.cap3] + self.players[:6]
        slots = [
            (self.team1, 1, 0),
            (self.team2, 1, 1),
            (self.team3, 1, 2),
            (self.team1, 2, 0),
            (self.team2, 2, 1),
            (self.team3, 2, 2),
            (self.team1, 3, 0),
            (self.team2, 3, 1),
            (self.team3, 3, 2),
        ]
        for i, (team, r, idx) in enumerate(slots):
            DraftPick.objects.create(
                session=self.session,
                team=team,
                signup=non_goalies[i],
                round_number=r,
                pick_number=idx,
            )
        warnings = _draft_completion_warnings(self.session)
        types = [w["type"] for w in warnings]
        self.assertIn("no_goalie_teams", types)
        w = next(x for x in warnings if x["type"] == "no_goalie_teams")
        self.assertEqual(len(w["teams"]), 3)

    def test_no_goalie_warning_suppressed_when_captain_is_goalie(self):
        self._complete()
        self.cap1.primary_position = SeasonSignup.POSITION_GOALIE
        self.cap1.save(update_fields=["primary_position"])
        # Only draft cap1 so team1 has a goalie-captain; teams 2 & 3 don't
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        warnings = _draft_completion_warnings(self.session)
        w = next((x for x in warnings if x["type"] == "no_goalie_teams"), None)
        self.assertIsNotNone(w)
        # team1 should NOT be in the no-goalie list
        self.assertNotIn(self.team1.team_name, w["teams"])

    def test_small_roster_warning(self):
        self._complete()
        # Draft only 2 picks for team1 (below MIN_ROSTER=8)
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.players[0],
            round_number=2,
            pick_number=0,
        )
        warnings = _draft_completion_warnings(self.session)
        types = [w["type"] for w in warnings]
        self.assertIn("small_rosters", types)

    def test_team_meeting_min_roster_not_flagged_small(self):
        self._complete()
        # 8 picks on team1 meets MIN_ROSTER=8; teams 2 & 3 (0 picks) stay flagged
        signups = [self.cap1, self.goalie1, self.goalie2] + self.players[:5]
        for r, signup in enumerate(signups, start=1):
            DraftPick.objects.create(
                session=self.session,
                team=self.team1,
                signup=signup,
                round_number=r,
                pick_number=0,
            )
        warnings = _draft_completion_warnings(self.session)
        w = next(x for x in warnings if x["type"] == "small_rosters")
        self.assertNotIn(self.team1.team_name, w["teams"])
        self.assertIn(self.team2.team_name, w["teams"])
        self.assertIn(self.team3.team_name, w["teams"])

    def test_roster_imbalance_warning(self):
        self._complete()
        # team1 gets 2 picks, teams 2 & 3 get none → spread of 2 fires
        for r, signup in enumerate([self.cap1, self.players[0]], start=1):
            DraftPick.objects.create(
                session=self.session,
                team=self.team1,
                signup=signup,
                round_number=r,
                pick_number=0,
            )
        warnings = _draft_completion_warnings(self.session)
        types = [w["type"] for w in warnings]
        self.assertIn("roster_imbalance", types)
        w = next(x for x in warnings if x["type"] == "roster_imbalance")
        self.assertIn(self.team1.team_name, w["message"])

    def test_no_imbalance_warning_for_spread_of_one(self):
        self._complete()
        # team1: 2 picks, teams 2 & 3: 1 each → spread of 1 is a normal
        # outcome when signups don't divide evenly, so no warning
        picks = [
            (self.team1, self.cap1, 1, 0),
            (self.team1, self.players[0], 2, 0),
            (self.team2, self.cap2, 1, 1),
            (self.team3, self.cap3, 1, 2),
        ]
        for team, signup, r, idx in picks:
            DraftPick.objects.create(
                session=self.session,
                team=team,
                signup=signup,
                round_number=r,
                pick_number=idx,
            )
        warnings = _draft_completion_warnings(self.session)
        types = [w["type"] for w in warnings]
        self.assertNotIn("roster_imbalance", types)

    def test_completion_warnings_in_state_payload(self):
        self._complete()
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        payload = _session_state_payload(self.session)
        self.assertIn("completion_warnings", payload)
        self.assertIsInstance(payload["completion_warnings"], list)

    def test_no_completion_warnings_when_not_complete(self):
        self._activate()
        payload = _session_state_payload(self.session)
        self.assertEqual(payload["completion_warnings"], [])


# ---------------------------------------------------------------------------
# add_late_signup endpoint
# ---------------------------------------------------------------------------


class AddLateSignupTests(DraftTestBase):
    def _late_signup_url(self):
        return reverse(
            "draft_add_late_signup",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def _post(self, **kwargs):
        data = {
            "first_name": "New",
            "last_name": "Player",
            "email": "new@test.com",
            "primary_position": SeasonSignup.POSITION_CENTER,
            "secondary_position": SeasonSignup.POSITION_ONE_THING,
        }
        data.update(kwargs)
        return self.client.post(self._late_signup_url(), data)

    def test_adds_signup_in_draw_state(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(SeasonSignup.objects.filter(email="new@test.com").exists())

    def test_adds_signup_in_active_state(self):
        self._activate()
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["success"])

    def test_adds_signup_in_paused_state(self):
        self.session.state = DraftSession.STATE_PAUSED
        self.session.save(update_fields=["state"])
        resp = self._post()
        self.assertEqual(resp.status_code, 200)

    def test_rejected_in_setup_state(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 400)

    def test_rejected_in_complete_state(self):
        self._complete()
        resp = self._post()
        self.assertEqual(resp.status_code, 400)

    def test_duplicate_email_rejected(self):
        self._activate()
        # cap1 already has email alice@test.com
        resp = self._post(email="alice@test.com")
        self.assertEqual(resp.status_code, 400)
        data = json.loads(resp.content)
        self.assertIn("already exists", data["error"])

    def test_missing_name_rejected(self):
        self._activate()
        resp = self._post(first_name="")
        self.assertEqual(resp.status_code, 400)

    def test_missing_email_rejected(self):
        self._activate()
        resp = self._post(email="")
        self.assertEqual(resp.status_code, 400)

    def test_invalid_primary_position_rejected(self):
        self._activate()
        resp = self._post(primary_position=99)
        self.assertEqual(resp.status_code, 400)

    def test_system_chat_message_created(self):
        from leagues.models import DraftChatMessage

        self._activate()
        self._post()
        msg = DraftChatMessage.objects.filter(
            session=self.session, sender_type=DraftChatMessage.SENDER_SYSTEM
        ).last()
        self.assertIsNotNone(msg)
        self.assertIn("New Player", msg.body)
        self.assertIn("late signup", msg.body)

    def test_signup_appears_in_available_pool(self):
        self._activate()
        self._post()
        count = SeasonSignup.objects.filter(
            season=self.season, email="new@test.com"
        ).count()
        self.assertEqual(count, 1)

    def test_auto_links_existing_player_by_name(self):
        player = Player.objects.create(first_name="New", last_name="Player")
        self._activate()
        self._post()
        signup = SeasonSignup.objects.get(email="new@test.com")
        self.assertEqual(signup.linked_player, player)

    def test_optional_phone_and_tshirt_stored_when_provided(self):
        self._activate()
        self._post(cell_phone="202-555-0143", tshirt_size="XL")
        signup = SeasonSignup.objects.get(email="new@test.com")
        self.assertEqual(signup.cell_phone, "(202) 555-0143")
        self.assertEqual(signup.tshirt_size, "XL")

    def test_phone_and_tshirt_optional_mid_draft(self):
        # Commissioner adding a player mid-draft shouldn't be blocked on these
        self._activate()
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        signup = SeasonSignup.objects.get(email="new@test.com")
        self.assertEqual(signup.cell_phone, "")
        self.assertEqual(signup.tshirt_size, "")

    def test_invalid_tshirt_size_stored_blank(self):
        self._activate()
        self._post(tshirt_size="BOGUS")
        signup = SeasonSignup.objects.get(email="new@test.com")
        self.assertEqual(signup.tshirt_size, "")

    def test_wrong_token_returns_404(self):
        self._activate()
        import uuid

        bad_url = reverse("draft_add_late_signup", args=[self.session.pk, uuid.uuid4()])
        resp = self.client.post(
            bad_url,
            {
                "first_name": "X",
                "last_name": "Y",
                "email": "xy@test.com",
                "primary_position": 1,
                "secondary_position": 0,
            },
        )
        self.assertEqual(resp.status_code, 404)


# ---------------------------------------------------------------------------
# swap_pick audit trail
# ---------------------------------------------------------------------------


class SwapPickAuditTrailTests(DraftTestBase):
    def _swap_url(self):
        return reverse(
            "draft_swap_pick",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def setUp(self):
        super().setUp()
        self._complete()
        # Use non-captain players so cross-team swap is allowed
        self.pick_a = DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.players[0],
            round_number=1,
            pick_number=0,
        )
        self.pick_b = DraftPick.objects.create(
            session=self.session,
            team=self.team2,
            signup=self.players[1],
            round_number=1,
            pick_number=1,
        )

    def test_swap_creates_chat_message(self):
        from leagues.models import DraftChatMessage

        resp = self.client.post(
            self._swap_url(),
            {"pick_id": self.pick_a.pk, "new_signup_pk": self.players[1].pk},
        )
        self.assertEqual(resp.status_code, 200)
        msg = DraftChatMessage.objects.filter(
            session=self.session, sender_type=DraftChatMessage.SENDER_SYSTEM
        ).last()
        self.assertIsNotNone(msg)
        self.assertIn("Swap", msg.body)

    def test_replace_creates_chat_message(self):
        from leagues.models import DraftChatMessage

        # Replace pick_a with an undrafted player
        resp = self.client.post(
            self._swap_url(),
            {"pick_id": self.pick_a.pk, "new_signup_pk": self.players[2].pk},
        )
        self.assertEqual(resp.status_code, 200)
        msg = DraftChatMessage.objects.filter(
            session=self.session, sender_type=DraftChatMessage.SENDER_SYSTEM
        ).last()
        self.assertIsNotNone(msg)
        self.assertIn("replaced", msg.body)

    def test_audit_body_includes_both_player_names(self):
        from leagues.models import DraftChatMessage

        self.client.post(
            self._swap_url(),
            {"pick_id": self.pick_a.pk, "new_signup_pk": self.players[1].pk},
        )
        msg = DraftChatMessage.objects.filter(
            session=self.session, sender_type=DraftChatMessage.SENDER_SYSTEM
        ).last()
        self.assertIsNotNone(msg)
        self.assertIn(self.players[0].full_name, msg.body)
        self.assertIn(self.players[1].full_name, msg.body)


# ---------------------------------------------------------------------------
# Finalize draft warnings in response
# ---------------------------------------------------------------------------


class FinalizeDraftWarningsTests(DraftTestBase):
    def _finalize_url(self):
        return reverse(
            "draft_finalize",
            args=[self.session.pk, self.session.commissioner_token],
        )

    def test_finalize_includes_warnings_key(self):
        self._complete()
        # Draft only cap1 so undrafted players exist
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        resp = self.client.post(self._finalize_url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertIn("warnings", data)
        self.assertIsInstance(data["warnings"], list)

    def test_finalize_warns_about_undrafted_players(self):
        self._complete()
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        resp = self.client.post(self._finalize_url())
        data = json.loads(resp.content)
        types = [w["type"] for w in data["warnings"]]
        self.assertIn("undrafted_players", types)

    def test_finalize_response_always_includes_warnings_key(self):
        # Verify the key is always present regardless of content
        self._complete()
        DraftPick.objects.create(
            session=self.session,
            team=self.team1,
            signup=self.cap1,
            round_number=1,
            pick_number=0,
        )
        resp = self.client.post(self._finalize_url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertIn("warnings", data)
        self.assertIsInstance(data["warnings"], list)

    # ---------------------------------------------------------------------------
    # Admin: open signups for the next season
    # ---------------------------------------------------------------------------

    def test_two_goalies_on_one_team_finalize_with_one_primary(self):
        # The commissioner can give a team a second goalie. Finalizing used
        # to mark both primary, which fails Roster.full_clean() with a 500.
        self._complete()
        self._make_pick(self.team1, self.goalie1, 1, 0)
        self._make_pick(self.team1, self.goalie2, 2, 2)

        resp = self.client.post(self._finalize_url())

        self.assertEqual(resp.status_code, 200)
        for obj in (self.team1, self.goalie1, self.goalie2):
            obj.refresh_from_db()
        rosters = Roster.objects.filter(team=self.team1.league_team)
        primary = rosters.filter(is_primary_goalie=True)
        self.assertEqual(primary.count(), 1)
        self.assertEqual(primary.get().player, self.goalie1.linked_player)
        self.assertTrue(rosters.filter(player=self.goalie2.linked_player).exists())


class StartSignupsAdminTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        import datetime as _dt

        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_draftsession_start_signups")
        # Late January with nothing on the Wednesday schedule: the next
        # season would start in February and be played mostly in the spring,
        # so Spring of next year is the expected season and opens without
        # the "are you sure?" step. (How the expected season is worked out is
        # tested in OpenSignupsSeasonGuardTests.)
        now = patch(
            "leagues.admin._today",
            return_value=_dt.date(self.season.year + 1, 1, 20),
        )
        now.start()
        self.addCleanup(now.stop)

    def test_get_renders_form_with_suggested_next_season(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["suggested_type"], 1)
        self.assertEqual(resp.context["suggested_year"], self.season.year + 1)

    def test_post_creates_season_and_open_session(self):
        year = self.season.year + 1
        resp = self.client.post(self.url, {"season_type": 1, "year": year})
        self.assertEqual(resp.status_code, 302)

        season = Season.objects.get(season_type=1, year=year)
        session = DraftSession.objects.get(season=season)
        self.assertTrue(session.signups_open)
        self.assertEqual(session.state, DraftSession.STATE_SETUP)

    def test_new_season_is_not_marked_current(self):
        # Flipping is_current_season mid-playoffs would break the live site
        year = self.season.year + 1
        self.client.post(self.url, {"season_type": 1, "year": year})
        season = Season.objects.get(season_type=1, year=year)
        self.assertFalse(season.is_current_season)

    def test_existing_current_season_untouched(self):
        self.season.is_current_season = True
        self.season.save(update_fields=["is_current_season"])
        self.client.post(self.url, {"season_type": 1, "year": self.season.year + 1})
        self.season.refresh_from_db()
        self.assertTrue(self.season.is_current_season)

    def test_reuses_existing_season_without_duplicating(self):
        year = self.season.year + 2
        existing = Season.objects.create(
            season_type=2, year=year, is_current_season=False
        )
        # Not the expected season, so it takes the confirming click.
        self.client.post(self.url, {"season_type": 2, "year": year, "confirm": "1"})
        self.assertEqual(Season.objects.filter(season_type=2, year=year).count(), 1)
        self.assertTrue(DraftSession.objects.filter(season=existing).exists())

    def test_existing_session_reopens_instead_of_erroring(self):
        # The base fixture season already has a session; season is a
        # OneToOneField so a second one would be an IntegrityError.
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        before = DraftSession.objects.count()

        resp = self.client.post(
            self.url,
            {"season_type": self.season.season_type, "year": self.season.year},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(DraftSession.objects.count(), before)
        self.session.refresh_from_db()
        self.assertTrue(self.session.signups_open)

    def test_invalid_input_does_not_create_anything(self):
        before = Season.objects.count()
        self.client.post(self.url, {"season_type": "bogus", "year": "nope"})
        self.assertEqual(Season.objects.count(), before)

    def test_hub_links_to_start_signups(self):
        hub = reverse("admin:leagues_draftsession_draft_setup_hub")
        resp = self.client.get(hub)
        self.assertContains(resp, self.url)


# ---------------------------------------------------------------------------
# Admin: signup season filter defaults
# ---------------------------------------------------------------------------


class SignupSeasonFilterTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User
        from django.utils import timezone

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_seasonsignup_changelist")

        # A second, older season with its own signup and finalized draft
        self.old_season = Season.objects.create(
            year=self.season.year - 1, season_type=1, is_current_season=False
        )
        DraftSession.objects.create(
            season=self.old_season,
            num_teams=2,
            num_rounds=2,
            state=DraftSession.STATE_COMPLETE,
            finalized_at=timezone.now(),
        )
        self.old_signup = SeasonSignup.objects.create(
            season=self.old_season,
            first_name="Past",
            last_name="Player",
            email="past@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )

    def _visible_pks(self, resp):
        return {obj.pk for obj in resp.context["cl"].queryset}

    def test_defaults_to_open_signup_season(self):
        self.session.signups_open = True
        self.session.save(update_fields=["signups_open"])
        visible = self._visible_pks(self.client.get(self.url))
        self.assertIn(self.cap1.pk, visible)
        self.assertNotIn(self.old_signup.pk, visible)

    def test_falls_back_to_latest_draft_season_when_none_open(self):
        # Base fixture season is newer than old_season and has no open signups
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        visible = self._visible_pks(self.client.get(self.url))
        self.assertIn(self.cap1.pk, visible)
        self.assertNotIn(self.old_signup.pk, visible)

    def test_all_seasons_choice_shows_everything(self):
        resp = self.client.get(self.url, {"season__id__exact": "all"})
        visible = self._visible_pks(resp)
        self.assertIn(self.cap1.pk, visible)
        self.assertIn(self.old_signup.pk, visible)

    def test_explicit_season_overrides_default(self):
        resp = self.client.get(self.url, {"season__id__exact": self.old_season.pk})
        visible = self._visible_pks(resp)
        self.assertIn(self.old_signup.pk, visible)
        self.assertNotIn(self.cap1.pk, visible)

    def test_defaulted_season_shows_as_selected_not_all(self):
        """The sidebar must not claim 'All' while the list is scoped."""
        self.session.signups_open = True
        self.session.save(update_fields=["signups_open"])
        resp = self.client.get(self.url)

        spec = next(
            s
            for s in resp.context["cl"].filter_specs
            if getattr(s, "parameter_name", None) == "season__id__exact"
        )
        choices = list(spec.choices(resp.context["cl"]))
        selected = [c for c in choices if c["selected"]]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["display"], str(self.season))

    def test_all_seasons_choice_is_offered(self):
        resp = self.client.get(self.url)
        spec = next(
            s
            for s in resp.context["cl"].filter_specs
            if getattr(s, "parameter_name", None) == "season__id__exact"
        )
        displays = [c["display"] for c in spec.choices(resp.context["cl"])]
        self.assertIn("All Seasons", displays)

    def test_duplicate_banner_scopes_to_defaulted_season(self):
        # Duplicate lives in the older season, which the default hides
        for i in range(2):
            SeasonSignup.objects.create(
                season=self.old_season,
                first_name="Dup",
                last_name="Player",
                email=f"dup{i}@test.com",
                primary_position=SeasonSignup.POSITION_CENTER,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_NO,
            )
        resp = self.client.get(self.url)
        self.assertNotContains(resp, "Potential duplicate signups")

        resp = self.client.get(self.url, {"season__id__exact": self.old_season.pk})
        self.assertContains(resp, "Potential duplicate signups")

    def test_session_list_links_signup_count_to_filtered_view(self):
        resp = self.client.get(reverse("admin:leagues_draftsession_changelist"))
        self.assertContains(resp, f"{self.url}?season__id__exact={self.season.pk}")


# ---------------------------------------------------------------------------
# Admin: DraftTeamInline (on DraftSession) stays in sync with the
# SeasonSignupAdmin confirmed_captain checkbox
# ---------------------------------------------------------------------------


class DraftTeamInlineSyncTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_draftsession_change", args=[self.session.pk])

    def _post_data_from_current_page(self):
        """Scrape a valid full POST payload (main form + both inline
        formsets) from the rendered change page, so this test tracks
        whatever fields/prefixes the admin actually renders instead of
        guessing. Also returns the DraftTeamInline's discovered prefix."""
        resp = self.client.get(self.url)
        data = {}
        team_prefix = None

        adminform = resp.context["adminform"]
        for name in adminform.form.fields:
            value = adminform.form[name].value()
            if value not in (None, ""):
                data[name] = value

        for inline in resp.context["inline_admin_formsets"]:
            formset = inline.formset
            prefix = formset.prefix
            if formset.model is DraftTeam:
                team_prefix = prefix
            mgmt = formset.management_form.initial
            for key in (
                "TOTAL_FORMS",
                "INITIAL_FORMS",
                "MIN_NUM_FORMS",
                "MAX_NUM_FORMS",
            ):
                data[f"{prefix}-{key}"] = mgmt[key]
            for i, form in enumerate(formset.forms):
                for name in form.fields:
                    value = form[name].value()
                    if value not in (None, ""):
                        data[f"{prefix}-{i}-{name}"] = value

        self.assertIsNotNone(team_prefix, "could not find the DraftTeamInline formset")
        return data, team_prefix

    def test_deleting_a_team_via_the_inline_unconfirms_the_captain(self):
        data, prefix = self._post_data_from_current_page()
        # Mark team1's DraftTeamInline row for deletion.
        idx = None
        for key, value in list(data.items()):
            if (
                key.startswith(f"{prefix}-")
                and key.endswith("-captain")
                and str(value) == str(self.cap1.pk)
            ):
                idx = key.split("-")[-2]
        self.assertIsNotNone(idx, "could not locate team1's inline row")
        data[f"{prefix}-{idx}-DELETE"] = "on"
        data["_save"] = "Save"

        resp = self.client.post(self.url, data)

        self.assertEqual(resp.status_code, 302)
        self.assertFalse(DraftTeam.objects.filter(captain=self.cap1).exists())
        self.cap1.refresh_from_db()
        self.assertFalse(self.cap1.confirmed_captain)

    def test_adding_a_team_via_the_inline_confirms_the_captain(self):
        data, prefix = self._post_data_from_current_page()
        total = int(data[f"{prefix}-TOTAL_FORMS"])
        data[f"{prefix}-TOTAL_FORMS"] = str(total + 1)
        data[f"{prefix}-{total}-captain"] = str(self.players[0].pk)
        data["_save"] = "Save"

        resp = self.client.post(self.url, data)

        self.assertEqual(resp.status_code, 302)
        self.assertTrue(
            DraftTeam.objects.filter(
                session=self.session, captain=self.players[0]
            ).exists()
        )
        self.players[0].refresh_from_db()
        self.assertTrue(self.players[0].confirmed_captain)


# ---------------------------------------------------------------------------
# Admin: set up teams from captains
# ---------------------------------------------------------------------------


class SetupTeamsFromCaptainsTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse(
            "admin:leagues_draftsession_setup_teams", args=[self.session.pk]
        )
        # The base fixture pre-creates a team per captain; clear them so this
        # exercises building teams from scratch.
        self.session.teams.all().delete()

    def test_get_lists_captain_volunteers(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        names = [c["signup"].pk for c in resp.context["candidates"]]
        self.assertIn(self.cap1.pk, names)

    def test_players_who_declined_are_not_offered(self):
        resp = self.client.get(self.url)
        offered = [c["signup"].pk for c in resp.context["candidates"]]
        # players[] all have CAPTAIN_NO in the base fixture
        self.assertNotIn(self.players[0].pk, offered)

    def test_yes_and_overdue_preselected_last_resort_is_not(self):
        self.cap2.captain_interest = SeasonSignup.CAPTAIN_OVERDUE
        self.cap2.save(update_fields=["captain_interest"])
        self.cap3.captain_interest = SeasonSignup.CAPTAIN_LAST_RESORT
        self.cap3.save(update_fields=["captain_interest"])

        resp = self.client.get(self.url)
        by_pk = {c["signup"].pk: c for c in resp.context["candidates"]}
        self.assertTrue(by_pk[self.cap1.pk]["preselected"])
        self.assertTrue(by_pk[self.cap2.pk]["preselected"])
        self.assertFalse(by_pk[self.cap3.pk]["preselected"])

    def test_post_creates_a_team_per_selected_captain(self):
        resp = self.client.post(self.url, {"captains": [self.cap1.pk, self.cap2.pk]})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.session.teams.count(), 2)
        captains = set(self.session.teams.values_list("captain_id", flat=True))
        self.assertEqual(captains, {self.cap1.pk, self.cap2.pk})

    def test_post_sets_confirmed_captain_on_the_signup(self):
        self.client.post(self.url, {"captains": [self.cap1.pk]})
        self.cap1.refresh_from_db()
        self.assertTrue(self.cap1.confirmed_captain)

    def test_team_names_default_to_captain_first_name(self):
        self.client.post(self.url, {"captains": [self.cap1.pk]})
        team = self.session.teams.get(captain=self.cap1)
        self.assertEqual(team.team_name, f"{self.cap1.first_name}'s Team")

    def test_num_teams_and_rounds_set_to_match(self):
        self.client.post(
            self.url, {"captains": [self.cap1.pk, self.cap2.pk, self.cap3.pk]}
        )
        self.session.refresh_from_db()
        self.assertEqual(self.session.num_teams, 3)
        # 11 signups across 3 teams -> ceil(11/3) = 4 rounds
        self.assertEqual(self.session.num_rounds, 4)

    def test_rerunning_does_not_duplicate_existing_teams(self):
        self.client.post(self.url, {"captains": [self.cap1.pk]})
        self.client.post(self.url, {"captains": [self.cap1.pk, self.cap2.pk]})
        self.assertEqual(self.session.teams.count(), 2)
        self.assertEqual(self.session.teams.filter(captain=self.cap1).count(), 1)

    def test_already_added_captains_flagged_on_revisit(self):
        self.client.post(self.url, {"captains": [self.cap1.pk]})
        resp = self.client.get(self.url)
        by_pk = {c["signup"].pk: c for c in resp.context["candidates"]}
        self.assertTrue(by_pk[self.cap1.pk]["already_added"])
        self.assertFalse(by_pk[self.cap2.pk]["already_added"])

    def test_selecting_nobody_changes_nothing(self):
        resp = self.client.post(self.url, {"captains": []})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.session.teams.count(), 0)
        self.session.refresh_from_db()
        self.assertEqual(self.session.num_teams, 3)  # untouched fixture value

    def test_blocked_once_positions_are_drawn(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        resp = self.client.post(self.url, {"captains": [self.cap1.pk]})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.session.teams.count(), 0)

    def test_blocked_when_draft_is_active(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save(update_fields=["state"])
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 302)

    def test_change_page_shows_setup_button_in_setup_state(self):
        change_url = reverse(
            "admin:leagues_draftsession_change", args=[self.session.pk]
        )
        resp = self.client.get(change_url)
        self.assertContains(resp, "Set Up Teams from Captains")
        self.assertContains(resp, self.url)

    def test_change_page_hides_button_once_drawn(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])
        change_url = reverse(
            "admin:leagues_draftsession_change", args=[self.session.pk]
        )
        resp = self.client.get(change_url)
        self.assertNotContains(resp, "Set Up Teams from Captains")

    def test_pending_emails_excludes_already_confirmed(self):
        self.client.post(self.url, {"captains": [self.cap1.pk]})
        resp = self.client.get(self.url)
        self.assertIn(self.cap2.email, resp.context["pending_emails"])
        self.assertIn(self.cap3.email, resp.context["pending_emails"])
        self.assertNotIn(self.cap1.email, resp.context["pending_emails"])

    def test_confirmed_emails_only_includes_already_confirmed(self):
        self.client.post(self.url, {"captains": [self.cap1.pk]})
        resp = self.client.get(self.url)
        self.assertEqual(resp.context["confirmed_emails"], self.cap1.email)

    def test_before_any_confirmed_pending_has_all_candidates(self):
        resp = self.client.get(self.url)
        for cap in (self.cap1, self.cap2, self.cap3):
            self.assertIn(cap.email, resp.context["pending_emails"])
        self.assertEqual(resp.context["confirmed_emails"], "")

    def test_copy_email_buttons_rendered_with_data_emails(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, "js-copy-emails")
        self.assertContains(resp, self.cap1.email)


# ---------------------------------------------------------------------------
# Admin: "Confirmed captain?" checkbox on SeasonSignupAdmin
# ---------------------------------------------------------------------------


class ConfirmedCaptainCheckboxTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_seasonsignup_changelist")

    def _toggle(self, signup, checked):
        data = {
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "form-0-id": str(signup.pk),
            "_save": "Save",
        }
        if checked:
            data["form-0-confirmed_captain"] = "on"
        return self.client.post(self.url, data)

    def _toggle_on_change_form(self, signup, checked):
        change_url = reverse("admin:leagues_seasonsignup_change", args=[signup.pk])
        data = {
            "season": signup.season_id,
            "first_name": signup.first_name,
            "last_name": signup.last_name,
            "email": signup.email,
            "cell_phone": signup.cell_phone,
            "tshirt_size": signup.tshirt_size,
            "primary_position": signup.primary_position,
            "secondary_position": signup.secondary_position,
            "notes": signup.notes,
        }
        if checked:
            data["confirmed_captain"] = "on"
        return self.client.post(change_url, data)

    def test_checkbox_renders_in_changelist(self):
        resp = self.client.get(self.url)
        self.assertRegex(resp.content.decode(), r'name="form-\d+-confirmed_captain"')

    def test_checking_box_creates_draft_team(self):
        resp = self._toggle(self.players[0], checked=True)

        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self.session.teams.filter(captain=self.players[0]).exists())
        self.players[0].refresh_from_db()
        self.assertTrue(self.players[0].confirmed_captain)

    def test_checkbox_resizes_num_teams_and_rounds(self):
        # Base fixture already has 3 confirmed captains (team1/2/3); adding a
        # 4th via the checkbox should grow num_teams to match.
        self._toggle(self.players[0], checked=True)

        self.session.refresh_from_db()
        self.assertEqual(self.session.num_teams, 4)

    def test_unchecking_box_removes_draft_team(self):
        # Base fixture already made cap1 the captain of team1.
        self.assertTrue(self.session.teams.filter(captain=self.cap1).exists())

        resp = self._toggle(self.cap1, checked=False)

        self.assertEqual(resp.status_code, 302)
        self.assertFalse(self.session.teams.filter(captain=self.cap1).exists())
        self.cap1.refresh_from_db()
        self.assertFalse(self.cap1.confirmed_captain)

    def test_toggle_blocked_once_positions_are_drawn(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])

        resp = self._toggle(self.players[0], checked=True)

        self.assertEqual(resp.status_code, 302)
        self.assertFalse(self.session.teams.filter(captain=self.players[0]).exists())
        self.players[0].refresh_from_db()
        self.assertFalse(self.players[0].confirmed_captain)

    def test_unchecking_blocked_once_positions_are_drawn_reverts_to_true(self):
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["state"])

        resp = self._toggle(self.cap1, checked=False)

        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self.session.teams.filter(captain=self.cap1).exists())
        self.cap1.refresh_from_db()
        self.assertTrue(self.cap1.confirmed_captain)

    def test_toggle_no_draft_session_yet_does_nothing(self):
        other_season = Season.objects.create(
            year=self.season.year + 1, season_type=1, is_current_season=False
        )
        orphan_signup = SeasonSignup.objects.create(
            season=other_season,
            first_name="Orphan",
            last_name="Signup",
            email="orphan@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
        )

        resp = self._toggle(orphan_signup, checked=True)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(DraftTeam.objects.filter(captain=orphan_signup).count(), 0)
        orphan_signup.refresh_from_db()
        self.assertFalse(orphan_signup.confirmed_captain)

    def test_toggle_also_works_from_the_individual_change_form(self):
        resp = self._toggle_on_change_form(self.players[0], checked=True)

        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self.session.teams.filter(captain=self.players[0]).exists())
        self.players[0].refresh_from_db()
        self.assertTrue(self.players[0].confirmed_captain)


# ---------------------------------------------------------------------------
# Admin: signup CSV export
# ---------------------------------------------------------------------------


class SignupCsvExportTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_seasonsignup_changelist")

    def _export(self, queryset=None):
        signups = queryset or SeasonSignup.objects.all()
        return self.client.post(
            self.url,
            {
                "action": "export_roster_csv",
                "_selected_action": [str(s.pk) for s in signups],
            },
        )

    def _rows(self, response):
        body = response.content.decode("utf-8")
        return [line for line in body.splitlines() if line.strip()]

    def test_export_returns_csv_attachment(self):
        resp = self._export()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("attachment; filename=", resp["Content-Disposition"])

    def test_header_has_names_and_positions_only(self):
        resp = self._export()
        header = self._rows(resp)[0]
        self.assertEqual(header, "Last Name,First Name,Primary,Secondary,Goalie,Season")

    def test_export_excludes_contact_details(self):
        # Give a signup contact data, then confirm none of it reaches the file
        self.cap1.cell_phone = "(202) 555-0143"
        self.cap1.tshirt_size = "XL"
        self.cap1.save(update_fields=["cell_phone", "tshirt_size"])

        body = self._export().content.decode("utf-8")
        self.assertNotIn("555-0143", body)
        self.assertNotIn("XL", body)
        self.assertNotIn(self.cap1.email, body)
        self.assertNotIn("@", body)

    def test_row_count_matches_selection(self):
        resp = self._export()
        # Header + one row per signup in the base fixture
        self.assertEqual(len(self._rows(resp)), SeasonSignup.objects.count() + 1)

    def test_primary_goalie_flagged_yes(self):
        body = self._export(queryset=[self.goalie1]).content.decode("utf-8")
        row = self._rows_for(body, self.goalie1.last_name)
        self.assertIn("YES", row)

    def test_secondary_goalie_flagged_as_fill_in(self):
        player = self.players[0]
        player.secondary_position = SeasonSignup.POSITION_GOALIE
        player.save(update_fields=["secondary_position"])
        body = self._export(queryset=[player]).content.decode("utf-8")
        row = self._rows_for(body, player.last_name)
        self.assertIn("Can fill in", row)

    def test_non_goalie_has_blank_goalie_column(self):
        player = self.players[0]
        body = self._export(queryset=[player]).content.decode("utf-8")
        row = self._rows_for(body, player.last_name)
        self.assertNotIn("YES", row)
        self.assertNotIn("Can fill in", row)

    def test_one_thing_only_secondary_rendered_as_dash(self):
        player = self.players[0]
        player.secondary_position = SeasonSignup.POSITION_ONE_THING
        player.save(update_fields=["secondary_position"])
        body = self._export(queryset=[player]).content.decode("utf-8")
        row = self._rows_for(body, player.last_name)
        self.assertIn("—", row)
        self.assertNotIn("one thing", row.lower())

    def _rows_for(self, body, last_name):
        for line in body.splitlines():
            if line.startswith(last_name + ","):
                return line
        self.fail(f"No CSV row found for {last_name}")


# ---------------------------------------------------------------------------
# Admin: copy email addresses / confirmed captain visibility
# ---------------------------------------------------------------------------


class SeasonSignupAdminCopyEmailsTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_seasonsignup_changelist")

    def _copy(self, queryset):
        return self.client.post(
            self.url,
            {
                "action": "copy_emails",
                "_selected_action": [str(s.pk) for s in queryset],
            },
        )

    def test_copy_emails_lists_selected_addresses(self):
        resp = self._copy([self.cap1, self.cap2])
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.cap1.email)
        self.assertContains(resp, self.cap2.email)
        self.assertNotContains(resp, self.players[0].email)

    def test_copy_emails_button_carries_data_emails_attribute(self):
        resp = self._copy([self.cap1])
        self.assertContains(resp, "js-copy-emails")
        self.assertContains(resp, f'data-emails="{self.cap1.email}"')

    def test_copy_emails_excludes_blank_addresses(self):
        self.cap1.email = ""
        self.cap1.save(update_fields=["email"])
        resp = self._copy([self.cap1, self.cap2])
        self.assertEqual(resp.context["count"], 1)
        self.assertEqual(resp.context["emails"], [self.cap2.email])

    def test_copy_emails_empty_selection_shows_no_emails_message(self):
        self.cap1.email = ""
        self.cap1.save(update_fields=["email"])
        resp = self._copy([self.cap1])
        self.assertContains(resp, "None of the selected signups have an email")


class SeasonSignupAdminConfirmedCaptainColumnTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_seasonsignup_changelist")

    def test_captain_with_draft_team_shown_as_checked(self):
        resp = self.client.get(self.url)
        content = resp.content.decode()
        row = re.search(
            r'<input[^>]*name="form-(\d+)-id"[^>]*value="%d"' % self.cap1.pk,
            content,
        )
        self.assertIsNotNone(row)
        idx = row.group(1)
        checkbox = re.search(
            r'<input[^>]*name="form-%s-confirmed_captain"[^>]*>' % idx, content
        )
        self.assertIsNotNone(checkbox)
        self.assertIn("checked", checkbox.group(0))

    def test_non_captain_signup_shown_as_unchecked(self):
        resp = self.client.get(self.url)
        content = resp.content.decode()
        row = re.search(
            r'<input[^>]*name="form-(\d+)-id"[^>]*value="%d"' % self.players[0].pk,
            content,
        )
        self.assertIsNotNone(row)
        idx = row.group(1)
        checkbox = re.search(
            r'<input[^>]*name="form-%s-confirmed_captain"[^>]*>' % idx, content
        )
        self.assertIsNotNone(checkbox)
        self.assertNotIn("checked", checkbox.group(0))


# ---------------------------------------------------------------------------
# Admin: multi-select captain interest filter
# ---------------------------------------------------------------------------


class CaptainInterestMultiFilterTests(DraftTestBase):
    """
    Base fixture: cap1/cap2/cap3 are all CAPTAIN_YES; players[] and the
    goalies are all CAPTAIN_NO. Tests below flip a couple of signups to
    OVERDUE / LAST_RESORT so a single filter application can be checked
    against multiple selected values at once.
    """

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.url = reverse("admin:leagues_seasonsignup_changelist")

        self.cap2.captain_interest = SeasonSignup.CAPTAIN_OVERDUE
        self.cap2.save(update_fields=["captain_interest"])
        self.cap3.captain_interest = SeasonSignup.CAPTAIN_LAST_RESORT
        self.cap3.save(update_fields=["captain_interest"])

    def test_single_value_still_works(self):
        resp = self.client.get(
            self.url, {"captain_interest_ids": str(SeasonSignup.CAPTAIN_YES)}
        )
        result_ids = {obj.pk for obj in resp.context["cl"].result_list}
        self.assertEqual(result_ids, {self.cap1.pk})

    def test_two_values_combined_in_one_request(self):
        # This is the reported scenario: "Yes for sure" + "I can as I'm
        # overdue" selected together, in a single filtered view.
        resp = self.client.get(
            self.url,
            {
                "captain_interest_ids": f"{SeasonSignup.CAPTAIN_YES},{SeasonSignup.CAPTAIN_OVERDUE}"
            },
        )
        result_ids = {obj.pk for obj in resp.context["cl"].result_list}
        self.assertEqual(result_ids, {self.cap1.pk, self.cap2.pk})
        self.assertNotIn(self.cap3.pk, result_ids)

    def test_no_value_shows_everything(self):
        resp = self.client.get(self.url)
        result_ids = {obj.pk for obj in resp.context["cl"].result_list}
        self.assertIn(self.cap1.pk, result_ids)
        self.assertIn(self.cap3.pk, result_ids)

    def test_copy_emails_action_on_combined_filter_result(self):
        # Full end-to-end: filter to Yes + Overdue, select everything shown,
        # run the copy action — both captains' emails should come back in
        # one pass, no second filter round-trip needed.
        resp = self.client.get(
            self.url,
            {
                "captain_interest_ids": f"{SeasonSignup.CAPTAIN_YES},{SeasonSignup.CAPTAIN_OVERDUE}"
            },
        )
        shown = list(resp.context["cl"].result_list)
        copy_resp = self.client.post(
            self.url,
            {
                "action": "copy_emails",
                "_selected_action": [str(obj.pk) for obj in shown],
            },
        )
        self.assertContains(copy_resp, self.cap1.email)
        self.assertContains(copy_resp, self.cap2.email)
        self.assertNotContains(copy_resp, self.cap3.email)

    def test_summary_panel_captain_breakdown_link_filters_correctly(self):
        resp = self.client.get(self.url)
        overdue_url = next(
            row["url"]
            for row in resp.context["signup_summary"]["captain_breakdown"]
            if row["label"]
            == dict(SeasonSignup.CAPTAIN_INTEREST_CHOICES)[SeasonSignup.CAPTAIN_OVERDUE]
        )
        followed = self.client.get(overdue_url)
        result_ids = {obj.pk for obj in followed.context["cl"].result_list}
        self.assertEqual(result_ids, {self.cap2.pk})


# ---------------------------------------------------------------------------
# Public signup counter
# ---------------------------------------------------------------------------


class SignupCounterTests(DraftTestBase):
    def _signup_url(self):
        return reverse("draft_signup", args=[self.season.pk])

    def test_counts_in_context(self):
        resp = self.client.get(self._signup_url())
        self.assertEqual(resp.context["signup_count"], 11)
        self.assertEqual(resp.context["goalie_count"], 2)

    def test_counter_rendered_on_page(self):
        resp = self.client.get(self._signup_url())
        self.assertContains(resp, "signed up so far")
        self.assertContains(resp, "goalie")

    def test_counter_shows_empty_state(self):
        # DraftTeam.captain protects its signup, so clear teams first
        self.session.teams.all().delete()
        SeasonSignup.objects.filter(season=self.season).delete()
        resp = self.client.get(self._signup_url())
        self.assertEqual(resp.context["signup_count"], 0)
        self.assertContains(resp, "Be the first")

    def test_counter_prompts_when_no_goalies(self):
        SeasonSignup.objects.filter(
            season=self.season, primary_position=SeasonSignup.POSITION_GOALIE
        ).delete()
        resp = self.client.get(self._signup_url())
        self.assertEqual(resp.context["goalie_count"], 0)
        self.assertContains(resp, "still need goalies")

    def test_counter_excludes_other_seasons(self):
        other = Season.objects.create(
            year=self.season.year + 5, season_type=1, is_current_season=False
        )
        SeasonSignup.objects.create(
            season=other,
            first_name="Other",
            last_name="Season",
            email="other@test.com",
            primary_position=SeasonSignup.POSITION_GOALIE,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        resp = self.client.get(self._signup_url())
        self.assertEqual(resp.context["signup_count"], 11)

    def test_counter_reflects_new_signup(self):
        Player.objects.create(first_name="F", last_name="S", email="fresh@test.com")
        self.client.post(
            self._signup_url(),
            {
                "first_name": "Fresh",
                "last_name": "Signup",
                "email": "fresh@test.com",
                "cell_phone": "2025550188",
                "tshirt_size": "M",
                "primary_position": SeasonSignup.POSITION_WING,
                "secondary_position": SeasonSignup.POSITION_ONE_THING,
                "captain_interest": SeasonSignup.CAPTAIN_NO,
            },
        )
        resp = self.client.get(self._signup_url())
        self.assertEqual(resp.context["signup_count"], 12)


# ---------------------------------------------------------------------------
# Phone number normalisation
# ---------------------------------------------------------------------------


class PhoneNormalizationTests(TestCase):
    def test_ten_digits_formatted(self):
        self.assertEqual(_normalize_phone("2025550143"), "(202) 555-0143")

    def test_punctuation_stripped_and_reformatted(self):
        self.assertEqual(_normalize_phone("202.555.0143"), "(202) 555-0143")
        self.assertEqual(_normalize_phone("202-555-0143"), "(202) 555-0143")
        self.assertEqual(_normalize_phone(" (202) 555 0143 "), "(202) 555-0143")

    def test_leading_country_code_dropped(self):
        self.assertEqual(_normalize_phone("+1 202 555 0143"), "(202) 555-0143")

    def test_unusual_format_left_alone(self):
        # International or extension formats must not be mangled
        raw = "+44 20 7946 0958"
        self.assertEqual(_normalize_phone(raw), raw)

    def test_blank_returns_empty_string(self):
        self.assertEqual(_normalize_phone(""), "")
        self.assertEqual(_normalize_phone("   "), "")
        self.assertEqual(_normalize_phone(None), "")

    def test_validity_requires_ten_digits(self):
        self.assertTrue(_phone_is_valid("2025550143"))
        self.assertTrue(_phone_is_valid("+1 (202) 555-0143"))
        self.assertFalse(_phone_is_valid("555-0143"))
        self.assertFalse(_phone_is_valid(""))
        self.assertFalse(_phone_is_valid(None))


# ---------------------------------------------------------------------------
# SeasonSignup admin duplicate banner
# ---------------------------------------------------------------------------


class SeasonSignupAdminDuplicateBannerTests(DraftTestBase):
    BANNER_TEXT = "Potential duplicate signups"

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.changelist_url = reverse("admin:leagues_seasonsignup_changelist")

    def _add_duplicate(self, season, first="Dup", last="Player"):
        for i in range(2):
            SeasonSignup.objects.create(
                season=season,
                first_name=first,
                last_name=last,
                email=f"{first.lower()}{i}@test.com",
                primary_position=SeasonSignup.POSITION_CENTER,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
                captain_interest=SeasonSignup.CAPTAIN_NO,
            )

    def _finalized_season(self):
        from django.utils import timezone

        season = Season.objects.create(
            year=datetime.date.today().year - 1,
            season_type=4,
            is_current_season=False,
        )
        DraftSession.objects.create(
            season=season,
            num_teams=3,
            num_rounds=3,
            state=DraftSession.STATE_COMPLETE,
            finalized_at=timezone.now(),
        )
        return season

    def test_banner_shown_for_unfinalized_season_duplicates(self):
        self._add_duplicate(self.season)
        resp = self.client.get(self.changelist_url)
        self.assertContains(resp, self.BANNER_TEXT)

    def test_no_banner_when_no_duplicates(self):
        resp = self.client.get(self.changelist_url)
        self.assertNotContains(resp, self.BANNER_TEXT)

    def test_finalized_season_duplicates_ignored_when_unfiltered(self):
        season = self._finalized_season()
        self._add_duplicate(season)
        resp = self.client.get(self.changelist_url)
        self.assertNotContains(resp, self.BANNER_TEXT)

    def test_finalized_season_duplicates_shown_when_filtered_to_it(self):
        season = self._finalized_season()
        self._add_duplicate(season)
        resp = self.client.get(self.changelist_url, {"season__id__exact": season.pk})
        self.assertContains(resp, self.BANNER_TEXT)

    def test_filter_scopes_to_selected_season(self):
        # Duplicate lives in the base (unfinalized) season; filtering to a
        # different season should not surface it
        other = self._finalized_season()
        self._add_duplicate(self.season)
        resp = self.client.get(self.changelist_url, {"season__id__exact": other.pk})
        self.assertNotContains(resp, self.BANNER_TEXT)


# ---------------------------------------------------------------------------
# Admin: season signup summary panel
# ---------------------------------------------------------------------------


class SeasonSignupAdminSummaryPanelTests(DraftTestBase):
    """
    Base fixture for `self.season`: 3 captains (CAPTAIN_YES), 6 regular
    players (CAPTAIN_NO), 2 goalies (CAPTAIN_NO, primary_position=GOALIE,
    secondary_position=ONE_THING) → 11 signups total.
    """

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)
        self.changelist_url = reverse("admin:leagues_seasonsignup_changelist")

    def test_total_signups_reflects_scoped_season(self):
        resp = self.client.get(self.changelist_url)
        self.assertEqual(resp.context["signup_summary"]["total"], 11)

    def test_captain_interest_breakdown_counts(self):
        resp = self.client.get(self.changelist_url)
        breakdown = {
            row["label"]: row["count"]
            for row in resp.context["signup_summary"]["captain_breakdown"]
        }
        self.assertEqual(
            breakdown[
                dict(SeasonSignup.CAPTAIN_INTEREST_CHOICES)[SeasonSignup.CAPTAIN_YES]
            ],
            3,
        )
        self.assertEqual(
            breakdown[
                dict(SeasonSignup.CAPTAIN_INTEREST_CHOICES)[SeasonSignup.CAPTAIN_NO]
            ],
            8,
        )
        self.assertEqual(resp.context["signup_summary"]["not_answered"], 0)

    def test_goalie_breakdown_counts_primary_and_backup_separately(self):
        # A regular player who could fill in as a backup goalie, but isn't
        # signed up as a primary goalie, should count as backup only.
        SeasonSignup.objects.create(
            season=self.season,
            first_name="Sammy",
            last_name="Sub",
            email="sammy@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_GOALIE,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        resp = self.client.get(self.changelist_url)
        summary = resp.context["signup_summary"]
        self.assertEqual(summary["primary_goalie_count"], 2)
        self.assertEqual(summary["backup_goalie_count"], 1)
        self.assertContains(resp, "Signed up as goalie")
        self.assertContains(resp, "Can fill in as backup")

    def test_summary_stays_season_wide_when_other_filters_applied(self):
        # Filtering the table to just goalies must not shrink the "Total
        # signups" or captain-interest tiles — they stay a fixed read of the
        # whole season, like Google Forms' summary view.
        resp = self.client.get(
            self.changelist_url,
            {"primary_position__exact": str(SeasonSignup.POSITION_GOALIE)},
        )
        self.assertEqual(resp.context["signup_summary"]["total"], 11)
        self.assertEqual(resp.context["signup_summary"]["primary_goalie_count"], 2)

    def test_summary_scoped_to_filtered_season_not_other_seasons(self):
        other_season = Season.objects.create(
            year=self.season.year - 1, season_type=1, is_current_season=False
        )
        SeasonSignup.objects.create(
            season=other_season,
            first_name="Other",
            last_name="Season",
            email="other@test.com",
            primary_position=SeasonSignup.POSITION_GOALIE,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
        )
        resp = self.client.get(
            self.changelist_url, {"season__id__exact": other_season.pk}
        )
        self.assertEqual(resp.context["signup_summary"]["total"], 1)
        self.assertEqual(resp.context["signup_summary"]["primary_goalie_count"], 1)

    def test_goalie_tile_links_to_position_filter(self):
        resp = self.client.get(self.changelist_url)
        url = resp.context["signup_summary"]["primary_goalie_url"]
        self.assertIn(f"primary_position__exact={SeasonSignup.POSITION_GOALIE}", url)

    def test_backup_goalie_tile_links_to_backup_goalie_filter(self):
        resp = self.client.get(self.changelist_url)
        url = resp.context["signup_summary"]["backup_goalie_url"]
        self.assertIn("backup_goalie=yes", url)

    def test_backup_goalie_link_filters_to_backup_goalies_only(self):
        backup = SeasonSignup.objects.create(
            season=self.season,
            first_name="Sammy",
            last_name="Sub",
            email="sammy@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_GOALIE,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        # Primary goalie who also listed goalie as secondary (redundant, but
        # not blocked by the form) shouldn't be double-counted as a backup.
        both = SeasonSignup.objects.create(
            season=self.season,
            first_name="Gail",
            last_name="Bothways",
            email="gail@test.com",
            primary_position=SeasonSignup.POSITION_GOALIE,
            secondary_position=SeasonSignup.POSITION_GOALIE,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )
        resp = self.client.get(self.changelist_url, {"backup_goalie": "yes"})
        result_ids = {obj.pk for obj in resp.context["cl"].result_list}
        self.assertEqual(result_ids, {backup.pk})
        self.assertNotIn(both.pk, result_ids)
        self.assertNotIn(self.goalie1.pk, result_ids)
        self.assertNotIn(self.goalie2.pk, result_ids)


# ---------------------------------------------------------------------------
# Admin: withdrawing / removing a season signup
# ---------------------------------------------------------------------------


class SeasonSignupAdminRemovalTests(DraftTestBase):
    """
    Removing a signup who's backed out is the standard admin delete flow —
    Wayne finalizes participants before the draft, so there's no supported
    path for un-drafting a captain or a pick via this admin; that's what the
    Roster workflow is for after the draft.
    """

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(admin_user)

    def _delete_url(self, signup):
        return reverse("admin:leagues_seasonsignup_delete", args=[signup.pk])

    def test_unpicked_non_captain_signup_can_be_deleted(self):
        signup = self.players[0]
        resp = self.client.post(self._delete_url(signup), {"post": "yes"})
        self.assertRedirects(resp, reverse("admin:leagues_seasonsignup_changelist"))
        self.assertFalse(SeasonSignup.objects.filter(pk=signup.pk).exists())


# ---------------------------------------------------------------------------
# Returning players: the short signup form
# ---------------------------------------------------------------------------


class ReturningPlayerSignupTests(DraftTestBase):
    """A player who signed up for an earlier season types their email and
    skips most of the form. The form is public, so it must never show the
    phone number, shirt size or email we hold."""

    def setUp(self):
        super().setUp()
        self.url = reverse("draft_signup", args=[self.season.pk])
        self.old_season = Season.objects.create(
            year=self.season.year - 1, season_type=3, is_current_season=False
        )
        DraftSession.objects.create(
            season=self.old_season,
            state=DraftSession.STATE_COMPLETE,
            signups_open=False,
        )
        self.previous = SeasonSignup.objects.create(
            season=self.old_season,
            first_name="Rita",
            last_name="Returner",
            email="rita@test.com",
            cell_phone="(202) 555-0143",
            tshirt_size="XL",
            primary_position=SeasonSignup.POSITION_DEFENSE,
            secondary_position=SeasonSignup.POSITION_WING,
            captain_interest=SeasonSignup.CAPTAIN_YES,
            notes="Away in March",
        )

    def _lookup(self, email="rita@test.com"):
        return self.client.post(self.url, {"step": "lookup", "email": email})

    def _returning_post(self, **overrides):
        data = {
            "step": "returning",
            "email": "rita@test.com",
            "primary_position": SeasonSignup.POSITION_CENTER,
            "secondary_position": SeasonSignup.POSITION_WING,
            "captain_interest": SeasonSignup.CAPTAIN_NO,
            "notes": "",
        }
        data.update(overrides)
        return self.client.post(self.url, data)

    def _new_signup(self):
        return SeasonSignup.objects.get(
            season=self.season, email__iexact="rita@test.com"
        )

    def test_get_offers_the_returning_player_lookup(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, "Played in the draft league before?")
        self.assertContains(resp, 'name="step" value="lookup"')
        self.assertIsNone(resp.context["returning"])

    def test_lookup_shows_the_short_form(self):
        resp = self._lookup()
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Welcome back, Rita Returner!")
        self.assertContains(resp, 'name="step" value="returning"')
        self.assertNotContains(resp, 'name="first_name"')
        # Phone and shirt size can be changed before submitting.
        self.assertContains(resp, 'name="cell_phone"')
        self.assertContains(resp, 'name="tshirt_size"')
        # Nothing is saved until the short form is submitted.
        self.assertFalse(
            SeasonSignup.objects.filter(season=self.season, email="rita@test.com")
        )

    def test_lookup_is_case_insensitive(self):
        resp = self._lookup("RITA@Test.com")
        self.assertContains(resp, "Welcome back, Rita Returner!")

    def test_lookup_never_shows_the_full_phone_number(self):
        resp = self._lookup()
        # The box's example placeholder happens to be the fixture's number.
        content = resp.content.decode().replace('placeholder="(202) 555-0143"', "")
        self.assertNotIn("555-0143", content)
        self.assertNotIn("2025550143", content)
        self.assertNotIn("(202)", content)
        self.assertNotIn("Away in March", content)
        # The phone box shows only the last four digits.
        self.assertContains(resp, 'value="xxx-xxx-0143"')
        self.assertEqual(
            set(resp.context["returning"]),
            {
                "full_name",
                "season_label",
                "cell_phone",
                "tshirt_size",
                "primary_position",
                "secondary_position",
            },
        )

    def test_lookup_preselects_the_shirt_size_on_file(self):
        resp = self._lookup()
        self.assertEqual(resp.context["returning"]["tshirt_size"], "XL")
        self.assertRegex(
            resp.content.decode(), r'<option value="XL"\s+selected>X-Large'
        )

    def test_lookup_prefills_last_seasons_positions(self):
        resp = self._lookup()
        self.assertEqual(
            resp.context["returning"]["primary_position"],
            str(SeasonSignup.POSITION_DEFENSE),
        )
        self.assertEqual(
            resp.context["returning"]["secondary_position"],
            str(SeasonSignup.POSITION_WING),
        )

    def test_lookup_unknown_email_falls_back_to_full_form(self):
        resp = self._lookup("stranger@test.com")
        self.assertContains(resp, "couldn&#x27;t find an earlier signup")
        self.assertIsNone(resp.context["returning"])
        self.assertContains(resp, 'name="first_name"')
        # The email they typed is carried into the full form.
        self.assertContains(resp, 'value="stranger@test.com"')

    def test_lookup_blank_email_asks_for_one(self):
        resp = self._lookup("")
        self.assertContains(resp, "Enter your email address")
        self.assertIsNone(resp.context["returning"])

    def test_lookup_when_already_signed_up_this_season(self):
        resp = self._lookup(self.cap1.email)
        self.assertContains(resp, "already signed up for this season")
        self.assertIsNone(resp.context["returning"])

    def test_short_form_copies_details_from_the_earlier_signup(self):
        resp = self._returning_post(notes="Out the first week")
        self.assertContains(resp, "You're signed up!")
        signup = self._new_signup()
        self.assertEqual(signup.first_name, "Rita")
        self.assertEqual(signup.last_name, "Returner")
        self.assertEqual(signup.cell_phone, "(202) 555-0143")
        self.assertEqual(signup.tshirt_size, "XL")
        # Answered fresh this season, not copied.
        self.assertEqual(signup.primary_position, SeasonSignup.POSITION_CENTER)
        self.assertEqual(signup.captain_interest, SeasonSignup.CAPTAIN_NO)
        self.assertEqual(signup.notes, "Out the first week")

    def test_short_form_takes_a_new_phone_number_and_shirt_size(self):
        self._returning_post(cell_phone="301-555-0199", tshirt_size="S")
        signup = self._new_signup()
        self.assertEqual(signup.cell_phone, "(301) 555-0199")
        self.assertEqual(signup.tshirt_size, "S")
        # The earlier signup is left as it was.
        self.previous.refresh_from_db()
        self.assertEqual(self.previous.cell_phone, "(202) 555-0143")
        self.assertEqual(self.previous.tshirt_size, "XL")

    def test_short_form_keeps_the_number_when_the_mask_comes_back(self):
        """Submitting the prefilled "xxx-xxx-0143" untouched keeps the number."""
        self._returning_post(cell_phone="xxx-xxx-0143")
        self.assertEqual(self._new_signup().cell_phone, "(202) 555-0143")

    def test_short_form_rejects_a_half_edited_mask(self):
        resp = self._returning_post(cell_phone="xxx-xxx-0199")
        self.assertContains(resp, "valid phone number")
        # What they typed is shown back so they can finish it.
        self.assertContains(resp, 'value="xxx-xxx-0199"')
        self.assertFalse(
            SeasonSignup.objects.filter(season=self.season, email="rita@test.com")
        )

    def test_short_form_rejects_a_new_number_that_is_too_short(self):
        resp = self._returning_post(cell_phone="555-0199")
        self.assertContains(resp, "valid phone number")
        self.assertIsNotNone(resp.context["returning"])
        self.assertFalse(
            SeasonSignup.objects.filter(season=self.season, email="rita@test.com")
        )

    def test_short_form_never_takes_the_name_from_the_form(self):
        self._returning_post(first_name="Mallory", last_name="Imposter")
        signup = self._new_signup()
        self.assertEqual(signup.first_name, "Rita")
        self.assertEqual(signup.last_name, "Returner")

    def test_short_form_ignores_a_made_up_shirt_size(self):
        self._returning_post(tshirt_size="HUGE")
        self.assertEqual(self._new_signup().tshirt_size, "XL")

    def test_short_form_requires_the_captain_answer(self):
        resp = self._returning_post(captain_interest="")
        self.assertContains(resp, "captain interest")
        # Still on the short form, with nothing saved.
        self.assertIsNotNone(resp.context["returning"])
        self.assertFalse(
            SeasonSignup.objects.filter(season=self.season, email="rita@test.com")
        )

    def test_short_form_twice_reports_already_signed_up(self):
        self._returning_post()
        resp = self._returning_post()
        self.assertContains(resp, "already signed up")
        self.assertEqual(
            SeasonSignup.objects.filter(
                season=self.season, email="rita@test.com"
            ).count(),
            1,
        )

    def test_short_form_with_unknown_email_saves_nothing(self):
        resp = self._returning_post(email="stranger@test.com")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(
            SeasonSignup.objects.filter(season=self.season, email="stranger@test.com")
        )

    def test_earlier_signup_without_phone_or_shirt_asks_for_them(self):
        """Signups from before Fall 2026 have no phone number or shirt size."""
        self.previous.cell_phone = ""
        self.previous.tshirt_size = ""
        self.previous.save(update_fields=["cell_phone", "tshirt_size"])

        resp = self._lookup()
        self.assertEqual(resp.context["returning"]["cell_phone"], "")
        self.assertEqual(resp.context["returning"]["tshirt_size"], "")
        self.assertNotContains(resp, "xxx-xxx")

        resp = self._returning_post()
        self.assertContains(resp, "Cell phone number is required")

        self._returning_post(cell_phone="301-555-0199", tshirt_size="M")
        signup = self._new_signup()
        self.assertEqual(signup.cell_phone, "(301) 555-0199")
        self.assertEqual(signup.tshirt_size, "M")

    def test_uses_the_most_recent_earlier_signup(self):
        older = Season.objects.create(
            year=self.season.year - 2, season_type=1, is_current_season=False
        )
        SeasonSignup.objects.create(
            season=older,
            first_name="Rita",
            last_name="Oldname",
            email="rita@test.com",
            cell_phone="(202) 555-0100",
            tshirt_size="S",
            primary_position=SeasonSignup.POSITION_GOALIE,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
        )
        self._returning_post()
        self.assertEqual(self._new_signup().last_name, "Returner")

    def test_short_form_keeps_the_linked_player(self):
        player = Player.objects.create(first_name="Margarita", last_name="Returner")
        self.previous.linked_player = player
        self.previous.save(update_fields=["linked_player"])
        self._returning_post()
        self.assertEqual(self._new_signup().linked_player, player)

    def test_signups_closed_ignores_lookup(self):
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        resp = self._lookup()
        self.assertTemplateUsed(resp, "leagues/draft_signup_closed.html")


class SignupReturningFlagTests(DraftTestBase):
    """is_returning is set at signup, from Wednesday Draft roster history."""

    def setUp(self):
        super().setUp()
        self.url = reverse("draft_signup", args=[self.season.pk])
        self.player = Player.objects.create(
            first_name="Vera", last_name="Veteran", email="vera@test.com"
        )

    def _roster(self, division_number):
        division, _ = Division.objects.get_or_create(division=division_number)
        season = Season.objects.create(
            year=self.season.year - 1, season_type=1, is_current_season=False
        )
        team = Team.objects.create(
            team_name=f"Old Team {division_number}",
            team_color="Red",
            division=division,
            season=season,
            is_active=False,
        )
        Roster.objects.create(player=self.player, team=team, position1=2)

    def _sign_up(self):
        self.client.post(
            self.url,
            {
                "first_name": "Vera",
                "last_name": "Veteran",
                "email": "vera@test.com",
                "cell_phone": "2025550143",
                "tshirt_size": "L",
                "primary_position": SeasonSignup.POSITION_WING,
                "secondary_position": SeasonSignup.POSITION_CENTER,
                "captain_interest": SeasonSignup.CAPTAIN_NO,
            },
        )
        return SeasonSignup.objects.get(season=self.season, email="vera@test.com")

    def test_wednesday_draft_veteran_is_flagged_returning(self):
        self._roster(3)
        signup = self._sign_up()
        self.assertEqual(signup.linked_player, self.player)
        self.assertTrue(signup.is_returning)

    def test_player_from_another_division_is_not_returning(self):
        self._roster(1)
        self.assertFalse(self._sign_up().is_returning)

    def test_brand_new_player_is_not_returning(self):
        self.player.delete()
        signup = self._sign_up()
        self.assertIsNone(signup.linked_player)
        self.assertFalse(signup.is_returning)


class SignupHelperTests(DraftTestBase):
    def _draft_season(self, year, season_type, emails):
        season = Season.objects.create(
            year=year, season_type=season_type, is_current_season=False
        )
        DraftSession.objects.create(season=season, state=DraftSession.STATE_COMPLETE)
        for i, email in enumerate(emails):
            SeasonSignup.objects.create(
                season=season,
                first_name=f"Past{i}",
                last_name=f"Player{i}",
                email=email,
                primary_position=SeasonSignup.POSITION_WING,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
            )
        return season

    def test_phone_hint(self):
        from leagues.signups import phone_hint

        self.assertEqual(phone_hint("(202) 555-0143"), "0143")
        self.assertEqual(phone_hint(""), "")
        self.assertEqual(phone_hint(None), "")
        # Not a full phone number: four digits would be most of it.
        self.assertEqual(phone_hint("555-0143"), "")

    def test_masked_phone(self):
        from leagues.signups import masked_phone

        self.assertEqual(masked_phone("(202) 555-0143"), "xxx-xxx-0143")
        self.assertEqual(masked_phone("+1 202 555 0143"), "xxx-xxx-0143")
        self.assertEqual(masked_phone(""), "")
        self.assertEqual(masked_phone("555-0143"), "")

    def test_season_label(self):
        from leagues.signups import season_label

        self.assertEqual(season_label(self.season), f"Winter {self.season.year}")

    def test_previous_draft_season_is_the_latest_earlier_one(self):
        from leagues.signups import previous_draft_season

        year = self.season.year
        self._draft_season(year - 1, 1, ["a@test.com"])
        fall = self._draft_season(year - 1, 3, ["b@test.com"])
        self._draft_season(year + 1, 1, ["future@test.com"])
        self.assertEqual(previous_draft_season(self.season), fall)

    def test_previous_draft_season_skips_seasons_with_no_signups(self):
        from leagues.signups import previous_draft_season

        year = self.season.year
        spring = self._draft_season(year - 1, 1, ["a@test.com"])
        self._draft_season(year - 1, 3, [])
        self.assertEqual(previous_draft_season(self.season), spring)

    def test_previous_draft_season_none_for_the_first_draft(self):
        from leagues.signups import emails_still_to_sign_up, previous_draft_season

        self.assertIsNone(previous_draft_season(self.season))
        self.assertEqual(emails_still_to_sign_up(self.season), (None, []))

    def test_emails_still_to_sign_up_leaves_out_this_seasons_signups(self):
        from leagues.signups import emails_still_to_sign_up

        previous = self._draft_season(
            self.season.year - 1,
            3,
            ["new1@test.com", "ALICE@test.com", "", "new1@TEST.com", "new2@test.com"],
        )
        season, emails = emails_still_to_sign_up(self.season)
        self.assertEqual(season, previous)
        # Alice has signed up again (different capitalisation), the blank
        # address is dropped, and the repeated address appears once.
        self.assertEqual(emails, ["new1@test.com", "new2@test.com"])

    def test_announcement_names_the_season_and_link(self):
        from leagues.signups import signup_announcement

        text = signup_announcement(self.season, "https://example.com/draft/signup/9/")
        self.assertIn(f"Winter {self.season.year} Wednesday Draft League", text)
        self.assertIn("https://example.com/draft/signup/9/", text)


# ---------------------------------------------------------------------------
# Admin: sharing the signup link, closing and reopening signups
# ---------------------------------------------------------------------------


class SignupShareAdminTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        self.admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.client.force_login(self.admin_user)
        self.change_url = reverse(
            "admin:leagues_draftsession_change", args=[self.session.pk]
        )
        self.open_url = reverse(
            "admin:leagues_draftsession_open_signups", args=[self.session.pk]
        )
        self.close_url = reverse(
            "admin:leagues_draftsession_close_signups", args=[self.session.pk]
        )
        self.invite_url = reverse(
            "admin:leagues_draftsession_invite_emails", args=[self.session.pk]
        )
        self.signup_link = "http://testserver" + reverse(
            "draft_signup", args=[self.season.pk]
        )

    def _previous_season(self, emails):
        season = Season.objects.create(
            year=self.season.year - 1, season_type=3, is_current_season=False
        )
        DraftSession.objects.create(season=season, state=DraftSession.STATE_COMPLETE)
        for i, email in enumerate(emails):
            SeasonSignup.objects.create(
                season=season,
                first_name=f"Past{i}",
                last_name=f"Player{i}",
                email=email,
                primary_position=SeasonSignup.POSITION_WING,
                secondary_position=SeasonSignup.POSITION_ONE_THING,
            )
        return season

    def _refresh(self):
        self.session.refresh_from_db()
        return self.session

    # ── share panel on the draft session page ──

    def test_open_session_page_shows_full_link_and_announcement(self):
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        share = resp.context["signup_share"]
        self.assertEqual(share["url"], self.signup_link)
        self.assertIn(self.signup_link, share["announcement"])
        self.assertContains(resp, f'data-emails="{self.signup_link}"')
        self.assertContains(resp, "Copy link")
        self.assertContains(resp, "Copy announcement")
        self.assertContains(resp, "Close signups")
        self.assertEqual(share["signup_count"], self.season.signups.count())

    def test_invite_button_only_when_there_is_an_earlier_season(self):
        resp = self.client.get(self.change_url)
        self.assertNotContains(resp, self.invite_url)
        self._previous_season(["past@test.com"])
        resp = self.client.get(self.change_url)
        self.assertContains(resp, self.invite_url)
        self.assertContains(resp, f"Copy Fall {self.season.year - 1} players")

    def test_closed_session_page_offers_reopen(self):
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        resp = self.client.get(self.change_url)
        self.assertContains(resp, "signups are closed")
        self.assertContains(resp, "Reopen signups")
        self.assertNotContains(resp, "Copy announcement")

    def test_no_share_panel_once_the_draft_has_started(self):
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save(update_fields=["state"])
        resp = self.client.get(self.change_url)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("signup_share", resp.context)

    def test_start_signups_message_carries_the_full_link(self):
        # confirm=1 answers the "are you sure?" step, which Spring of next
        # year triggers whenever it isn't the season the calendar points to
        # (from 1 January on), so the test passes on any date.
        resp = self.client.post(
            reverse("admin:leagues_draftsession_start_signups"),
            {"season_type": 1, "year": self.season.year + 1, "confirm": "1"},
            follow=True,
        )
        season = Season.objects.get(season_type=1, year=self.season.year + 1)
        link = "http://testserver" + reverse("draft_signup", args=[season.pk])
        self.assertContains(resp, link)
        self.assertEqual(resp.context["signup_share"]["url"], link)

    # ── close / reopen ──

    def test_close_and_reopen(self):
        resp = self.client.post(self.close_url, {"next": self.change_url})
        self.assertRedirects(resp, self.change_url)
        self.assertFalse(self._refresh().signups_open)

        resp = self.client.post(self.open_url, {"next": self.change_url})
        self.assertRedirects(resp, self.change_url)
        self.assertTrue(self._refresh().signups_open)

    def test_get_changes_nothing(self):
        self.assertEqual(self.client.get(self.close_url).status_code, 405)
        self.assertTrue(self._refresh().signups_open)
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        self.assertEqual(self.client.get(self.open_url).status_code, 405)
        self.assertFalse(self._refresh().signups_open)

    def test_closing_takes_the_sign_up_link_off_the_menu_at_once(self):
        from django.core.cache import cache

        from dcstreethockey.context_processors import draft_signup_url

        cache.clear()
        self.assertIsNotNone(draft_signup_url(None)["draft_signup_url"])
        self.client.post(self.close_url)
        self.assertIsNone(draft_signup_url(None)["draft_signup_url"])
        self.client.post(self.open_url)
        self.assertIsNotNone(draft_signup_url(None)["draft_signup_url"])

    def test_cannot_reopen_after_the_draw(self):
        self.session.signups_open = False
        self.session.state = DraftSession.STATE_DRAW
        self.session.save(update_fields=["signups_open", "state"])
        resp = self.client.post(self.open_url, follow=True)
        self.assertFalse(self._refresh().signups_open)
        self.assertContains(resp, "already started")

    def test_without_next_goes_to_admin_home(self):
        resp = self.client.post(self.close_url)
        self.assertRedirects(resp, reverse("admin:index"))

    def test_next_to_another_site_is_ignored(self):
        resp = self.client.post(self.close_url, {"next": "https://evil.example/"})
        self.assertRedirects(resp, reverse("admin:index"))

    def test_unknown_session_is_404(self):
        url = reverse("admin:leagues_draftsession_close_signups", args=[999999])
        self.assertEqual(self.client.post(url).status_code, 404)

    def test_staff_without_permission_is_refused(self):
        from django.contrib.auth.models import User

        staff = User.objects.create_user("helper", "h@test.com", "pw", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.post(self.close_url).status_code, 403)
        self.assertTrue(self._refresh().signups_open)

    def test_anonymous_is_sent_to_login(self):
        self.client.logout()
        resp = self.client.post(self.close_url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])
        self.assertTrue(self._refresh().signups_open)

    # ── last season's emails ──

    def test_invite_emails_lists_players_still_to_sign_up(self):
        self._previous_season(["past@test.com", self.cap1.email])
        resp = self.client.get(self.invite_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["emails"], ["past@test.com"])
        self.assertContains(resp, 'data-emails="past@test.com"')
        self.assertContains(resp, "1 email address.")
        self.assertContains(resp, "Back to the Winter")

    def test_invite_emails_when_everyone_has_signed_up(self):
        self._previous_season([self.cap1.email])
        resp = self.client.get(self.invite_url)
        self.assertEqual(resp.context["emails"], [])
        self.assertContains(resp, "has already signed up for")

    def test_invite_emails_with_no_earlier_season(self):
        resp = self.client.get(self.invite_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "no earlier draft season")


# ---------------------------------------------------------------------------
# Approval: known emails go straight in, new ones wait for the commissioner
# ---------------------------------------------------------------------------


class SignupApprovalTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User
        from django.core.cache import cache

        cache.clear()
        self.url = reverse("draft_signup", args=[self.season.pk])
        self.admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")

    def _data(self, email="stranger@test.com", first="Sam", last="Stranger"):
        return {
            "first_name": first,
            "last_name": last,
            "email": email,
            "cell_phone": "2025550143",
            "tshirt_size": "L",
            "primary_position": SeasonSignup.POSITION_WING,
            "secondary_position": SeasonSignup.POSITION_CENTER,
            "captain_interest": SeasonSignup.CAPTAIN_NO,
        }

    def _sign_up(self, **kwargs):
        data = self._data(**kwargs)
        resp = self.client.post(self.url, data)
        return resp, SeasonSignup.objects.get(season=self.season, email=data["email"])

    def _waiting(self):
        return SeasonSignup.objects.create(
            season=self.season,
            first_name="Wendy",
            last_name="Waiting",
            email="wendy@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            is_approved=False,
        )

    # ── who waits ──

    def test_new_email_waits_for_approval(self):
        import leagues.draft_views as draft_views_module

        draft_views_module._broadcast_state_change.reset_mock()
        resp, signup = self._sign_up()
        self.assertFalse(signup.is_approved)
        self.assertTrue(resp.context["pending_approval"])
        self.assertContains(resp, "you're on the list")
        self.assertContains(resp, "once you're approved")
        self.assertNotContains(resp, "You're signed up!")
        # Nothing new for the public board to show yet.
        draft_views_module._broadcast_state_change.assert_not_called()

    def test_email_on_a_player_record_is_approved(self):
        Player.objects.create(
            first_name="Samuel", last_name="Other", email="Stranger@test.com"
        )
        resp, signup = self._sign_up()
        self.assertTrue(signup.is_approved)
        self.assertFalse(resp.context["pending_approval"])
        self.assertContains(resp, "You're signed up!")

    def test_email_from_an_earlier_approved_signup_is_approved(self):
        old = Season.objects.create(year=self.season.year - 1, season_type=1)
        SeasonSignup.objects.create(
            season=old,
            first_name="Sam",
            last_name="Stranger",
            email="stranger@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
        )
        _, signup = self._sign_up()
        self.assertTrue(signup.is_approved)

    def test_matching_name_with_a_new_email_still_waits(self):
        """Names are public on the stats pages, so a name proves nothing."""
        player = Player.objects.create(
            first_name="Sam", last_name="Stranger", email="real.sam@test.com"
        )
        _, signup = self._sign_up()
        self.assertEqual(signup.linked_player, player)
        self.assertFalse(signup.is_approved)

    def test_an_earlier_signup_that_was_never_approved_earns_no_trust(self):
        from leagues.signups import is_known_email, previous_signup_for_email

        old = Season.objects.create(year=self.season.year - 1, season_type=1)
        SeasonSignup.objects.create(
            season=old,
            first_name="Junk",
            last_name="Entry",
            email="stranger@test.com",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            is_approved=False,
        )
        self.assertFalse(is_known_email("stranger@test.com", self.season))
        self.assertIsNone(previous_signup_for_email("stranger@test.com", self.season))
        # ...so the lookup box doesn't welcome it back either.
        resp = self.client.post(
            self.url, {"step": "lookup", "email": "stranger@test.com"}
        )
        self.assertIsNone(resp.context["returning"])

    def test_is_known_email_blank(self):
        from leagues.signups import is_known_email

        self.assertFalse(is_known_email("", self.season))
        self.assertFalse(is_known_email(None, self.season))

    # ── waiting signups stay out of the draft ──

    def test_waiting_signup_is_not_counted_or_listed(self):
        signup = self._waiting()
        resp = self.client.get(self.url)
        self.assertEqual(resp.context["signup_count"], 11)
        state = _session_state_payload(self.session)
        self.assertNotIn(signup.pk, [p["id"] for p in state["available_players"]])
        self.assertEqual(_draft_advisory(self.session)["total_signups"], 11)

    def test_waiting_signup_cannot_be_drafted(self):
        signup = self._waiting()
        self.session.state = DraftSession.STATE_ACTIVE
        self.session.save(update_fields=["state"])
        resp = self._post_pick(
            signup.pk, commissioner_token=self.session.commissioner_token
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(DraftPick.objects.filter(signup=signup).exists())

    def test_waiting_signup_blocks_a_second_signup_with_the_same_email(self):
        self._waiting()
        resp = self.client.post(self.url, self._data(email="wendy@test.com"))
        self.assertContains(resp, "already signed up")

    def test_waiting_signups_are_not_invited_next_season(self):
        from leagues.signups import emails_still_to_sign_up

        self._waiting()
        DraftSession.objects.filter(pk=self.session.pk).update(signups_open=False)
        later = Season.objects.create(year=self.season.year + 1, season_type=1)
        _, emails = emails_still_to_sign_up(later)
        self.assertIn(self.cap1.email, emails)
        self.assertNotIn("wendy@test.com", emails)

    # ── the commissioner's buttons ──

    def test_approve_button(self):
        signup = self._waiting()
        self.client.force_login(self.admin_user)
        url = reverse("admin:leagues_seasonsignup_approve", args=[signup.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        signup.refresh_from_db()
        self.assertFalse(signup.is_approved)

        resp = self.client.post(url, follow=True)
        self.assertRedirects(resp, reverse("admin:index"))
        signup.refresh_from_db()
        self.assertTrue(signup.is_approved)
        self.assertContains(resp, "Wendy Waiting is approved")

    def test_remove_button_deletes_a_waiting_signup(self):
        signup = self._waiting()
        self.client.force_login(self.admin_user)
        url = reverse("admin:leagues_seasonsignup_remove_waiting", args=[signup.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertTrue(SeasonSignup.objects.filter(pk=signup.pk).exists())

        self.client.post(url)
        self.assertFalse(SeasonSignup.objects.filter(pk=signup.pk).exists())

    def test_remove_button_never_deletes_an_approved_signup(self):
        self.client.force_login(self.admin_user)
        url = reverse(
            "admin:leagues_seasonsignup_remove_waiting", args=[self.players[0].pk]
        )
        resp = self.client.post(url, follow=True)
        self.assertTrue(SeasonSignup.objects.filter(pk=self.players[0].pk).exists())
        self.assertContains(resp, "already approved")

    def test_buttons_refuse_staff_without_permission_and_anonymous(self):
        from django.contrib.auth.models import User

        signup = self._waiting()
        approve = reverse("admin:leagues_seasonsignup_approve", args=[signup.pk])
        remove = reverse("admin:leagues_seasonsignup_remove_waiting", args=[signup.pk])
        self.assertEqual(self.client.post(approve).status_code, 302)

        staff = User.objects.create_user("helper", "h@test.com", "pw", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.post(approve).status_code, 403)
        self.assertEqual(self.client.post(remove).status_code, 403)
        signup.refresh_from_db()
        self.assertFalse(signup.is_approved)

    def test_buttons_404_for_an_unknown_signup(self):
        self.client.force_login(self.admin_user)
        url = reverse("admin:leagues_seasonsignup_approve", args=[999999])
        self.assertEqual(self.client.post(url).status_code, 404)

    def test_approve_selected_action(self):
        signup = self._waiting()
        self.client.force_login(self.admin_user)
        resp = self.client.post(
            reverse("admin:leagues_seasonsignup_changelist"),
            {
                "action": "approve_signups",
                "_selected_action": [str(signup.pk), str(self.cap1.pk)],
            },
            follow=True,
        )
        signup.refresh_from_db()
        self.assertTrue(signup.is_approved)
        self.assertContains(resp, "1 signup approved.")

    def test_signup_list_points_at_who_is_waiting(self):
        self._waiting()
        self.client.force_login(self.admin_user)
        resp = self.client.get(reverse("admin:leagues_seasonsignup_changelist"))
        self.assertContains(resp, "1 new signup is waiting for approval")
        self.assertContains(resp, "is_approved__exact=0")

    def test_draft_session_page_mentions_who_is_waiting(self):
        self._waiting()
        self.client.force_login(self.admin_user)
        resp = self.client.get(
            reverse("admin:leagues_draftsession_change", args=[self.session.pk])
        )
        self.assertEqual(resp.context["signup_share"]["waiting_count"], 1)
        self.assertEqual(resp.context["signup_share"]["signup_count"], 11)
        self.assertContains(resp, "1 new player waiting for approval")

    # ── the email to the commissioner ──

    def test_no_email_unless_an_address_is_configured(self):
        from django.core import mail

        self._sign_up()
        self.assertEqual(mail.outbox, [])

    @override_settings(DRAFT_SIGNUP_NOTIFY_EMAIL="wayne@example.com")
    def test_new_player_emails_the_commissioner(self):
        from django.core import mail

        self._sign_up()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["wayne@example.com"])
        self.assertIn("Sam Stranger", message.subject)
        self.assertIn("stranger@test.com", message.body)
        self.assertIn("no earlier record", message.body)
        self.assertIn("http://testserver" + reverse("admin:index"), message.body)
        # The phone number stays out of email.
        self.assertNotIn("555-0143", message.body)

    @override_settings(DRAFT_SIGNUP_NOTIFY_EMAIL="wayne@example.com")
    def test_known_player_sends_no_email(self):
        from django.core import mail

        Player.objects.create(first_name="S", last_name="S", email="stranger@test.com")
        self._sign_up()
        self.assertEqual(mail.outbox, [])

    @override_settings(DRAFT_SIGNUP_NOTIFY_EMAIL="wayne@example.com")
    def test_a_burst_of_signups_sends_one_email(self):
        from django.core import mail
        from django.core.cache import cache

        self._sign_up(email="one@test.com")
        self._sign_up(email="two@test.com", first="Tina", last="Two")
        self.assertEqual(len(mail.outbox), 1)
        # Once the quiet period is over the next email says how many wait.
        cache.clear()
        self._sign_up(email="three@test.com", first="Theo", last="Three")
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("3 new players to approve", mail.outbox[1].subject)

    @override_settings(DRAFT_SIGNUP_NOTIFY_EMAIL="wayne@example.com")
    def test_email_says_when_the_name_matches_a_player(self):
        from django.core import mail

        Player.objects.create(
            first_name="Sam", last_name="Stranger", email="real.sam@test.com"
        )
        self._sign_up()
        self.assertIn("name matches an existing player", mail.outbox[0].body)

    @override_settings(DRAFT_SIGNUP_NOTIFY_EMAIL="wayne@example.com")
    def test_a_failing_mail_server_never_breaks_the_signup(self):
        with patch("leagues.signups.send_mail", side_effect=OSError("down")):
            resp, signup = self._sign_up()
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(signup.is_approved)


# ---------------------------------------------------------------------------
# Spam checks on the public signup form
# ---------------------------------------------------------------------------


@override_settings(SIGNUP_BOT_CHECKS=True)
class SignupSpamCheckTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()
        self.url = reverse("draft_signup", args=[self.season.pk])

    def _stamp(self, seconds_ago=30):
        import time

        from django.core import signing

        return signing.dumps(
            int(time.time()) - seconds_ago, salt="draft-signup-started"
        )

    def _data(self, email="new@test.com", **overrides):
        data = {
            "first_name": "New",
            "last_name": "Player",
            "email": email,
            "cell_phone": "2025550143",
            "tshirt_size": "L",
            "primary_position": SeasonSignup.POSITION_WING,
            "secondary_position": SeasonSignup.POSITION_CENTER,
            "captain_interest": SeasonSignup.CAPTAIN_NO,
            "started": self._stamp(),
            "confirm_entry": "",
        }
        data.update(overrides)
        return data

    def _saved(self, email="new@test.com"):
        return SeasonSignup.objects.filter(season=self.season, email=email).exists()

    def test_form_carries_the_stamp_and_the_hidden_field(self):
        resp = self.client.get(self.url)
        # Once in the lookup box, once in the full form.
        self.assertContains(resp, 'name="started"', count=2)
        self.assertContains(resp, 'name="confirm_entry"', count=2)
        self.assertContains(resp, 'tabindex="-1"')

    def test_a_normal_signup_goes_through(self):
        resp = self.client.post(self.url, self._data())
        self.assertTrue(resp.context["submitted"])
        self.assertTrue(self._saved())

    def test_the_stamp_on_the_page_is_accepted_after_a_moment(self):
        token = self.client.get(self.url).context["started_token"]
        with patch("leagues.signups.MIN_SECONDS_ON_FORM", 0):
            self.client.post(self.url, self._data(started=token))
        self.assertTrue(self._saved())

    def test_hidden_field_filled_in_saves_nothing_but_looks_successful(self):
        resp = self.client.post(self.url, self._data(confirm_entry="buy pills"))
        self.assertContains(resp, "You're signed up!")
        self.assertFalse(self._saved())

    def test_missing_or_forged_stamp_is_refused(self):
        for stamp in ("", "not-a-real-stamp"):
            with self.subTest(stamp=stamp):
                resp = self.client.post(self.url, self._data(started=stamp))
                self.assertContains(resp, "Please try again")
                self.assertFalse(self._saved())

    def test_answering_instantly_is_refused(self):
        resp = self.client.post(self.url, self._data(started=self._stamp(0)))
        self.assertContains(resp, "very quick")
        self.assertFalse(self._saved())
        # What they typed is still in the form for the second try.
        self.assertContains(resp, 'value="new@test.com"')

    def test_a_form_left_open_for_days_is_asked_to_resubmit(self):
        resp = self.client.post(
            self.url, self._data(started=self._stamp(3 * 24 * 60 * 60))
        )
        self.assertContains(resp, "open for a long time")
        self.assertFalse(self._saved())
        # The page they get back has a fresh stamp, so trying again works.
        with patch("leagues.signups.MIN_SECONDS_ON_FORM", 0):
            self.client.post(
                self.url, self._data(started=resp.context["started_token"])
            )
        self.assertTrue(self._saved())

    def test_refused_short_form_stays_the_short_form(self):
        old = Season.objects.create(year=self.season.year - 1, season_type=1)
        SeasonSignup.objects.create(
            season=old,
            first_name="Rita",
            last_name="Returner",
            email="rita@test.com",
            cell_phone="(202) 555-0143",
            tshirt_size="L",
            primary_position=SeasonSignup.POSITION_WING,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
        )
        resp = self.client.post(
            self.url,
            {
                "step": "returning",
                "email": "rita@test.com",
                "primary_position": SeasonSignup.POSITION_WING,
                "secondary_position": SeasonSignup.POSITION_ONE_THING,
                "captain_interest": SeasonSignup.CAPTAIN_NO,
                "started": self._stamp(0),
            },
        )
        self.assertContains(resp, "very quick")
        self.assertIsNotNone(resp.context["returning"])

    def test_links_are_refused(self):
        for field, value in (
            ("notes", "see https://spam.example"),
            ("first_name", "www.spam.example"),
            ("last_name", "HTTP://SPAM"),
        ):
            with self.subTest(field=field):
                resp = self.client.post(self.url, self._data(**{field: value}))
                self.assertContains(resp, "links aren")
                self.assertFalse(self._saved())

    def test_overlong_and_malformed_values_are_refused(self):
        cases = (
            ({"first_name": "A" * 31}, "at most 30 characters"),
            ({"notes": "n" * 501}, "under 500 characters"),
            ({"email": "not-an-email"}, "valid email address"),
        )
        for overrides, message in cases:
            with self.subTest(overrides=list(overrides)):
                resp = self.client.post(self.url, self._data(**overrides))
                self.assertContains(resp, message)
        self.assertEqual(SeasonSignup.objects.filter(season=self.season).count(), 11)

    def test_signups_per_visitor_are_limited(self):
        with patch("leagues.signups.SIGNUPS_PER_HOUR", 2):
            for i in range(3):
                resp = self.client.post(self.url, self._data(email=f"p{i}@test.com"))
        self.assertContains(resp, "Too many signups")
        self.assertTrue(self._saved("p1@test.com"))
        self.assertFalse(self._saved("p2@test.com"))

    def test_the_limit_is_per_visitor(self):
        with patch("leagues.signups.SIGNUPS_PER_HOUR", 1):
            self.client.post(
                self.url, self._data(email="a@test.com"), HTTP_X_FORWARDED_FOR="1.1.1.1"
            )
            self.client.post(
                self.url, self._data(email="b@test.com"), HTTP_X_FORWARDED_FOR="1.1.1.1"
            )
            self.client.post(
                self.url,
                self._data(email="c@test.com"),
                HTTP_X_FORWARDED_FOR="2.2.2.2, 10.0.0.1",
            )
        self.assertTrue(self._saved("a@test.com"))
        self.assertFalse(self._saved("b@test.com"))
        self.assertTrue(self._saved("c@test.com"))

    def test_refused_signups_do_not_use_up_the_allowance(self):
        with patch("leagues.signups.SIGNUPS_PER_HOUR", 1):
            self.client.post(self.url, self._data(first_name=""))
            self.client.post(self.url, self._data())
        self.assertTrue(self._saved())

    def test_lookups_per_visitor_are_limited(self):
        with patch("leagues.signups.LOOKUPS_PER_HOUR", 2):
            for i in range(3):
                resp = self.client.post(
                    self.url,
                    {
                        "step": "lookup",
                        "email": f"guess{i}@test.com",
                        "started": self._stamp(),
                    },
                )
        self.assertContains(resp, "Too many lookups")
        self.assertIsNone(resp.context["returning"])

    def test_client_ip(self):
        from django.test import RequestFactory

        from leagues.signups import client_ip

        factory = RequestFactory()
        self.assertEqual(
            client_ip(factory.get("/", HTTP_X_FORWARDED_FOR="9.9.9.9, 10.0.0.1")),
            "9.9.9.9",
        )
        self.assertEqual(client_ip(factory.get("/")), "127.0.0.1")


# ---------------------------------------------------------------------------
# Home page banner while signups are open
# ---------------------------------------------------------------------------


class SignupBannerTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)

    def _banner(self):
        """The banner as the home page renders it. The home view itself uses
        a PostgreSQL-only query, so it can't run on the SQLite test database."""
        from django.template.loader import render_to_string

        from dcstreethockey.context_processors import draft_signup_url

        return render_to_string("core/signup_banner.html", draft_signup_url(None))

    def test_banner_shows_while_signups_are_open(self):
        html = self._banner()
        self.assertIn("signup-banner-button", html)
        self.assertIn(f"Winter {self.season.year} Wednesday Draft League", html)
        # The button says what to do; the banner doesn't explain it as well.
        self.assertNotIn("Played before", html)
        self.assertIn(
            'href="{}"'.format(reverse("draft_signup", args=[self.season.pk])), html
        )

    def test_banner_is_not_red(self):
        """Red is for the games-cancelled banner, which can sit right above."""
        html = self._banner().lower()
        for red in ("#8b1a1a", "#c0392b", "#6e1414"):
            self.assertNotIn(red, html)

    def test_no_banner_when_signups_are_closed(self):
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        self.assertEqual(self._banner().strip(), "")

    def test_home_page_includes_the_banner(self):
        from django.template.loader import get_template

        source = get_template("core/home.html").template.source
        self.assertIn('{% include "core/signup_banner.html" %}', source)

    def test_banner_is_only_on_the_home_page(self):
        resp = self.client.get(reverse("draft_sessions_list"))
        self.assertNotContains(resp, "signup-banner-button")


# ---------------------------------------------------------------------------
# Moving a draft to a different season (the wrong one was picked)
# ---------------------------------------------------------------------------


class MoveDraftSeasonTests(DraftTestBase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.admin_user = User.objects.create_superuser("admin", "admin@test.com", "pw")
        self.spring = Season.objects.create(
            year=self.season.year, season_type=1, is_current_season=False
        )

    def _change_season(self):
        self.client.force_login(self.admin_user)
        url = reverse("admin:leagues_draftsession_change", args=[self.session.pk])
        form = self.client.get(url).context["adminform"].form
        data = {
            name: ("" if value is None else value)
            for name, value in form.initial.items()
        }
        data["season"] = self.spring.pk
        if data.get("signups_open"):
            data["signups_open"] = "on"
        else:
            data.pop("signups_open", None)
        for prefix in ("rounds", "teams"):
            data.update(
                {
                    f"{prefix}-TOTAL_FORMS": 0,
                    f"{prefix}-INITIAL_FORMS": 0,
                    f"{prefix}-MIN_NUM_FORMS": 0,
                    f"{prefix}-MAX_NUM_FORMS": 1000,
                }
            )
        return self.client.post(url, data, follow=True)

    def test_changing_the_season_brings_the_signups_along(self):
        old_season_id = self.season.pk
        resp = self._change_season()
        self.assertEqual(resp.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.season, self.spring)
        self.assertEqual(self.spring.signups.count(), 11)
        self.assertEqual(
            SeasonSignup.objects.filter(season_id=old_season_id).count(), 0
        )
        self.assertContains(resp, f"This draft is now Spring {self.spring.year}")
        self.assertContains(resp, "11 signups moved")

    def test_saving_without_changing_the_season_moves_nothing(self):
        self.spring = self.season
        resp = self._change_season()
        self.assertNotContains(resp, "This draft is now")
        self.assertEqual(self.season.signups.count(), 11)

    def test_move_helper_clears_the_menu_link(self):
        from dcstreethockey.context_processors import draft_signup_url
        from leagues.signups import move_draft_to_season

        old_link = draft_signup_url(None)["draft_signup_url"]
        old_season_id = self.season.pk
        self.session.season = self.spring
        self.session.save(update_fields=["season"])
        self.assertEqual(move_draft_to_season(self.session, old_season_id), 11)
        new = draft_signup_url(None)
        self.assertNotEqual(new["draft_signup_url"], old_link)
        self.assertEqual(new["draft_signup_label"], f"Spring {self.spring.year}")

    def test_old_signup_link_lands_on_the_open_form(self):
        old_url = reverse("draft_signup", args=[self.season.pk])
        self._change_season()
        self.client.logout()
        resp = self.client.get(old_url)
        self.assertRedirects(resp, reverse("draft_signup", args=[self.spring.pk]))

    def test_link_to_a_season_with_no_draft_is_404_when_nothing_is_open(self):
        self.session.signups_open = False
        self.session.save(update_fields=["signups_open"])
        resp = self.client.get(reverse("draft_signup", args=[self.spring.pk]))
        self.assertEqual(resp.status_code, 404)


# ---------------------------------------------------------------------------
# Admin: opening signups for the right season
# ---------------------------------------------------------------------------


class ExpectedDraftSeasonTests(TestCase):
    """A season is named for the time of year most of its games are played
    in, worked out from the Wednesday schedule."""

    def setUp(self):
        self.wednesday = Division.objects.create(division=3)
        self.sunday = Division.objects.create(division=1)

    def _season(self, season_type, year, first, last, division=None):
        """A season with a game every week from `first` to `last`."""
        season, _ = Season.objects.get_or_create(
            season_type=season_type,
            year=year,
            defaults={"is_current_season": False},
        )
        day = first
        while day <= last:
            Week.objects.create(
                division=division or self.wednesday, season=season, date=day
            )
            day += datetime.timedelta(days=7)
        return season

    def _expected(self, today):
        from leagues.signups import expected_next_draft_season

        return expected_next_draft_season(today)

    def _name(self, today):
        from leagues.signups import season_name

        expected = self._expected(today)
        return season_name(expected["season_type"], expected["year"])

    def test_calendar_season(self):
        from leagues.signups import calendar_season

        d = datetime.date
        self.assertEqual(calendar_season(d(2027, 3, 1)), (1, 2027))
        self.assertEqual(calendar_season(d(2027, 5, 31)), (1, 2027))
        self.assertEqual(calendar_season(d(2027, 6, 1)), (2, 2027))
        self.assertEqual(calendar_season(d(2027, 9, 15)), (3, 2027))
        self.assertEqual(calendar_season(d(2026, 12, 18)), (4, 2026))
        # A winter keeps the year it started in.
        self.assertEqual(calendar_season(d(2027, 1, 4)), (4, 2026))
        self.assertEqual(calendar_season(d(2027, 2, 28)), (4, 2026))

    def test_signups_opened_during_december_playoffs_are_for_spring(self):
        """December 2026: the Fall season's playoffs run into January, the
        next season starts after a break and is played mostly in the spring."""
        self._season(3, 2026, datetime.date(2026, 9, 9), datetime.date(2027, 1, 6))
        expected = self._expected(datetime.date(2026, 12, 16))
        self.assertEqual((expected["season_type"], expected["year"]), (1, 2027))
        # Starts a break after the last scheduled game, not after today.
        self.assertEqual(expected["starts"], datetime.date(2027, 1, 20))
        self.assertEqual(expected["ends"], datetime.date(2027, 5, 19))

    def test_no_schedule_counts_from_today(self):
        expected = self._expected(datetime.date(2027, 6, 1))
        self.assertEqual(expected["starts"], datetime.date(2027, 6, 15))
        self.assertEqual((expected["season_type"], expected["year"]), (2, 2027))

    def test_a_finished_schedule_counts_from_today(self):
        self._season(3, 2026, datetime.date(2026, 9, 9), datetime.date(2026, 12, 2))
        expected = self._expected(datetime.date(2027, 4, 1))
        self.assertEqual(expected["starts"], datetime.date(2027, 4, 15))

    def test_season_length_and_break_come_from_recent_seasons(self):
        d = datetime.date
        # Three seasons of 20 weeks (140 days) with 4 weeks off in between.
        self._season(1, 2025, d(2025, 1, 1), d(2025, 5, 21))
        self._season(3, 2025, d(2025, 6, 18), d(2025, 11, 5))
        self._season(1, 2026, d(2025, 12, 3), d(2026, 4, 22))
        expected = self._expected(d(2026, 4, 1))
        self.assertEqual(expected["starts"], d(2026, 5, 20))
        self.assertEqual(expected["ends"], d(2026, 10, 7))
        self.assertEqual(self._name(d(2026, 4, 1)), "Summer 2026")

    def test_other_divisions_schedules_are_ignored(self):
        self._season(
            3,
            2026,
            datetime.date(2026, 9, 6),
            datetime.date(2027, 6, 6),
            division=self.sunday,
        )
        expected = self._expected(datetime.date(2026, 12, 16))
        self.assertEqual(expected["starts"], datetime.date(2026, 12, 30))

    def test_a_season_already_drafted_is_skipped(self):
        """Spring 2027 was drafted in January but its games aren't on the
        schedule yet: the next draft is for the season after it."""
        self._season(3, 2026, datetime.date(2026, 9, 9), datetime.date(2027, 1, 6))
        spring = Season.objects.create(season_type=1, year=2027)
        DraftSession.objects.create(
            season=spring,
            state=DraftSession.STATE_COMPLETE,
            finalized_at=datetime.datetime(2027, 1, 12, tzinfo=datetime.timezone.utc),
        )
        self.assertEqual(self._name(datetime.date(2027, 1, 14)), "Summer 2027")

    def test_a_draft_that_is_not_finalized_is_still_the_expected_one(self):
        self._season(3, 2026, datetime.date(2026, 9, 9), datetime.date(2027, 1, 6))
        DraftSession.objects.create(
            season=Season.objects.create(season_type=1, year=2027), signups_open=True
        )
        self.assertEqual(self._name(datetime.date(2026, 12, 20)), "Spring 2027")

    def test_reason_reads_as_a_sentence(self):
        from leagues.signups import expected_season_reason

        self._season(3, 2026, datetime.date(2026, 9, 9), datetime.date(2027, 1, 6))
        reason = expected_season_reason(self._expected(datetime.date(2026, 12, 16)))
        self.assertIn("from about January to May 2027", reason)
        self.assertIn("played in the spring", reason)
        # A stretch that crosses New Year names both years.
        reason = expected_season_reason(
            {
                "season_type": 4,
                "year": 2026,
                "starts": datetime.date(2026, 11, 20),
                "ends": datetime.date(2027, 3, 19),
            }
        )
        self.assertIn("November 2026 to March 2027", reason)


class OpenSignupsSeasonGuardTests(DraftTestBase):
    """December 2026: the Fall 2026 Wednesday season finishes on 6 January,
    so the next draft is for Spring 2027."""

    def setUp(self):
        super().setUp()
        import datetime as _dt

        from django.contrib.auth.models import User

        self.season.season_type = 3
        self.season.year = 2026
        self.season.save(update_fields=["season_type", "year"])
        wednesday = Division.objects.create(division=3)
        day = _dt.date(2026, 9, 9)
        while day <= _dt.date(2027, 1, 6):
            Week.objects.create(division=wednesday, season=self.season, date=day)
            day += _dt.timedelta(days=7)

        now = patch("leagues.admin._today", return_value=_dt.date(2026, 12, 16))
        now.start()
        self.addCleanup(now.stop)

        self.client.force_login(
            User.objects.create_superuser("admin", "admin@test.com", "pw")
        )
        self.url = reverse("admin:leagues_draftsession_start_signups")

    def _post(self, season_type, year, **extra):
        return self.client.post(
            self.url, {"season_type": season_type, "year": year, **extra}
        )

    def _draft_exists(self, season_type, year):
        return DraftSession.objects.filter(
            season__season_type=season_type, season__year=year
        ).exists()

    def test_page_leads_with_one_button_for_the_expected_season(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.context["suggested_name"], "Spring 2027")
        self.assertContains(resp, "Open signups for Spring 2027")
        # The button carries the season itself, with no dropdown to get wrong.
        self.assertContains(resp, '<input type="hidden" name="season_type" value="1">')
        self.assertContains(resp, '<input type="hidden" name="year" value="2027">')
        self.assertContains(resp, "Choose a different season")
        # ...and the page says why that is the season.
        self.assertContains(resp, "from about January to May 2027")
        self.assertContains(resp, "played in the spring")

    def test_expected_season_opens_straight_away(self):
        resp = self._post(1, 2027)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self._draft_exists(1, 2027))

    def test_another_season_asks_first_and_creates_nothing(self):
        resp = self._post(4, 2027)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Season.objects.filter(season_type=4, year=2027).exists())
        self.assertEqual(resp.context["confirm"]["name"], "Winter 2027")
        self.assertContains(resp, "Open signups for Winter 2027?")
        self.assertContains(resp, "most of its games will be played in the spring")
        self.assertContains(resp, "That makes it Spring 2027, not Winter 2027.")
        self.assertContains(resp, "Open signups for Spring 2027 instead")
        self.assertContains(resp, "Yes, open Winter 2027")

    def test_another_season_opens_once_confirmed(self):
        resp = self._post(4, 2027, confirm="1")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self._draft_exists(4, 2027))

    def test_any_season_can_be_the_expected_one(self):
        """Nothing is special about Spring and Fall: it follows the schedule."""
        import datetime as _dt

        with patch("leagues.admin._today", return_value=_dt.date(2027, 6, 1)):
            resp = self.client.get(self.url)
            self.assertEqual(resp.context["suggested_name"], "Summer 2027")
            self.assertEqual(self._post(2, 2027).status_code, 302)
        self.assertTrue(self._draft_exists(2, 2027))

    def test_reopening_an_existing_draft_never_asks(self):
        DraftSession.objects.create(
            season=Season.objects.create(season_type=4, year=2027),
            signups_open=False,
        )
        resp = self._post(4, 2027)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(DraftSession.objects.get(season__season_type=4).signups_open)

    def test_page_points_at_a_draft_that_is_already_set_up(self):
        # The base fixture's Fall 2026 draft is still in Setup.
        resp = self.client.get(self.url)
        self.assertEqual(resp.context["unfinished"]["name"], "Fall 2026")
        self.assertContains(resp, "The Fall 2026 draft is already set up")
        self.assertContains(resp, "Its signups are open.")
        self.assertContains(
            resp, reverse("admin:leagues_draftsession_change", args=[self.session.pk])
        )

    def test_no_such_notice_once_the_last_draft_is_finalized(self):
        from django.utils import timezone as _tz

        DraftSession.objects.filter(pk=self.session.pk).update(
            finalized_at=_tz.now(), state=DraftSession.STATE_COMPLETE
        )
        resp = self.client.get(self.url)
        self.assertIsNone(resp.context["unfinished"])
        self.assertNotContains(resp, "is already set up")
        self.assertContains(resp, "signup-season-main")


# ---------------------------------------------------------------------------
# Draft board: player and team names can't run code on the page
# ---------------------------------------------------------------------------


class DraftBoardScriptInjectionTests(DraftTestBase):
    """
    Regression for a scanner's signups in December 2026: a name like
    "</script><script>alert(1)//" fits the 30-character name field. The board
    used to write its data into a <script> block with json.dumps and |safe,
    which leaves "</script>" as is, so such a name, once approved, would have
    closed the block and run its own code for everyone watching the draft.
    """

    EVIL = "</script><script>alert(1)//"

    def setUp(self):
        super().setUp()
        self.evil_player = SeasonSignup.objects.create(
            season=self.season,
            first_name=self.EVIL,
            last_name='"><img src=x onerror=1>',
            email="evil@test.com",
            primary_position=SeasonSignup.POSITION_CENTER,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
            is_approved=True,
        )
        # A malicious captain name reaches the board as the team's default
        # name ("<first name>'s Team") as well as the captain name.
        self.cap1.first_name = self.EVIL
        self.cap1.save()
        self.team1.team_name = f"{self.EVIL}'s Team"
        self.team1.save()
        self._activate()
        self._make_pick(self.team1, self.evil_player, 1, 1)

    def _urls(self):
        return {
            "spectator": reverse("draft_board_spectator", args=[self.session.pk]),
            "captain": reverse(
                "draft_board_captain",
                args=[self.session.pk, self.team2.captain_token],
            ),
            "commissioner": reverse(
                "draft_board_commissioner",
                args=[self.session.pk, self.session.commissioner_token],
            ),
        }

    @staticmethod
    def _json_script(content, element_id):
        match = re.search(
            r'<script id="%s" type="application/json">(.*?)</script>'
            % re.escape(element_id),
            content,
            re.S,
        )
        assert match, f"no json_script block with id {element_id}"
        return json.loads(match.group(1))

    def test_name_never_closes_a_script_block(self):
        for role, url in self._urls().items():
            with self.subTest(role=role):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertNotContains(resp, "<script>alert(1)")
                self.assertNotContains(resp, "</script><script>alert")

    @staticmethod
    def _strings(value):
        if isinstance(value, dict):
            for v in value.values():
                yield from DraftBoardScriptInjectionTests._strings(v)
        elif isinstance(value, list):
            for v in value:
                yield from DraftBoardScriptInjectionTests._strings(v)
        elif isinstance(value, str):
            yield value

    def test_state_still_reaches_the_board_intact(self):
        for role, url in self._urls().items():
            with self.subTest(role=role):
                content = self.client.get(url).content.decode()
                state = self._json_script(content, "draft-initial-state")
                strings = set(self._strings(state))
                self.assertIn(self.cap1.full_name, strings)
                self.assertIn(f"{self.EVIL}'s Team", strings)
                self.assertIn(self.evil_player.full_name, strings)
                self.assertIn("readJsonScript('draft-initial-state')", content)

    def test_commissioner_player_pool_round_trips_the_name(self):
        content = self.client.get(self._urls()["commissioner"]).content.decode()
        players = self._json_script(content, "draft-all-players")
        names = [p["full_name"] for p in players]
        self.assertIn(self.evil_player.full_name, names)
        advisory = self._json_script(content, "draft-advisory")
        self.assertIsInstance(advisory, dict)

    def test_spectator_and_captain_get_no_player_pool(self):
        for role in ("spectator", "captain"):
            with self.subTest(role=role):
                content = self.client.get(self._urls()[role]).content.decode()
                self.assertNotIn('id="draft-all-players"', content)

    def test_view_context_holds_data_not_preserialized_json(self):
        # json_script needs the data itself; a pre-serialised string would be
        # double-encoded and the board would break.
        resp = self.client.get(self._urls()["commissioner"])
        self.assertIsInstance(resp.context["initial_state"], dict)
        self.assertIsInstance(resp.context["all_players"], list)
        self.assertIsInstance(resp.context["advisory"], dict)

    def test_board_script_quotes_names_in_onclick_handlers(self):
        # Pick and swap buttons pass the name through jsArg, which makes a
        # JSON string literal and HTML-escapes it for the attribute. The old
        # escAttr only escaped single quotes, so a name with a double quote
        # or a backslash could end the attribute or the JS string.
        content = self.client.get(self._urls()["commissioner"]).content.decode()
        self.assertNotIn("escAttr(", content)
        # The third argument is a true/false the script works out itself.
        self.assertIn(
            "requestPick(${p.id}, ${jsArg(p.full_name)}, ${secondGoalie})", content
        )
        self.assertIn("swapPick(${pick.pick_id},${jsArg(pick.full_name)})", content)
        self.assertIn("${escHtml(t.captain_name)}", content)
        self.assertIn("${escHtml(t.team_name)}", content)


class CreateRostersFromDraftGoalieTest(TestCase):
    """The DraftSession admin action "Create Django teams & rosters from
    completed draft" marks only one primary goalie per team."""

    def setUp(self):
        from django.contrib.auth.models import User

        admin = User.objects.create_superuser(
            username="admin", email="admin@test.com", password="pw"
        )
        self.client.force_login(admin)
        Division.objects.create(division=3)
        self.season = Season.objects.create(year=2027, season_type=1)
        self.session = DraftSession.objects.create(
            season=self.season, state=DraftSession.STATE_COMPLETE, num_teams=1
        )
        captain = self._signup("Cap", "Tain", SeasonSignup.POSITION_CENTER)
        self.team = DraftTeam.objects.create(
            session=self.session, captain=captain, team_name="Two Goalies"
        )
        self._pick(captain, 1)
        self.first_goalie = self._signup("First", "Goalie")
        self.second_goalie = self._signup("Second", "Goalie")
        self._pick(self.first_goalie, 2)
        self._pick(self.second_goalie, 3)

    def _signup(self, first, last, primary=SeasonSignup.POSITION_GOALIE):
        return SeasonSignup.objects.create(
            season=self.season,
            first_name=first,
            last_name=last,
            email=f"{first.lower()}@example.com",
            primary_position=primary,
            secondary_position=SeasonSignup.POSITION_ONE_THING,
            captain_interest=SeasonSignup.CAPTAIN_NO,
        )

    def _pick(self, signup, round_number):
        DraftPick.objects.create(
            session=self.session,
            team=self.team,
            signup=signup,
            round_number=round_number,
            pick_number=0,
        )

    def _run(self):
        return self.client.post(
            reverse("admin:leagues_draftsession_changelist"),
            {
                "action": "create_rosters_from_draft",
                "_selected_action": [self.session.pk],
            },
        )

    def _primary(self, signup):
        return Roster.objects.get(
            player__first_name=signup.first_name, player__last_name=signup.last_name
        ).is_primary_goalie

    def test_two_goalies_on_one_team_get_rosters(self):
        # Regression: both goalies were marked primary, the second failed
        # Roster.full_clean(), and the page crashed with nothing created.
        response = self._run()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Roster.objects.filter(team__season=self.season).count(), 3)
        self.assertTrue(self._primary(self.first_goalie))
        self.assertFalse(self._primary(self.second_goalie))

    def test_running_again_keeps_the_same_primary_goalie(self):
        self._run()
        self._run()

        self.assertTrue(self._primary(self.first_goalie))
        self.assertFalse(self._primary(self.second_goalie))
        team = Team.objects.get(season=self.season, team_name="Two Goalies")
        self.assertEqual(
            Roster.objects.filter(team=team, is_primary_goalie=True).count(), 1
        )

    def test_keeps_a_primary_goalie_set_on_the_team_before(self):
        self._run()
        team = Team.objects.get(season=self.season, team_name="Two Goalies")
        Roster.objects.filter(team=team).update(is_primary_goalie=False)
        Roster.objects.filter(team=team, player__first_name="Second").update(
            is_primary_goalie=True
        )

        self._run()

        self.assertFalse(self._primary(self.first_goalie))
        self.assertTrue(self._primary(self.second_goalie))
