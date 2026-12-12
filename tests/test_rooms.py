import json
import secrets
from datetime import date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

import habitual.points as points
import habitual.rooms as rooms_module
from habitual import game
from habitual.frequency import WEEKDAY_BIT
from habitual.habits import EMOJI_CHOICES
from habitual.models import Checkin, Habit, PointTransaction, Room, RoomCrown, RoomMember, User, Vouch
from habitual.points import week_start
from habitual.rooms import (
    JOIN_CODE_ALPHABET,
    JOIN_CODE_LENGTH,
    JOIN_CODE_MAX_FAILURES,
    MAX_ROOM_MEMBERS,
    _flame_size_class,
    finalize_due_crowns,
    generate_join_code,
    normalize_join_code,
    room_streak_value,
)
from habitual.utils.time import local_today

VALID_PASSWORD = "Sup3r$ecret"


def _create_user(db, username="aadhira", password=VALID_PASSWORD, timezone="Asia/Kolkata"):
    # avatar set (not the Phase 4b onboarding NULL sentinel) - this file
    # tests rooms/fleet behavior, not onboarding itself (see
    # tests/test_onboarding.py for that).
    user = User(name=username.title(), username=username, timezone=timezone, avatar=dict(game.DEFAULT_AVATAR))
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user


def _login(client, db, username="aadhira", timezone="Asia/Kolkata"):
    user = _create_user(db, username=username, timezone=timezone)
    client.post("/login", data={"username": username, "password": VALID_PASSWORD, "next": ""})
    return user


def _create_room(
    db, creator, title="Morning Run", emoji="🏃", duration_days=14, start_date=None,
    frequency_type="daily", frequency_days=None, frequency_target=None, category="other",
):
    start_date = start_date or date.today()
    room = Room(
        title=title, emoji=emoji, creator_id=creator.id, duration_days=duration_days,
        start_date=start_date, invite_token=secrets.token_urlsafe(16), join_code=generate_join_code(),
        frequency_type=frequency_type, frequency_days=frequency_days, frequency_target=frequency_target,
        category=category,
    )
    db.session.add(room)
    db.session.flush()
    db.session.add(RoomMember(room_id=room.id, user_id=creator.id, joined_on=start_date))
    db.session.add(Habit(
        user_id=creator.id, room_id=room.id, title=title, emoji=emoji, created_on=start_date,
        frequency_type=frequency_type, frequency_days=frequency_days, frequency_target=frequency_target,
        category=category,
    ))
    db.session.commit()
    return room


def _join_room_direct(db, room, user, joined_on=None):
    joined_on = joined_on or date.today()
    db.session.add(RoomMember(room_id=room.id, user_id=user.id, joined_on=joined_on))
    db.session.add(Habit(
        user_id=user.id, room_id=room.id, title=room.title, emoji=room.emoji, created_on=joined_on,
        frequency_type=room.frequency_type, frequency_days=room.frequency_days,
        frequency_target=room.frequency_target,
    ))
    db.session.commit()


def _local_time_to_utc(d, hour, minute, tz_name):
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=ZoneInfo(tz_name)).astimezone(dt_timezone.utc)


# -- create room --------------------------------------------------------------


def test_create_room_requires_login(client):
    response = client.post("/rooms", data={"title": "Run Club", "emoji": EMOJI_CHOICES[0], "duration_days": "14"})
    assert response.status_code == 302
    assert "/login" in response.location


def test_create_room_creates_membership_and_habit(client, db):
    user = _login(client, db)
    response = client.post("/rooms", data={"title": "Run Club", "emoji": EMOJI_CHOICES[0], "duration_days": "14"})
    assert response.status_code == 302

    room = Room.query.filter_by(title="Run Club").first()
    assert f"/rooms/{room.id}" in response.location
    assert room is not None
    assert room.creator_id == user.id
    assert room.duration_days == 14
    assert RoomMember.query.filter_by(room_id=room.id, user_id=user.id).count() == 1
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    assert habit is not None
    assert habit.title == "Run Club"
    assert habit.created_on == local_today(user)


def test_create_room_rejects_duration_outside_7_to_90(client, db):
    _login(client, db)
    response = client.post("/rooms", data={"title": "Run Club", "emoji": EMOJI_CHOICES[0], "duration_days": "5"})
    assert response.status_code == 400
    assert Room.query.count() == 0


def test_create_room_rejects_emoji_outside_picker(client, db):
    _login(client, db)
    response = client.post("/rooms", data={"title": "Run Club", "emoji": "💩", "duration_days": "14"})
    assert response.status_code == 400
    assert Room.query.count() == 0


def test_create_room_rejects_blank_title(client, db):
    _login(client, db)
    response = client.post("/rooms", data={"title": "   ", "emoji": EMOJI_CHOICES[0], "duration_days": "14"})
    assert response.status_code == 400
    assert Room.query.count() == 0


# -- join flow ----------------------------------------------------------------


def test_join_landing_shows_room_info_without_login(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, title="Run Club")

    response = client.get(f"/join/{room.invite_token}")
    assert response.status_code == 200
    assert b"Run Club" in response.data
    assert b"Log in" in response.data


def test_join_landing_shows_frequency_commitment_for_a_weekly_room(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, frequency_type="weekly", frequency_target=4)

    response = client.get(f"/join/{room.invite_token}")
    assert response.status_code == 200
    assert b"4x/week" in response.data


def test_join_landing_404_for_unknown_token(client, db):
    response = client.get("/join/not-a-real-token")
    assert response.status_code == 404


def test_join_room_requires_login(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)

    response = client.post(f"/join/{room.invite_token}")
    assert response.status_code == 302
    assert "/login" in response.location


def test_join_room_creates_membership_and_habit(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, title="Run Club")
    _login(client, db, username="joiner")

    response = client.post(f"/join/{room.invite_token}")
    assert response.status_code == 302
    assert f"/rooms/{room.id}" in response.location
    assert RoomMember.query.filter_by(room_id=room.id).count() == 2
    assert Habit.query.filter_by(room_id=room.id).count() == 2


def test_join_room_twice_is_a_no_op(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    _login(client, db, username="joiner")

    client.post(f"/join/{room.invite_token}")
    client.post(f"/join/{room.invite_token}")

    assert RoomMember.query.filter_by(room_id=room.id).count() == 2


def test_join_room_blocked_after_final_day_for_joiner(client, db):
    creator = _create_user(db, username="creator")
    today = date.today()
    room = _create_room(db, creator, duration_days=7, start_date=today - timedelta(days=10))
    _login(client, db, username="latecomer")

    response = client.post(f"/join/{room.invite_token}")
    assert response.status_code == 400
    assert RoomMember.query.filter_by(room_id=room.id).count() == 1


def test_join_landing_reflects_ended_state_for_a_logged_in_viewer(client, db):
    creator = _create_user(db, username="creator")
    today = date.today()
    room = _create_room(db, creator, duration_days=7, start_date=today - timedelta(days=10))
    _login(client, db, username="latecomer")

    response = client.get(f"/join/{room.invite_token}")
    assert response.status_code == 200
    assert b"already ended" in response.data


# -- frequency (Specific Days / Weekly) ---------------------------------------


def test_create_room_with_specific_days_frequency_copies_to_creators_habit(client, db):
    _login(client, db)
    today = date.today()
    mask = WEEKDAY_BIT[today.weekday()]
    response = client.post(
        "/rooms",
        data={
            "title": "Run Club", "emoji": EMOJI_CHOICES[0], "duration_days": "14",
            "frequency_type": "days", "frequency_days": str(mask),
        },
    )
    assert response.status_code == 302

    room = Room.query.filter_by(title="Run Club").first()
    assert room.frequency_type == "days"
    assert room.frequency_days == mask
    habit = Habit.query.filter_by(room_id=room.id).first()
    assert habit.frequency_type == "days"
    assert habit.frequency_days == mask


def test_create_room_with_weekly_frequency_copies_to_creators_habit(client, db):
    _login(client, db)
    response = client.post(
        "/rooms",
        data={
            "title": "Run Club", "emoji": EMOJI_CHOICES[0], "duration_days": "14",
            "frequency_type": "weekly", "frequency_target": "3",
        },
    )
    assert response.status_code == 302

    room = Room.query.filter_by(title="Run Club").first()
    assert room.frequency_type == "weekly"
    assert room.frequency_target == 3
    habit = Habit.query.filter_by(room_id=room.id).first()
    assert habit.frequency_type == "weekly"
    assert habit.frequency_target == 3


def test_join_room_copies_room_frequency_to_new_members_habit(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, frequency_type="weekly", frequency_target=4)
    _login(client, db, username="joiner")

    client.post(f"/join/{room.invite_token}")

    joiner_habit = Habit.query.filter_by(room_id=room.id).filter(Habit.user_id != creator.id).first()
    assert joiner_habit.frequency_type == "weekly"
    assert joiner_habit.frequency_target == 4


def test_room_crown_skipped_on_a_non_scheduled_day(db):
    # A Specific-Days room with today excluded from the mask - nobody was
    # asked to show up, so no crown race, no RoomCrown row, no bonus, even
    # with a (would-be) valid check-in on the books for yesterday.
    creator = _create_user(db, username="creator")
    today = date.today()
    tomorrow_only = WEEKDAY_BIT[(today + timedelta(days=1)).weekday()]
    room = _create_room(
        db, creator, start_date=today - timedelta(days=1),
        frequency_type="days", frequency_days=tomorrow_only,
    )
    habit = Habit.query.filter_by(room_id=room.id, user_id=creator.id).first()
    db.session.add(Checkin(habit_id=habit.id, date=today, proof_note="done it"))
    db.session.commit()

    finalize_due_crowns(room)

    assert RoomCrown.query.filter_by(room_id=room.id).count() == 0
    assert PointTransaction.query.filter_by(habit_id=habit.id, reason="crown").count() == 0


def test_weekly_room_streak_requires_every_member_to_hit_target_that_week(db):
    creator = _create_user(db, username="creator")
    joiner = _create_user(db, username="joiner")
    today = local_today(creator)
    this_week = week_start(today)
    last_week = this_week - timedelta(days=7)
    room = _create_room(db, creator, start_date=last_week, frequency_type="weekly", frequency_target=2)
    _join_room_direct(db, room, joiner, joined_on=last_week)

    creator_habit = Habit.query.filter_by(room_id=room.id, user_id=creator.id).first()
    joiner_habit = Habit.query.filter_by(room_id=room.id, user_id=joiner.id).first()

    # Last week: both members hit target (2). This week: the joiner falls
    # short (only 1), breaking the room streak for everyone.
    for d in (last_week, last_week + timedelta(days=1)):
        db.session.add(Checkin(habit_id=creator_habit.id, date=d))
        db.session.add(Checkin(habit_id=joiner_habit.id, date=d))
    db.session.add(Checkin(habit_id=creator_habit.id, date=this_week))
    db.session.add(Checkin(habit_id=creator_habit.id, date=this_week + timedelta(days=1)))
    db.session.add(Checkin(habit_id=joiner_habit.id, date=this_week))
    db.session.commit()

    members = [RoomMember.query.filter_by(room_id=room.id, user_id=creator.id).first(),
               RoomMember.query.filter_by(room_id=room.id, user_id=joiner.id).first()]
    assert room_streak_value(room, members) == 1  # last week only - this week isn't decided yet either way


def test_flame_size_grows_weekly_for_a_weekly_room():
    # A 2-WEEK streak is a much bigger real commitment than a 2-DAY one -
    # the flame must grow one size class per week for a Weekly room,
    # not get stuck at the smallest size for nearly two months.
    assert _flame_size_class(2, "day") == "text-xs"
    assert _flame_size_class(2, "week") == "text-base"
    assert _flame_size_class(0, "week") is None


# -- leave + ownership transfer -----------------------------------------------


def test_leave_room_archives_habit_and_removes_membership(client, db):
    """Phase 3: leaving archives the room habit in place rather than
    deleting it - a 2-member room so the room itself survives, isolating
    this from test_last_member_leaving_deletes_the_room below."""
    user = _login(client, db)
    room = _create_room(db, user)
    other = _create_user(db, username="other")
    _join_room_direct(db, room, other)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.post(f"/rooms/{room.id}/leave")
    assert response.status_code == 302
    stored = db.session.get(Habit, habit.id)
    assert stored is not None
    assert stored.archived_at is not None
    assert RoomMember.query.filter_by(room_id=room.id, user_id=user.id).count() == 0
    assert Habit.active().filter_by(id=habit.id).first() is None


def test_leave_room_requires_membership(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    _login(client, db, username="outsider")

    response = client.post(f"/rooms/{room.id}/leave")
    assert response.status_code == 404


def test_last_member_leaving_deletes_the_room(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    room_id = room.id

    client.post(f"/rooms/{room_id}/leave")
    assert db.session.get(Room, room_id) is None


def test_last_member_leaving_deletes_room_without_fk_error_and_keeps_points(client, db):
    """The schema-impact regression this migration exists for: by the time
    the LAST member leaves, there can already be an archived habit left
    behind by an EARLIER leaver, still pointing at this room_id and not
    loaded in this request's session. Deleting the room must not blow up
    on that dangling FK (habits.room_id is ON DELETE SET NULL precisely
    for this), and both archived habits' point_transactions must still
    count toward their own user's earned points."""
    creator = _login(client, db, username="creator")
    other = _create_user(db, username="other")
    room = _create_room(db, creator)
    _join_room_direct(db, room, other)
    room_id = room.id

    other_habit = Habit.query.filter_by(room_id=room_id, user_id=other.id).first()
    creator_habit = Habit.query.filter_by(room_id=room_id, user_id=creator.id).first()
    db.session.add(PointTransaction(
        user_id=other.id, habit_id=other_habit.id, amount=25, reason="daily", date=date.today(),
    ))
    db.session.add(PointTransaction(
        user_id=creator.id, habit_id=creator_habit.id, amount=15, reason="daily", date=date.today(),
    ))
    db.session.commit()
    other_habit_id, creator_habit_id = other_habit.id, creator_habit.id

    # `other` leaves first - room survives with just the creator, but now
    # carries one archived habit already pointing at it.
    rooms_module._leave_room_as(room, rooms_module._room_members(room), other)
    db.session.commit()
    assert db.session.get(Room, room_id) is not None

    # The creator leaving next is the last member - this is the delete
    # that must not raise an IntegrityError over `other`'s archived habit.
    response = client.post(f"/rooms/{room_id}/leave")
    assert response.status_code == 302
    assert db.session.get(Room, room_id) is None

    other_after = db.session.get(Habit, other_habit_id)
    creator_after = db.session.get(Habit, creator_habit_id)
    assert other_after is not None and other_after.archived_at is not None and other_after.room_id is None
    assert creator_after is not None and creator_after.archived_at is not None and creator_after.room_id is None

    assert points.earned_points(
        [pt.amount for pt in PointTransaction.query.filter_by(user_id=other.id)]
    ) == 25
    assert points.earned_points(
        [pt.amount for pt in PointTransaction.query.filter_by(user_id=creator.id)]
    ) == 15


def test_one_of_several_members_leaving_keeps_the_room(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    other = _create_user(db, username="other")
    _join_room_direct(db, room, other)

    client.post(f"/rooms/{room.id}/leave")
    assert db.session.get(Room, room.id) is not None
    assert RoomMember.query.filter_by(room_id=room.id).count() == 1


def test_creator_leaving_transfers_ownership_to_top_ranked_member(client, db):
    creator = _login(client, db, username="creator")
    room = _create_room(db, creator)
    other = _create_user(db, username="other")
    _join_room_direct(db, room, other)

    other_habit = Habit.query.filter_by(room_id=room.id, user_id=other.id).first()
    db.session.add(PointTransaction(
        user_id=other.id, habit_id=other_habit.id, amount=50, reason="daily", date=date.today(),
    ))
    db.session.commit()

    client.post(f"/rooms/{room.id}/leave")

    room_after = db.session.get(Room, room.id)
    assert room_after is not None
    assert room_after.creator_id == other.id


def test_leave_after_winning_a_crown_keeps_history_and_points(client, db):
    today = date.today()
    d0 = today - timedelta(days=5)
    winner = _login(client, db, username="winner")
    other = _create_user(db, username="other")
    room = _create_room(db, winner, duration_days=30, start_date=d0)
    _join_room_direct(db, room, other, joined_on=d0)

    winner_habit = Habit.query.filter_by(room_id=room.id, user_id=winner.id).first()
    other_habit = Habit.query.filter_by(room_id=room.id, user_id=other.id).first()

    winner_checkin = Checkin(
        habit_id=winner_habit.id, date=d0, proof_note="early bird",
        created_at=datetime(d0.year, d0.month, d0.day, 6, 0, tzinfo=dt_timezone.utc),
    )
    other_checkin = Checkin(
        habit_id=other_habit.id, date=d0, proof_note="late riser",
        created_at=datetime(d0.year, d0.month, d0.day, 10, 0, tzinfo=dt_timezone.utc),
    )
    db.session.add_all([winner_checkin, other_checkin])
    db.session.commit()

    finalize_due_crowns(room)

    crown = RoomCrown.query.filter_by(room_id=room.id, date=d0).first()
    assert crown is not None
    assert crown.user_id == winner.id
    assert crown.checkin_id == winner_checkin.id
    assert PointTransaction.query.filter_by(habit_id=winner_habit.id, reason="crown").count() == 1

    response = client.post(f"/rooms/{room.id}/leave")
    assert response.status_code == 302

    # Phase 3: the habit is archived, not deleted - its whole ledger
    # (including the crown's +2) survives, so earned points are unaffected.
    stored = db.session.get(Habit, winner_habit.id)
    assert stored is not None
    assert stored.archived_at is not None
    assert PointTransaction.query.filter_by(habit_id=winner_habit.id, reason="crown").count() == 1

    # The crown row is untouched - archiving doesn't delete the check-in it
    # points to, so there's nothing to null (unlike the old hard-delete).
    crown_after = db.session.get(RoomCrown, crown.id)
    assert crown_after is not None
    assert crown_after.user_id == winner.id
    assert crown_after.checkin_id == winner_checkin.id


# -- regenerate invite ---------------------------------------------------------


def test_regenerate_invite_changes_the_token(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    old_token = room.invite_token

    client.post(f"/rooms/{room.id}/regenerate-invite")

    room_after = db.session.get(Room, room.id)
    assert room_after.invite_token != old_token


def test_regenerate_invite_requires_creator(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    old_token = room.invite_token
    member = _login(client, db, username="member")
    _join_room_direct(db, room, member)

    response = client.post(f"/rooms/{room.id}/regenerate-invite")
    assert response.status_code == 404
    assert db.session.get(Room, room.id).invite_token == old_token


# -- edit room category --------------------------------------------------------


def test_edit_room_category_creator_can_change_it(client, db):
    user = _login(client, db)
    room = _create_room(db, user, category="fitness")

    response = client.post(f"/rooms/{room.id}/category", data={"category": "study"})
    assert response.status_code == 302

    room_after = db.session.get(Room, room.id)
    assert room_after.category == "study"


def test_edit_room_category_requires_creator(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, category="fitness")
    member = _login(client, db, username="member")
    _join_room_direct(db, room, member)

    response = client.post(f"/rooms/{room.id}/category", data={"category": "study"})
    assert response.status_code == 404
    assert db.session.get(Room, room.id).category == "fitness"


def test_edit_room_category_propagates_to_every_current_members_habit(client, db):
    creator = _login(client, db, username="creator")
    room = _create_room(db, creator, category="fitness")
    member = _create_user(db, username="member")
    _join_room_direct(db, room, member)

    client.post(f"/rooms/{room.id}/category", data={"category": "study"})

    creator_habit = Habit.query.filter_by(room_id=room.id, user_id=creator.id).first()
    member_habit = Habit.query.filter_by(room_id=room.id, user_id=member.id).first()
    assert creator_habit.category == "study"
    assert member_habit.category == "study"


def test_join_room_copies_the_rooms_current_category(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, category="fitness")
    room.category = "study"  # changed after creation, before the new member joins
    db.session.commit()

    _login(client, db, username="joiner")
    client.post(f"/join/{room.invite_token}")

    joiner_habit = Habit.query.filter_by(room_id=room.id).filter(Habit.user_id != creator.id).first()
    assert joiner_habit.category == "study"


# -- owner report: category picker/edit control were missing from the UI --
# (the backend above already worked - rooms.edit_room_category, join_room's
# category copy, and create_room's category=form.category.data were all
# correct; this is the fix for the UI never offering a way to reach any of
# it)


def test_create_room_form_accepts_a_category_and_sets_it_on_creators_habit(client, db):
    user = _login(client, db)
    response = client.post(
        "/rooms", data={"title": "Run Club", "emoji": EMOJI_CHOICES[0], "duration_days": "14", "category": "fitness"},
    )
    assert response.status_code == 302

    room = Room.query.filter_by(title="Run Club").first()
    assert room.category == "fitness"
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    assert habit.category == "fitness"


def test_dashboard_create_fleet_modal_has_a_category_picker(client, db):
    _login(client, db)
    response = client.get("/dashboard").get_data(as_text=True)

    # The picker lives inside the "New fleet" modal's own form, posting to
    # rooms.create_room - this help text is specific to that form (the
    # create-habit modal's own picker says "this habit", not "this
    # fleet"), so it alone proves the fleet form has a working picker.
    assert 'action="/rooms"' in response
    assert "Category decides which colony building this fleet" in response
    for category in ("Fitness", "Study", "Sleep", "Water", "Food", "Mind", "Other"):
        assert category in response


def test_room_page_shows_edit_category_control_to_the_creator(client, db):
    user = _login(client, db)
    room = _create_room(db, user, category="fitness")

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)

    assert "Edit category" in response
    assert f'action="/rooms/{room.id}/category"' in response


def test_room_page_hides_edit_category_control_from_a_non_creator(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, category="fitness")
    member = _login(client, db, username="member")
    _join_room_direct(db, room, member)

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)

    assert "Edit category" not in response
    assert f'action="/rooms/{room.id}/category"' not in response
    # Read-only instead - the category is still visible, just not editable.
    assert "Fitness" in response


def test_room_page_shows_the_category_icon_for_everyone(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator, category="fitness")
    member = _login(client, db, username="member")
    _join_room_direct(db, room, member)

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)

    assert "icon_defense_tower.png" in response  # fitness -> Defense Tower


def test_fleet_list_card_shows_the_category_icon(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Squad Run", category="fitness")

    response = client.get("/rooms").get_data(as_text=True)

    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 2000]
    assert "icon_defense_tower.png" in card_html  # fitness -> Defense Tower


# -- crown finalization: lazy, idempotent, per-member local dates -----------


def test_crown_is_fair_across_timezones(client, db):
    # IST checks in at 9am IST (their local morning) - EST checks in at
    # 7am EST (earlier in their own day). IST's UTC instant is actually
    # earlier (IST is UTC+5:30 vs EST's UTC-5), so a naive UTC-timestamp
    # comparison would wrongly crown the IST member - the crown must go to
    # EST, the one who was genuinely earlier in their own day.
    ist_user = _create_user(db, username="ist_user", timezone="Asia/Kolkata")
    est_user = _create_user(db, username="est_user", timezone="America/New_York")
    d0 = date.today() - timedelta(days=5)
    room = _create_room(db, ist_user, duration_days=30, start_date=d0)
    _join_room_direct(db, room, est_user, joined_on=d0)

    ist_habit = Habit.query.filter_by(room_id=room.id, user_id=ist_user.id).first()
    est_habit = Habit.query.filter_by(room_id=room.id, user_id=est_user.id).first()

    db.session.add(Checkin(
        habit_id=ist_habit.id, date=d0, proof_note="ran 5k",
        created_at=_local_time_to_utc(d0, 9, 0, "Asia/Kolkata"),
    ))
    db.session.add(Checkin(
        habit_id=est_habit.id, date=d0, proof_note="morning run",
        created_at=_local_time_to_utc(d0, 7, 0, "America/New_York"),
    ))
    db.session.commit()

    finalize_due_crowns(room)

    crown = RoomCrown.query.filter_by(room_id=room.id, date=d0).first()
    assert crown is not None
    assert crown.user_id == est_user.id


def test_crown_not_finalized_for_a_date_until_every_members_day_has_ended(client, db):
    user_a = _login(client, db, username="a")
    user_b = _create_user(db, username="b")
    today = local_today(user_a)
    room = _create_room(db, user_a, duration_days=30, start_date=today)
    _join_room_direct(db, room, user_b, joined_on=today)

    habit_a = Habit.query.filter_by(room_id=room.id, user_id=user_a.id).first()
    db.session.add(Checkin(
        habit_id=habit_a.id, date=today, proof_note="done", created_at=datetime.now(dt_timezone.utc),
    ))
    db.session.commit()

    finalize_due_crowns(room)

    # Today is never closed - neither member's local day has ended yet.
    assert RoomCrown.query.filter_by(room_id=room.id, date=today).count() == 0


def test_finalize_due_crowns_twice_awards_only_once(client, db):
    today = date.today()
    d0 = today - timedelta(days=3)
    user = _login(client, db, username="solo_winner")
    room = _create_room(db, user, duration_days=30, start_date=d0)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    db.session.add(Checkin(
        habit_id=habit.id, date=d0, proof_note="valid note",
        created_at=datetime(d0.year, d0.month, d0.day, 8, 0, tzinfo=dt_timezone.utc),
    ))
    db.session.commit()

    finalize_due_crowns(room)
    finalize_due_crowns(room)

    assert RoomCrown.query.filter_by(room_id=room.id, date=d0).count() == 1
    assert PointTransaction.query.filter_by(habit_id=habit.id, reason="crown").count() == 1


def test_crown_skips_checkins_without_a_valid_proof_note(client, db):
    today = date.today()
    d0 = today - timedelta(days=3)
    short_note_user = _login(client, db, username="short_note")
    good_note_user = _create_user(db, username="good_note")
    room = _create_room(db, short_note_user, duration_days=30, start_date=d0)
    _join_room_direct(db, room, good_note_user, joined_on=d0)

    short_habit = Habit.query.filter_by(room_id=room.id, user_id=short_note_user.id).first()
    good_habit = Habit.query.filter_by(room_id=room.id, user_id=good_note_user.id).first()

    # Checks in first (earliest local time) but the note is too short to
    # count - the crown must skip it even though it'd otherwise win.
    db.session.add(Checkin(
        habit_id=short_habit.id, date=d0, proof_note="ok",
        created_at=datetime(d0.year, d0.month, d0.day, 5, 0, tzinfo=dt_timezone.utc),
    ))
    db.session.add(Checkin(
        habit_id=good_habit.id, date=d0, proof_note="ran a full 5k today",
        created_at=datetime(d0.year, d0.month, d0.day, 9, 0, tzinfo=dt_timezone.utc),
    ))
    db.session.commit()

    finalize_due_crowns(room)

    crown = RoomCrown.query.filter_by(room_id=room.id, date=d0).first()
    assert crown is not None
    assert crown.user_id == good_note_user.id


def test_crown_finalization_ignores_members_who_joined_after_the_date(client, db):
    d0 = date.today() - timedelta(days=5)
    early_user = _login(client, db, username="early")
    room = _create_room(db, early_user, duration_days=30, start_date=d0)
    early_habit = Habit.query.filter_by(room_id=room.id, user_id=early_user.id).first()

    db.session.add(Checkin(
        habit_id=early_habit.id, date=d0, proof_note="first day done",
        created_at=datetime(d0.year, d0.month, d0.day, 8, 0, tzinfo=dt_timezone.utc),
    ))
    db.session.commit()

    # Joins the room two days later - must not be considered for, or block
    # finalizing, a crown on a date before they existed in the room.
    latecomer = _create_user(db, username="latecomer")
    _join_room_direct(db, room, latecomer, joined_on=d0 + timedelta(days=2))

    finalize_due_crowns(room)

    crown = RoomCrown.query.filter_by(room_id=room.id, date=d0).first()
    assert crown is not None
    assert crown.user_id == early_user.id


def test_finalize_due_crowns_advances_finalized_through_past_a_crownless_date(client, db):
    # Nobody checked in at all - every closed date (up through yesterday)
    # has no winner, so the old RoomCrown-only dedup had no record of any of
    # them ever being decided and would re-walk the whole range on every
    # single call forever. finalized_through must move past all of them
    # anyway.
    user = _login(client, db, username="nobody_checked_in")
    today = local_today(user)
    d0 = today - timedelta(days=3)
    room = _create_room(db, user, duration_days=30, start_date=d0)

    finalize_due_crowns(room)

    assert db.session.get(Room, room.id).finalized_through == today - timedelta(days=1)
    assert RoomCrown.query.filter_by(room_id=room.id).count() == 0


def test_finalize_due_crowns_never_reexamines_an_already_decided_date(client, db, monkeypatch):
    user = _login(client, db, username="decided_once")
    today = local_today(user)
    d0 = today - timedelta(days=3)
    room = _create_room(db, user, duration_days=30, start_date=d0)

    finalize_due_crowns(room)
    horizon = today - timedelta(days=1)
    assert db.session.get(Room, room.id).finalized_through == horizon

    calls = []
    original_date_closed = rooms_module._date_closed
    monkeypatch.setattr(
        rooms_module, "_date_closed",
        lambda room, members, d: (calls.append(d), original_date_closed(room, members, d))[1],
    )
    finalize_due_crowns(room)

    assert calls == []  # nothing from start_date..horizon was re-examined


def test_late_joiner_does_not_reopen_already_finalized_dates(client, db):
    today = date.today()
    d0 = today - timedelta(days=5)
    early_user = _login(client, db, username="early_finalizer")
    room = _create_room(db, early_user, duration_days=30, start_date=d0)
    early_habit = Habit.query.filter_by(room_id=room.id, user_id=early_user.id).first()
    db.session.add(Checkin(
        habit_id=early_habit.id, date=d0, proof_note="day one done",
        created_at=datetime(d0.year, d0.month, d0.day, 8, 0, tzinfo=dt_timezone.utc),
    ))
    db.session.commit()

    finalize_due_crowns(room)
    finalized_after_first = db.session.get(Room, room.id).finalized_through
    assert finalized_after_first is not None and finalized_after_first >= d0
    crown_before = RoomCrown.query.filter_by(room_id=room.id, date=d0).first()
    assert crown_before.user_id == early_user.id

    # A new member joins today, long after d0 was already decided - must
    # neither block further finalization nor reopen/reassign d0's crown.
    latecomer = _create_user(db, username="latecomer_after_finalize")
    _join_room_direct(db, room, latecomer, joined_on=today)

    finalize_due_crowns(room)

    room_after = db.session.get(Room, room.id)
    assert room_after.finalized_through >= finalized_after_first
    crown_after = RoomCrown.query.filter_by(room_id=room.id, date=d0).first()
    assert crown_after.user_id == early_user.id


def test_finalize_due_crowns_handles_a_long_backlog_in_a_bounded_number_of_queries(client, db, count_queries):
    # Regression test for the perf fix: finalize_due_crowns used to commit
    # once PER DATE, and SQLAlchemy's default expire_on_commit meant every
    # commit threw away the room/members/habits objects the loop was
    # holding, forcing a fresh reload on the very next date - a real
    # 34-day-stale room measured ~340 queries/28s from this alone. The fix
    # batches commits (_FINALIZE_BATCH_SIZE) instead of committing per
    # date - this test proves that changed nothing about WHAT gets
    # decided (same crown/point/badge outcome a correct day-by-day walk
    # would produce) and only changed HOW MANY round trips it costs.
    BACKLOG_DAYS = 120  # > 2x _FINALIZE_BATCH_SIZE, so this exercises more than one batch
    user = _login(client, db, username="long_backlog_winner")
    today = local_today(user)
    d0 = today - timedelta(days=BACKLOG_DAYS)
    room = _create_room(db, user, duration_days=BACKLOG_DAYS + 30, start_date=d0)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    # One valid-proof check-in every single day of the backlog - solo
    # member, so every closed day has exactly one (winning) candidate.
    for n in range(BACKLOG_DAYS):
        day = d0 + timedelta(days=n)
        db.session.add(Checkin(
            habit_id=habit.id, date=day, proof_note="logged today's run",
            created_at=datetime(day.year, day.month, day.day, 8, 0, tzinfo=dt_timezone.utc),
        ))
    db.session.commit()

    with count_queries() as queries:
        finalize_due_crowns(room)
    first_call_queries = queries()

    horizon = today - timedelta(days=1)
    room_after = db.session.get(Room, room.id)
    assert room_after.finalized_through == horizon

    # Every one of the BACKLOG_DAYS closed dates got its crown and its
    # point bonus - nothing skipped, nothing double-awarded, no
    # suppression (this habit was never archived-and-recreated).
    crowns = RoomCrown.query.filter_by(room_id=room.id).all()
    assert len(crowns) == BACKLOG_DAYS
    assert {c.date for c in crowns} == {d0 + timedelta(days=n) for n in range(BACKLOG_DAYS)}
    assert all(c.user_id == user.id for c in crowns)
    crown_transactions = PointTransaction.query.filter_by(habit_id=habit.id, reason="crown").all()
    assert len(crown_transactions) == BACKLOG_DAYS
    assert sum(t.amount for t in crown_transactions) == BACKLOG_DAYS * points.CROWN_BONUS

    # 120 crowns clears the crown_collector threshold (10) - proves badge
    # awarding survived being batched (once per distinct winner, not once
    # per date - see finalize_due_crowns' docstring) rather than silently
    # dropped.
    from habitual.models import Badge
    from habitual.badges import CROWN_COLLECTOR
    assert Badge.query.filter_by(user_id=user.id, type=CROWN_COLLECTOR).count() == 1

    # Bounded, not just "fewer than before". Two real rows (a RoomCrown +
    # a PointTransaction) per won date is an inherent floor - no amount
    # of batching avoids those BACKLOG_DAYS*2 inserts - so the budget is
    # that floor plus a small constant margin for setup, batch-boundary
    # reloads (ceil(BACKLOG_DAYS / _FINALIZE_BATCH_SIZE) of those, not
    # one per date) and badge bookkeeping. The old per-date-commit code
    # measured roughly 10x this (a full room/members/habits/checkins/
    # freezes/point_transactions reload after every single date's
    # commit) - this budget would reject that by a wide margin while
    # still tolerating real, bounded, non-backlog-scaling overhead.
    budget = BACKLOG_DAYS * 2 + 50
    assert first_call_queries <= budget, (
        f"{first_call_queries} queries for a {BACKLOG_DAYS}-day backlog exceeds the {budget}-query "
        "budget (2 rows/date + a small constant) - finalize_due_crowns looks like it's reloading "
        "objects per date again instead of per batch"
    )

    # Idempotency survives batching too - calling it again decides nothing
    # new and re-awards nothing (same contract as test_finalize_due_
    # crowns_twice_awards_only_once above, at backlog scale).
    with count_queries() as second_call_queries:
        finalize_due_crowns(room)
    assert RoomCrown.query.filter_by(room_id=room.id).count() == BACKLOG_DAYS
    assert PointTransaction.query.filter_by(habit_id=habit.id, reason="crown").count() == BACKLOG_DAYS
    assert Badge.query.filter_by(user_id=user.id, type=CROWN_COLLECTOR).count() == 1
    # Nothing left to decide - members/habits_by_user get their one fetch
    # (this call passes neither in, same as every page-load caller that
    # doesn't already have them), then the loop's first iteration finds
    # cursor > horizon and exits immediately, with no per-date cost at all.
    assert second_call_queries() <= 10


# -- room page -----------------------------------------------------------------


def test_room_detail_requires_membership(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    _login(client, db, username="outsider")

    response = client.get(f"/rooms/{room.id}")
    assert response.status_code == 404


def test_room_detail_renders_for_a_member(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Run Club")

    response = client.get(f"/rooms/{room.id}")
    assert response.status_code == 200
    assert b"Run Club" in response.data
    assert b"Leaderboard" in response.data
    assert b'id="my-room-panel"' in response.data


def test_room_detail_shows_health_and_streak(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    client.post(f"/habits/{habit.id}/checkin", data={"room_view": "1"})

    response = client.get(f"/rooms/{room.id}")
    assert b'id="room-health"' in response.data
    assert b"100%" in response.data  # the only member, checked in today


def test_room_leaderboard_orders_by_points_desc(client, db):
    leader = _login(client, db, username="leader")
    room = _create_room(db, leader)
    trailing = _create_user(db, username="trailing")
    _join_room_direct(db, room, trailing)

    leader_habit = Habit.query.filter_by(room_id=room.id, user_id=leader.id).first()
    db.session.add(PointTransaction(user_id=leader.id, habit_id=leader_habit.id, amount=50, reason="daily", date=date.today()))
    db.session.commit()

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)
    # "Leader" is also a substring of the "Leaderboard" heading above it - skip past it.
    after_heading = response.index("Leaderboard") + len("Leaderboard")
    assert response.index("Leader", after_heading) < response.index("Trailing", after_heading)


def test_room_leaderboard_rows_have_stable_flip_ids(client, db):
    user = _login(client, db)
    room = _create_room(db, user)

    response = client.get(f"/rooms/{room.id}")
    assert f'data-flip-id="leaderboard-row-{user.id}"'.encode() in response.data


def test_room_leaderboard_shows_flat_rank_order_for_top_three(client, db):
    # Group 5: the podium/stair-step top-3 treatment is gone - WebFleet.dc.html/
    # PhoneFleet.dc.html show one flat ranked list, no special-casing for
    # the top 3.
    leader = _login(client, db, username="leader")
    room = _create_room(db, leader)
    second = _create_user(db, username="second")
    third = _create_user(db, username="third")
    _join_room_direct(db, room, second)
    _join_room_direct(db, room, third)

    habits = {u.username: Habit.query.filter_by(room_id=room.id, user_id=u.id).first() for u in (leader, second, third)}
    today = date.today()
    for username, amount in {"leader": 100, "second": 70, "third": 50}.items():
        db.session.add(PointTransaction(user_id=habits[username].user_id, habit_id=habits[username].id, amount=amount, reason="daily", date=today))
    db.session.commit()

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)
    # "Leader" is also a substring of the "Leaderboard" heading above it - skip past it.
    after_heading = response.index("Leaderboard") + len("Leaderboard")
    leader_idx = response.index("Leader", after_heading)
    second_idx = response.index("Second", after_heading)
    third_idx = response.index("Third", after_heading)
    assert leader_idx < second_idx < third_idx


def test_room_leaderboard_crown_marks_todays_holder_not_the_points_leader(client, db):
    leader = _login(client, db, username="leader", timezone="UTC")
    # local_today(leader), not date.today() - the app's crown/leaderboard
    # logic computes "today" per room member via local_today (UTC here,
    # matching both fixture users), never the test RUNNER's own system
    # timezone. date.today() on a machine whose system TZ is ahead of UTC
    # (e.g. IST, UTC+5:30) silently returns tomorrow's date for roughly
    # the first 5.5 hours of every UTC day - which made this fixture's
    # "today" disagree with the app's "today" and fail with no real bug
    # behind it. Use the same definition the app uses instead of hoping
    # the test happens to run outside that window. This has to be computed
    # BEFORE creating the room/membership below too: _create_room's and
    # _join_room_direct's own date.today() defaults (start_date/joined_on)
    # hit the exact same mismatch - rooms._crown_candidates skips any
    # member whose joined_on is after the date being judged, so a
    # system-local "tomorrow" joined_on silently excludes the challenger
    # from today's crown race.
    today = local_today(leader)
    room = _create_room(db, leader, start_date=today)
    challenger = _create_user(db, username="challenger", timezone="UTC")
    _join_room_direct(db, room, challenger, joined_on=today)

    leader_habit = Habit.query.filter_by(room_id=room.id, user_id=leader.id).first()
    challenger_habit = Habit.query.filter_by(room_id=room.id, user_id=challenger.id).first()
    # Leader has way more points (all-time) but hasn't checked in today -
    # challenger is the only one racing for today's crown.
    db.session.add(PointTransaction(user_id=leader.id, habit_id=leader_habit.id, amount=200, reason="daily", date=today - timedelta(days=1)))
    db.session.add(Checkin(habit_id=challenger_habit.id, date=today, proof_note="did the thing"))
    db.session.commit()

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)
    # "Leader" is also a substring of the "Leaderboard" heading above it - skip past it.
    after_heading = response.index("Leaderboard") + len("Leaderboard")
    leader_idx = response.index("Leader", after_heading)
    challenger_idx = response.index("Challenger", after_heading)
    leader_block = response[leader_idx - 400 : leader_idx + 100]
    challenger_block = response[challenger_idx - 400 : challenger_idx + 100]
    assert "👑" not in leader_block
    assert "👑" in challenger_block


def test_room_leaderboard_context_computes_gap_behind_the_rank_above(client, db):
    # Group 5 dropped the "N pts behind #rank" text from the leaderboard
    # row display (neither mock shows it, and it's not in the explicit
    # "keep every existing feature" list) - the computation itself is
    # still exercised here directly, off _leaderboard_context, rather
    # than through rendered HTML that no longer contains it.
    leader = _login(client, db, username="leader")
    room = _create_room(db, leader)
    for name in ("second", "third", "fourth"):
        _join_room_direct(db, room, _create_user(db, username=name))

    habits = {u.username: Habit.query.filter_by(room_id=room.id, user_id=u.id).first() for u in User.query.all()}
    today = date.today()
    amounts = {"leader": 100, "second": 70, "third": 50, "fourth": 20}
    for username, amount in amounts.items():
        db.session.add(PointTransaction(user_id=habits[username].user_id, habit_id=habits[username].id, amount=amount, reason="daily", date=today))
    db.session.commit()

    members = rooms_module._room_members(room)
    habits_by_user = rooms_module._room_member_habits(room, members)
    entries = rooms_module._leaderboard_context(room, members, leader, habits_by_user)
    by_username = {e["user"].username: e for e in entries}
    assert by_username["fourth"]["gap_to_above"] == 30  # fourth (20) vs third (50)


def test_room_leaderboard_context_computes_rank_movement_since_yesterday(client, db):
    # Group 5 dropped the ▲▼ rank-movement display from the leaderboard
    # row (see test_room_leaderboard_context_computes_gap_behind_the_rank_above
    # above for why) - the computation itself is still exercised here
    # directly.
    leader = _login(client, db, username="leader", timezone="UTC")
    # local_today(leader), not date.today() - see the identical comment in
    # test_room_leaderboard_crown_marks_todays_holder_not_the_points_leader
    # above for why: the app's rank-movement computation is anchored on
    # each room member's own local_today (UTC here), never the test
    # runner's system timezone.
    anchor_today = local_today(leader)
    room = _create_room(db, leader, start_date=anchor_today - timedelta(days=5))
    challenger = _create_user(db, username="challenger", timezone="UTC")
    _join_room_direct(db, room, challenger, joined_on=anchor_today - timedelta(days=5))

    leader_habit = Habit.query.filter_by(room_id=room.id, user_id=leader.id).first()
    challenger_habit = Habit.query.filter_by(room_id=room.id, user_id=challenger.id).first()
    yesterday = anchor_today - timedelta(days=1)
    today = anchor_today
    # Yesterday: leader (50) ahead of challenger (0). Today: a fresh 60 for
    # the challenger vaults them into 1st, dropping the leader to 2nd.
    db.session.add(PointTransaction(user_id=leader.id, habit_id=leader_habit.id, amount=50, reason="daily", date=yesterday))
    db.session.add(PointTransaction(user_id=challenger.id, habit_id=challenger_habit.id, amount=60, reason="daily", date=today))
    db.session.commit()

    members = rooms_module._room_members(room)
    habits_by_user = rooms_module._room_member_habits(room, members)
    entries = rooms_module._leaderboard_context(room, members, leader, habits_by_user)
    by_username = {e["user"].username: e for e in entries}
    assert by_username["leader"]["movement"] == -1
    assert by_username["challenger"]["movement"] == 1


def test_room_leaderboard_own_row_links_to_my_stats_others_dont(client, db):
    viewer = _login(client, db, username="viewer")
    room = _create_room(db, viewer)
    other = _create_user(db, username="other")
    _join_room_direct(db, room, other)

    viewer_habit = Habit.query.filter_by(room_id=room.id, user_id=viewer.id).first()
    other_habit = Habit.query.filter_by(room_id=room.id, user_id=other.id).first()

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)
    assert f'href="/habits/{viewer_habit.id}"' in response
    assert f'href="/habits/{other_habit.id}"' not in response


def test_room_feed_shows_provisional_crown_badge(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    client.post(f"/habits/{habit.id}/checkin", data={"proof_note": "ran 5k", "room_view": "1"})

    response = client.get(f"/rooms/{room.id}")
    assert "👑".encode() in response.data


def test_room_page_check_in_returns_live_update_partial(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.post(f"/habits/{habit.id}/checkin", data={"room_view": "1"})
    assert response.status_code == 200
    html = response.data.decode()
    assert 'id="my-room-panel"' in html
    assert 'id="leaderboard-list" hx-swap-oob="true"' in html
    assert 'id="room-health" hx-swap-oob="true"' in html
    assert "habit-card-" not in html  # the dashboard-shaped fragment never leaks into the room-page response


def test_room_page_undo_on_an_active_room_habit_removes_vouches_and_crown(client, db):
    # Regression test: undo on a room habit silently did nothing in the
    # browser right after a check-in made on the same page load, because the
    # undo button lives inside a <template x-teleport="body"> popover - htmx
    # only processes the subtree it just swapped in, so it never saw the
    # clone Alpine teleports into <body> afterwards, and the button's
    # hx-delete was never wired up (fixed in base.html's htmx:afterSettle
    # handler). This test covers the route itself: an active (non-ended)
    # room, a real check-in, a vouch on it, and the daily crown all in play.
    owner = _login(client, db, username="owner")
    room = _create_room(db, owner)
    owner_habit = Habit.query.filter_by(room_id=room.id, user_id=owner.id).first()

    voucher = _create_user(db, username="voucher")
    _join_room_direct(db, room, voucher)

    checkin_resp = client.post(
        f"/habits/{owner_habit.id}/checkin", data={"proof_note": "ran 5k", "room_view": "1"}
    )
    assert checkin_resp.status_code == 200
    checkin = Checkin.query.filter_by(habit_id=owner_habit.id).first()
    assert checkin is not None

    db.session.add(Vouch(checkin_id=checkin.id, user_id=voucher.id, emoji="✅"))
    db.session.commit()

    # Not yet finalized (today isn't closed for anyone), but provisionally
    # held by the owner - the leaderboard shows a crown badge. (Not a bare
    # "👑" search: the check-in popover's own static copy ("...your shot at
    # today's crown 👑") always contains that emoji regardless of state.)
    assert b"Holding today" in client.get(f"/rooms/{room.id}").data

    response = client.delete(f"/habits/{owner_habit.id}/checkin", data={"room_view": "1"})
    assert response.status_code == 200
    html = response.data.decode()
    # Same room-shaped OOB bundle as a live check-in response - every panel
    # that could be stale after an undo, never the dashboard-shaped partial.
    assert 'id="my-room-panel"' in html
    assert 'id="leaderboard-list" hx-swap-oob="true"' in html
    assert 'id="room-health" hx-swap-oob="true"' in html
    assert 'id="room-streak-stat" hx-swap-oob="true"' in html
    assert 'id="room-feed" hx-swap-oob="true"' in html
    assert "habit-card-" not in html

    assert Checkin.query.filter_by(habit_id=owner_habit.id).count() == 0
    assert PointTransaction.query.filter_by(habit_id=owner_habit.id).count() == 0
    assert Vouch.query.filter_by(checkin_id=checkin.id).count() == 0  # cascaded away with the checkin

    # No check-in left today, so nobody provisionally holds the crown.
    assert b"Holding today" not in client.get(f"/rooms/{room.id}").data


def test_dashboard_check_in_still_returns_dashboard_shaped_partial_for_a_room_habit(client, db):
    # The SAME habit's dashboard room-card checks in through the same route
    # without the room_view flag - it must get the normal dashboard partial,
    # not the room page's.
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.post(f"/habits/{habit.id}/checkin")
    assert response.status_code == 200
    html = response.data.decode()
    assert f'id="habit-card-{habit.id}"' in html
    assert 'id="my-room-panel"' not in html


def test_room_habits_own_detail_page_check_in_returns_its_own_panel(client, db):
    # A room habit's own /habits/<id> page (reachable directly, separate
    # from the room page's "Your progress" panel) sets detail_view, not
    # room_view - it must get its own habit-panel partial, never the
    # room-shaped or dashboard-shaped one.
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.post(f"/habits/{habit.id}/checkin", data={"detail_view": "1"})
    assert response.status_code == 200
    html = response.data.decode()
    assert f'id="habit-panel-{habit.id}"' in html
    assert 'id="my-room-panel"' not in html
    assert f'id="habit-card-{habit.id}"' not in html


def test_dashboard_shows_room_badge_and_leader(client, db):
    user = _login(client, db)
    _create_room(db, user, title="Run Club")

    response = client.get("/dashboard")
    assert b"Run Club" in response.data
    assert b"Room" in response.data
    assert b"You lead" in response.data


def test_dashboard_room_card_links_to_the_room_not_the_habit_stats_page(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Run Club")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.get("/dashboard").get_data(as_text=True)
    assert f'href="/rooms/{room.id}"' in response
    assert f'href="/habits/{habit.id}"' not in response


def test_dashboard_room_card_relabels_health_as_room_health(client, db):
    # Room cards keep the member-health % stat, but item 4 relabels it
    # "Fleet health" (group 5 renamed "Room" to "Fleet" everywhere) so it
    # reads distinctly from the new per-habit strength bar (also shown on
    # the same card) rather than implying they're the same number.
    user = _login(client, db)
    room = _create_room(db, user, title="Run Club")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.get("/dashboard").get_data(as_text=True)
    assert "Fleet health" in response
    assert ">Health<" not in response


def test_dashboard_room_card_has_leave_button_not_delete(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Run Club")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.get("/dashboard").get_data(as_text=True)
    assert f'/rooms/{room.id}/leave' in response
    # The habit title renders in IBM Plex Sans (font-body), not the
    # surrounding Silkscreen heading - user-entered text never uses the
    # pixel font (see CLAUDE.md Design direction).
    assert 'Leave <span class="font-body normal-case">"Run Club"</span>?' in response
    # The card's own top-right trigger must never show the bare delete
    # glyph for a room habit - only the confirm modal's content (asserted
    # above) isn't enough, since that passes even if the trigger itself
    # still renders "x". It's the same small icon-button trigger as a solo
    # habit's delete button, just with a "leave" icon and tooltip instead.
    card_start = response.index(f'id="habit-card-{habit.id}"')
    card_html = response[card_start:card_start + 2000]
    assert ">&times;</button>" not in card_html
    assert 'title="Leave Fleet"' in card_html
    assert 'aria-label="Leave Run Club"' in card_html


def test_dashboard_shows_correct_leader_for_each_of_two_rooms_at_once(client, db):
    # The dashboard batch-fetches every room a user's in with one shared
    # query set (rooms.room_bundle_for_user) instead of each room card
    # re-fetching its own - this guards against that batching mixing up
    # which members/points belong to which room.
    user = _login(client, db, username="multi_room")
    other_a = _create_user(db, username="other_a")
    other_b = _create_user(db, username="other_b")

    room_a = _create_room(db, user, title="Room A")
    _join_room_direct(db, room_a, other_a)
    room_b = _create_room(db, user, title="Room B")
    _join_room_direct(db, room_b, other_b)

    # other_a outscores the viewer in Room A; the viewer stays ahead in Room B.
    other_a_habit = Habit.query.filter_by(room_id=room_a.id, user_id=other_a.id).first()
    db.session.add(PointTransaction(
        user_id=other_a.id, habit_id=other_a_habit.id, amount=50, reason="daily", date=date.today(),
    ))
    db.session.commit()

    viewer_habit_a = Habit.query.filter_by(room_id=room_a.id, user_id=user.id).first()
    viewer_habit_b = Habit.query.filter_by(room_id=room_b.id, user_id=user.id).first()
    html = client.get("/dashboard").get_data(as_text=True)

    def _card(habit):
        start = html.index(f'id="habit-card-{habit.id}"')
        # Window generous enough to cover the Colonies card's trailing-14-day
        # (desktop) + trailing-7-day (phone) strips - both render in the same
        # markup, toggled by CSS breakpoint, not server-side.
        return html[start:start + 14000]

    assert "You lead" not in _card(viewer_habit_a)
    # The leader's name renders in IBM Plex Sans (font-body), not the
    # surrounding Silkscreen tag - user-entered text never uses the pixel
    # font (see CLAUDE.md Design direction).
    assert f'<span class="font-body normal-case">{other_a.name}</span> leads' in _card(viewer_habit_a)
    assert "You lead" in _card(viewer_habit_b)


def test_delete_habit_route_rejects_a_room_habit(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.delete(f"/habits/{habit.id}")
    assert response.status_code == 400
    assert db.session.get(Habit, habit.id) is not None


def test_room_page_my_panel_links_to_my_own_habit_stats(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)
    assert f'href="/habits/{habit.id}"' in response


def test_habit_detail_back_link_points_to_room_for_a_room_habit(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.get(f"/habits/{habit.id}")
    assert f'/rooms/{room.id}'.encode() in response.data


def test_dashboard_finalizes_due_crowns_without_opening_the_room_page(client, db):
    # Fix #1: crown points must reach the dashboard's header total even if
    # nobody ever opens the room page itself.
    today = date.today()
    d0 = today - timedelta(days=3)
    user = _login(client, db, username="solo_winner")
    room = _create_room(db, user, duration_days=30, start_date=d0)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    db.session.add(Checkin(
        habit_id=habit.id, date=d0, proof_note="valid note",
        created_at=datetime(d0.year, d0.month, d0.day, 8, 0, tzinfo=dt_timezone.utc),
    ))
    db.session.commit()
    assert PointTransaction.query.filter_by(habit_id=habit.id, reason="crown").count() == 0

    response = client.get("/dashboard")
    assert response.status_code == 200
    assert PointTransaction.query.filter_by(habit_id=habit.id, reason="crown").count() == 1


# -- my fleets (/rooms) ------------------------------------------------------


def test_fleet_list_requires_login(client):
    response = client.get("/rooms")
    assert response.status_code == 302
    assert "/login" in response.location


def test_fleet_list_shows_empty_state_with_no_fleets(client, db):
    _login(client, db)

    response = client.get("/rooms").get_data(as_text=True)

    assert "No fleets yet" in response


def test_fleet_list_shows_a_card_per_fleet_with_member_count_and_health(client, db):
    leader = _login(client, db, username="leader")
    room = _create_room(db, leader, title="Night Owls")
    _join_room_direct(db, room, _create_user(db, username="second"))

    response = client.get("/rooms").get_data(as_text=True)

    assert "Night Owls" in response
    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 5500]
    # The number is IBM Plex Mono, the word is IBM Plex Sans - a nested
    # <span> for the number breaks "2 commanders" as one contiguous string.
    assert '<span class="font-mono">2</span> commander' in card_html
    assert "0%" in card_html  # nobody's checked in yet today
    assert "Check in" in card_html
    assert "Open" not in card_html


def test_fleet_list_shows_open_once_checked_in_today(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    client.post(f"/habits/{habit.id}/checkin")

    response = client.get("/rooms").get_data(as_text=True)

    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 5500]
    assert "100%" in card_html
    assert "Open" in card_html
    assert "Check in" not in card_html


def test_fleet_list_card_title_links_to_the_fleet_page(client, db):
    # Bug fix: the whole card is clickable via its title's stretched link
    # (habit_card.html's pattern - a real, keyboard-focusable <a> whose
    # ::after covers the card - not a bare div @click, which no keyboard
    # user could ever activate). The card's own x-data (scoping the Leave
    # control's confirm modal - see test_fleet_card_has_a_leave_control
    # below) is unrelated to this - what matters is that the TITLE LINK
    # itself needs no click handler to work.
    leader = _login(client, db, username="leader")
    room = _create_room(db, leader, title="Night Owls")

    response = client.get("/rooms").get_data(as_text=True)

    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 5500]
    assert f'href="/rooms/{room.id}"' in card_html
    assert "after:absolute" in card_html
    title_link_start = card_html.index(f'href="/rooms/{room.id}"')
    title_link_html = card_html[title_link_start:card_html.index("</a>", title_link_start)]
    assert "@click" not in title_link_html
    assert "x-on" not in title_link_html


def test_fleet_list_check_in_button_is_an_htmx_post_not_a_link(client, db):
    # Check in now checks the habit in on the spot (real HTMX POST to the
    # same endpoint the dashboard's cards use), not a navigate-away link -
    # no openPopover/@click either, since the CHECK-IN BUTTON itself needs
    # no Alpine scope (the card's own x-data, for the unrelated Leave
    # control's confirm modal, is scoped separately below).
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.get("/rooms").get_data(as_text=True)

    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 5500]
    assert f'hx-post="/habits/{habit.id}/checkin"' in card_html
    assert 'hx-vals=\'{"fleet_list_view": "1"}\'' in card_html
    assert f'hx-target="#fleet-card-{room.id}"' in card_html
    checkin_button_start = card_html.index('hx-post=')
    checkin_button_html = card_html[checkin_button_start:card_html.index("</button>", checkin_button_start)]
    assert "openPopover" not in checkin_button_html
    assert "@click" not in checkin_button_html


def test_fleet_list_checkin_returns_the_updated_card_and_nav_stats(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    response = client.post(f"/habits/{habit.id}/checkin", data={"fleet_list_view": "1"})
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    # The card itself (its own primary swap target - no hx-swap-oob here,
    # same reasoning as header_stats.html on /freezes/buy) now shows "Open",
    # not "Check in".
    assert f'id="fleet-card-{room.id}"' in html
    assert "hx-swap-oob" not in html[: html.index(f'id="fleet-card-{room.id}"') + 200]
    assert "Open" in html
    assert "Check in" not in html
    # Sidebar/phone-bar Energy OOB-swapped alongside it, same as every
    # other check-in response.
    for stats_id in ("sidebar-nav-stats", "phone-nav-stats"):
        start = html.index(f'id="{stats_id}"')
        assert 'hx-swap-oob="true"' in html[start:start + 100]
    assert "+5 Energy!" in response.headers["HX-Trigger"]


def test_fleet_list_checkin_awards_energy_once(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    client.post(f"/habits/{habit.id}/checkin", data={"fleet_list_view": "1"})

    assert Checkin.query.filter_by(habit_id=habit.id).count() == 1
    assert sum(pt.amount for pt in PointTransaction.query.filter_by(habit_id=habit.id)) == 5


def test_fleet_list_second_checkin_does_not_double_award(client, db):
    # UNIQUE(habit_id, date) blocks the second Checkin row before any
    # points are written for it - same double-submit safety as every
    # other check-in route, exercised here via the fleet-list flag.
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()

    client.post(f"/habits/{habit.id}/checkin", data={"fleet_list_view": "1"})
    response = client.post(f"/habits/{habit.id}/checkin", data={"fleet_list_view": "1"})

    assert response.status_code == 200
    assert Checkin.query.filter_by(habit_id=habit.id).count() == 1
    assert sum(pt.amount for pt in PointTransaction.query.filter_by(habit_id=habit.id)) == 5


# -- leave a fleet from /rooms -------------------------------------------------


def test_fleet_card_has_a_leave_control(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")

    response = client.get("/rooms").get_data(as_text=True)

    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 5500]
    assert 'title="Leave Fleet"' in card_html
    assert 'aria-label="Leave Night Owls"' in card_html
    assert f'action="/rooms/{room.id}/leave"' in card_html
    # Stacked above the stretched title link (explicit z-10, not DOM order
    # alone - the title's ::after has no z-index of its own to out-rank).
    assert "z-10" in card_html


def test_fleet_list_leave_modal_warns_when_user_is_the_last_member(client, db):
    user = _login(client, db)
    _create_room(db, user, title="Solo Fleet")

    response = client.get("/rooms").get_data(as_text=True)

    assert "You're the last member, so this fleet will be deleted. Energy you earned stays." in response


def test_fleet_list_leave_modal_uses_regular_wording_with_other_members(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Crew Fleet")
    _join_room_direct(db, room, _create_user(db, username="other"))

    response = client.get("/rooms").get_data(as_text=True)

    assert "It disappears from your list. Energy you earned stays." in response


def test_leave_from_fleet_list_archives_habit_keeps_points_and_redirects_back(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Night Owls")
    _join_room_direct(db, room, _create_user(db, username="other"))  # keeps the room alive
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    db.session.add(PointTransaction(user_id=user.id, habit_id=habit.id, amount=20, reason="daily", date=date.today()))
    db.session.commit()
    habit_id = habit.id

    response = client.post(f"/rooms/{room.id}/leave", data={"next": "/rooms"})

    assert response.status_code == 302
    assert response.location == "/rooms"  # back to the fleet list, not the dashboard

    stored = db.session.get(Habit, habit_id)
    assert stored is not None  # archived, not deleted (Phase 3)
    assert stored.archived_at is not None
    assert RoomMember.query.filter_by(room_id=room.id, user_id=user.id).count() == 0
    assert points.earned_points(
        [pt.amount for pt in PointTransaction.query.filter_by(user_id=user.id)]
    ) == 20  # earned points unaffected by leaving

    # Sidebar Energy/streak come from the same unaffected ledger/habit
    # queries every other page uses - nothing fleet-list-specific to break.
    follow_up = client.get("/rooms").get_data(as_text=True)
    assert "Left" in follow_up and "Night Owls" in follow_up  # flash -> toast bridge (base.html)


def test_leave_from_fleet_list_rejects_a_non_member(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    _login(client, db, username="outsider")

    response = client.post(f"/rooms/{room.id}/leave", data={"next": "/rooms"})

    assert response.status_code == 404
    assert RoomMember.query.filter_by(room_id=room.id, user_id=creator.id).count() == 1


def test_leave_from_fleet_list_as_last_member_deletes_room_and_shows_empty_state(client, db):
    user = _login(client, db)
    room = _create_room(db, user, title="Solo Fleet")
    room_id = room.id

    response = client.post(f"/rooms/{room_id}/leave", data={"next": "/rooms"})
    assert response.status_code == 302
    assert response.location == "/rooms"
    assert db.session.get(Room, room_id) is None  # deleted without an FK error

    follow_up = client.get("/rooms").get_data(as_text=True)
    assert "No fleets yet" in follow_up


def test_dashboard_auto_open_fleet_modal_hook_is_present(client, db):
    # The "My fleets" page's Create/Join buttons link to the dashboard with
    # ?open=create-fleet / ?open=join-fleet, which dashboard.html's own
    # x-init reads to pop the matching modal straight away - a regression
    # guard for that hook's two param values, since the actual pop-open
    # behavior is client-side Alpine the test client can't exercise.
    _login(client, db)

    html = client.get("/dashboard").get_data(as_text=True)

    assert "create-fleet" in html
    assert "join-fleet" in html


# -- final-day gate (fix #3): check-in, undo, freeze-use, vouch -------------


def _ended_room_habit(db, user):
    today = date.today()
    room = _create_room(db, user, duration_days=7, start_date=today - timedelta(days=10))
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    return room, habit


def test_checkin_blocked_after_viewers_final_day(client, db):
    user = _login(client, db)
    _room, habit = _ended_room_habit(db, user)

    response = client.post(f"/habits/{habit.id}/checkin")
    assert response.status_code == 400
    assert Checkin.query.filter_by(habit_id=habit.id).count() == 0


def test_checkin_blocked_after_final_day_shows_a_toast_instead_of_failing_silently(client, db):
    # The dashboard/fleet-list/detail-page controls all stop offering
    # Check in once the room's ended (see the "Fleet ended" template
    # branches) - this covers a page that's gone stale regardless (open
    # from before the room ended, or before that fix shipped), so the
    # 400 it still gets back is never silent.
    user = _login(client, db)
    _room, habit = _ended_room_habit(db, user)

    response = client.post(f"/habits/{habit.id}/checkin")

    assert response.status_code == 400
    trigger = json.loads(response.headers["HX-Trigger"])
    assert trigger["toast"]["message"] == "This fleet has ended"
    assert trigger["toast"]["type"] == "error"


def test_undo_checkin_blocked_after_viewers_final_day(client, db):
    user = _login(client, db)
    room, habit = _ended_room_habit(db, user)
    # Backdate a checkin directly (bypassing the now-gated route) so there's
    # something a working undo route would otherwise remove.
    db.session.add(Checkin(habit_id=habit.id, date=date.today()))
    db.session.commit()

    response = client.delete(f"/habits/{habit.id}/checkin")
    assert response.status_code == 400
    assert Checkin.query.filter_by(habit_id=habit.id).count() == 1


def test_use_freeze_blocked_after_viewers_final_day(client, db):
    user = _login(client, db)
    room, habit = _ended_room_habit(db, user)
    db.session.add(PointTransaction(user_id=user.id, habit_id=None, amount=50, reason="daily", date=date.today()))
    db.session.commit()
    client.post("/freezes/buy")

    response = client.post(f"/habits/{habit.id}/freeze")
    assert response.status_code == 400


def test_vouch_blocked_after_viewers_final_day(client, db):
    today = date.today()
    d0 = today - timedelta(days=10)
    owner = _create_user(db, username="owner")
    room = _create_room(db, owner, duration_days=7, start_date=d0)
    owner_habit = Habit.query.filter_by(room_id=room.id, user_id=owner.id).first()
    checkin = Checkin(habit_id=owner_habit.id, date=d0, proof_note="early bird")
    db.session.add(checkin)
    db.session.commit()

    voucher = _login(client, db, username="voucher")
    _join_room_direct(db, room, voucher, joined_on=d0)

    response = client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "✅"})
    assert response.status_code == 400
    assert checkin.vouches == []


# -- "Fleet ended" state instead of a dead Check in button -----------------


def test_dashboard_card_shows_fleet_ended_instead_of_checkin_button(client, db):
    user = _login(client, db)
    _room, habit = _ended_room_habit(db, user)

    response = client.get("/dashboard").get_data(as_text=True)

    card_start = response.index(f'id="habit-card-{habit.id}"')
    card_html = response[card_start:card_start + 8000]  # past the 14-day trailing strip
    assert f'hx-post="/habits/{habit.id}/checkin"' not in card_html
    assert "Fleet ended" in card_html


def test_fleet_list_card_shows_fleet_ended_instead_of_checkin_button(client, db):
    user = _login(client, db)
    room, habit = _ended_room_habit(db, user)

    response = client.get("/rooms").get_data(as_text=True)

    card_start = response.index(f'id="fleet-card-{room.id}"')
    card_html = response[card_start:card_start + 5500]
    assert f'hx-post="/habits/{habit.id}/checkin"' not in card_html
    assert "Fleet ended" in card_html


def test_fleet_list_puts_an_ended_fleet_in_its_own_section_below_active_ones(client, db):
    user = _login(client, db)
    ended_room, _ = _ended_room_habit(db, user)
    active_room = _create_room(db, user, title="Active Fleet")

    response = client.get("/rooms").get_data(as_text=True)

    active_idx = response.index(f'id="fleet-card-{active_room.id}"')
    ended_idx = response.index(f'id="fleet-card-{ended_room.id}"')
    ended_heading_idx = response.index(">Ended<")
    # The active fleet's card comes before the "Ended" heading, the ended
    # fleet's card comes after it - active-first, ended in its own section
    # below, same split the dashboard's ENDED tab uses.
    assert active_idx < ended_heading_idx < ended_idx


def test_fleet_list_shows_no_ended_heading_with_only_active_fleets(client, db):
    user = _login(client, db)
    _create_room(db, user, title="Active Fleet")

    response = client.get("/rooms").get_data(as_text=True)

    assert ">Ended<" not in response


def test_habit_detail_page_shows_fleet_ended_instead_of_checkin_button(client, db):
    # Same gap, found on the habit's own detail page (reachable for a room
    # habit too - habit_detail() doesn't redirect those elsewhere) while
    # fixing the two explicitly-reported spots - not named in the report,
    # but the identical bug, so fixed alongside them.
    user = _login(client, db)
    _room, habit = _ended_room_habit(db, user)

    response = client.get(f"/habits/{habit.id}").get_data(as_text=True)

    assert f'hx-post="/habits/{habit.id}/checkin"' not in response
    assert "Fleet ended" in response


def test_room_page_own_progress_panel_shows_fleet_ended_not_a_live_status(client, db):
    # Caught live in the browser (ended-fleets feature): the room page's
    # own "Your progress" panel (_personal_stats) reuses habits.
    # _analytics_context the same way the dashboard/detail cards do, but
    # was missed when threading viewer_ended through - it kept computing
    # "At risk"/"Due today" off streak/completion data for a fleet that
    # had already ended, right there on the room's own page.
    user = _login(client, db)
    room, habit = _ended_room_habit(db, user)

    response = client.get(f"/rooms/{room.id}").get_data(as_text=True)

    assert "Fleet ended" in response
    assert "At risk" not in response
    assert "Due today" not in response


# -- vouch ----------------------------------------------------------------


def test_vouch_requires_membership(client, db):
    owner = _create_user(db, username="owner")
    room = _create_room(db, owner)
    owner_habit = Habit.query.filter_by(room_id=room.id, user_id=owner.id).first()
    checkin = Checkin(habit_id=owner_habit.id, date=date.today(), proof_note="note")
    db.session.add(checkin)
    db.session.commit()

    _login(client, db, username="outsider")
    response = client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "✅"})
    assert response.status_code == 404


def test_vouch_rejects_self_vouch(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    habit = Habit.query.filter_by(room_id=room.id, user_id=user.id).first()
    checkin = Checkin(habit_id=habit.id, date=date.today(), proof_note="note")
    db.session.add(checkin)
    db.session.commit()

    response = client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "✅"})
    assert response.status_code == 400


def test_vouch_rejects_invalid_emoji(client, db):
    owner = _create_user(db, username="owner")
    room = _create_room(db, owner)
    owner_habit = Habit.query.filter_by(room_id=room.id, user_id=owner.id).first()
    checkin = Checkin(habit_id=owner_habit.id, date=date.today(), proof_note="note")
    db.session.add(checkin)
    db.session.commit()

    voucher = _login(client, db, username="voucher")
    _join_room_direct(db, room, voucher)

    response = client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "😀"})
    assert response.status_code == 400


def test_vouch_toggle_adds_switches_and_removes(client, db):
    owner = _create_user(db, username="owner")
    room = _create_room(db, owner)
    owner_habit = Habit.query.filter_by(room_id=room.id, user_id=owner.id).first()
    checkin = Checkin(habit_id=owner_habit.id, date=date.today(), proof_note="note")
    db.session.add(checkin)
    db.session.commit()

    voucher = _login(client, db, username="voucher")
    _join_room_direct(db, room, voucher)

    client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "✅"})
    from habitual.models import Vouch
    assert Vouch.query.filter_by(checkin_id=checkin.id, user_id=voucher.id).first().emoji == "✅"

    client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "🔥"})
    assert Vouch.query.filter_by(checkin_id=checkin.id, user_id=voucher.id).first().emoji == "🔥"

    client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "🔥"})
    assert Vouch.query.filter_by(checkin_id=checkin.id, user_id=voucher.id).first() is None


# -- join codes -----------------------------------------------------------


def test_generate_join_code_format(db):
    for _ in range(50):
        code = generate_join_code()
        assert len(code) == JOIN_CODE_LENGTH
        assert all(c in JOIN_CODE_ALPHABET for c in code)
    assert not set("0O1IL") & set(JOIN_CODE_ALPHABET)


def test_generate_join_code_is_unique(db):
    creator = _create_user(db, username="creator")
    existing = {_create_room(db, creator, title=f"Room {i}").join_code for i in range(20)}
    assert len(existing) == 20  # no collisions among 20 real rows

    new_code = generate_join_code()
    assert new_code not in existing


def test_normalize_join_code_strips_dashes_spaces_and_case():
    assert normalize_join_code("k7m4-qx") == "K7M4QX"
    assert normalize_join_code("K7M4 QX") == "K7M4QX"
    assert normalize_join_code(" k7m4qx ") == "K7M4QX"
    assert normalize_join_code("K7M4QX") == "K7M4QX"


def test_find_by_code_redirects_to_join_landing_case_and_format_insensitive(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    _login(client, db, username="finder")

    variants = [room.join_code.lower(), f"{room.join_code[:3]}-{room.join_code[3:]}", f" {room.join_code} "]
    for variant in variants:
        response = client.post("/rooms/find-by-code", data={"code": variant})
        assert response.status_code == 302
        assert f"/join/{room.invite_token}" in response.location


def test_find_by_code_never_auto_joins(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    finder = _login(client, db, username="finder")

    client.post("/rooms/find-by-code", data={"code": room.join_code})
    assert RoomMember.query.filter_by(room_id=room.id, user_id=finder.id).count() == 0


def test_find_by_code_wrong_code_shows_friendly_error(client, db):
    _login(client, db)
    response = client.post("/rooms/find-by-code", data={"code": "ZZZZZZ"})
    assert response.status_code == 400
    assert b"No Fleet found with that code" in response.data


def test_find_by_code_rate_limits_after_max_failures(client, db):
    user = _login(client, db)
    for _ in range(JOIN_CODE_MAX_FAILURES):
        client.post("/rooms/find-by-code", data={"code": "ZZZZZZ"})

    assert db.session.get(User, user.id).join_locked_until is not None

    response = client.post("/rooms/find-by-code", data={"code": "ZZZZZZ"})
    assert response.status_code == 400
    assert b"Too many attempts" in response.data


def test_find_by_code_success_clears_failed_attempts(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    user = _login(client, db, username="finder")

    client.post("/rooms/find-by-code", data={"code": "ZZZZZZ"})
    client.post("/rooms/find-by-code", data={"code": "ZZZZZZ"})
    assert db.session.get(User, user.id).failed_join_attempts == 2

    client.post("/rooms/find-by-code", data={"code": room.join_code})
    assert db.session.get(User, user.id).failed_join_attempts == 0


def test_regenerate_invite_invalidates_old_token_and_code(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    old_token, old_code = room.invite_token, room.join_code

    client.post(f"/rooms/{room.id}/regenerate-invite")

    room_after = db.session.get(Room, room.id)
    assert room_after.invite_token != old_token
    assert room_after.join_code != old_code

    assert client.get(f"/join/{old_token}").status_code == 404
    found = client.post("/rooms/find-by-code", data={"code": old_code})
    assert found.status_code == 400
    assert b"No Fleet found with that code" in found.data


# -- room member cap --------------------------------------------------------


def test_join_landing_shows_full_message_at_cap(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    for i in range(MAX_ROOM_MEMBERS - 1):
        _join_room_direct(db, room, _create_user(db, username=f"member{i}"))

    _login(client, db, username="latecomer")
    response = client.get(f"/join/{room.invite_token}")
    assert response.status_code == 200
    assert f"{MAX_ROOM_MEMBERS}/{MAX_ROOM_MEMBERS}".encode() in response.data
    assert b"full" in response.data.lower()


def test_join_room_rejected_at_cap(client, db):
    creator = _create_user(db, username="creator")
    room = _create_room(db, creator)
    for i in range(MAX_ROOM_MEMBERS - 1):
        _join_room_direct(db, room, _create_user(db, username=f"member{i}"))
    assert RoomMember.query.filter_by(room_id=room.id).count() == MAX_ROOM_MEMBERS

    _login(client, db, username="latecomer")
    response = client.post(f"/join/{room.invite_token}")
    assert response.status_code == 400
    assert RoomMember.query.filter_by(room_id=room.id).count() == MAX_ROOM_MEMBERS


# -- security review ---------------------------------------------------------
#
# Same "sequential double-click" caveat as habits.py's freeze-quota tests:
# this exercises the double-submit case (second request sees the first's
# already-committed state), not genuine concurrency, which SQLite can't
# simulate. The route's own try/except IntegrityError around the insert
# guards the real race on Postgres.


def test_vouch_repeated_clicks_cannot_create_duplicate_vouches(client, db):
    owner = _create_user(db, username="owner")
    room = _create_room(db, owner)
    owner_habit = Habit.query.filter_by(room_id=room.id, user_id=owner.id).first()
    checkin = Checkin(habit_id=owner_habit.id, date=date.today(), proof_note="note")
    db.session.add(checkin)
    db.session.commit()

    voucher = _login(client, db, username="voucher")
    _join_room_direct(db, room, voucher)

    responses = [client.post(f"/checkins/{checkin.id}/vouch", data={"emoji": "✅"}) for _ in range(3)]

    # First click adds it, second toggles it off, third adds it back - never
    # an error, and never more than one row for this (checkin, user) pair.
    assert [r.status_code for r in responses] == [200, 200, 200]
    from habitual.models import Vouch
    assert Vouch.query.filter_by(checkin_id=checkin.id, user_id=voucher.id).count() <= 1


def test_room_fully_ended_blocks_checkin_and_vouch_for_every_member(client, db):
    today = date.today()
    start = today - timedelta(days=20)
    user_a = _login(client, db, username="a")
    user_b = _create_user(db, username="b")
    room = _create_room(db, user_a, duration_days=7, start_date=start)  # final_day long past
    _join_room_direct(db, room, user_b, joined_on=start)

    habit_a = Habit.query.filter_by(room_id=room.id, user_id=user_a.id).first()
    habit_b = Habit.query.filter_by(room_id=room.id, user_id=user_b.id).first()
    checkin_b = Checkin(habit_id=habit_b.id, date=start, proof_note="old note")
    db.session.add(checkin_b)
    db.session.commit()

    members = RoomMember.query.filter_by(room_id=room.id).all()
    from habitual.rooms import room_fully_ended
    assert room_fully_ended(room, members) is True

    # The still-logged-in member (a) can't check in or vouch on b's old entry.
    assert client.post(f"/habits/{habit_a.id}/checkin").status_code == 400
    assert client.post(f"/checkins/{checkin_b.id}/vouch", data={"emoji": "✅"}).status_code == 400
