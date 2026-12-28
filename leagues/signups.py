"""
Helpers for Wednesday Draft League signups, shared by the public signup
form, the admin pages and the admin home page.
"""

import logging
import statistics
import time
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.mail import send_mail
from django.urls import reverse

from django.db.models import Count, Max, Min

from leagues.models import DraftSession, Player, Roster, Season, SeasonSignup, Week

logger = logging.getLogger(__name__)

WEDNESDAY_DRAFT_DIVISION = 3

# The public menu caches its "Sign Up" and "Draft Board" links (see
# dcstreethockey/context_processors.py). Opening or closing signups clears
# them so the menu changes straight away instead of up to five minutes later.
_MENU_CACHE_KEYS = ("draft_signup_url_ctx", "current_draft_board_url_ctx")


def season_label(season):
    """'Spring 2027', the way a season is written in a sentence."""
    return f"{season.get_season_type_display()} {season.year}"


def previous_signup_for_email(email, season):
    """The most recent approved signup this email made for any other season."""
    email = (email or "").strip()
    if not email:
        return None
    # Approved only: an entry the commissioner never let in is not someone
    # to welcome back, or to copy a name and phone number from.
    return (
        SeasonSignup.objects.filter(email__iexact=email, is_approved=True)
        .exclude(season=season)
        .select_related("season", "linked_player")
        .order_by("-season__year", "-season__season_type", "-submitted_at")
        .first()
    )


def has_wednesday_history(player):
    """True if the player has ever been on a Wednesday Draft League roster."""
    if player is None:
        return False
    return Roster.objects.filter(
        player=player, team__division__division=WEDNESDAY_DRAFT_DIVISION
    ).exists()


def phone_hint(cell_phone):
    """The last four digits of a phone number, or '' when it isn't a full one.

    Enough for a returning player to recognise the number we hold, without
    showing the number to anyone else who types in their email address.
    """
    digits = "".join(ch for ch in (cell_phone or "") if ch.isdigit())
    return digits[-4:] if len(digits) >= 10 else ""


def masked_phone(cell_phone):
    """'xxx-xxx-0143': what the short signup form shows in the phone box.

    Sent back unchanged it means "keep the number on file"; anything else
    is a new number.
    """
    hint = phone_hint(cell_phone)
    return f"xxx-xxx-{hint}" if hint else ""


def previous_draft_season(season):
    """The most recent draft season before this one that had signups."""
    sessions = (
        DraftSession.objects.exclude(season=season)
        .filter(season__signups__isnull=False)
        .select_related("season")
        .distinct()
        .order_by("-season__year", "-season__season_type")
    )
    this_one = (season.year, season.season_type or 0)
    for session in sessions:
        other = session.season
        if (other.year, other.season_type or 0) < this_one:
            return other
    return None


def emails_still_to_sign_up(season):
    """Emails from the previous draft season that haven't signed up for this one.

    Returns (previous season or None, sorted list of emails).
    """
    previous = previous_draft_season(season)
    if previous is None:
        return None, []
    already = {
        email.lower() for email in season.signups.values_list("email", flat=True)
    }
    emails = []
    seen = set()
    for email in (
        approved(previous.signups)
        .exclude(email="")
        .order_by("last_name", "first_name")
        .values_list("email", flat=True)
    ):
        key = email.lower()
        if key in already or key in seen:
            continue
        seen.add(key)
        emails.append(email)
    return previous, emails


def signup_path(season):
    return reverse("draft_signup", args=[season.pk])


def signup_announcement(season, signup_url):
    """A message the commissioner can paste into an email or group chat."""
    return (
        f"Signups are open for the {season_label(season)} Wednesday Draft "
        "League!\n\n"
        f"Sign up here: {signup_url}\n\n"
        "Played before? Enter your email on that page and we'll reuse your "
        "details from last time."
    )


def set_signups_open(session, is_open):
    """Open or close a draft session's signup form."""
    session.signups_open = is_open
    session.save(update_fields=["signups_open"])
    clear_menu_cache()


def move_draft_to_season(session, old_season_id):
    """A draft session was pointed at a different season: bring its signups.

    Signups carry their own season, so changing only the session (say, from
    "Winter 2027" to "Spring 2027" because the wrong one was picked when
    signups opened) would leave everyone who had already signed up behind on
    the old season. Returns how many signups moved.
    """
    moved = SeasonSignup.objects.filter(season_id=old_season_id).update(
        season=session.season
    )
    clear_menu_cache()
    return moved


def clear_menu_cache():
    cache.delete_many(_MENU_CACHE_KEYS)


# ---------------------------------------------------------------------------
# Approval: people we know go straight in, strangers wait for one click
# ---------------------------------------------------------------------------


def approved(signups):
    """Narrow a signup queryset to the ones that count: on the draft board,
    in the public tally and in the draft pool."""
    return signups.filter(is_approved=True)


def pending(signups):
    return signups.filter(is_approved=False)


def is_known_email(email, season):
    """True if this email belongs to someone the league already knows.

    Known means an approved signup for another season, or a player record,
    carries the same address. A matching name is deliberately not enough:
    every player's name is on the public stats pages, so anyone could type
    one in.
    """
    email = (email or "").strip()
    if not email:
        return False
    if previous_signup_for_email(email, season) is not None:
        return True
    return Player.objects.filter(email__iexact=email).exists()


# ---------------------------------------------------------------------------
# Spam checks on the public forms (the draft signup form and the player and
# team photo upload pages). None of them ask the visitor to do anything.
# ---------------------------------------------------------------------------

# A field people never see (it is moved off screen) but form-filling bots
# complete along with everything else. The name is one no browser autofill
# recognises, so a real player's browser never fills it in for them.
HONEYPOT_FIELD = "confirm_entry"
# Signed "when this form was shown" stamp.
STARTED_FIELD = "started"
_STARTED_SALT = "draft-signup-started"
# Nobody reads the form and answers it faster than this.
MIN_SECONDS_ON_FORM = 2
# A form left open longer than this is asked to try again with a fresh one.
MAX_SECONDS_ON_FORM = 24 * 60 * 60

# Per visitor (IP address), per hour. Generous, because a whole team on the
# rink's wifi shares one address.
SIGNUPS_PER_HOUR = 20
LOOKUPS_PER_HOUR = 30
PHOTO_UPLOADS_PER_HOUR = 10
_RATE_WINDOW = 60 * 60

_LINK_MARKERS = ("http:", "https:", "://", "www.")


def bot_checks_on():
    return getattr(settings, "SIGNUP_BOT_CHECKS", True)


def new_started_token():
    return signing.dumps(int(time.time()), salt=_STARTED_SALT)


def looks_like_a_bot(post):
    """True when the hidden field was filled in. The caller answers as if
    the signup worked, so the bot has nothing to adapt to."""
    return bot_checks_on() and bool((post.get(HONEYPOT_FIELD) or "").strip())


def timing_error(post):
    """An error message if the form came back implausibly fast, without its
    stamp, or after sitting open for a day. None when it is fine."""
    if not bot_checks_on():
        return None
    try:
        started = signing.loads(post.get(STARTED_FIELD, ""), salt=_STARTED_SALT)
        elapsed = time.time() - int(started)
    except (signing.BadSignature, TypeError, ValueError):
        return "Something went wrong sending the form. Please try again."
    if elapsed < MIN_SECONDS_ON_FORM:
        return "That was very quick! Please check your answers and submit again."
    if elapsed > MAX_SECONDS_ON_FORM:
        return "This page was open for a long time. Please submit again."
    return None


def contains_link(*values):
    """True if any of the text fields has a web address in it. Nobody needs
    one to sign up, and they are what spam is for."""
    for value in values:
        lowered = (value or "").lower()
        if any(marker in lowered for marker in _LINK_MARKERS):
            return True
    return False


def client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "") or "unknown"


def _rate_key(kind, request):
    return f"draft_signup_rate:{kind}:{client_ip(request)}"


def _hourly_limit(kind):
    return {
        "signup": SIGNUPS_PER_HOUR,
        "lookup": LOOKUPS_PER_HOUR,
        "photo": PHOTO_UPLOADS_PER_HOUR,
    }[kind]


def over_limit(kind, request):
    """True if this visitor has used up the hour's allowance of `kind`
    ("signup", "lookup" or "photo")."""
    if not bot_checks_on():
        return False
    limit = _hourly_limit(kind)
    return (cache.get(_rate_key(kind, request)) or 0) >= limit


def count_against_limit(kind, request):
    if not bot_checks_on():
        return
    key = _rate_key(kind, request)
    if not cache.add(key, 1, _RATE_WINDOW):
        try:
            cache.incr(key)
        except ValueError:  # expired between the add and the incr
            cache.set(key, 1, _RATE_WINDOW)


# ---------------------------------------------------------------------------
# Telling the commissioner someone is waiting
# ---------------------------------------------------------------------------

# At most one email per this many seconds, however many people sign up: the
# email says how many are waiting, and the admin home page lists them all.
NOTIFY_EVERY = 15 * 60
_NOTIFY_CACHE_KEY = "draft_signup_notify_sent"


def notify_new_signup(signup, admin_url):
    """Email the commissioner that a new player is waiting. Never raises.

    Does nothing unless DRAFT_SIGNUP_NOTIFY_EMAIL is set. Returns True if an
    email was handed to the mail server.
    """
    to = getattr(settings, "DRAFT_SIGNUP_NOTIFY_EMAIL", "")
    if not to:
        return False
    if not cache.add(_NOTIFY_CACHE_KEY, 1, NOTIFY_EVERY):
        return False
    waiting = pending(signup.season.signups).count()
    label = season_label(signup.season)
    if waiting > 1:
        subject = f"{waiting} new players to approve for the {label} draft"
    else:
        subject = f"New player to approve for the {label} draft: {signup.full_name}"
    if signup.linked_player_id:
        match = (
            "The name matches an existing player, but the email address is "
            "new to us."
        )
    else:
        match = "We have no earlier record of this name or email address."
    body = (
        f"{signup.full_name} just signed up for the {label} Wednesday Draft "
        f"League.\n\n"
        f"Email: {signup.email}\n"
        f"Position: {signup.get_primary_position_display()}\n"
        f"{match}\n\n"
        "They won't appear on the draft board until you approve them.\n"
        f"Approve or remove: {admin_url}\n\n"
        f"Waiting for approval right now: {waiting}.\n"
        "You'll get at most one of these emails every 15 minutes."
    )
    try:
        sent = send_mail(
            subject,
            body,
            getattr(settings, "DEFAULT_FROM_EMAIL", None),
            [to],
            fail_silently=True,
        )
    except Exception:  # pragma: no cover - a misconfigured backend
        logger.exception("Could not email the draft signup notification")
        return False
    return bool(sent)


# ---------------------------------------------------------------------------
# Which season the next draft is for
# ---------------------------------------------------------------------------
#
# A Wednesday season is named for the time of year most of its games are
# played in, not for the day signups open. Signups open during the playoffs
# of the season before, and weather, snow and holidays stretch every season
# well past its number of weeks: one that opens for signups in December
# usually starts in late January and is mostly played in the spring.

# Used until the schedule has enough history to measure them.
DEFAULT_GAP_DAYS = 14  # last game of one season to first game of the next
DEFAULT_SEASON_DAYS = 119  # first game to last game, delays included
_SEASONS_MEASURED = 8
_MIN_WEEKS_FOR_A_FULL_SEASON = 6

SPRING, SUMMER, FALL, WINTER = 1, 2, 3, 4


def calendar_season(day):
    """(season_type, year) for a date: Mar-May Spring, Jun-Aug Summer,
    Sep-Nov Fall, Dec-Feb Winter.

    A winter is named for the year it starts in, the way the league has
    always named them: January 2027 is in "Winter 2026".
    """
    if day.month in (3, 4, 5):
        return SPRING, day.year
    if day.month in (6, 7, 8):
        return SUMMER, day.year
    if day.month in (9, 10, 11):
        return FALL, day.year
    return WINTER, day.year if day.month == 12 else day.year - 1


def _wednesday_season_spans():
    """(first game date, last game date) of each Wednesday season that has
    games on the schedule, oldest first."""
    rows = (
        Week.objects.filter(
            division__division=WEDNESDAY_DRAFT_DIVISION,
            season__isnull=False,
            date__isnull=False,
        )
        .values("season_id")
        .annotate(first=Min("date"), last=Max("date"), weeks=Count("id"))
        .order_by("first")
    )
    return [(row["first"], row["last"], row["weeks"]) for row in rows]


def expected_next_draft_season(today):
    """The season the next Wednesday draft is most likely for.

    Estimates when the next season will run: it starts a typical break after
    the last game now on the Wednesday schedule (or after today, if that has
    passed) and lasts as long as recent seasons really have, delays included.
    The season is named for the middle of that stretch.

    Returns a dict: season_type, year, starts, ends (dates).
    """
    spans = _wednesday_season_spans()
    recent = spans[-_SEASONS_MEASURED:]
    lengths = [
        (last - first).days
        for first, last, weeks in recent
        if weeks >= _MIN_WEEKS_FOR_A_FULL_SEASON
    ]
    gaps = [
        (later[0] - earlier[1]).days
        for earlier, later in zip(recent, recent[1:])
        if later[0] > earlier[1]
    ]
    season_days = (
        int(statistics.median(lengths)) if len(lengths) >= 2 else DEFAULT_SEASON_DAYS
    )
    gap_days = int(statistics.median(gaps)) if len(gaps) >= 2 else DEFAULT_GAP_DAYS

    last_game = spans[-1][1] if spans else today
    starts = max(today, last_game) + timedelta(days=gap_days)

    drafted = set(
        DraftSession.objects.filter(finalized_at__isnull=False).values_list(
            "season__season_type", "season__year"
        )
    )
    for _ in range(4):
        ends = starts + timedelta(days=season_days)
        season_type, year = calendar_season(starts + timedelta(days=season_days // 2))
        if (season_type, year) not in drafted:
            break
        # That season's draft is done and its games just aren't on the
        # schedule yet, so the next draft is for the season after it.
        starts = ends + timedelta(days=gap_days)
    return {"season_type": season_type, "year": year, "starts": starts, "ends": ends}


def season_name(season_type, year):
    return f"{dict(Season.SEASON_TYPE).get(season_type, '')} {year}".strip()


def expected_season_reason(expected):
    """One sentence saying why that is the expected season."""
    starts, ends = expected["starts"], expected["ends"]
    months = (
        f"{starts:%B} to {ends:%B %Y}"
        if starts.year == ends.year
        else f"{starts:%B %Y} to {ends:%B %Y}"
    )
    time_of_year = dict(Season.SEASON_TYPE)[expected["season_type"]].lower()
    return (
        f"Going by the Wednesday schedule, the next season should run from "
        f"about {months}, so most of its games will be played in the "
        f"{time_of_year}."
    )
