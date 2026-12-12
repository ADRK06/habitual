"""Query-count regression guards (perf-queries branch).

Each test below pins the number of SQL statements ONE request to a given
page is allowed to cost, measured via the `count_queries` fixture
(tests/conftest.py - counts real round trips through the app's engine,
not SQL text). The budget is the actual count measured right after the
/colony and /commander double-fetch fix (habitual/colony.py, habitual/
avatar.py) plus a small margin - not an aspirational target. A future
change that quietly reintroduces a duplicate fetch, or adds a query that
scales with habit/room count, should fail one of these before it ever
reaches a real page load.
"""

import secrets
from datetime import date, timedelta

from habitual import game
from habitual.models import Checkin, Habit, Room, RoomMember, User
from habitual.rooms import generate_join_code

VALID_PASSWORD = "Sup3r$ecret"


def _login(client, db, username="budgetuser"):
    user = User(name="Budget User", username=username, timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    user.set_password(VALID_PASSWORD)
    db.session.add(user)
    db.session.commit()
    client.post("/login", data={"username": username, "password": VALID_PASSWORD, "next": ""})
    return user


def _with_a_solo_habit(db, user):
    # Not an empty account - an empty dashboard/colony is cheaper than a
    # real one and would make these budgets meaningless.
    habit = Habit(
        user_id=user.id, title="Read", emoji="📖", category="study",
        created_on=date.today() - timedelta(days=5),
    )
    db.session.add(habit)
    db.session.commit()
    for n in range(1, 6):
        db.session.add(Checkin(habit_id=habit.id, date=date.today() - timedelta(days=n)))
    db.session.commit()
    return habit


def _with_a_room(db, user):
    room = Room(
        title="Run Club", emoji="🏃", creator_id=user.id, duration_days=14,
        start_date=date.today() - timedelta(days=3), invite_token=secrets.token_urlsafe(16),
        join_code=generate_join_code(), frequency_type="daily", category="fitness",
    )
    db.session.add(room)
    db.session.flush()
    db.session.add(RoomMember(room_id=room.id, user_id=user.id, joined_on=date.today() - timedelta(days=3)))
    room_habit = Habit(
        user_id=user.id, room_id=room.id, title="Run Club", emoji="🏃", category="fitness",
        created_on=date.today() - timedelta(days=3),
    )
    db.session.add(room_habit)
    db.session.commit()
    db.session.add(Checkin(habit_id=room_habit.id, date=date.today() - timedelta(days=2), proof_note="ran 5k"))
    db.session.add(Checkin(habit_id=room_habit.id, date=date.today() - timedelta(days=1), proof_note="ran 5k"))
    db.session.commit()
    return room


def _account_with_data(db, client, username):
    user = _login(client, db, username=username)
    _with_a_solo_habit(db, user)
    _with_a_room(db, user)
    return user


def test_colony_query_budget(client, db, count_queries):
    _account_with_data(db, client, "colony_budget")

    with count_queries() as queries:
        response = client.get("/colony")

    assert response.status_code == 200
    # Measured 14 right after the _header_stats/_user_habits double-fetch
    # fix (colony.colony_home used to call nav_shell_context on top of
    # _colony_context, which already loads both - see colony.py).
    assert queries() <= 17, f"/colony cost {queries()} queries - budget is 17"


def test_commander_query_budget(client, db, count_queries):
    _account_with_data(db, client, "commander_budget")

    with count_queries() as queries:
        response = client.get("/commander")

    assert response.status_code == 200
    # Measured 10 right after the same fix in avatar.commander_locker
    # (it called _header_stats twice: once directly for the rank figure,
    # once more via nav_shell_context for the nav pills).
    assert queries() <= 13, f"/commander cost {queries()} queries - budget is 13"


def test_dashboard_query_budget(client, db, count_queries):
    _account_with_data(db, client, "dashboard_budget")

    with count_queries() as queries:
        response = client.get("/dashboard")

    assert response.status_code == 200
    # Measured 40 - /dashboard already avoided the double-fetch (see
    # habits._dashboard_context's own nav_balance/nav_streak lines), so
    # this budget exists to catch a FUTURE regression, not to document a
    # fix made here. Highest of the four: it's also the one page that
    # finalizes due crowns and runs badge checks on every load.
    assert queries() <= 45, f"/dashboard cost {queries()} queries - budget is 45"


def test_rooms_index_query_budget(client, db, count_queries):
    _account_with_data(db, client, "rooms_budget")

    with count_queries() as queries:
        response = client.get("/rooms")

    assert response.status_code == 200
    # Measured 38 on a fresh account - higher than the other three
    # because fleet_list() also calls finalize_due_crowns_for_user, and
    # this account's 2 pending crown-eligible dates are being decided for
    # the very first time here (crown + point inserts, plus whatever
    # badge thresholds that newly crosses). A second /rooms load with
    # nothing left to finalize is much cheaper, but the budget has to
    # cover the real first-load cost, not the warm one.
    assert queries() <= 45, f"/rooms cost {queries()} queries - budget is 45"
