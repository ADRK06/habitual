from datetime import datetime, timezone as dt_timezone

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from habitual import db, login_manager


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    username = db.Column(db.String(20), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    timezone = db.Column(db.String(50), nullable=False, default="Asia/Kolkata")
    theme = db.Column(db.String(10), nullable=False, default="dark")
    # Minutes since local midnight (480-1290 = 08:00-21:30, enforced server-
    # side at save time) for the one daily reminder push - NULL means
    # reminders are off. Read-only with respect to `timezone` above: turning
    # reminders on never changes it (see habitual.push - Phase 10 plan).
    reminder_minutes_local = db.Column(db.Integer, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )
    failed_login_attempts = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime(timezone=True), nullable=True)
    failed_join_attempts = db.Column(db.Integer, nullable=False, default=0)
    join_locked_until = db.Column(db.DateTime(timezone=True), nullable=True)
    failed_forgot_attempts = db.Column(db.Integer, nullable=False, default=0)
    forgot_locked_until = db.Column(db.DateTime(timezone=True), nullable=True)
    failed_delete_attempts = db.Column(db.Integer, nullable=False, default=0)
    delete_locked_until = db.Column(db.DateTime(timezone=True), nullable=True)
    # Bumped on every password reset/change - see get_id()/load_user below.
    session_version = db.Column(db.Integer, nullable=False, default=0)

    # Stored lowercased/stripped. Nullable at the DB level (pre-existing
    # accounts have none yet) even though the signup form requires it for
    # new ones. Deliberately NOT globally unique - see the partial index
    # below - an unverified claim is provisional and never blocks anyone
    # else from claiming (and then verifying) the same address first.
    email = db.Column(db.String(255), nullable=True, index=True)
    # A new/changed address staged here until ITS OWN verification link is
    # clicked - only then does it get promoted into `email` (see
    # auth._claim_verified_email). Never unique: two people mid-change to
    # the same typo'd address is harmless until one of them actually proves
    # ownership.
    pending_email = db.Column(db.String(255), nullable=True)
    email_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # NULL until the user finishes (or skips) the commander step - this is
    # the ONLY "has this user onboarded yet" sentinel for the whole Phase
    # 4b flow (see habitual.avatar.onboarding_redirect_or_none). Once set,
    # a dict with one key per slot (helmet/visor/face/hair/suit/gear/
    # emblem) - see habitual.game.AVATAR_SLOTS - never NULL again.
    avatar = db.Column(db.JSON, nullable=True)

    __table_args__ = (
        # Uniqueness only among VERIFIED emails - see the `email` column's
        # comment. Both dialects this app runs on (Postgres in prod/dev,
        # SQLite in tests) support a partial/filtered unique index.
        db.Index(
            "uq_users_email_verified", "email", unique=True,
            postgresql_where=db.text("email_verified_at IS NOT NULL"),
            sqlite_where=db.text("email_verified_at IS NOT NULL"),
        ),
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        # Encodes session_version into Flask-Login's session identifier so
        # bumping it (on an email-link password reset) invalidates every
        # session cookie already holding the old value - see load_user,
        # which refuses to resolve a mismatched version. A self-service
        # password change on the account security page bumps this too, but
        # immediately re-calls login_user() to refresh ITS OWN session with
        # the new version, so only other sessions get logged out.
        return f"{self.id}.{self.session_version}"

    @staticmethod
    def parse_id(user_id):
        try:
            raw_id, version = user_id.split(".", 1)
            return int(raw_id), int(version)
        except (AttributeError, ValueError):
            return None, None


@login_manager.user_loader
def load_user(user_id):
    raw_id, version = User.parse_id(user_id)
    if raw_id is None:
        return None
    user = db.session.get(User, raw_id)
    if user is None or user.session_version != version:
        return None
    return user


class Habit(db.Model):
    __tablename__ = "habits"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    # ON DELETE SET NULL: once leaving/archiving no longer deletes a room
    # habit (see archived_at below), an archived member's habit can outlive
    # its room (e.g. the last member leaving deletes the Room row while
    # every past member's archived habit still points at it) - this lets
    # that Room delete succeed instead of failing on a dangling FK.
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="SET NULL"), nullable=True, index=True)
    title = db.Column(db.String(60), nullable=False)
    emoji = db.Column(db.String(8), nullable=False)
    tiny_version = db.Column(db.String(120), nullable=True)
    created_on = db.Column(db.Date, nullable=False)
    # Set when this habit is "deleted" from the user's perspective (solo
    # delete, or leaving its room) - never when it's hard-deleted outright
    # (only account deletion does that). Checkins/freezes/point_transactions
    # are untouched: Phase 3's whole point is that the ledger survives, so
    # earned points/balance never change from archiving. See Habit.active().
    archived_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # True only for a habit created the same local day an earlier habit of
    # the same normalized title was archived for this user - the checkin
    # route skips writing points for this habit on its created_on date only,
    # so archive-then-recreate-same-day can't double-pay a day already paid
    # out under the old habit. See habits._recently_archived_same_title.
    first_day_points_suppressed = db.Column(
        db.Boolean, nullable=False, default=False, server_default="false"
    )
    # "fitness" | "study" | "sleep" | "water_food" | "mind" | "other" (default,
    # and what every pre-Colonies habit backfills to). Decides which building
    # (habitual/game.py) the habit's check-ins power - plain string, app-
    # validated, same convention as frequency_type below (no DB-level enum).
    # Editable after creation (habits.edit_habit_frequency's sibling route),
    # which means a habit's historical check-ins move with it if its category
    # changes - see habitual/game.py's category-count docstring for why that's
    # an accepted, flagged tradeoff rather than a bug.
    category = db.Column(db.String(20), nullable=False, default="other", server_default="other")
    # "daily" (default) | "days" (specific weekdays) | "weekly" (X times/week).
    # frequency_days: 7-bit mask (bit i = weekday i scheduled, Mon=0..Sun=6,
    # matching date.weekday()) - only meaningful for "days". frequency_target:
    # 1-6 - only meaningful for "weekly". frequency_changed_on: set to the
    # local date of the most recent frequency edit, NULL if never edited -
    # every frequency-aware stat restarts counting from this date rather than
    # created_on once it's set (see habitual/frequency.py).
    frequency_type = db.Column(db.String(10), nullable=False, default="daily", server_default="daily")
    frequency_days = db.Column(db.Integer, nullable=True)
    frequency_target = db.Column(db.Integer, nullable=True)
    frequency_changed_on = db.Column(db.Date, nullable=True)

    checkins = db.relationship(
        "Checkin", backref="habit", cascade="all, delete-orphan", passive_deletes=False
    )
    freezes = db.relationship(
        "Freeze", backref="habit", cascade="all, delete-orphan", passive_deletes=False
    )
    point_transactions = db.relationship(
        "PointTransaction", backref="habit", cascade="all, delete-orphan", passive_deletes=False
    )
    # No cascade here on purpose - a room habit is a normal habit, and when
    # a member leaves, their own Habit is now archived in place (not
    # deleted) - see archived_at above and rooms._leave_room_as.
    room = db.relationship("Room", backref="habits")
    # Read-only, one-directional (no backref) - User has no "habits"
    # collection to keep in sync, so this can't conflict with anything on
    # that side or with account deletion's own explicit delete loop (which
    # deletes Habit rows directly, not through this relationship). Only
    # needed so the room feed can attribute an archived habit's past
    # check-ins to its owner without a surviving RoomMember row to read the
    # name off of (see rooms._feed_context).
    user = db.relationship("User", viewonly=True)

    @classmethod
    def active(cls):
        """Every query call site that means "this user's/room's *current*
        habits" (dashboard, streaks, success rates, analytics, room
        leaderboards/rankings/crowns, vouch eligibility...) should start
        here instead of bare `Habit.query`, so an archived habit (Phase 3:
        delete/leave now archives instead of deleting) never resurfaces as
        if it still existed. Deliberate exceptions that query Habit
        unfiltered - the room feed's history, badges.check_and_award's
        lifetime achievement check, and account deletion's hard-delete
        sweep - are commented at their own call sites."""
        return cls.query.filter(cls.archived_at.is_(None))


class Checkin(db.Model):
    __tablename__ = "checkins"
    __table_args__ = (db.UniqueConstraint("habit_id", "date", name="uq_checkin_habit_date"),)

    id = db.Column(db.Integer, primary_key=True)
    habit_id = db.Column(db.Integer, db.ForeignKey("habits.id"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )
    proof_note = db.Column(db.String(280), nullable=True)

    vouches = db.relationship(
        "Vouch", backref="checkin", cascade="all, delete-orphan", passive_deletes=False
    )


class Freeze(db.Model):
    __tablename__ = "freezes"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    habit_id = db.Column(db.Integer, db.ForeignKey("habits.id"), nullable=True, index=True)
    purchased_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )
    used_on = db.Column(db.Date, nullable=True)


class PointTransaction(db.Model):
    __tablename__ = "point_transactions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    habit_id = db.Column(db.Integer, db.ForeignKey("habits.id"), nullable=True, index=True)
    amount = db.Column(db.Integer, nullable=False)
    reason = db.Column(db.String(20), nullable=False)  # daily | milestone | crown | freeze_purchase
    date = db.Column(db.Date, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )


class Room(db.Model):
    __tablename__ = "rooms"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(60), nullable=False)
    emoji = db.Column(db.String(8), nullable=False)
    creator_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    duration_days = db.Column(db.Integer, nullable=False)
    # Always the creator's own local date at creation time (never server/UTC
    # time) - every member's final day is computed from this in their own
    # timezone, so the room has no single shared "today".
    start_date = db.Column(db.Date, nullable=False)
    invite_token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    # Short human-typeable alternative to the link - regenerated together
    # with invite_token so an old code/link pair is invalidated as a unit.
    join_code = db.Column(db.String(6), unique=True, nullable=False, index=True)
    # Same meaning as Habit's frequency_type/frequency_days/frequency_target -
    # set once by the creator and copied onto every member's Habit row at
    # join/create time. No frequency_changed_on here: room frequency is locked
    # after creation (no edit route), so there's nothing to re-base.
    frequency_type = db.Column(db.String(10), nullable=False, default="daily", server_default="daily")
    frequency_days = db.Column(db.Integer, nullable=True)
    frequency_target = db.Column(db.Integer, nullable=True)
    # Same copied-onto-every-member's-Habit idea as frequency_type above,
    # but NOT locked the same way: the creator can edit it any time via a
    # dedicated route (rooms.edit_room_category), which re-copies it onto
    # every CURRENT member's Habit.category in the same request. A new
    # joiner always gets whatever the room's category is at join time -
    # see rooms.create_room/join_room. Existing rooms default to "other".
    category = db.Column(db.String(20), nullable=False, default="other", server_default="other")
    # High-water mark for crown finalization - every date from start_date
    # through this one (inclusive) has already been decided for good
    # (crown awarded or not), so rooms.finalize_due_crowns never re-walks
    # it. NULL means nothing has been finalized yet. See that function's
    # docstring for why this makes finalization cost independent of room
    # age instead of re-scanning the whole history on every call.
    finalized_through = db.Column(db.Date, nullable=True)

    members = db.relationship(
        "RoomMember", backref="room", cascade="all, delete-orphan", passive_deletes=False
    )
    crowns = db.relationship(
        "RoomCrown", backref="room", cascade="all, delete-orphan", passive_deletes=False
    )


class RoomMember(db.Model):
    __tablename__ = "room_members"
    __table_args__ = (db.UniqueConstraint("room_id", "user_id", name="uq_room_member"),)

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    joined_on = db.Column(db.Date, nullable=False)

    user = db.relationship("User")


class Vouch(db.Model):
    __tablename__ = "vouches"
    __table_args__ = (db.UniqueConstraint("checkin_id", "user_id", name="uq_vouch_checkin_user"),)

    id = db.Column(db.Integer, primary_key=True)
    checkin_id = db.Column(db.Integer, db.ForeignKey("checkins.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    emoji = db.Column(db.String(8), nullable=False)  # ✅ or 🔥

    user = db.relationship("User")


class Badge(db.Model):
    __tablename__ = "badges"
    __table_args__ = (db.UniqueConstraint("user_id", "type", name="uq_badge_user_type"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    type = db.Column(db.String(30), nullable=False)
    earned_on = db.Column(db.Date, nullable=False)


class RoomCrown(db.Model):
    """One row per date a room's crown has been finalized - the permanent
    record backing the leaderboard's crown count and point history, created
    once by rooms.finalize_due_crowns() and never rewritten. checkin_id is
    nullable: if the winner later leaves the room (deleting their habit and
    its check-ins), this row survives as history with checkin_id cleared,
    rather than disappearing or dangling. user_id is nullable for the same
    reason, one level further: if the winner deletes their whole account
    (not just leaves this room), the row survives with the user reference
    cleared too, instead of a NOT NULL FK blocking the account delete."""

    __tablename__ = "room_crowns"
    __table_args__ = (db.UniqueConstraint("room_id", "date", name="uq_room_crown_room_date"),)

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    checkin_id = db.Column(db.Integer, db.ForeignKey("checkins.id"), nullable=True, index=True)

    user = db.relationship("User")


class EmailToken(db.Model):
    """A one-time link token - either `purpose="verify_email"` (confirms
    the user controls `target_email`, the first time or after an
    add/change) or `purpose="reset"` (forgot-password). Only a SHA-256
    digest is stored, not a slow password-style hash: unlike a password or
    the old recovery codes, this token is a fresh 256-bit random value
    (secrets.token_urlsafe), already far too high-entropy to brute-force
    offline, so a fast hash with a direct indexed lookup is both the
    standard approach for this kind of token and meaningfully cheaper per
    email sent. target_email freezes which address this specific token is
    for, so an older token can't verify a DIFFERENT (earlier) pending
    address if the user changed their mind in between. used_at (not a
    delete) keeps a permanent "already spent" record."""

    __tablename__ = "email_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    purpose = db.Column(db.String(20), nullable=False)
    target_email = db.Column(db.String(255), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)


class RateLimit(db.Model):
    """Generic rate limit/cooldown for anything with no logged-in user to
    key a lockout column off of - `key` is whatever identifies the
    requester for this scope (an IP address, an email address, ...). The
    account-keyed half of forgot-password's limiting lives on User
    (failed_forgot_attempts/forgot_locked_until) instead, mirroring
    login's/join's existing per-account pattern."""

    __tablename__ = "rate_limits"
    __table_args__ = (db.UniqueConstraint("key", "scope", name="uq_rate_limit_key_scope"),)

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(255), nullable=False)
    scope = db.Column(db.String(30), nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime(timezone=True), nullable=True)


class Colony(db.Model):
    """One planet per user (Phase 4a, "Colony core") - auto-created on a
    user's first GET /colony. `name` is user-editable from Phase 4b's
    planet editor (habitual.colony.edit_planet).

    `look` (Phase 4b) is the single source of truth for which world/
    atmosphere/ring/moons this colony displays - see habitual.game.
    LOOK_STARTER_VALUES/DEFAULT_LOOK. It's never NULL (a brand-new
    Colony row is never "mid-onboarding" with respect to its look, only
    the owning User's `avatar` can be - see User.avatar's comment).

    No buildings table: a building's level is DERIVED on read from
    lifetime check-in counts (habitual.game.level_for_checkins), not
    stored - there's no Build menu, no Energy spend on buildings, no
    construction timer in this design. A buildings table returns in
    Phase 5, when storm damage needs real per-building state to persist
    across page loads."""

    __tablename__ = "colonies"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, unique=True, index=True)
    name = db.Column(db.String(60), nullable=False)
    # Legacy, unused since Phase 4b - look["world"] is the single source
    # of truth for which world this colony shows (see the class
    # docstring). Nothing reads or writes this column any more; it's
    # kept only because dropping it is a separate migration of its own
    # (tracked in CLAUDE.md's Roadmap as cleanup, not done here).
    planet_type = db.Column(db.String(20), nullable=False, default="rust", server_default="rust")
    created_on = db.Column(db.Date, nullable=False)
    look = db.Column(
        db.JSON, nullable=False,
        default=lambda: {"world": "rust", "atmosphere": "steel", "ring": "none", "moons": "none"},
        server_default=db.text('\'{"world": "rust", "atmosphere": "steel", "ring": "none", "moons": "none"}\''),
    )

    user = db.relationship(
        "User", backref=db.backref("colony", uselist=False, cascade="all, delete-orphan", passive_deletes=False)
    )


class PushSubscription(db.Model):
    """One row per subscribed browser/device (Phase 10 - web push reminders),
    not per user - a user can hold several (phone + laptop). `endpoint` is
    globally unique per browser subscription, so POST /push/subscribe is an
    upsert keyed on it: a shared device re-subscribing under a different
    logged-in user REASSIGNS the row to that user rather than rejecting -
    see habitual.push.subscribe. Deletion is the only disable mechanism (no
    soft "enabled" flag) - a dead subscription has no history value worth
    keeping, unlike a habit or check-in."""

    __tablename__ = "push_subscriptions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    endpoint = db.Column(db.Text, nullable=False, unique=True)
    p256dh = db.Column(db.Text, nullable=False)
    auth = db.Column(db.Text, nullable=False)
    # Captured from the browser at subscribe time - informational only,
    # never drives scheduling (User.timezone is read-only for that - see
    # its own comment). Lets the settings panel show a neutral "this device
    # is in X, your account uses Y" note on a mismatch, nothing more.
    browser_timezone = db.Column(db.String(50), nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )
    # Stamped on every send ATTEMPT to this subscription, success or
    # failure - a health/debug signal only (e.g. a future cleanup job could
    # prune subscriptions untouched for months). Not a selection mechanism:
    # a reminder goes to every subscription a user holds, capped only by
    # the 10-per-user registration limit enforced at subscribe time.
    last_notified_at = db.Column(db.DateTime(timezone=True), nullable=True)


class ReminderLog(db.Model):
    """Idempotent, overlap-safe claim log for reminder sends (Phase 10) -
    exactly the UNIQUE-constraint-plus-commit-then-catch-IntegrityError
    pattern habitual.rooms.finalize_due_crowns already uses for the same
    "claim this unit of work, lock-free" problem.

    `kind` is a fixed SLOT NAME ("daily_reminder" for this entire phase),
    never the decided outcome - claiming the slot (insert + commit with
    `outcome` still NULL) must collide identically no matter what any
    concurrent run would go on to decide, or two overlapping runs could
    each land on a different outcome, neither colliding with the other,
    and both send. Only the run that wins the slot then calls
    decide_reminder and UPDATEs this same row's `outcome`/
    `habits_left_count` - an UPDATE on a row this run already exclusively
    owns has nothing left to conflict with. A future phase (e.g. a storm/
    supply-crate kind) adds its OWN slot name, independently tracked by
    the same unique key, without touching this phase's rows at all - that
    future-kinds extension point is the reason `kind` exists as a column
    rather than being implicit."""

    __tablename__ = "reminder_log"
    __table_args__ = (
        db.UniqueConstraint("user_id", "date", "kind", "channel", name="uq_reminder_log_user_date_kind_channel"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False)
    kind = db.Column(db.String(30), nullable=False)
    # NULL between the slot claim and decide_reminder actually running -
    # "streak_risk" / "nudge" / "none" after that (habitual.push.
    # reminder_payload builds content from this, never from a free-text
    # field - see CLAUDE.md's reminders privacy rule).
    outcome = db.Column(db.String(30), nullable=True)
    channel = db.Column(db.String(20), nullable=False, default="push", server_default="push")
    habits_left_count = db.Column(db.Integer, nullable=True)
    # How many subscriptions were actually attempted this send - a summary
    # metric for the settings panel/debugging, not a cap (there is no
    # per-device cap - see PushSubscription's comment).
    devices_notified = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(dt_timezone.utc)
    )
