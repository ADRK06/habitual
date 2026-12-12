import re
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from wtforms import HiddenField, IntegerField, StringField
from wtforms.validators import DataRequired, NumberRange, Optional

from habitual import badges, db, frequency, game, points
from habitual.auth import _aware_utc, safe_next_path
from habitual.habits import (
    CATEGORY_CHOICES,
    CATEGORY_DISPLAY_NAME,
    _analytics_context,
    _dashboard_context,
    _frequency_label,
    _habit_view,
    _recently_archived_same_title,
    _validate_category,
    _validate_emoji,
    _validate_frequency_days,
    _validate_frequency_target,
    _validate_frequency_type,
    _validate_title,
    nav_shell_context,
)
from habitual.models import Checkin, Freeze, Habit, PointTransaction, Room, RoomCrown, RoomMember, User, Vouch
from habitual.utils.time import local_now, local_today

rooms = Blueprint("rooms", __name__)

VOUCH_EMOJIS = ("✅", "🔥")
MAX_ROOM_MEMBERS = 20

JOIN_CODE_LENGTH = 6
# Uppercase letters + digits, minus the ones easy to mix up at a glance or
# when read aloud (0/O, 1/I/L).
JOIN_CODE_ALPHABET = "".join(
    c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" if c not in "0O1IL"
)
JOIN_CODE_MAX_FAILURES = 10
JOIN_CODE_LOCKOUT_MINUTES = 10


class RoomForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), _validate_title])
    emoji = HiddenField("Emoji", validators=[DataRequired(), _validate_emoji])
    duration_days = IntegerField(
        "Duration (days)", validators=[DataRequired(), NumberRange(min=7, max=90, message="7-90 days.")]
    )
    # Set once by the creator, locked for everyone after creation (no edit
    # route - see habitual/models.py's Room.frequency_type docstring).
    frequency_type = HiddenField("Frequency", default="daily", validators=[DataRequired(), _validate_frequency_type])
    frequency_days = HiddenField("Days", validators=[Optional(), _validate_frequency_days])
    frequency_target = HiddenField("Target", validators=[Optional(), _validate_frequency_target])
    # Unlike frequency, this one IS editable later (see RoomCategoryForm/
    # edit_room_category below) - the default here only matters for a
    # fleet created before a category picker exists in the create form.
    category = HiddenField("Category", default="other", validators=[DataRequired(), _validate_category])


class RoomCategoryForm(FlaskForm):
    """Used only by edit_room_category - mirrors edit_habit_frequency's
    standalone-form pattern (habitual/habits.py's FrequencyForm)."""
    category = HiddenField("Category", default="other", validators=[DataRequired(), _validate_category])


class JoinByCodeForm(FlaskForm):
    code = StringField("Code", validators=[DataRequired()])


# -- join codes -----------------------------------------------------------


def normalize_join_code(raw):
    """Upper-cases and strips spaces/dashes, so "k7m4-qx" and "K7M4 QX" and
    "K7M4QX" all look up the same room."""
    return re.sub(r"[\s-]", "", (raw or "")).upper()


def generate_join_code():
    while True:
        code = "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LENGTH))
        if Room.query.filter_by(join_code=code).first() is None:
            return code


def _join_locked_until(user):
    return _aware_utc(user.join_locked_until)


def _register_failed_code_attempt(user):
    now = datetime.now(dt_timezone.utc)
    user.failed_join_attempts += 1
    if user.failed_join_attempts >= JOIN_CODE_MAX_FAILURES:
        user.join_locked_until = now + timedelta(minutes=JOIN_CODE_LOCKOUT_MINUTES)
    db.session.commit()


def _clear_failed_code_attempts(user):
    if user.failed_join_attempts or user.join_locked_until:
        user.failed_join_attempts = 0
        user.join_locked_until = None
        db.session.commit()


# -- shared helpers -----------------------------------------------------------


def _room_or_404(room_id):
    return db.get_or_404(Room, room_id)


def _room_members(room):
    # Eager-load .user - every call site reads it (rank_members, the feed,
    # crown candidates...), and without this each access lazy-loads its own
    # User row, one query per member.
    return (
        RoomMember.query.filter_by(room_id=room.id)
        .options(selectinload(RoomMember.user))
        .all()
    )


def _member_habit(room, user, habits_by_user=None):
    """The CURRENT room habit for `user` in `room` - Habit.active() matters
    here, not just as a style choice: once leaving archives a habit instead
    of deleting it, a user who left and rejoined the same room can have
    both an old archived row and a new live one for the same (room_id,
    user_id) pair, and an unfiltered `.first()` could return either one
    depending on row order. Filtering to active is what makes rejoining
    reliably pick up the fresh habit."""
    if habits_by_user is not None:
        return habits_by_user.get(user.id)
    return Habit.active().filter_by(room_id=room.id, user_id=user.id).first()


def _room_member_habits(room, members):
    """One query for every CURRENT member's room habit, with checkins/
    freezes/point_transactions eagerly loaded - {user_id: Habit}. Used to
    replace the old pattern of calling _member_habit() (one query) per
    member, per call site (leaderboard, feed, health, streak, crown
    candidates...), each of which then lazy-loaded 3 more relationship
    queries on first access - an N+1 that used to scale with member count
    on every room page load and dashboard room-card render. Callers that
    already have this dict should pass it through rather than recomputing
    it.

    Habit.active(): a departed member has no RoomMember row left (so
    they're never in `members` here anyway), but filtering this too is
    what keeps rank_members/room_health_pct/crown candidates from ever
    picking up a stale archived habit for someone still in the room via a
    leave-then-rejoin. The room FEED is the one place that deliberately
    wants every habit ever created for this room, archived included - see
    _feed_context, which does not call this."""
    if not members:
        return {}
    user_ids = [m.user_id for m in members]
    habit_rows = (
        Habit.active().filter(Habit.room_id == room.id, Habit.user_id.in_(user_ids))
        .options(
            selectinload(Habit.checkins),
            selectinload(Habit.freezes),
            selectinload(Habit.point_transactions),
        )
        .all()
    )
    return {h.user_id: h for h in habit_rows}


def room_is_full(room, members=None):
    members = members if members is not None else _room_members(room)
    return len(members) >= MAX_ROOM_MEMBERS


def final_day(room):
    """The last date room membership is active for ANY member, in the
    sense of "room.start_date + duration". Each member's own participation
    actually ends on this date in their OWN timezone - see member_ended."""
    return room.start_date + timedelta(days=room.duration_days - 1)


def member_ended(room, user):
    """True once `user`'s own local date has moved past the room's final
    day - independent of whether other members (in other timezones) have
    gotten there yet. Gates check-in, undo, freeze-use and vouching for
    that member, even while the room is still live for teammates."""
    return local_today(user) > final_day(room)


def room_fully_ended(room, members):
    """True once every member's own final day has passed - this is when
    final standings lock and the room becomes read-only."""
    return all(member_ended(room, m.user) for m in members)


def _avg_checkin_time_seconds(user, checkins):
    """Average local time-of-day (seconds since midnight), in `user`'s own
    timezone, across `checkins` - a leaderboard tiebreaker only. A member
    with no check-ins sorts last (worst) on this dimension."""
    if not checkins:
        return float("inf")
    tz = ZoneInfo(user.timezone)
    seconds = []
    for c in checkins:
        local_dt = _aware_utc(c.created_at).astimezone(tz)
        seconds.append(local_dt.hour * 3600 + local_dt.minute * 60 + local_dt.second)
    return sum(seconds) / len(seconds)


def rank_members(room, members, as_of=None, habits_by_user=None):
    """Leaderboard order: room habit points desc, fewest missed days,
    earliest average check-in time. Used for the room page leaderboard, to
    pick the new owner when the creator leaves, and (with `as_of`) to
    reconstruct a past day's standings for the rank-movement indicator -
    every date-based calculation is restricted to `as_of` (inclusive)
    instead of each member's own live "today", with no other change in
    behavior (the default, `as_of=None`, is unchanged). `habits_by_user`
    lets a caller that already batch-fetched member habits (_room_member_
    habits) pass them in instead of this re-fetching them."""
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    entries = []
    for member in members:
        user = member.user
        habit = _member_habit(room, user, habits_by_user)
        reference_date = as_of if as_of is not None else local_today(user)
        completed = {c.date for c in habit.checkins if c.date <= reference_date}
        frozen = {f.used_on for f in habit.freezes if f.used_on is not None and f.used_on <= reference_date}
        amounts = [pt.amount for pt in habit.point_transactions if pt.date <= reference_date]
        checkins_as_of = [c for c in habit.checkins if c.date <= reference_date]

        # Streak/missed-days are frequency-aware, same as a solo habit's -
        # a Weekly room's "streak" is in weeks, and a Specific-Days room's
        # non-scheduled days bridge the chain instead of counting as misses.
        if room.frequency_type == "weekly":
            target = room.frequency_target or 1
            current_streak_value = points.weekly_streak(completed, target, reference_date, frozen)
            missed = points.weekly_missed_weeks(completed, target, habit.created_on, reference_date)
        else:
            not_scheduled = frequency.not_scheduled_dates(
                room.frequency_type, room.frequency_days, habit.created_on, reference_date
            )
            bridge = frozen | not_scheduled
            current_streak_value = points.current_streak(completed, bridge, reference_date)
            missed = points.missed_days(completed, bridge, habit.created_on, reference_date)

        entries.append({
            "member": member,
            "user": user,
            "habit": habit,
            "points": points.earned_points(amounts),
            "current_streak": current_streak_value,
            "missed_days": missed,
            "avg_checkin_seconds": _avg_checkin_time_seconds(user, checkins_as_of),
        })
    entries.sort(key=lambda e: (-e["points"], e["missed_days"], e["avg_checkin_seconds"]))
    return entries


def _member_completed_dates(room, user, habits_by_user=None):
    habit = _member_habit(room, user, habits_by_user)
    return {c.date for c in habit.checkins} if habit else set()


def room_health_pct(room, members, habits_by_user=None):
    """% of members checked in on their OWN local today - not a single
    shared "today", per member."""
    if not members:
        return 0
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    checked_in_today = sum(
        1 for m in members if local_today(m.user) in _member_completed_dates(room, m.user, habits_by_user)
    )
    return round(checked_in_today / len(members) * 100)


def room_streak_value(room, members, habits_by_user=None):
    if not members:
        return 0
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    # The most-behind member's own "today" - see points.room_streak's
    # docstring for why a day can't be judged "everyone made it" any
    # earlier than that.
    today_anchor = min(local_today(m.user) for m in members)

    if room.frequency_type == "weekly":
        member_states = [
            {"completed": _member_completed_dates(room, m.user, habits_by_user), "joined_on": m.joined_on}
            for m in members
        ]
        return points.weekly_room_streak(member_states, room.frequency_target or 1, today_anchor)

    # Specific-Days: every member shares the identical room-wide schedule,
    # so a non-scheduled day bridges the room streak the same way it
    # bridges a personal one - union it into every member's "completed"
    # set uniformly (empty for Daily, a true no-op).
    not_scheduled = frequency.not_scheduled_dates(room.frequency_type, room.frequency_days, room.start_date, today_anchor)
    member_states = [
        {"completed": _member_completed_dates(room, m.user, habits_by_user) | not_scheduled, "joined_on": m.joined_on}
        for m in members
    ]
    return points.room_streak(member_states, today_anchor)


def room_streak_unit(room):
    return "week" if room.frequency_type == "weekly" else "day"


def room_card_extra(room, viewer, members=None, habits_by_user=None):
    """Dashboard room-card fields - per-viewer (days remaining, ended) and
    room-wide (health, leader). `members`/`habits_by_user` let a caller that
    already batch-fetched them (the dashboard's per-request room bundle -
    see _room_bundle_for_user) pass them in instead of this re-fetching."""
    members = members if members is not None else _room_members(room)
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    ranked = rank_members(room, members, habits_by_user=habits_by_user)
    leader = ranked[0] if ranked else None
    return {
        "room": room,
        "member_count": len(members),
        "days_remaining": max((final_day(room) - local_today(viewer)).days, 0),
        "viewer_ended": member_ended(room, viewer),
        "health_pct": room_health_pct(room, members, habits_by_user),
        "leader_name": leader["user"].name if leader else None,
        "leader_is_viewer": bool(leader and leader["user"].id == viewer.id),
        "is_creator": room.creator_id == viewer.id,
    }


def _personal_stats(habit, viewer):
    """The room page's personal stats panel reuses the exact same pure
    display logic as the solo habit card/analytics page - a room habit is
    a normal habit (see CLAUDE.md's architecture decisions). viewer_ended
    (member_ended for this viewer) overrides the status pill to "Fleet
    ended" the same way the dashboard/habit-detail cards do - without it
    this panel kept showing "At risk"/"Due today" on the room's own page
    for a fleet that's already over."""
    today = local_today(viewer)
    now_hour = local_now(viewer).hour
    freezes_held = Freeze.query.filter_by(user_id=viewer.id, used_on=None).count()
    return {
        **_habit_view(habit, today, freezes_held),
        **_analytics_context(habit, today, now_hour, member_ended(habit.room, viewer)),
    }


# -- crown finalization (lazy, idempotent, per-member local dates) ----------


def _date_closed(room, members, date_d):
    """True once every member who'd joined by `date_d` has moved past it in
    their own timezone - i.e. date_d can never receive another eligible
    check-in from anyone, so its crown can be decided for good. A
    Specific-Days room (every member shares the identical room-wide
    schedule) short-circuits to "nothing to close" on a non-scheduled day -
    nobody was asked to show up, so there's no crown race, no RoomCrown
    row, no bonus. Weekly rooms are unchanged: the crown is a daily
    "first to check in" mechanic independent of the weekly target."""
    if not frequency.is_scheduled(date_d, room.frequency_type, room.frequency_days):
        return False
    joined = [m for m in members if m.joined_on <= date_d]
    if not joined:
        return False
    return all(local_today(m.user) > date_d for m in joined)


def _crown_candidates(room, members, date_d, habits_by_user=None):
    """Eligible (local_time, created_at_utc, user_id, checkin_id, habit_id)
    tuples for `date_d` - only members who'd joined by then, only check-ins
    with a valid proof note. Reads from `habits_by_user`'s preloaded
    checkins when given, instead of issuing a Checkin query per member per
    date (finalize_due_crowns' pending-dates loop can call this many times
    in one request)."""
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    candidates = []
    for member in members:
        if member.joined_on > date_d:
            continue
        habit = habits_by_user.get(member.user_id)
        if habit is None:
            continue
        checkin = next((c for c in habit.checkins if c.date == date_d), None)
        if checkin is None or not points.has_valid_proof_for_crown(checkin.proof_note):
            continue
        local_time = _aware_utc(checkin.created_at).astimezone(ZoneInfo(member.user.timezone)).time()
        candidates.append((local_time, _aware_utc(checkin.created_at), member.user.id, checkin.id, habit.id))
    return candidates


#  A D-day backlog used to cost D commits, each of which (SQLAlchemy's
# default expire_on_commit) expired every object the loop was holding -
# room, members, and every habit/checkin in habits_by_user - so the NEXT
# date's _date_closed/_crown_candidates silently re-issued a fresh SELECT
# per touched object. That's what made a 34-day-stale room cost ~340
# queries/28s on a single page load. Batching the commit instead (one
# per _FINALIZE_BATCH_SIZE dates, not one per date) cuts both the commit
# count and the reload count by the same factor, with no change in which
# dates get decided, what they're decided as, or the crown/point/badge
# rows that result - see finalize_due_crowns' docstring below for the
# conflict-safety argument. 50 is arbitrary but deliberately small enough
# to keep two things bounded: how much work a crash mid-backlog would
# need to redo (idempotent either way, just re-walked), and how many
# already-decided dates a same-batch IntegrityError (see below) discards
# and leaves for the next ordinary call to redo.
_FINALIZE_BATCH_SIZE = 50


def _finalize_one_date(room, members, habits_by_user, cursor):
    """Decides (but does not commit) the crown for exactly one date -
    unchanged logic, factored out of finalize_due_crowns so that function
    can commit in batches instead of once per date. Returns the winning
    user id (for a later, deduped badge check) or None."""
    winner = points.crown_winner(_crown_candidates(room, members, cursor, habits_by_user))
    if winner is None:
        return None
    _, _, winner_user_id, winner_checkin_id, winner_habit_id = winner
    db.session.add(RoomCrown(room_id=room.id, date=cursor, user_id=winner_user_id, checkin_id=winner_checkin_id))
    winner_habit = habits_by_user.get(winner_user_id)
    # Same anti-farming suppression as the daily/milestone points (see
    # habits.checkin) - the crown record itself still stands, only the +2
    # is withheld on the one day it could double-pay a same-day archive-
    # then-rejoin.
    crown_suppressed = (
        winner_habit is not None
        and winner_habit.first_day_points_suppressed
        and cursor == winner_habit.created_on
    )
    if not crown_suppressed:
        db.session.add(PointTransaction(
            user_id=winner_user_id, habit_id=winner_habit_id,
            amount=points.CROWN_BONUS, reason="crown", date=cursor,
        ))
    return winner_user_id


def finalize_due_crowns(room, members=None, habits_by_user=None):
    """Lazily finalizes the crown for every date that's fully closed and
    not yet decided - safe to call on every room-page/dashboard load.
    `room.finalized_through` is a high-water mark: once a date is decided
    (crown awarded or not), it's recorded there and never re-examined again,
    so this stops costing more the older/more-active a room gets - a date
    with no crown winner used to have no record of ever being checked, so
    the old RoomCrown-only dedup re-walked every such date on every single
    call. The UNIQUE(room_id, date) constraint still makes a concurrent
    double-finalize of the same date a no-op rather than a double-award, so
    this never needs a lock or a cron.

    Commits in batches of _FINALIZE_BATCH_SIZE dates (not once per date -
    see that constant's comment) and re-reads `room.finalized_through`
    from the ORM at the top of every loop iteration rather than tracking
    it locally, so a batch's outcome is always the single source of truth
    for where to resume: on success the next date is simply the one after
    it; on an IntegrityError (another request's call finalized part of
    this same range first - the exact race the UNIQUE constraint exists
    for), the rollback expires `room` along with everything else, so the
    very next read of `room.finalized_through` reflects whatever that
    other call actually committed, and this function simply stops (`win
    some, lose none` - nothing already committed by anyone is redone or
    re-awarded). Whatever's left (if anything) is picked up by the next
    ordinary call, exactly as the module docstring above already
    promises for any partial backlog.

    `habits_by_user` lets a caller that already batch-fetched member habits
    pass them in instead of this re-fetching - safe even though finalizing
    may go on to add PointTransaction rows, since every commit below expires
    the session's loaded objects, so a caller that re-reads `habit.
    point_transactions` afterward (e.g. for ranking) transparently gets the
    fresh data rather than a stale snapshot."""
    members = members if members is not None else _room_members(room)
    if not members:
        return

    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    # A date can only be closed once every member who could have earned it
    # has moved past it - so nothing newer than the most-behind member's
    # own "yesterday" is even worth checking yet.
    horizon = min(local_today(m.user) for m in members) - timedelta(days=1)

    all_winner_user_ids = set()
    batch_winner_user_ids = set()
    dates_in_batch = 0

    def commit_batch():
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return False
        all_winner_user_ids.update(batch_winner_user_ids)
        batch_winner_user_ids.clear()
        return True

    while True:
        cursor = (room.finalized_through + timedelta(days=1)) if room.finalized_through else room.start_date
        if cursor > horizon or not _date_closed(room, members, cursor):
            # Dates must be decided in order - if this one isn't closed yet
            # (someone eligible for it hasn't reached their own tomorrow),
            # nothing after it can be trusted to be closed either.
            break
        winner_user_id = _finalize_one_date(room, members, habits_by_user, cursor)
        if winner_user_id is not None:
            batch_winner_user_ids.add(winner_user_id)
        room.finalized_through = cursor
        dates_in_batch += 1
        if dates_in_batch >= _FINALIZE_BATCH_SIZE:
            dates_in_batch = 0
            if not commit_batch():
                return

    if dates_in_batch and not commit_batch():
        return

    for user_id in all_winner_user_ids:
        # Lands on whichever page load happened to finalize this date, not
        # necessarily the winner's own - that's fine, the badge shows up
        # next time they load a page. Checked once per distinct winner
        # across the whole backlog (not once per date won) - check_and_
        # award (habitual/badges.py) is a pure function of the user's
        # current cumulative state (total crown count, best streak ever,
        # etc.), never of "what changed since the last call", so it
        # awards exactly the same badges, on exactly the same earned_on
        # date (today - see its own docstring), regardless of how many
        # times or in what order it's called once every crown/point row
        # above has actually landed.
        winner_user = db.session.get(User, user_id)
        if winner_user is not None:
            badges.check_and_award(winner_user)


def room_bundle_for_user(user):
    """One batched fetch of every room `user` belongs to, each with its own
    members and member-habit rows - {room_id: {"room", "members",
    "habits_by_user"}}. The dashboard builds this once per request and
    passes it to both finalize_due_crowns_for_user and each room card's
    room_card_extra, instead of each of those (and each room the user is
    in) independently re-fetching the same members/habits."""
    memberships = RoomMember.query.filter_by(user_id=user.id).all()
    room_ids = [m.room_id for m in memberships]
    if not room_ids:
        return {}

    rooms_by_id = {r.id: r for r in Room.query.filter(Room.id.in_(room_ids))}
    all_members = (
        RoomMember.query.filter(RoomMember.room_id.in_(room_ids))
        .options(selectinload(RoomMember.user))
        .all()
    )
    members_by_room = {}
    for m in all_members:
        members_by_room.setdefault(m.room_id, []).append(m)

    member_user_ids = {m.user_id for m in all_members}
    # Habit.active() - this feeds habits_by_user for every room card's
    # ranking/health/leader (see _room_member_habits' docstring).
    habit_rows = (
        Habit.active().filter(Habit.room_id.in_(room_ids), Habit.user_id.in_(member_user_ids))
        .options(
            selectinload(Habit.checkins), selectinload(Habit.freezes), selectinload(Habit.point_transactions),
        )
        .all()
    )
    habits_by_room = {}
    for h in habit_rows:
        habits_by_room.setdefault(h.room_id, {})[h.user_id] = h

    return {
        room_id: {
            "room": room,
            "members": members_by_room.get(room_id, []),
            "habits_by_user": habits_by_room.get(room_id, {}),
        }
        for room_id, room in rooms_by_id.items()
    }


def finalize_due_crowns_for_user(user, room_bundle=None):
    """Called on dashboard load (and room-page load) so crown points reach
    the header/leaderboard even if nobody ever opens the room page itself.
    `room_bundle` (see room_bundle_for_user) lets the dashboard pass in its
    already-fetched members/habits instead of this re-fetching per room."""
    bundle = room_bundle if room_bundle is not None else room_bundle_for_user(user)
    for entry in bundle.values():
        finalize_due_crowns(entry["room"], entry["members"], entry["habits_by_user"])


def _crown_counts(room):
    counts = {}
    for rc in RoomCrown.query.filter_by(room_id=room.id):
        counts[rc.user_id] = counts.get(rc.user_id, 0) + 1
    return counts


def _room_today_anchor(members):
    """The most-behind member's own local date - the same "room's today"
    reference point used throughout (finalize_due_crowns, room_streak_value):
    a day can't be judged decided, or "today", any earlier than that."""
    return min(local_today(m.user) for m in members)


def _todays_crown_user_id(room, members, habits_by_user=None):
    """Who currently holds (or has already finalized) today's crown - the
    leaderboard's crown badge, distinct from "leader" (highest all-time
    points): whoever's first to check in with proof today, re-raced live
    the same way the feed's provisional badge is."""
    if not members:
        return None
    today_anchor = _room_today_anchor(members)
    if not frequency.is_scheduled(today_anchor, room.frequency_type, room.frequency_days):
        return None
    decided = RoomCrown.query.filter_by(room_id=room.id, date=today_anchor).first()
    if decided is not None:
        return decided.user_id
    winner = points.crown_winner(_crown_candidates(room, members, today_anchor, habits_by_user))
    return winner[2] if winner else None


def _rank_movement(room, members, ranked_today, habits_by_user=None):
    """{user_id: spots moved up (positive)/down (negative) since yesterday,
    or None for a member who hadn't joined yet then} - reconstructed by
    re-ranking as of yesterday (same today_anchor reference as the crown)
    rather than stored anywhere, since nothing else needs a past ranking."""
    if not members:
        return {}
    yesterday_anchor = _room_today_anchor(members) - timedelta(days=1)
    ranked_yesterday = rank_members(room, members, as_of=yesterday_anchor, habits_by_user=habits_by_user)
    yesterday_rank_by_user = {e["user"].id: i + 1 for i, e in enumerate(ranked_yesterday)}

    member_by_user_id = {m.user_id: m for m in members}
    movement = {}
    for i, entry in enumerate(ranked_today):
        user_id = entry["user"].id
        if member_by_user_id[user_id].joined_on > yesterday_anchor:
            movement[user_id] = None
        else:
            movement[user_id] = yesterday_rank_by_user.get(user_id, len(members) + 1) - (i + 1)
    return movement


FLAME_SIZE_CLASSES = ["text-xs", "text-sm", "text-base", "text-lg", "text-xl", "text-2xl"]


def _flame_size_class(streak, unit="day"):
    """A streak flame that visibly grows with the streak - None (no flame)
    at 0, one size class bigger every 7 days, capped at the biggest size.
    For a Weekly room, `streak` is already counted in weeks (much smaller
    numbers for the same real commitment), so it grows one size class per
    week instead - otherwise a weekly room's flames would stay stuck at
    the smallest size for nearly two months."""
    if streak <= 0:
        return None
    step = 1 if unit == "week" else 7
    return FLAME_SIZE_CLASSES[min(streak // step, len(FLAME_SIZE_CLASSES) - 1)]


def _crown_badges_for_checkins(room, members, checkins, habits_by_user=None):
    """Maps checkin.id -> "final" | "provisional" for every date represented
    in `checkins`. A date with a RoomCrown row is decided for good; one
    without is re-raced fresh from current state on every call, so the
    provisional badge can still move to someone else before the date
    closes."""
    if not checkins:
        return {}
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    dates = {c.date for c in checkins}
    finalized_checkin_by_date = {
        rc.date: rc.checkin_id
        for rc in RoomCrown.query.filter(RoomCrown.room_id == room.id, RoomCrown.date.in_(dates))
    }

    badges = {}
    for d in dates:
        if d in finalized_checkin_by_date:
            winner_checkin_id = finalized_checkin_by_date[d]
            if winner_checkin_id is not None:
                badges[winner_checkin_id] = "final"
            continue
        winner = points.crown_winner(_crown_candidates(room, members, d, habits_by_user))
        if winner is not None:
            badges[winner[3]] = "provisional"
    return badges


def _crown_badge_for_checkin(room, members, checkin):
    """Same "final"/"provisional"/None badge as _crown_badges_for_checkins,
    for a single checkin - without requiring every member's full habit
    history preloaded. vouch() only ever needs one checkin's one date, so it
    fetches just that date's checkins directly (two light queries: habit ids
    for the room, then checkins on that date) instead of _room_member_habits'
    full checkins+freezes+point_transactions eager load across the room."""
    finalized = RoomCrown.query.filter_by(room_id=room.id, date=checkin.date).first()
    if finalized is not None:
        return "final" if finalized.checkin_id == checkin.id else None

    eligible = [m for m in members if m.joined_on <= checkin.date]
    if not eligible:
        return None
    # Habit.active(): same reasoning as _room_member_habits - without it, a
    # same-day leave-then-rejoin would map this user_id to BOTH their old
    # archived habit and their new one, letting a pre-leave check-in count
    # toward today's crown race a second time.
    user_by_habit_id = dict(
        db.session.query(Habit.id, Habit.user_id)
        .filter(Habit.archived_at.is_(None), Habit.room_id == room.id, Habit.user_id.in_([m.user_id for m in eligible]))
    )
    if not user_by_habit_id:
        return None
    member_by_user_id = {m.user_id: m for m in eligible}
    day_checkins = Checkin.query.filter(
        Checkin.habit_id.in_(user_by_habit_id.keys()), Checkin.date == checkin.date,
    ).all()

    candidates = []
    for c in day_checkins:
        if not points.has_valid_proof_for_crown(c.proof_note):
            continue
        member = member_by_user_id.get(user_by_habit_id.get(c.habit_id))
        if member is None:
            continue
        local_time = _aware_utc(c.created_at).astimezone(ZoneInfo(member.user.timezone)).time()
        candidates.append((local_time, _aware_utc(c.created_at), member.user_id, c.id, c.habit_id))

    winner = points.crown_winner(candidates)
    return "provisional" if winner is not None and winner[3] == checkin.id else None


def _feed_context(room, members, viewer, limit=20, habits_by_user=None):
    """Recent check-ins across every habit EVER created for this room,
    newest first, each annotated with its crown badge and vouch state.
    There's no single shared "today" to scope this to (every member's
    today is their own local date), so it's simply the most recent
    activity in the room.

    Deliberately NOT `Habit.active()`/_room_member_habits here, unlike
    every other room query - a departed member's past check-ins are part
    of the room's permanent history (Phase 3 decision: archiving must not
    erase feed/crown history), so this reads every Habit row for
    `room_id` directly, active or archived, and uses Habit.user (not
    RoomMember.user, which no longer exists for someone who's left) to
    attribute them. `habits_by_user` (active-only, current members) is
    still used for the undecided-date crown race in
    _crown_badges_for_checkins - that one is correctly "going forward"
    only."""
    all_room_habits = (
        Habit.query.filter_by(room_id=room.id)
        .options(selectinload(Habit.user))
        .all()
    )
    habit_by_id = {h.id: h for h in all_room_habits}
    if not habit_by_id:
        return []

    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    checkins = (
        Checkin.query.filter(Checkin.habit_id.in_(habit_by_id.keys()))
        .options(selectinload(Checkin.vouches))
        .order_by(Checkin.created_at.desc())
        .limit(limit)
        .all()
    )
    badges = _crown_badges_for_checkins(room, members, checkins, habits_by_user)

    items = []
    for c in checkins:
        vouch_counts = {emoji: 0 for emoji in VOUCH_EMOJIS}
        viewer_vouch_emoji = None
        for v in c.vouches:
            vouch_counts[v.emoji] = vouch_counts.get(v.emoji, 0) + 1
            if v.user_id == viewer.id:
                viewer_vouch_emoji = v.emoji
        habit = habit_by_id[c.habit_id]
        owner = habit.user
        items.append({
            "checkin": c,
            "user": owner,
            "crown_badge": badges.get(c.id),
            "vouch_counts": vouch_counts,
            "viewer_vouch_emoji": viewer_vouch_emoji,
            # No new vouching once the habit behind a check-in is archived
            # (decision 4) - already-cast vouch_counts above still show.
            "can_vouch": owner is not None and owner.id != viewer.id and habit.archived_at is None,
        })
    return items


def _leaderboard_context(room, members, viewer, habits_by_user=None, skip_movement=False):
    """One entry per member, in rank order, with everything the podium +
    list view needs: today's crown holder (distinct from the points
    leader), rank movement since yesterday, a gap to whoever's directly
    above, a 0-100 bar relative to the leader, and a streak-scaled flame
    size - all computed here so the template stays pure presentation.

    `skip_movement=True` (used by render_room_live_update, the OOB partial
    after a check-in/undo/freeze) skips _rank_movement's own full second
    rank_members() pass (re-ranking "as of yesterday") - yesterday's
    standings can't have changed from an action taken today, so that whole
    second ranking is pure waste on the hot path; movement badges just show
    "–" until the next full page load instead of updating live."""
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    ranked = rank_members(room, members, habits_by_user=habits_by_user)
    crown_count_by_user = _crown_counts(room)
    todays_crown_user_id = _todays_crown_user_id(room, members, habits_by_user)
    movement_by_user = {} if skip_movement else _rank_movement(room, members, ranked, habits_by_user)
    leader_points = ranked[0]["points"] if ranked else 0

    entries = []
    for i, entry in enumerate(ranked):
        rank = i + 1
        above = ranked[i - 1] if i > 0 else None
        second = ranked[1] if rank == 1 and len(ranked) > 1 else None
        entries.append({
            **entry,
            "rank": rank,
            "crown_count": crown_count_by_user.get(entry["user"].id, 0),
            "is_viewer": entry["user"].id == viewer.id,
            "has_todays_crown": entry["user"].id == todays_crown_user_id,
            "movement": movement_by_user.get(entry["user"].id),
            "initial": (entry["user"].name[:1] or "?").upper(),
            "bar_pct": round(entry["points"] / leader_points * 100) if leader_points > 0 else 0,
            "gap_to_above": (above["points"] - entry["points"]) if above else None,
            "lead_margin": (entry["points"] - second["points"]) if second else None,
            "flame_size": _flame_size_class(entry["current_streak"], room_streak_unit(room)),
        })
    return entries


def _invite_message(room):
    join_url = url_for("rooms.join_landing", token=room.invite_token, _external=True)
    return f"Join my Habitual Fleet 🔥 {room.emoji} {room.title} — code: {room.join_code} or {join_url}"


def render_room_live_update(room, viewer):
    """The OOB bundle rendered after a check-in/undo/freeze made from the
    room page itself (habits.py's checkin()/undo_checkin()/use_freeze()
    call this instead of their usual dashboard-shaped response when the
    request came from there) - personal panel, leaderboard, health, streak,
    feed and the persistent sidebar/phone commander bar's Energy/streak
    figures (app_base.html, present on every page including this one), all
    re-derived from current state."""
    from habitual.habits import nav_shell_context  # local import avoids a circular import with habits.py

    members = _room_members(room)
    habits_by_user = _room_member_habits(room, members)
    viewer_habit = _member_habit(room, viewer, habits_by_user)
    return render_template(
        "partials/room_live_update.html",
        room=room,
        member_count=len(members),
        leaderboard=_leaderboard_context(room, members, viewer, habits_by_user, skip_movement=True),
        health_pct=room_health_pct(room, members, habits_by_user),
        streak_value=room_streak_value(room, members, habits_by_user),
        room_streak_unit=room_streak_unit(room),
        room_frequency_label=_frequency_label(room),
        feed=_feed_context(room, members, viewer, habits_by_user=habits_by_user),
        **_personal_stats(viewer_habit, viewer),
        **nav_shell_context(viewer),
    )


# -- routes -------------------------------------------------------------------


@rooms.post("/rooms")
@login_required
def create_room():
    form = RoomForm()
    if not form.validate_on_submit():
        context = _dashboard_context(room_form=form)
        context["new_habit_id"] = None
        return render_template("dashboard.html", **context), 400

    today = local_today(current_user)
    room = Room(
        title=form.title.data.strip(),
        emoji=form.emoji.data,
        creator_id=current_user.id,
        duration_days=form.duration_days.data,
        start_date=today,
        invite_token=secrets.token_urlsafe(16),
        join_code=generate_join_code(),
        frequency_type=form.frequency_type.data,
        frequency_days=int(form.frequency_days.data) if form.frequency_type.data == "days" else None,
        frequency_target=int(form.frequency_target.data) if form.frequency_type.data == "weekly" else None,
        category=form.category.data,
    )
    db.session.add(room)
    db.session.flush()  # need room.id before the member/habit rows below

    db.session.add(RoomMember(room_id=room.id, user_id=current_user.id, joined_on=today))
    db.session.add(Habit(
        user_id=current_user.id, room_id=room.id, title=room.title, emoji=room.emoji, created_on=today,
        frequency_type=room.frequency_type, frequency_days=room.frequency_days,
        frequency_target=room.frequency_target, category=room.category,
        first_day_points_suppressed=_recently_archived_same_title(current_user, room.title, today),
    ))
    db.session.commit()

    flash(f'"{room.title}" Fleet created - share the invite link!', "success")
    return redirect(url_for("rooms.room_detail", room_id=room.id))


@rooms.get("/join/<token>")
def join_landing(token):
    room = Room.query.filter_by(invite_token=token).first_or_404()
    members = _room_members(room)
    is_member = current_user.is_authenticated and any(m.user_id == current_user.id for m in members)
    is_full = room_is_full(room, members)
    # Only meaningful once we know WHOSE timezone to check - an anonymous
    # visitor sees the plain login/signup prompt instead (full still wins
    # over that, below, since joining is impossible for anyone either way).
    ended_for_viewer = current_user.is_authenticated and member_ended(room, current_user)
    can_join = current_user.is_authenticated and not is_member and not ended_for_viewer and not is_full

    return render_template(
        "rooms/join.html",
        room=room,
        member_count=len(members),
        max_members=MAX_ROOM_MEMBERS,
        final_day=final_day(room),
        is_member=is_member,
        is_full=is_full,
        can_join=can_join,
        ended_for_viewer=ended_for_viewer,
        frequency_label=_frequency_label(room),
    )


@rooms.post("/join/<token>")
@login_required
def join_room(token):
    room = Room.query.filter_by(invite_token=token).first_or_404()
    today = local_today(current_user)

    if RoomMember.query.filter_by(room_id=room.id, user_id=current_user.id).first():
        return redirect(url_for("rooms.room_detail", room_id=room.id))

    if member_ended(room, current_user):
        abort(400)

    if room_is_full(room):
        abort(400)

    db.session.add(RoomMember(room_id=room.id, user_id=current_user.id, joined_on=today))
    db.session.add(Habit(
        user_id=current_user.id, room_id=room.id, title=room.title, emoji=room.emoji, created_on=today,
        frequency_type=room.frequency_type, frequency_days=room.frequency_days,
        frequency_target=room.frequency_target, category=room.category,
        first_day_points_suppressed=_recently_archived_same_title(current_user, room.title, today),
    ))
    db.session.commit()

    flash(f'Joined "{room.title}"!', "success")
    return redirect(url_for("rooms.room_detail", room_id=room.id))


@rooms.get("/fleet")
@login_required
def fleet_index():
    """Nav entry point for the "FLEET" sidebar/tab-bar item (Sidebar.dc.html,
    PhoneNav.dc.html). A member of none lands on the dashboard, where
    "create a fleet" / "join a fleet" already live; a member of exactly
    one goes straight to that room page. A member of several used to just
    guess (most recently joined) - now sent to fleet_list (/rooms) below
    instead, since there's no mock for a multi-fleet switcher to copy and
    guessing wrong is worse than one extra click."""
    memberships = (
        RoomMember.query.filter_by(user_id=current_user.id)
        .order_by(RoomMember.joined_on.desc())
        .all()
    )
    if not memberships:
        return redirect(url_for("habits.dashboard"))
    if len(memberships) == 1:
        return redirect(url_for("rooms.room_detail", room_id=memberships[0].room_id))
    return redirect(url_for("rooms.fleet_list"))


def fleet_card_context(room, viewer, habit=None, members=None, habits_by_user=None):
    """Everything one "My fleets" card (partials/fleet_card.html) needs:
    member count, fleet streak, today's health, whether `viewer` has
    checked in today, and whether the room has ended for `viewer`
    (member_ended) - without that last one the card would keep offering a
    Check in button that habits.checkin() always 400s on via
    _room_gate_or_404 once the room's final day has passed. Shared by
    fleet_list (every fleet at once) and habits._fleet_list_live_response
    (one fleet, after a check-in/undo made from that list) so both render
    the exact same card. `members`/`habits_by_user` let a caller that
    already has them (fleet_list's batched room_bundle_for_user) skip
    refetching; `habit` likewise for a caller that already has the
    viewer's own room habit loaded."""
    members = members if members is not None else _room_members(room)
    habits_by_user = habits_by_user if habits_by_user is not None else _room_member_habits(room, members)
    habit = habit if habit is not None else habits_by_user.get(viewer.id)
    today = local_today(viewer)
    return {
        "room": room,
        "habit_id": habit.id if habit is not None else None,
        "member_count": len(members),
        "streak_value": room_streak_value(room, members, habits_by_user),
        "room_streak_unit": room_streak_unit(room),
        "health_pct": room_health_pct(room, members, habits_by_user),
        "checked_in_today": habit is not None and any(c.date == today for c in habit.checkins),
        "viewer_ended": member_ended(room, viewer),
    }


@rooms.get("/rooms")
@login_required
def fleet_list():
    """"My fleets" (no mock - see rooms/fleet_list.html) - every fleet the
    viewer belongs to, each with just enough to decide what to do next:
    member count, fleet streak, today's health, and one action - Check in
    (a real HTMX check-in, same endpoint and OOB-update pattern as the
    dashboard's cards - see habits._fleet_list_live_response) or Open
    (already done today). Reachable on its own (not just via
    fleet_index's 2+ redirect above), so 0 or 1 fleet renders exactly as
    honestly as 2+ - no redirect-back-out here."""
    bundle = room_bundle_for_user(current_user)
    finalize_due_crowns_for_user(current_user, bundle)

    fleets = [
        fleet_card_context(
            entry["room"], current_user, members=entry["members"], habits_by_user=entry["habits_by_user"]
        )
        for entry in bundle.values()
    ]
    fleets.sort(key=lambda f: f["room"].title.lower())
    # Active fleets first, ended ones (viewer_ended - member_ended for the
    # viewer's own local date) in their own section below - same split as
    # the dashboard's ALL/FLEET vs ENDED tabs (habits._dashboard_context).
    # The card itself already renders the read-only "Fleet ended" state
    # (fleet_card.html's viewer_ended branch) - this route just decides
    # which section each fleet's card lands in.
    active_fleets = [f for f in fleets if not f["viewer_ended"]]
    ended_fleets = [f for f in fleets if f["viewer_ended"]]

    return render_template(
        "rooms/fleet_list.html",
        fleets=fleets, active_fleets=active_fleets, ended_fleets=ended_fleets,
        building_type_for_category=game.BUILDING_TYPE_FOR_CATEGORY,
        **nav_shell_context(current_user),
    )


@rooms.get("/rooms/<int:room_id>")
@login_required
def room_detail(room_id):
    room = _room_or_404(room_id)
    members = _room_members(room)
    viewer_member = next((m for m in members if m.user_id == current_user.id), None)
    if viewer_member is None:
        abort(404)

    finalize_due_crowns(room, members)
    # Fetched once, after finalize_due_crowns (which may have just added
    # crown PointTransactions the leaderboard needs to reflect) and reused
    # by every section below instead of each re-querying member habits -
    # the fix for the room page's N+1 (previously ~4-5 queries per member
    # per section).
    habits_by_user = _room_member_habits(room, members)
    viewer_habit = _member_habit(room, current_user, habits_by_user)
    # Catches room_champion (this room may have just become fully ended) and
    # crown_collector for the viewer specifically, not just whoever happened
    # to trigger finalize_due_crowns above.
    newly_awarded_badges = badges.check_and_award(current_user)

    return render_template(
        "rooms/room.html",
        room=room,
        member_count=len(members),
        max_members=MAX_ROOM_MEMBERS,
        is_creator=room.creator_id == current_user.id,
        viewer_ended=member_ended(room, current_user),
        ended=room_fully_ended(room, members),
        days_remaining=max((final_day(room) - local_today(current_user)).days, 0),
        leaderboard=_leaderboard_context(room, members, current_user, habits_by_user),
        health_pct=room_health_pct(room, members, habits_by_user),
        streak_value=room_streak_value(room, members, habits_by_user),
        room_streak_unit=room_streak_unit(room),
        room_frequency_label=_frequency_label(room),
        feed=_feed_context(room, members, current_user, habits_by_user=habits_by_user),
        invite_message=_invite_message(room),
        newly_awarded_badges=newly_awarded_badges,
        category_form=RoomCategoryForm(category=room.category),
        category_choices=[(c, CATEGORY_DISPLAY_NAME[c]) for c in CATEGORY_CHOICES],
        category_display_name=CATEGORY_DISPLAY_NAME,
        building_type_for_category=game.BUILDING_TYPE_FOR_CATEGORY,
        **_personal_stats(viewer_habit, current_user),
        **nav_shell_context(current_user),
    )


def _leave_room_as(room, members, user):
    """Removes `user` from `room`: archives their room habit in place
    (Phase 3 - see Habit.archived_at) rather than deleting it, so its
    check-ins/freezes/point_transactions survive for the room's history
    and the user's own earned points/balance. No RoomCrown.checkin_id
    nulling needed here any more - archiving doesn't touch checkins, so
    an existing crown's checkin_id stays valid (that nulling only matters
    again if this habit is later hard-deleted - see
    habitual.auth._delete_account, which does its own nulling first). If
    they were the last member, the room itself is deleted (room_id on any
    archived habit still pointing at it is handled by the FK's ON DELETE
    SET NULL); if they were the creator and others remain, ownership
    transfers to the top-ranked remaining member. Shared by the leave_room
    route and account deletion (which calls this once per room the
    account is in) - caller still has to commit.

    Returns True if `user` was actually a member (and something happened),
    False if they weren't in this room at all."""
    member = next((m for m in members if m.user_id == user.id), None)
    if member is None:
        return False

    was_creator = room.creator_id == user.id
    habit = _member_habit(room, user)

    if habit is not None:
        habit.archived_at = datetime.now(dt_timezone.utc)

    db.session.delete(member)
    db.session.flush()

    remaining = [m for m in members if m.user_id != user.id]
    if not remaining:
        db.session.delete(room)
    elif was_creator:
        ranked = rank_members(room, remaining)
        room.creator_id = ranked[0]["user"].id

    return True


@rooms.post("/rooms/<int:room_id>/leave")
@login_required
def leave_room(room_id):
    room = _room_or_404(room_id)
    members = _room_members(room)
    if not _leave_room_as(room, members, current_user):
        abort(404)

    db.session.commit()
    flash(f'Left "{room.title}".', "info")
    # Every existing leave form (dashboard/room page) posts with no `next`
    # and keeps landing on the dashboard, unchanged; the fleet_list card's
    # form is the only one that sets it, to return there instead - same
    # route/CSRF/archiving, just where the flash-turned-toast lands.
    next_path = safe_next_path(request.form.get("next"))
    return redirect(next_path or url_for("habits.dashboard"))


@rooms.post("/rooms/<int:room_id>/category")
@login_required
def edit_room_category(room_id):
    """Creator-only, mirrors habits.edit_habit_frequency's pattern: unlike
    frequency (locked forever at creation), a fleet's category can be
    changed any time, and re-copies onto every CURRENT member's Habit.
    category in the same request - a new joiner gets whatever the room's
    category is at join time (see join_room above), never retroactively."""
    room = _room_or_404(room_id)
    if room.creator_id != current_user.id:
        abort(404)

    form = RoomCategoryForm()
    if not form.validate_on_submit():
        abort(400)

    room.category = form.category.data
    members = _room_members(room)
    for habit in _room_member_habits(room, members).values():
        habit.category = room.category
    db.session.commit()

    flash("Fleet category updated.", "info")
    return redirect(url_for("rooms.room_detail", room_id=room.id))


@rooms.post("/rooms/<int:room_id>/regenerate-invite")
@login_required
def regenerate_invite(room_id):
    room = _room_or_404(room_id)
    if room.creator_id != current_user.id:
        abort(404)

    # Both invalidated together - an old link and an old code are two paths
    # to the same door, so leaving one standing would defeat the point.
    room.invite_token = secrets.token_urlsafe(16)
    room.join_code = generate_join_code()
    db.session.commit()

    flash("Invite link and code regenerated.", "info")
    return redirect(url_for("rooms.room_detail", room_id=room.id))


@rooms.post("/rooms/find-by-code")
@login_required
def find_by_code():
    form = JoinByCodeForm()
    error = None
    now = datetime.now(dt_timezone.utc)
    locked_until = _join_locked_until(current_user)

    if locked_until and locked_until > now:
        minutes_left = int((locked_until - now).total_seconds() // 60) + 1
        error = f"Too many attempts. Try again in {minutes_left} minute(s)."
    elif form.validate_on_submit():
        code = normalize_join_code(form.code.data)
        room = Room.query.filter_by(join_code=code).first() if len(code) == JOIN_CODE_LENGTH else None
        if room is None:
            _register_failed_code_attempt(current_user)
            error = "No Fleet found with that code."
        else:
            # Finding a real room isn't an abuse signal, even if the viewer
            # then can't actually join it (full/ended/already a member) -
            # join_landing (below) handles all of those with their own
            # messaging, so this route's only job is the lookup itself.
            _clear_failed_code_attempts(current_user)
            return redirect(url_for("rooms.join_landing", token=room.invite_token))
    else:
        error = "Enter the 6-character code."

    context = _dashboard_context(join_code_form=form, join_code_error=error)
    context["new_habit_id"] = None
    return render_template("dashboard.html", **context), 400


@rooms.post("/checkins/<int:checkin_id>/vouch")
@login_required
def vouch(checkin_id):
    checkin = db.get_or_404(Checkin, checkin_id)
    habit = checkin.habit
    if habit.room_id is None:
        abort(404)

    room = db.session.get(Room, habit.room_id)
    members = _room_members(room)
    member = next((m for m in members if m.user_id == current_user.id), None)
    if member is None:
        abort(404)
    if habit.user_id == current_user.id:
        abort(400)  # no self-vouch
    if member_ended(room, current_user):
        abort(400)  # fix #3: a member's own final day gates vouching too
    if habit.archived_at is not None:
        abort(400)  # the check-in's owner has since left/deleted this habit

    emoji = request.form.get("emoji")
    if emoji not in VOUCH_EMOJIS:
        abort(400)

    existing = Vouch.query.filter_by(checkin_id=checkin.id, user_id=current_user.id).first()
    if existing and existing.emoji == emoji:
        db.session.delete(existing)  # clicking your own emoji again toggles it off
    elif existing:
        existing.emoji = emoji  # switching emoji replaces it - one vouch per person
    else:
        db.session.add(Vouch(checkin_id=checkin.id, user_id=current_user.id, emoji=emoji))
    try:
        db.session.commit()
    except IntegrityError:
        # A near-simultaneous double-submit (e.g. a double-click) can race
        # two inserts past the "existing" check above - UNIQUE(checkin_id,
        # user_id) rejects the second, same double-submit-safety pattern as
        # habits.checkin(). The first request's vouch already landed, so
        # there's nothing left to do here but recover and re-render current
        # state below.
        db.session.rollback()
    db.session.refresh(checkin)

    vouch_counts = {e: 0 for e in VOUCH_EMOJIS}
    viewer_vouch_emoji = None
    for v in checkin.vouches:
        vouch_counts[v.emoji] = vouch_counts.get(v.emoji, 0) + 1
        if v.user_id == current_user.id:
            viewer_vouch_emoji = v.emoji

    return render_template(
        "partials/room_feed_item.html",
        item={
            "checkin": checkin,
            "user": db.session.get(User, habit.user_id),
            "crown_badge": _crown_badges_for_checkins(room, members, [checkin]).get(checkin.id),
            "vouch_counts": vouch_counts,
            "viewer_vouch_emoji": viewer_vouch_emoji,
            "can_vouch": True,
        },
    )
