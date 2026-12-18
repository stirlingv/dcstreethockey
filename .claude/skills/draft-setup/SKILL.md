# Wednesday Draft League Setup Skill

Use this skill for any work related to the Wednesday Draft League: setting up a new draft season, running the draft, fixing draft state, or finalizing picks into real teams.

## How the draft works (big picture)

Players sign up publicly → commissioner creates a `DraftSession` → captains are drawn for position order → live snake draft via WebSocket boards → commissioner finalizes, which converts draft picks into real `Team` and `Roster` records.

## State machine

```
SETUP → DRAW → ACTIVE ↔ PAUSED → COMPLETE
```

- **SETUP**: Commissioner configures teams/rounds; signups open/close here
- **DRAW**: Captains draw positions (randomized order assignment)
- **ACTIVE**: Live draft in progress; captains make picks on their boards
- **PAUSED**: Draft paused mid-session (break, dispute, etc.)
- **COMPLETE**: All picks made; ready for finalization
- Transitions are triggered via `draft/<session_pk>/advance/<commissioner_token>/`

## Key URLs (all require session PK)

| Role | URL pattern |
| --- | --- |
| Spectator (public) | `/draft/<session_pk>/` |
| Commissioner | `/draft/<session_pk>/commissioner/<commissioner_token>/` |
| Captain | `/draft/<session_pk>/captain/<captain_token>/` |
| Captain portal | `/draft/<session_pk>/captains/` |
| Signup form | `/draft/signup/<season_pk>/` |

## Pre-draft checklist (new season)

### 1. Open signups (creates the season too)
On the admin home page, **Wednesday Draft Signups → Open signups for next season**
(or **Wednesday Draft → Setup Draft → Open Signups for Next Season**). Click the
one button, **Open signups for <season>**. A season is named for the time of year
most of its games are played in: `expected_next_draft_season` in `leagues/signups.py`
estimates that from the Wednesday schedule (a break after the last scheduled game,
then a season as long as recent ones really ran). "Choose a different season" is
tucked underneath, and picking any other season asks for a second click. This creates the `Season` if
needed and its `DraftSession` with `signups_open=True`. Do not create the season by
hand, and never touch `is_current_season`: nothing reads it, and the site works out
the current season from the schedule (`leagues/seasons.py`).

### 2. Share the link
The draft session page opens with a panel holding the full signup link, a
ready-to-paste announcement, **Copy <last season> players' emails** (leaves out
anyone already signed up, so it doubles as a reminder list) and **Close signups**.
The admin home page shows the running count and the same Close / Reopen buttons.
Signups can be reopened until positions are drawn.

Returning players type their email on the signup form and get a short form filled
in from their latest earlier signup (`leagues/signups.py`): positions and shirt size
are preselected and can be changed, and the phone box shows `xxx-xxx-0143`, which
keeps the number on file unless they type over it. The form is public, so the full
phone number and the email on file are never sent to the browser.

A signup from an email the league has never seen (no approved earlier signup, no
`Player` record) is saved with `is_approved=False` and stays off the draft board and
out of the draft pool. The admin home page lists these under **Wednesday Draft
Signups** with **Approve** and **Remove** buttons. Set `DRAFT_SIGNUP_NOTIFY_EMAIL`
on Render (plus the `EMAIL_HOST` settings) to email the commissioner when one arrives.
While signups are open the public home page shows a banner linking to the form.

### 3. Link signups to Player records
The signup form links each `SeasonSignup` to a `Player` (by name, then email) and
sets `is_returning` from Wednesday Draft roster history. For the ones it missed:
- Admin: **Draft → Season Signups** — set the `linked_player` FK for each
- New players need a `Player` record created first
- The `import_draft_signups` management command can bulk-import from a CSV:
  ```bash
  python manage.py import_draft_signups <csv_path>
  ```
- Use `link_draft_players` to auto-match by name:
  ```bash
  python manage.py link_draft_players
  ```

### 4. Configure the DraftSession
In admin: set `num_teams`, `num_rounds`, then add `DraftRound` objects for any rounds that should be **randomized** instead of snake (default is all snake).

### 5. Seed test data (local dev only)
```bash
python manage.py seed_draft_test
```
Creates fake signups, players, and a ready-to-draw session. Useful for testing the draft board without real data.

### 6. Run the draft

1. Commissioner opens `/draft/<session_pk>/commissioner/<token>/`
2. Click **Draw Positions Now** → advances to **DRAW** phase and randomizes each captain's draft position
3. Now that draft position is known: set every captain's draft round (the round each captain is auto-drafted onto their own team) — required before advancing to ACTIVE, since it affects which round makes sense for a captain given where they landed in the draw
4. Advance to **ACTIVE** → live draft begins
5. Captains pick on their boards; commissioner can `undo` last pick or `swap` two picks
6. Auto-captain: if a captain's turn is skipped (they don't pick in time), the system can auto-draft them in — controlled in admin

### 7. Finalize the draft
After all picks are made, commissioner triggers **Finalize** at:
`/draft/<session_pk>/finalize/<commissioner_token>/`

This creates real `Team` and `Roster` records from the draft picks. **Irreversible** — only do this when all picks are confirmed correct.

### 8. Post-draft
- Verify teams in admin: **Leagues → Teams** — new teams for the season should appear
- Verify rosters: **Leagues → Rosters**
- Set up `Week` and `MatchUp` records for the season schedule
- Share captain access codes (goalie status URLs) via the captain URLs page: `/captain-urls/`

---

## Undo / fix mid-draft

- **Undo last pick**: `POST /draft/<session_pk>/undo/<commissioner_token>/`
- **Swap two picks**: `POST /draft/<session_pk>/swap/<commissioner_token>/` with `pick1_id` and `pick2_id`
- **Reset entire draft**: `POST /draft/<session_pk>/reset/<commissioner_token>/` — removes all picks and resets to SETUP; use only in emergencies

## Debugging draft state

```bash
# Check current session state
python manage.py shell -c "
from leagues.models import DraftSession
s = DraftSession.objects.latest('created_at')
print(s.state, s.current_pick, s.num_teams, s.num_rounds)
print('Picks made:', s.picks.count())
print('Teams:', [(t.team_name, t.draft_position) for t in s.teams.all()])
"
```

## Tests

Draft logic is tested in `leagues/test_draft.py`. Always run after any draft model/view changes:
```bash
python manage.py test leagues.test_draft --verbosity=2
```
