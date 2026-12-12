import calendar as calendar_module
import json
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, abort, flash, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from werkzeug.exceptions import BadRequest
from wtforms import HiddenField, StringField
from wtforms.validators import DataRequired, Length, Optional, ValidationError

from habitual import analytics, badges, db, frequency, game, points
from habitual.models import Checkin, Freeze, Habit, PointTransaction, User
from habitual.utils.time import local_now, local_today, midnight_epoch_ms

FREQUENCY_CHOICES = ("daily", "days", "weekly")
# Order matches the Game Plan's Buildings table - also the order the build
# menu (Phase 4a UI, not yet wired) lists them in.
CATEGORY_CHOICES = ("fitness", "study", "sleep", "water_food", "mind", "other")
# Display label for the category picker (habit create/edit) - colony.py
# imports this rather than keeping its own copy, since colony.py already
# imports from here and the reverse would be circular.
CATEGORY_DISPLAY_NAME = {
    "fitness": "Fitness",
    "study": "Study",
    "sleep": "Sleep",
    "water_food": "Water & Food",
    "mind": "Mind",
    "other": "Other",
}

habits = Blueprint("habits", __name__)

EMOJI_CHOICES = [
    "🏃", "💧", "📚", "🧘", "💪", "🥗", "😴", "✍️",
    "🎨", "🎵", "🚭", "🧹", "💊", "🙏", "☀️", "🦷",
    "🚴", "🎯", "💰", "📵", "🌱", "🧠", "🫧", "🔥",
]

HABIT_TEMPLATES = [
    {"title": "Drink water", "emoji": "💧", "tiny_version": "Drink one glass", "category": "water_food"},
    {"title": "Read", "emoji": "📚", "tiny_version": "Read one page", "category": "study"},
    {"title": "Move your body", "emoji": "🏃", "tiny_version": "Do 5 pushups", "category": "fitness"},
    {"title": "Meditate", "emoji": "🧘", "tiny_version": "Breathe for 1 minute", "category": "mind"},
    {"title": "Sleep on time", "emoji": "😴", "tiny_version": "Lights off by 11pm", "category": "sleep"},
    {"title": "Journal", "emoji": "✍️", "tiny_version": "Write one sentence", "category": "mind"},
]


def _validate_title(form, field):
    if not (1 <= len((field.data or "").strip()) <= 60):
        raise ValidationError("Title must be 1-60 characters.")


def _validate_emoji(form, field):
    if field.data not in EMOJI_CHOICES:
        raise ValidationError("Pick an emoji from the list.")


def _validate_frequency_type(form, field):
    if field.data not in FREQUENCY_CHOICES:
        raise ValidationError("Pick a frequency.")


def _validate_category(form, field):
    if field.data not in CATEGORY_CHOICES:
        raise ValidationError("Pick a category.")


def _validate_frequency_days(form, field):
    if form.frequency_type.data != "days":
        return
    try:
        mask = int(field.data or 0)
    except (TypeError, ValueError):
        mask = 0
    if not (0 < mask <= frequency.ALL_DAYS_MASK):
        raise ValidationError("Pick at least one day.")


def _validate_frequency_target(form, field):
    if form.frequency_type.data != "weekly":
        return
    try:
        target = int(field.data or 0)
    except (TypeError, ValueError):
        target = 0
    if not (1 <= target <= 6):
        raise ValidationError("Pick 1-6 times a week.")


class HabitForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), _validate_title])
    emoji = HiddenField("Emoji", validators=[DataRequired(), _validate_emoji])
    tiny_version = StringField("Tiny version", validators=[Optional(), Length(max=120)])
    category = HiddenField("Category", default="other", validators=[DataRequired(), _validate_category])
    frequency_type = HiddenField("Frequency", default="daily", validators=[DataRequired(), _validate_frequency_type])
    frequency_days = HiddenField("Days", validators=[Optional(), _validate_frequency_days])
    frequency_target = HiddenField("Target", validators=[Optional(), _validate_frequency_target])


class FrequencyForm(FlaskForm):
    """Just the frequency fields, reusing HabitForm's validators - used by
    the standalone edit-frequency route, which never touches title/emoji."""
    frequency_type = HiddenField("Frequency", default="daily", validators=[DataRequired(), _validate_frequency_type])
    frequency_days = HiddenField("Days", validators=[Optional(), _validate_frequency_days])
    frequency_target = HiddenField("Target", validators=[Optional(), _validate_frequency_target])


class CategoryForm(FlaskForm):
    """Just the category field - used by the standalone edit-category
    route, mirroring FrequencyForm above."""
    category = HiddenField("Category", default="other", validators=[DataRequired(), _validate_category])


WEEKDAY_ABBREVIATIONS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _not_scheduled_for(habit, start, end):
    """A habit's non-scheduled dates in [start, end] - empty for Daily (and,
    once it ships, Weekly). The integration point with points.py: union this
    into a habit's `frozen` set before calling its streak functions, since
    "bridges the chain without counting" is already exactly what `frozen`
    means - see habitual/frequency.py."""
    return frequency.not_scheduled_dates(habit.frequency_type, habit.frequency_days, start, end)


def _freeze_schedule_for(habit, today):
    """The (missed_candidate, window_end) pair points.freeze_target_date
    needs for a Specific-Days habit - None for Daily (points.py's own
    "yesterday" default applies)."""
    if habit.frequency_type != "days":
        return None
    missed_candidate = frequency.prev_scheduled(today, habit.frequency_type, habit.frequency_days)
    window_end = frequency.next_scheduled(missed_candidate, habit.frequency_type, habit.frequency_days)
    return missed_candidate, window_end


def _effective_start(habit):
    """The start boundary every frequency-aware stat (streak, success rate,
    habit strength, rings, insights) counts from - `habit.created_on` for a
    habit whose frequency has never been edited (`frequency_changed_on` is
    NULL), or the edit date otherwise. This is the restart mechanism: an
    edit doesn't rewrite history (the ledger is untouched, and the grid/
    calendar still show real pre-edit completions), but every *live-
    computed* number treats the edit date as a fresh start, so a streak
    broken before the edit can never bridge across it and resurrect
    itself - see habitual/points.py's `floor` parameter."""
    return habit.frequency_changed_on or habit.created_on


def _frequency_label(habit):
    if habit.frequency_type == "days":
        return " ".join(
            WEEKDAY_ABBREVIATIONS[i] for i in range(7) if (habit.frequency_days or 0) & frequency.WEEKDAY_BIT[i]
        )
    if habit.frequency_type == "weekly":
        return f"{habit.frequency_target}x/week"
    return "Daily"


def _shorten_days_label(days_label):
    """Compacts a Specific-Days label for the dashboard card's one-line
    badge row - a run of 3+ consecutive weekdays (in the Mon..Sun order
    _frequency_label always produces) collapses to "First-Last", e.g.
    "Fri Sat Sun" -> "Fri-Sun". Runs of 1-2 days are left as-is: there's
    nothing to gain by collapsing "Fri Sat" to anything shorter."""
    indices = [WEEKDAY_ABBREVIATIONS.index(label) for label in days_label.split()]
    runs = []
    for i in indices:
        if runs and i == runs[-1][-1] + 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    pieces = []
    for run in runs:
        if len(run) >= 3:
            pieces.append(f"{WEEKDAY_ABBREVIATIONS[run[0]]}–{WEEKDAY_ABBREVIATIONS[run[-1]]}")
        else:
            pieces.extend(WEEKDAY_ABBREVIATIONS[i] for i in run)
    return " ".join(pieces)


def _frequency_badge_label(habit):
    """The dashboard card badge's version of _frequency_label - same text
    for Daily/Weekly, a collapsed-run version for Specific Days so the
    badges row never needs to wrap. Every other consumer of
    _frequency_label (the habit detail page, room page, join page, where
    there's room for the full day list) is untouched."""
    if habit.frequency_type == "days":
        return _shorten_days_label(_frequency_label(habit))
    return _frequency_label(habit)


CARD_DAY_STRIP_LENGTH = 14


def _card_day_strip(completed, frozen, not_scheduled, start_date, today, days=CARD_DAY_STRIP_LENGTH):
    """Oldest-to-newest {date, state} for the dashboard card's trailing-
    N-days strip (Colonies WebHabits/PhoneHabits mock) - phone just renders
    the last 7 of this same list, so one computation serves both
    breakpoints. Each entry carries its own `date` (not just the state) so
    the phone strip's weekday-letter row needs no date arithmetic in the
    template - Jinja has no `timedelta`."""
    return [
        {
            "date": d,
            "state": analytics.day_state(d, completed, frozen, start_date, today, not_scheduled),
        }
        for d in (today - timedelta(days=i) for i in range(days - 1, -1, -1))
    ]


def _habit_view(habit, today, freezes_held):
    """Pricing/stats for one habit card, derived from points.py's pure
    functions. For Daily/Specific-Days, non-scheduled dates bridge the
    streak/freeze math exactly like a frozen day already does (`bridge`),
    but stay distinct from real freezes for success_rate, which excludes
    them from both sides of the ratio instead of bridging. Weekly habits
    use a parallel week-granularity family instead (`streak_unit` tells the
    templates which word - "day" or "week" - to use for the streak)."""
    completed = {c.date for c in habit.checkins}
    frozen = {f.used_on for f in habit.freezes if f.used_on is not None}
    amounts = [pt.amount for pt in habit.point_transactions]
    effective_start = _effective_start(habit)

    not_scheduled = _not_scheduled_for(habit, effective_start, today)

    if habit.frequency_type == "weekly":
        target = habit.frequency_target or 1
        floor = points.week_start(effective_start)
        current_streak = points.weekly_streak(completed, target, today, frozen, floor)
        longest_streak = points.longest_weekly_streak(completed, target, effective_start, today, frozen)
        success_rate = round(points.weekly_success_rate(completed, effective_start, today, target))
        can_save_streak = points.weekly_freeze_available(completed, target, today, frozen, floor)
        is_due_today = True
        streak_unit = "week"
    else:
        bridge = frozen | not_scheduled
        current_streak = points.current_streak(completed, bridge, today, effective_start)
        longest_streak = points.longest_streak(completed, bridge, effective_start, today)
        success_rate = round(points.success_rate(completed, effective_start, today, not_scheduled))
        can_save_streak = points.freeze_available(
            completed, bridge, today, _freeze_schedule_for(habit, today), effective_start
        )
        is_due_today = today not in not_scheduled
        streak_unit = "day"

    return {
        "habit": habit,
        "current_streak": current_streak,
        "longest_streak": longest_streak,
        "habit_points": points.earned_points(amounts),
        "success_rate": success_rate,
        "checked_in_today": today in completed,
        "can_save_streak": can_save_streak,
        "has_freeze_to_use": freezes_held > 0,
        "is_due_today": is_due_today,
        "frequency_label": _frequency_label(habit),
        "frequency_badge_label": _frequency_badge_label(habit),
        "day_strip": _card_day_strip(completed, frozen, not_scheduled, effective_start, today),
        "streak_unit": streak_unit,
        "category_icon_type": game.BUILDING_TYPE_FOR_CATEGORY.get(habit.category, game.CUSTOM_MODULE),
    }


def _header_stats(user):
    # SQL-side equivalent of points.earned_points/points.balance (sum of
    # positive amounts; sum of everything) - the header renders on every
    # page load and action, so this can't pull the user's entire lifetime
    # ledger into Python just to add it up (CLAUDE.md: earned points never
    # decrease, so that list only grows).
    earned_points, balance = db.session.query(
        func.coalesce(func.sum(case((PointTransaction.amount > 0, PointTransaction.amount), else_=0)), 0),
        func.coalesce(func.sum(PointTransaction.amount), 0),
    ).filter(PointTransaction.user_id == user.id).one()
    earned_points, balance = int(earned_points), int(balance)

    freezes_held = Freeze.query.filter_by(user_id=user.id, used_on=None).count()
    can_buy_freeze = points.can_purchase_freeze(balance, freezes_held)
    if can_buy_freeze:
        freeze_buy_disabled_reason = None
    elif freezes_held >= points.MAX_UNUSED_FREEZES:
        freeze_buy_disabled_reason = f"You already hold the max of {points.MAX_UNUSED_FREEZES} freezes."
    else:
        freeze_buy_disabled_reason = f"Need {points.FREEZE_COST} balance to buy a freeze (you have {balance})."
    return {
        "earned_points": earned_points,
        "balance": balance,
        "freezes_held": freezes_held,
        "can_buy_freeze": can_buy_freeze,
        "freeze_buy_disabled_reason": freeze_buy_disabled_reason,
        "badge_rows": badges.badge_rows_for(user),
    }


def _best_current_streak(habit_rows, today):
    """Value+unit for the persistent nav shell's streak pill (the
    Colonies sidebar/commander-bar - see nav_shell_context below) - the
    same "best current streak across every habit" idea as
    analytics.overview_summary's best_streak, trimmed to just the number
    and its unit (no title/emoji) since the shell only ever shows a bare
    "14d" (or "3w", for a habit whose best streak happens to be a Weekly
    one) figure."""
    best_value, best_unit = 0, "d"
    for h in habit_rows:
        completed = {c.date for c in h.checkins}
        effective_start = _effective_start(h)
        if h.frequency_type == "weekly":
            floor = points.week_start(effective_start)
            streak = points.weekly_streak(completed, h.frequency_target or 1, today, floor=floor)
            unit = "w"
        else:
            frozen = {f.used_on for f in h.freezes if f.used_on is not None}
            bridge = frozen | _not_scheduled_for(h, effective_start, today)
            streak = points.current_streak(completed, bridge, today, effective_start)
            unit = "d"
        if streak > best_value:
            best_value, best_unit = streak, unit
    return {"value": best_value, "unit": best_unit}


def nav_shell_context(user):
    """Data the persistent sidebar (web) / commander bar (phone) shell -
    app_base.html, Sidebar.dc.html, PhoneHud.dc.html - needs on every
    page that shows it: the Energy (balance) and streak pills. No level/
    XP bar - CLAUDE.md's "no fake levels" rule still applies in Phase 1.

    Callers that already have this user's habits/header loaded (right
    now, just habits.dashboard) should read nav_balance/nav_freezes_held
    off their existing _header_stats() result and nav_streak off their
    existing best_streak instead of calling this, to avoid loading the
    habit list twice in one request."""
    header = _header_stats(user)
    today = local_today(user)
    # An ended Fleet habit's streak is frozen history, not an ongoing
    # commitment - excluded here the same way it's excluded from the
    # dashboard's own nav_streak (see _dashboard_context), so this shell's
    # streak pill never reads "current" off a fleet nobody can check into
    # any more.
    habit_rows = [h for h in _user_habits(user) if not _is_ended_fleet_habit(h, user)]
    return {
        "nav_balance": header["balance"],
        "nav_freezes_held": header["freezes_held"],
        "nav_streak": _best_current_streak(habit_rows, today),
    }


def _user_habits(user):
    # Eager-load the three relationships every dashboard card/overview stat
    # reads (checkins, freezes, point_transactions) in one query apiece
    # instead of 3 lazy queries per habit - the N+1 that used to scale with
    # habit count on every dashboard load and checkin/undo/freeze response.
    # Habit.active(): an archived habit is excluded from the dashboard and
    # every stat derived from this list (streaks, success rate, habit
    # count, health, heatmap, needs-attention) - see Habit.active()'s
    # docstring for the deliberate exceptions elsewhere.
    return (
        Habit.active().filter_by(user_id=user.id)
        .options(
            selectinload(Habit.checkins),
            selectinload(Habit.freezes),
            selectinload(Habit.point_transactions),
        )
        .order_by(Habit.created_on.desc(), Habit.id.desc())
        .all()
    )


def _active_user_habits(user):
    """_user_habits(user), minus any ended Fleet habit (rooms.member_ended
    for this viewer) - the shared input for every "current/today" number
    that isn't the dashboard's own ENDED tab: the 30-day overview, needs-
    attention, the habits-left countdown, the nav streak pill. Every OOB
    response that rebuilds these after a checkin/undo/freeze/delete
    (checkin, undo_checkin, use_freeze, delete_habit below) uses this
    instead of _user_habits directly, so an ended fleet can't silently
    reappear in them the moment any OTHER habit on the page is acted on.
    _dashboard_context filters _user_habits itself instead of calling this -
    it also needs the ended-only complement, for the ENDED tab."""
    return [h for h in _user_habits(user) if not _is_ended_fleet_habit(h, user)]


def _active_habit_or_404(habit_id, user):
    """Shared fetch for every single-habit action route (checkin, undo,
    use-freeze, edit-frequency, detail, delete) - 404s on a habit owned by
    someone else exactly as before, and now also 404s on an archived one,
    same as if it had been actually deleted."""
    return Habit.active().filter_by(id=habit_id, user_id=user.id).first_or_404()


def _normalize_title(title):
    return " ".join(title.split()).casefold()


def _recently_archived_same_title(user, title, today):
    """True if `user` archived a habit (solo delete or leaving its room)
    with the same normalized title earlier today, in their own local
    timezone - the anti-farming check for create_habit/create_room/
    join_room. A room's member-habit title is always room.title, so
    "rejoin the same room today" is already covered by this same
    title-match without a separate room_id check."""
    normalized = _normalize_title(title)
    candidates = Habit.query.filter(Habit.user_id == user.id, Habit.archived_at.isnot(None))
    return any(
        _normalize_title(h.title) == normalized and local_today(user, h.archived_at) == today
        for h in candidates
    )


def _overview_context(habit_rows, today):
    """Dashboard overview (Part B): a 30-day grid + line chart across every
    active habit, plus summary tiles. Built from analytics.py's pure
    aggregation functions so the math stays testable."""
    habit_infos = [
        {
            "id": h.id,
            "title": h.title,
            "emoji": h.emoji,
            "completed": {c.date for c in h.checkins},
            "frozen": {f.used_on for f in h.freezes if f.used_on is not None},
            # `created_on` stays the habit's true creation date - the 30-day
            # grid's day_state() call needs it unchanged so history from
            # before a frequency edit still renders as plain done/missed,
            # not "not tracked yet". `effective_start` is the restart floor
            # the month_success/best_streak/needs_attention aggregates below
            # use instead, so an edited habit's dashboard numbers can't
            # resurrect a pre-edit streak either.
            "created_on": h.created_on,
            "effective_start": _effective_start(h),
            "not_scheduled": _not_scheduled_for(h, _effective_start(h), today),
            "frequency_type": h.frequency_type,
            "frequency_days": h.frequency_days,
            "frequency_target": h.frequency_target,
        }
        for h in habit_rows
    ]
    grid_rows = analytics.thirty_day_grid(habit_infos, today)
    # The 30-day heatmap table (overview_rows) keeps its full fixed window -
    # a "not tracked yet" cell is a meaningful, intentional part of that
    # grid. The line chart is different: a flat 0% for every day before the
    # user's first habit existed reads as "you failed every day", not
    # "there was nothing to track yet" - so it starts at whichever is later,
    # the earliest habit's creation date or 30 days ago.
    earliest_created_on = min((h["created_on"] for h in habit_infos), default=today)
    chart_start = max(earliest_created_on, today - timedelta(days=29))
    chart_rows = [r for r in grid_rows if r["date"] >= chart_start]
    return {
        "overview_habits": habit_infos,
        "overview_rows": grid_rows,
        "overview_series": analytics.completion_series(chart_rows),
        "overview_chart_labels": [r["date"].strftime("%b %-d") for r in reversed(chart_rows)],
        **analytics.overview_summary(habit_infos, today),
    }


def _weekly_progress_for(habit_rows, today):
    """Small 'Gym · 2/3 this week' chips, one per Weekly habit, always shown
    (not just when incomplete) - Weekly habits are excluded from the
    `habits_remaining` countdown entirely (a week isn't "due today"), so
    this is their only presence in the header."""
    week_start = points.week_start(today)
    chips = []
    for h in habit_rows:
        if h.frequency_type != "weekly":
            continue
        completed = {c.date for c in h.checkins}
        done_this_week = sum(1 for d in completed if week_start <= d <= today)
        chips.append({
            "id": h.id,
            "title": h.title,
            "emoji": h.emoji,
            "done_this_week": done_this_week,
            "target": h.frequency_target or 1,
        })
    return chips


def _day_status_context(user, today, habit_rows, habits_remaining):
    """Header countdown fields: time left until the user's own local
    midnight (computed here from the server, never guessed from the
    browser's clock/timezone - the client just ticks a fixed target) plus
    the urgency flag for the last-3-hours treatment. `habits_remaining` of
    None (nothing to track yet) propagates through so the template can skip
    the countdown widget, but `weekly_progress` is still computed either
    way (empty if there's really nothing, including no weekly habits)."""
    weekly_progress = _weekly_progress_for(habit_rows, today)
    if habits_remaining is None:
        return {"habits_remaining": None, "weekly_progress": weekly_progress}
    midnight_ms = midnight_epoch_ms(user)
    seconds_left = max(0.0, midnight_ms / 1000 - local_now(user).timestamp())
    return {
        "habits_remaining": habits_remaining,
        "midnight_epoch_ms": midnight_ms,
        "hours_left": int(seconds_left // 3600),
        "minutes_left": int((seconds_left % 3600) // 60),
        "is_urgent": habits_remaining > 0 and seconds_left <= 3 * 3600,
        "weekly_progress": weekly_progress,
    }


def _room_card_context(habit, room_bundle=None):
    """Extra Room-badge/leader/health/days-left fields for a dashboard card
    whose habit belongs to a room - {} for a solo habit. `room_bundle` (see
    rooms.room_bundle_for_user) lets the dashboard pass in its already-
    fetched members/habits for this room instead of this re-fetching them -
    every other caller (checkin/undo/freeze responses) has no bundle and
    falls back to room_card_extra's own fetch, unchanged."""
    if habit.room_id is None:
        return {}
    from habitual import rooms  # local import avoids a circular import with rooms.py
    entry = (room_bundle or {}).get(habit.room_id)
    if entry is not None:
        return rooms.room_card_extra(entry["room"], current_user, entry["members"], entry["habits_by_user"])
    return rooms.room_card_extra(habit.room, current_user)


def _dashboard_context(form=None, room_form=None, join_code_form=None, join_code_error=None):
    from habitual import rooms  # local import avoids a circular import with rooms.py
    # One batched fetch of every room this user's in, shared below by crown
    # finalization and every room card - instead of each re-fetching the
    # same room's members/habits independently.
    room_bundle = rooms.room_bundle_for_user(current_user)
    rooms.finalize_due_crowns_for_user(current_user, room_bundle)  # fix #1: crown points land even if nobody opens the room page
    # Evaluated before _header_stats below, so its badge_rows (and the header
    # stats it re-renders) already reflect anything newly awarded this load.
    newly_awarded_badges = badges.check_and_award(current_user)

    today = local_today(current_user)
    header = _header_stats(current_user)
    all_habit_rows = _user_habits(current_user)
    # An ended Fleet habit (rooms.member_ended for this viewer) moves out
    # of every "current"/"today" view - the ALL/SOLO/FLEET filters, the
    # 30-day overview, needs-attention, the habits-left countdown, the nav
    # streak pill - into its own read-only ENDED tab instead. Nothing here
    # deletes or archives anything: checkins/points/building progress are
    # untouched, this only decides which bucket a still-active Habit row
    # renders into.
    habit_rows = [h for h in all_habit_rows if not _is_ended_fleet_habit(h, current_user, room_bundle)]
    ended_habit_rows = [h for h in all_habit_rows if _is_ended_fleet_habit(h, current_user, room_bundle)]
    context = {
        "habit_cards": [
            {**_habit_view(h, today, header["freezes_held"]), **_room_card_context(h, room_bundle)}
            for h in habit_rows
        ],
        "ended_habit_cards": [
            {**_habit_view(h, today, header["freezes_held"]), **_room_card_context(h, room_bundle)}
            for h in ended_habit_rows
        ],
        "form": form or HabitForm(),
        "room_form": room_form or rooms.RoomForm(),
        "join_code_form": join_code_form or rooms.JoinByCodeForm(),
        "join_code_error": join_code_error,
        "emoji_choices": EMOJI_CHOICES,
        "habit_templates": HABIT_TEMPLATES,
        "category_choices": [(c, CATEGORY_DISPLAY_NAME[c]) for c in CATEGORY_CHOICES],
        "building_type_for_category": game.BUILDING_TYPE_FOR_CATEGORY,
        "newly_awarded_badges": newly_awarded_badges,
        **header,
    }
    if habit_rows:
        context.update(_overview_context(habit_rows, today))
    context.update(_day_status_context(current_user, today, habit_rows, context.get("habits_remaining")))
    # Nav shell (sidebar/commander-bar) pills, derived from data already
    # computed above - see nav_shell_context's docstring for why this
    # route doesn't just call that helper (it would reload habit_rows).
    context["nav_balance"] = context["balance"]
    context["nav_freezes_held"] = context["freezes_held"]
    context["nav_streak"] = _best_current_streak(habit_rows, today)
    return context


@habits.get("/dashboard")
@login_required
def dashboard():
    from habitual import avatar  # local import avoids a circular import with avatar.py
    gate = avatar.onboarding_redirect_or_none(current_user)
    if gate is not None:
        return gate

    context = _dashboard_context()
    context["new_habit_id"] = request.args.get("new", type=int)
    return render_template("dashboard.html", **context)


@habits.post("/habits")
@login_required
def create_habit():
    form = HabitForm()
    if form.validate_on_submit():
        today = local_today(current_user)
        title = form.title.data.strip()
        habit = Habit(
            user_id=current_user.id,
            title=title,
            emoji=form.emoji.data,
            tiny_version=(form.tiny_version.data or "").strip() or None,
            category=form.category.data,
            created_on=today,
            frequency_type=form.frequency_type.data,
            frequency_days=int(form.frequency_days.data) if form.frequency_type.data == "days" else None,
            frequency_target=int(form.frequency_target.data) if form.frequency_type.data == "weekly" else None,
            first_day_points_suppressed=_recently_archived_same_title(current_user, title, today),
        )
        db.session.add(habit)
        db.session.commit()
        flash(f'"{habit.title}" added - go check in!', "success")
        # Phase 4b, onboarding step 3: land on the colony instead of
        # the dashboard - the whole point of this step was getting a
        # first habit created, not showing the dashboard specifically.
        if request.args.get("onboarding"):
            return redirect(url_for("colony.colony_home"))
        return redirect(url_for("habits.dashboard", new=habit.id))

    context = _dashboard_context(form=form)
    context["new_habit_id"] = None
    return render_template("dashboard.html", **context), 400


@habits.post("/habits/<int:habit_id>/frequency")
@login_required
def edit_habit_frequency(habit_id):
    """Edits a habit's frequency - the only thing editable on an existing
    habit for now (title/emoji stay create-only). Room habits reject this
    entirely: a room's frequency is locked for every member and only ever
    set via the room itself (create_room/join_room), never per-member -
    mirrors delete_habit's existing `room_id is not None` guard."""
    habit = _active_habit_or_404(habit_id, current_user)
    if habit.room_id is not None:
        abort(400)

    form = FrequencyForm()
    if not form.validate_on_submit():
        abort(400)

    habit.frequency_type = form.frequency_type.data
    habit.frequency_days = int(form.frequency_days.data) if form.frequency_type.data == "days" else None
    habit.frequency_target = int(form.frequency_target.data) if form.frequency_type.data == "weekly" else None
    # The restart mechanism (see _effective_start): this date becomes the
    # new floor every live-computed stat counts from. The ledger - every
    # PointTransaction already earned - is never touched.
    habit.frequency_changed_on = local_today(current_user)
    db.session.commit()

    flash("Frequency updated - your streak restarts from today. Points you've earned are kept.", "info")
    return redirect(url_for("habits.habit_detail", habit_id=habit.id))


@habits.post("/habits/<int:habit_id>/category")
@login_required
def edit_habit_category(habit_id):
    """Edits a habit's category - unlike frequency, this never restarts
    anything (category only decides which colony building the habit
    powers - see game.py/colony.py). Room habits reject this entirely,
    same as edit_habit_frequency: a fleet's category is locked for every
    member and only ever set via the room itself (rooms.edit_room_
    category/create_room/join_room), never per-member."""
    habit = _active_habit_or_404(habit_id, current_user)
    if habit.room_id is not None:
        abort(400)

    form = CategoryForm()
    if not form.validate_on_submit():
        abort(400)

    habit.category = form.category.data
    db.session.commit()

    flash("Category updated.", "info")
    return redirect(url_for("habits.habit_detail", habit_id=habit.id))


WEEKDAY_LETTERS = "MTWTFSS"


def _weekly_analytics_context(habit, today, now_hour, viewer_ended=False):
    """Weekly-habit twin of `_analytics_context` - same return shape, but
    everything is computed at week granularity (freezes key on a week's
    Monday, not a day) via points.py's weekly function family. Day cells
    (this week's row, the heatmap) have no frozen/not_scheduled distinction
    at the day level - a frozen WEEK isn't "this one day was saved", so
    they only ever show done/missed/future/before_created."""
    completed = {c.date for c in habit.checkins}
    frozen_weeks = {f.used_on for f in habit.freezes if f.used_on is not None}
    target = habit.frequency_target or 1
    effective_start = _effective_start(habit)
    floor = points.week_start(effective_start)

    this_week = points.week_start(today)
    last_week = this_week - timedelta(days=7)
    froze_last_week = last_week in frozen_weeks

    week_ring = analytics.weekly_week_ring(completed, today, target)
    month_ring = analytics.weekly_month_ring(completed, effective_start, today, target)
    streak = points.weekly_streak(completed, target, today, frozen_weeks, floor)
    status_label, status_variant = analytics.habit_status(
        completed, frozen_weeks, froze_last_week, effective_start, today, now_hour,
        not_due_today=(week_ring[0] >= target), ended=viewer_ended,
    )

    def _day_state(d):
        if d > today:
            return "future"
        if d < habit.created_on:
            return "before_created"
        return "done" if d in completed else "missed"

    week_days = [
        {
            "letter": WEEKDAY_LETTERS[i],
            "state": _day_state(this_week + timedelta(days=i)),
            "is_today": (this_week + timedelta(days=i)) == today,
        }
        for i in range(7)
    ]

    heatmap_start = this_week - timedelta(days=7 * 4)
    heatmap_weeks = [
        [_day_state(heatmap_start + timedelta(days=7 * w + i)) for i in range(7)]
        for w in range(5)
    ]

    return {
        "week_ring": week_ring,
        "month_ring": month_ring,
        "milestone_ring": (streak, points.next_milestone(streak)),
        "strength": round(analytics.weekly_habit_strength(completed, target, effective_start, today)),
        "status_label": status_label,
        "status_variant": status_variant,
        "week_days": week_days,
        "heatmap_weeks": heatmap_weeks,
        "insight": analytics.weekly_smart_insight(completed, target, effective_start, today),
        "streak_unit": "week",
        "ring_unit": "times",
    }


def _analytics_context(habit, today, now_hour, viewer_ended=False):
    """Everything habits/detail.html's ring card needs, derived from
    analytics.py's pure functions. `viewer_ended` (rooms.member_ended for
    the current viewer - False for a solo habit) overrides the status pill
    to "Fleet ended" regardless of streak/completion data - see
    analytics.habit_status's own docstring for why."""
    if habit.frequency_type == "weekly":
        return _weekly_analytics_context(habit, today, now_hour, viewer_ended)

    completed = {c.date for c in habit.checkins}
    frozen = {f.used_on for f in habit.freezes if f.used_on is not None}
    yesterday = today - timedelta(days=1)
    froze_used_yesterday = any(f.used_on == yesterday for f in habit.freezes)
    effective_start = _effective_start(habit)

    week_start = today - timedelta(days=today.weekday())
    heatmap_start = week_start - timedelta(days=7 * 4)  # 5 weeks total, current week last
    # Bounded below by effective_start (not heatmap_start) - a frequency
    # edit's restart floor, see _effective_start - so dates before an edit
    # lose the not_scheduled distinction and read as plain done/missed
    # instead (the accepted cosmetic trade-off; day_state's own
    # before_created check still uses habit.created_on, unchanged, so real
    # pre-edit history still renders instead of greying out).
    not_scheduled = _not_scheduled_for(habit, max(heatmap_start, effective_start), today)
    bridge = frozen | not_scheduled

    week_ring = analytics.week_ring(completed, effective_start, today, not_scheduled)
    month_ring = analytics.month_ring(completed, effective_start, today, not_scheduled)
    streak = points.current_streak(completed, bridge, today, effective_start)
    status_label, status_variant = analytics.habit_status(
        completed, frozen, froze_used_yesterday, effective_start, today, now_hour,
        not_due_today=(today in not_scheduled), not_scheduled=not_scheduled, ended=viewer_ended,
    )

    week_days = [
        {
            "letter": WEEKDAY_LETTERS[i],
            "state": analytics.day_state(
                week_start + timedelta(days=i), completed, frozen, habit.created_on, today, not_scheduled
            ),
            "is_today": (week_start + timedelta(days=i)) == today,
        }
        for i in range(7)
    ]

    heatmap_weeks = [
        [
            analytics.day_state(
                heatmap_start + timedelta(days=7 * w + i), completed, frozen, habit.created_on, today, not_scheduled
            )
            for i in range(7)
        ]
        for w in range(5)
    ]

    return {
        "week_ring": week_ring,
        "month_ring": month_ring,
        "milestone_ring": (streak, points.next_milestone(streak)),
        "strength": round(analytics.habit_strength(completed, frozen, effective_start, today, not_scheduled)),
        "status_label": status_label,
        "status_variant": status_variant,
        "week_days": week_days,
        "heatmap_weeks": heatmap_weeks,
        "insight": analytics.smart_insight(completed, effective_start, today, not_scheduled),
        "streak_unit": "day",
        "ring_unit": "days",
    }


def _month_calendar_context(habit, month_start, today):
    completed = {c.date for c in habit.checkins}
    frozen = {f.used_on for f in habit.freezes if f.used_on is not None}

    cal = calendar_module.Calendar(firstweekday=0)
    month_weeks = cal.monthdatescalendar(month_start.year, month_start.month)
    not_scheduled = _not_scheduled_for(
        habit, max(month_weeks[0][0], _effective_start(habit)), month_weeks[-1][-1]
    )
    weeks = [
        [
            {
                "day": d.day,
                "state": analytics.day_state(d, completed, frozen, habit.created_on, today, not_scheduled),
                "is_today": d == today,
            }
            if d.month == month_start.month
            else None
            for d in week
        ]
        for week in month_weeks
    ]

    prev_month = (month_start - timedelta(days=1)).replace(day=1)
    next_last_day = calendar_module.monthrange(month_start.year, month_start.month)[1]
    next_month = (month_start.replace(day=next_last_day) + timedelta(days=1)).replace(day=1)

    return {
        "month_start": month_start,
        "weeks": weeks,
        "prev_month": prev_month,
        "next_month": next_month,
        "can_go_prev": prev_month >= habit.created_on.replace(day=1),
        "can_go_next": next_month <= today.replace(day=1),
    }


@habits.get("/habits/<int:habit_id>")
@login_required
def habit_detail(habit_id):
    habit = _active_habit_or_404(habit_id, current_user)

    today = local_today(current_user)
    now_hour = local_now(current_user).hour
    freezes_held = Freeze.query.filter_by(user_id=current_user.id, used_on=None).count()

    month_param = request.args.get("month")
    try:
        calendar_month = date.fromisoformat(f"{month_param}-01") if month_param else today.replace(day=1)
    except ValueError:
        calendar_month = today.replace(day=1)
    # Never show a month before the habit existed or after the current one.
    calendar_month = max(habit.created_on.replace(day=1), min(calendar_month, today.replace(day=1)))

    back_url = (
        url_for("rooms.room_detail", room_id=habit.room_id)
        if habit.room_id is not None
        else url_for("habits.dashboard")
    )
    viewer_ended = _viewer_ended(habit)
    context = {
        **_habit_view(habit, today, freezes_held),
        **_analytics_context(habit, today, now_hour, viewer_ended),
        "calendar": _month_calendar_context(habit, calendar_month, today),
        "recent_checkins": (
            Checkin.query.filter_by(habit_id=habit.id).order_by(Checkin.date.desc()).limit(10).all()
        ),
        "back_url": back_url,
        "frequency_form": FrequencyForm(
            frequency_type=habit.frequency_type, frequency_days=habit.frequency_days,
            frequency_target=habit.frequency_target,
        ),
        "category_form": CategoryForm(category=habit.category),
        "category_choices": [(c, CATEGORY_DISPLAY_NAME[c]) for c in CATEGORY_CHOICES],
        "building_type_for_category": game.BUILDING_TYPE_FOR_CATEGORY,
        "viewer_ended": viewer_ended,
        **nav_shell_context(current_user),
    }
    return render_template("habits/detail.html", **context)


def _viewer_ended(habit):
    """True if `habit` is a room habit whose room has ended for the
    current viewer (rooms.member_ended) - False for a solo habit.
    Dashboard cards get this from room_card_extra's own `viewer_ended`
    (rooms.py); the habit detail page/panel has no equivalent context of
    its own, so habit_detail() and _detail_live_response() compute it
    here instead - feeds habit_panel.html's "Fleet ended" branch, so a
    dead check-in control isn't offered once _room_gate_or_404 below
    would always 400 it."""
    if habit.room_id is None:
        return False
    from habitual import rooms  # local import avoids a circular import with rooms.py
    return rooms.member_ended(habit.room, current_user)


def _is_ended_fleet_habit(habit, user, room_bundle=None):
    """Same check as _viewer_ended, but for any `user` (not just
    current_user) and able to reuse an already-fetched room_bundle (see
    rooms.room_bundle_for_user) to avoid an N+1 lazy-load of `habit.room`
    per fleet habit - the dashboard always has one; nav_shell_context's
    other callers (colony.py, avatar.py) don't, and fall back to the lazy
    load, same cost `_room_card_context` already accepts without one."""
    if habit.room_id is None:
        return False
    from habitual import rooms  # local import avoids a circular import with rooms.py
    room = None
    if room_bundle is not None:
        entry = room_bundle.get(habit.room_id)
        room = entry["room"] if entry else None
    if room is None:
        room = habit.room
    return rooms.member_ended(room, user)


def _room_gate_or_404(habit):
    """For a room habit, blocks the action once the current user's OWN
    local day has moved past the room's final day - independent of
    whether teammates in other timezones are still mid-room. Gates
    check-in, undo, freeze-use and vouching alike."""
    if habit.room_id is None:
        return
    from habitual import rooms  # local import avoids a circular import with rooms.py
    if rooms.member_ended(habit.room, current_user):
        abort(400)


def _schedule_gate_or_404(habit, today):
    """Blocks check-in/freeze-use on a day that isn't scheduled for a
    Specific-Days habit - "this action doesn't apply right now", same style
    as _room_gate_or_404. A no-op for Daily (and, once it ships, Weekly,
    which has no single-day due/not-due concept)."""
    if not frequency.is_scheduled(today, habit.frequency_type, habit.frequency_days):
        abort(404)


def _building_level_up_event(habit):
    """HX-Trigger payload for a 'buildingProgress' event, or None - fired
    only when the check-in just committed in checkin() (below) crossed a
    level threshold for the building `habit`'s category powers. Must only
    ever be called from checkin() itself, right after a genuinely NEW
    Checkin row commits (decision 4: never on a plain page load, and
    never from undo_checkin/use_freeze, which never call this)."""
    from habitual import colony  # local import avoids a circular import with colony.py
    building_type, old_level, new_level = colony.level_up_for_checkin(habit, current_user)
    if new_level <= old_level:
        return None
    name = colony.BUILDING_DISPLAY_NAME[building_type]
    message = f"{name} built!" if old_level == 0 else f"{name} reached LV{new_level}!"
    return {"buildingType": building_type, "level": new_level, "message": message}


def _room_live_response(habit, toast=None, celebration=None, badges_earned=None, building_level_up=None):
    """If this check-in/undo/freeze came from the room page itself (its
    forms flag that with a `room_view` field) and the habit belongs to a
    room, renders that room's live-update partial instead of the usual
    dashboard-shaped one. Returns None otherwise - including for a room
    habit checked in from its dashboard card, which still wants the normal
    dashboard-shaped response below.

    Deliberately skips finalize_due_crowns: a check-in/undo/freeze here only
    ever touches today (or, for a freeze, yesterday's gap) and can't close
    any new PAST date, so there's never a fresh date for it to decide - any
    backlog was already cleared by the most recent dashboard/room-page load.
    Today's own live/provisional crown (render_room_live_update's
    leaderboard, via _todays_crown_user_id) is unaffected and stays fresh."""
    if not request.values.get("room_view") or habit.room_id is None:
        return None
    from habitual import rooms  # local import avoids a circular import with rooms.py
    resp = make_response(rooms.render_room_live_update(habit.room, current_user))
    trigger = {}
    if toast:
        trigger["toast"] = toast
    if celebration:
        trigger["checkinCelebration"] = celebration
    if badges_earned:
        trigger["badgesEarned"] = badges_earned
    if building_level_up:
        trigger["buildingProgress"] = building_level_up
    if trigger:
        resp.headers["HX-Trigger"] = json.dumps(trigger)
    return resp


def _fleet_list_live_response(habit, toast=None, celebration=None, badges_earned=None, building_level_up=None):
    """If this check-in/undo came from "My fleets" itself (flagged with a
    `fleet_list_view` field, mirroring `_room_live_response`'s `room_view`)
    and the habit belongs to a room, re-renders just that one fleet's card
    (partials/fleet_card.html - its own primary swap target, hx-swap=
    "outerHTML", so it renders with no `oob` of its own) plus the
    persistent sidebar/phone commander bar's Energy/streak figures (a
    genuine OOB sibling here, same as checkin_response.html's)."""
    if not request.values.get("fleet_list_view") or habit.room_id is None:
        return None
    from habitual import rooms  # local import avoids a circular import with rooms.py
    fleet = rooms.fleet_card_context(habit.room, current_user, habit=habit)
    resp = make_response(render_template(
        "partials/fleet_card_response.html", fleet=fleet,
        building_type_for_category=game.BUILDING_TYPE_FOR_CATEGORY, **nav_shell_context(current_user)
    ))
    trigger = {}
    if toast:
        trigger["toast"] = toast
    if celebration:
        trigger["checkinCelebration"] = celebration
    if badges_earned:
        trigger["badgesEarned"] = badges_earned
    if building_level_up:
        trigger["buildingProgress"] = building_level_up
    if trigger:
        resp.headers["HX-Trigger"] = json.dumps(trigger)
    return resp


def _detail_live_response(habit, today, now_hour, toast=None, celebration=None, badges_earned=None, building_level_up=None):
    """If this check-in/undo/freeze came from the habit's own detail page
    (flagged with a `detail_view` field, mirroring `_room_live_response`'s
    `room_view`), re-renders that page's own panel (ring card + month
    calendar + recent check-ins + the controls themselves) instead of the
    dashboard-shaped response below. habits/detail.html has no header
    stats/badges row of its own (those only live on the dashboard), but
    the persistent sidebar/phone commander bar (app_base.html) is on every
    page including this one, so its Energy/streak figures still need the
    same OOB swap the dashboard-shaped response gives them below."""
    if not request.values.get("detail_view"):
        return None
    freezes_held = Freeze.query.filter_by(user_id=current_user.id, used_on=None).count()
    viewer_ended = _viewer_ended(habit)
    context = {
        **_habit_view(habit, today, freezes_held),
        **_analytics_context(habit, today, now_hour, viewer_ended),
        "calendar": _month_calendar_context(habit, today.replace(day=1), today),
        "recent_checkins": (
            Checkin.query.filter_by(habit_id=habit.id).order_by(Checkin.date.desc()).limit(10).all()
        ),
        "viewer_ended": viewer_ended,
        **nav_shell_context(current_user),
        "oob": True,
    }
    resp = make_response(render_template("partials/habit_panel.html", **context))
    trigger = {}
    if toast:
        trigger["toast"] = toast
    if celebration:
        trigger["checkinCelebration"] = celebration
    if badges_earned:
        trigger["badgesEarned"] = badges_earned
    if building_level_up:
        trigger["buildingProgress"] = building_level_up
    if trigger:
        resp.headers["HX-Trigger"] = json.dumps(trigger)
    return resp


def _colony_live_response(toast=None, celebration=None, badges_earned=None, building_level_up=None):
    """If this check-in came from the colony home page itself (flagged
    with a `colony_view` field, mirroring `_room_live_response`'s
    `room_view`), re-renders the whole colony panel (planet, building
    grid, today's habits) instead of the dashboard-shaped response below -
    unlike the other three live-response helpers, this one isn't scoped
    to one habit, since a check-in can move a building's unlock count or
    settle a finished one, both colony-wide state."""
    if not request.values.get("colony_view"):
        return None
    from habitual import colony  # local import avoids a circular import with colony.py
    # _colony_context already includes nav_balance/nav_freezes_held/
    # nav_streak (see its own comment, habitual/colony.py) - merging
    # nav_shell_context on top used to reload _header_stats/_user_habits
    # a second time on every check-in made from the colony page itself.
    context = colony._colony_context(current_user)
    resp = make_response(render_template("partials/colony_panel_response.html", **context))
    trigger = {}
    if toast:
        trigger["toast"] = toast
    if celebration:
        trigger["checkinCelebration"] = celebration
    if badges_earned:
        trigger["badgesEarned"] = badges_earned
    if building_level_up:
        trigger["buildingProgress"] = building_level_up
    if trigger:
        resp.headers["HX-Trigger"] = json.dumps(trigger)
    return resp


@habits.post("/habits/<int:habit_id>/checkin")
@login_required
def checkin(habit_id):
    habit = _active_habit_or_404(habit_id, current_user)
    try:
        _room_gate_or_404(habit)
    except BadRequest:
        # _room_gate_or_404 itself is unchanged (still a bare abort(400) -
        # undo_checkin/use_freeze still get that plain response). This is
        # the one route reachable from a dashboard/fleet/detail card that
        # can go stale and silently fail - the fix above (habit_card.html/
        # fleet_card.html/habit_panel.html's "Fleet ended" branch) stops
        # offering the control in the first place, but a page already open
        # from before a room ended (or before that fix shipped) can still
        # submit this. HX-Trigger fires regardless of status code, so the
        # toast shows even though htmx won't swap a 400's body.
        resp = make_response("", 400)
        resp.headers["HX-Trigger"] = json.dumps(
            {"toast": {"message": "This fleet has ended", "type": "error"}}
        )
        return resp

    today = local_today(current_user)
    now_hour = local_now(current_user).hour
    _schedule_gate_or_404(habit, today)
    points_earned = 0
    bonus = 0
    streak_day = None
    suppressed = False
    capped = False
    # Defensive server-side cap - the textarea's maxlength is UX only.
    proof_note = (request.form.get("proof_note") or "").strip()[:280] or None

    # The checkin row and its point transactions commit as one transaction.
    # A double-submit fails the unique(habit_id, date) constraint on flush,
    # before any points are written, so the whole thing rolls back cleanly.
    db.session.add(Checkin(habit_id=habit.id, date=today, proof_note=proof_note))
    checkin_added = False
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
    else:
        checkin_added = True
        completed = {c.date for c in Checkin.query.filter_by(habit_id=habit.id)}
        frozen = {
            f.used_on
            for f in Freeze.query.filter_by(habit_id=habit.id)
            if f.used_on is not None
        }
        effective_start = _effective_start(habit)
        if habit.frequency_type == "weekly":
            target = habit.frequency_target or 1
            floor = points.week_start(effective_start)
            bonus = points.weekly_milestone_bonus_for_checkin(completed, target, today, frozen, floor)
            streak_day = points.weekly_streak(completed, target, today, frozen, floor)
        else:
            bridge = frozen | _not_scheduled_for(habit, effective_start, today)
            streak_day = points.streak_day_on(completed, bridge, today, effective_start)
            bonus = points.milestone_bonus(streak_day)

        # Anti-farming (see _recently_archived_same_title): a habit flagged
        # at creation only ever has this matter on its own created_on date -
        # the one day its predecessor could otherwise be double-paid for.
        # The checkin itself (and the streak it extends) is unaffected;
        # only the ledger write is skipped.
        suppressed = habit.first_day_points_suppressed and today == habit.created_on

        # Daily Energy cap (game.DAILY_ENERGY_CAP): partial top-up against
        # the user's local day, summed across EVERY habit (archived ones
        # included - their rows never leave the ledger) and ONLY reasons
        # "daily"/"milestone" - a room crown ("crown") never counts toward
        # this sum, and is never itself capped, since crowns are awarded
        # entirely separately in rooms.finalize_due_crowns, which never
        # calls this. Archiving-then-recreating a habit doesn't grant a
        # fresh cap either - the sum is keyed on user_id + date, not habit_id,
        # so it can't be bypassed that way. Daily is topped up before
        # milestone, so a cap reached mid-way through a milestone day still
        # pays whatever of the base 5 was left before touching the bonus.
        already_earned_today = int(db.session.query(
            func.coalesce(func.sum(PointTransaction.amount), 0)
        ).filter(
            PointTransaction.user_id == current_user.id,
            PointTransaction.date == today,
            PointTransaction.reason.in_(("daily", "milestone")),
        ).scalar())
        daily_awarded = game.energy_awarded_with_cap(already_earned_today, points.BASE_POINTS)
        milestone_awarded = (
            game.energy_awarded_with_cap(already_earned_today + daily_awarded, bonus) if bonus else 0
        )
        capped = (daily_awarded + milestone_awarded) < (points.BASE_POINTS + bonus)

        if not suppressed:
            if daily_awarded:
                db.session.add(PointTransaction(
                    user_id=current_user.id, habit_id=habit.id,
                    amount=daily_awarded, reason="daily", date=today,
                ))
            if milestone_awarded:
                db.session.add(PointTransaction(
                    user_id=current_user.id, habit_id=habit.id,
                    amount=milestone_awarded, reason="milestone", date=today,
                ))
        db.session.commit()
        points_earned = 0 if suppressed else daily_awarded + milestone_awarded

    toast, celebration, newly_badges = None, None, []
    if points_earned:
        label = points.milestone_label(streak_day)
        toast = {
            "message": f"+{points_earned} · {label}" if label else f"+{points_earned} Energy!",
            "type": "success",
        }
        celebration = {"habitId": habit.id, "milestone": bool(bonus), "pointsEarned": points_earned}
        newly_badges = badges.check_and_award(current_user)
    elif suppressed:
        toast = {"message": "No Energy today for a habit you just archived and re-created.", "type": "info"}
    elif checkin_added and capped:
        toast = {"message": f"Daily Energy cap reached ({game.DAILY_ENERGY_CAP}). Resets tomorrow.", "type": "info"}

    # Counted from Checkin rows, never from the points ledger (decision 3:
    # a check-in suppressed by the anti-farming rule or the daily cap
    # still counts toward a building's level) - only ever computed for a
    # genuinely NEW check-in (decision 4: never on a plain page load, and
    # never from undo_checkin/use_freeze, which don't call this at all).
    building_level_up = _building_level_up_event(habit) if checkin_added else None

    room_response = _room_live_response(
        habit, toast=toast, celebration=celebration, badges_earned=newly_badges, building_level_up=building_level_up,
    )
    if room_response is not None:
        return room_response
    fleet_list_response = _fleet_list_live_response(
        habit, toast=toast, celebration=celebration, badges_earned=newly_badges, building_level_up=building_level_up,
    )
    if fleet_list_response is not None:
        return fleet_list_response
    detail_response = _detail_live_response(
        habit, today, now_hour, toast=toast, celebration=celebration, badges_earned=newly_badges,
        building_level_up=building_level_up,
    )
    if detail_response is not None:
        return detail_response
    colony_response = _colony_live_response(
        toast=toast, celebration=celebration, badges_earned=newly_badges, building_level_up=building_level_up,
    )
    if colony_response is not None:
        return colony_response

    header = _header_stats(current_user)
    habit_rows = _active_user_habits(current_user)
    context = {
        **_habit_view(habit, today, header["freezes_held"]),
        **_room_card_context(habit),
        **header,
        **_overview_context(habit_rows, today),
        "nav_balance": header["balance"],
        "nav_streak": _best_current_streak(habit_rows, today),
        "oob": True,
    }
    context.update(_day_status_context(current_user, today, habit_rows, context["habits_remaining"]))
    resp = make_response(render_template("partials/checkin_response.html", **context))
    trigger = {}
    if toast:
        trigger["toast"] = toast
    if celebration:
        trigger["checkinCelebration"] = celebration
    if newly_badges:
        trigger["badgesEarned"] = newly_badges
    if building_level_up:
        trigger["buildingProgress"] = building_level_up
    if trigger:
        resp.headers["HX-Trigger"] = json.dumps(trigger)
    return resp


@habits.delete("/habits/<int:habit_id>/checkin")
@login_required
def undo_checkin(habit_id):
    habit = _active_habit_or_404(habit_id, current_user)
    _room_gate_or_404(habit)

    today = local_today(current_user)
    now_hour = local_now(current_user).hour

    # Only today's checkin is ever targeted here (no date is accepted from the
    # client), so past days can never be undone through this route.
    checkin_row = Checkin.query.filter_by(habit_id=habit.id, date=today).first()
    if checkin_row is None:
        abort(404)

    # Checkin + every one of today's ledger entries (daily and milestone, but
    # never a freeze purchase - those carry no habit_id) are removed in one
    # transaction, so a later re-checkin reprices exactly as if today never
    # happened. Freeze rows are untouched, so a freeze used for yesterday
    # stays intact.
    for txn in PointTransaction.query.filter_by(habit_id=habit.id, date=today):
        db.session.delete(txn)
    db.session.delete(checkin_row)
    db.session.commit()

    toast = {"message": "Check-in undone.", "type": "info"}
    room_response = _room_live_response(habit, toast=toast)
    if room_response is not None:
        return room_response
    fleet_list_response = _fleet_list_live_response(habit, toast=toast)
    if fleet_list_response is not None:
        return fleet_list_response
    detail_response = _detail_live_response(habit, today, now_hour, toast=toast)
    if detail_response is not None:
        return detail_response

    header = _header_stats(current_user)
    habit_rows = _active_user_habits(current_user)
    context = {
        **_habit_view(habit, today, header["freezes_held"]),
        **_room_card_context(habit),
        **header,
        **_overview_context(habit_rows, today),
        "nav_balance": header["balance"],
        "nav_streak": _best_current_streak(habit_rows, today),
        "oob": True,
    }
    context.update(_day_status_context(current_user, today, habit_rows, context["habits_remaining"]))
    resp = make_response(render_template("partials/checkin_response.html", **context))
    resp.headers["HX-Trigger"] = json.dumps({"toast": toast})
    return resp


@habits.post("/freezes/buy")
@login_required
def buy_freeze():
    # Lock this user's row for the rest of the transaction. Without it, two
    # near-simultaneous buys (a double-click, or two tabs) can both read
    # "balance is enough" before either commits, letting balance go negative
    # or freezes_held exceed MAX_UNUSED_FREEZES. The second request blocks
    # here until the first commits, then re-reads the now-current state.
    db.session.query(User).filter_by(id=current_user.id).with_for_update().first()

    header = _header_stats(current_user)
    if not header["can_buy_freeze"]:
        abort(400)

    db.session.add(Freeze(user_id=current_user.id))
    db.session.add(PointTransaction(
        user_id=current_user.id, habit_id=None,
        amount=-points.FREEZE_COST, reason="freeze_purchase", date=local_today(current_user),
    ))
    db.session.commit()

    # One _header_stats call (balance/freezes_held just changed, so this
    # one has to be fresh - the pre-purchase `header` above is now
    # stale), reused for the nav pills below instead of calling
    # nav_shell_context on top of it, which would re-run the same
    # point-ledger/freezes/badges queries a second time. Still needs its
    # own _user_habits call for nav_streak - this route has no habit list
    # loaded otherwise.
    header = _header_stats(current_user)
    habit_rows = [h for h in _user_habits(current_user) if not _is_ended_fleet_habit(h, current_user)]
    context = {
        **header,
        "nav_balance": header["balance"],
        "nav_freezes_held": header["freezes_held"],
        "nav_streak": _best_current_streak(habit_rows, local_today(current_user)),
    }
    resp = make_response(render_template("partials/buy_freeze_response.html", **context))
    resp.headers["HX-Trigger"] = json.dumps(
        {"toast": {"message": "Freeze purchased 🧊", "type": "success"}}
    )
    return resp


@habits.post("/habits/<int:habit_id>/freeze")
@login_required
def use_freeze(habit_id):
    habit = _active_habit_or_404(habit_id, current_user)
    _room_gate_or_404(habit)

    # Same lock as buy_freeze: serializes this against a concurrent buy or
    # another "use a freeze" for this user, so the specific Freeze row this
    # request commits to can't be silently overwritten by a second
    # near-simultaneous request before this one's changes land.
    db.session.query(User).filter_by(id=current_user.id).with_for_update().first()

    today = local_today(current_user)
    now_hour = local_now(current_user).hour
    completed = {c.date for c in Checkin.query.filter_by(habit_id=habit.id)}
    frozen = {
        f.used_on for f in Freeze.query.filter_by(habit_id=habit.id) if f.used_on is not None
    }

    effective_start = _effective_start(habit)
    is_weekly = habit.frequency_type == "weekly"
    if is_weekly:
        target = habit.frequency_target or 1
        floor = points.week_start(effective_start)
        target_date = points.weekly_freeze_target_week(completed, target, today, frozen, floor)
    else:
        not_scheduled = _not_scheduled_for(habit, effective_start, today)
        bridge = frozen | not_scheduled
        target_date = points.freeze_target_date(
            completed, bridge, today, _freeze_schedule_for(habit, today), effective_start
        )

    if target_date is None:
        abort(400)

    freeze = Freeze.query.filter_by(user_id=current_user.id, used_on=None).first()
    if freeze is None:
        abort(400)

    freeze.habit_id = habit.id
    freeze.used_on = target_date

    # Order-independent reprice: if today was already checked in before this
    # freeze bridged the gap, today's streak day (or, for Weekly, this
    # week's milestone eligibility) - and therefore its points - may now be
    # higher. Replace today's ledger entries to match, same logic as pricing
    # a fresh check-in (habitual/points.py). Mon/Wed/Fri example: miss Wed,
    # check in Fri (prices without the bridge), *then* freeze Wed - this
    # reprices Friday (today, at that point) to exactly what it'd have been
    # freezing Wed first. Weekly example: miss last week, check in this week
    # (prices without the bridge), *then* freeze last week - this reprices
    # today's check-in to exactly what it'd have been freezing last week
    # first.
    if today in completed:
        if is_weekly:
            new_frozen_weeks = frozen | {target_date}
            new_bonus = points.weekly_milestone_bonus_for_checkin(completed, target, today, new_frozen_weeks, floor)
            new_total = points.BASE_POINTS + new_bonus
        else:
            new_bridge = bridge | {target_date}
            new_streak_day = points.streak_day_on(completed, new_bridge, today, effective_start)
            new_total = points.points_for_day(new_streak_day)
        todays_txns = PointTransaction.query.filter_by(habit_id=habit.id, date=today).all()
        old_total = sum(txn.amount for txn in todays_txns)
        if new_total != old_total:
            for txn in todays_txns:
                db.session.delete(txn)
            db.session.add(PointTransaction(
                user_id=current_user.id, habit_id=habit.id,
                amount=points.BASE_POINTS, reason="daily", date=today,
            ))
            bonus = new_bonus if is_weekly else points.milestone_bonus(new_streak_day)
            if bonus:
                db.session.add(PointTransaction(
                    user_id=current_user.id, habit_id=habit.id,
                    amount=bonus, reason="milestone", date=today,
                ))

    db.session.commit()

    toast = {"message": "Streak saved with a freeze 🧊", "type": "info"}
    newly_badges = badges.check_and_award(current_user)
    room_response = _room_live_response(habit, toast=toast, badges_earned=newly_badges)
    if room_response is not None:
        return room_response
    detail_response = _detail_live_response(habit, today, now_hour, toast=toast, badges_earned=newly_badges)
    if detail_response is not None:
        return detail_response

    header = _header_stats(current_user)
    habit_rows = _active_user_habits(current_user)
    context = {
        **_habit_view(habit, today, header["freezes_held"]),
        **_room_card_context(habit),
        **header,
        **_overview_context(habit_rows, today),
        "nav_balance": header["balance"],
        "nav_streak": _best_current_streak(habit_rows, today),
        "oob": True,
    }
    context.update(_day_status_context(current_user, today, habit_rows, context["habits_remaining"]))
    resp = make_response(render_template("partials/checkin_response.html", **context))
    trigger = {"toast": toast}
    if newly_badges:
        trigger["badgesEarned"] = newly_badges
    resp.headers["HX-Trigger"] = json.dumps(trigger)
    return resp


@habits.delete("/habits/<int:habit_id>")
@login_required
def delete_habit(habit_id):
    habit = _active_habit_or_404(habit_id, current_user)
    if habit.room_id is not None:
        # A room habit only ever goes away through leave_room(), which also
        # cleans up the RoomMember row and (if needed) ownership transfer.
        abort(400)

    # Archived, not deleted (Phase 3): checkins/freezes/point_transactions
    # all survive, so earned points/balance are unaffected - see
    # Habit.archived_at's docstring. Account deletion is the only path
    # that still hard-deletes a habit (habitual.auth._delete_account).
    title = habit.title
    habit.archived_at = datetime.now(timezone.utc)
    db.session.commit()

    today = local_today(current_user)
    remaining_rows = _active_user_habits(current_user)
    context = {
        **_header_stats(current_user),
        **_overview_context(remaining_rows, today),
        "oob": True,
        "no_habits_left": len(remaining_rows) == 0,
    }
    context.update(_day_status_context(current_user, today, remaining_rows, context["habits_remaining"]))
    resp = make_response(render_template("partials/delete_response.html", **context))
    resp.headers["HX-Trigger"] = json.dumps(
        {"toast": {"message": f'Deleted "{title}".', "type": "info"}}
    )
    return resp
