import secrets
from datetime import date

from habitual import game
from habitual.models import Checkin, Habit, Room, RoomMember, User
from habitual.rooms import generate_join_code

VALID_PASSWORD = "Sup3r$ecret"


def _create_user(db, username="aadhira"):
    # avatar set (not the Phase 4b onboarding NULL sentinel) - this
    # file tests the persistent nav shell, not onboarding itself.
    user = User(name="Aadhira Kamal", username=username, timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    user.set_password(VALID_PASSWORD)
    db.session.add(user)
    db.session.commit()
    return user


def _login(client, db, username="aadhira"):
    user = _create_user(db, username=username)
    client.post("/login", data={"username": username, "password": VALID_PASSWORD, "next": ""})
    return user


def _create_habit(db, user, title="Read", created_on=None, frequency_type="daily"):
    habit = Habit(
        user_id=user.id, title=title, emoji="📚", created_on=created_on or date.today(),
        frequency_type=frequency_type,
    )
    db.session.add(habit)
    db.session.commit()
    return habit


def _create_room(db, creator, title="Night Owls", start_date=None):
    start_date = start_date or date.today()
    room = Room(
        title=title, emoji="🦉", creator_id=creator.id, duration_days=14, start_date=start_date,
        invite_token=secrets.token_urlsafe(16), join_code=generate_join_code(),
        frequency_type="daily",
    )
    db.session.add(room)
    db.session.flush()
    db.session.add(RoomMember(room_id=room.id, user_id=creator.id, joined_on=start_date))
    db.session.add(Habit(
        user_id=creator.id, room_id=room.id, title=title, emoji="🦉", created_on=start_date,
        frequency_type="daily",
    ))
    db.session.commit()
    return room


def _active_nav_classes(html, href, label):
    """Pulls the class="..." of the sidebar <a> for `label` whose href is
    `href` - distinguishes the real nav link from the energy/streak pills,
    which also contain a label-less <svg> and could otherwise collide."""
    import re
    m = re.search(rf'<a\s+href="{re.escape(href)}"\s+class="([^"]*)"[^>]*>\s*<svg.*?</svg>\s*{label}', html, re.S)
    return m.group(1) if m else None


# -- which items render, driven by NAV_FEATURES ------------------------------


def test_dashboard_shows_only_the_enabled_nav_items(client, db):
    _login(client, db)

    html = client.get("/dashboard").get_data(as_text=True)

    assert "COLONY" in html
    assert "HABITS" in html
    assert "FLEET" in html
    assert "COMMANDER" in html
    assert "SECTOR" not in html
    assert "GALAXY" not in html
    assert "SHOP" not in html


def test_phone_tab_bar_has_no_empty_slots(client, db):
    # Colony, Habits and Fleet are the three NAV_FEATURES-enabled items
    # eligible for the phone tab bar now (Profile isn't - PhoneNav.dc.html
    # never has a Commander tab) - the grid must divide by that real
    # count (3), not a hardcoded 5, so the tabs fill the bar evenly.
    _login(client, db)

    html = client.get("/dashboard").get_data(as_text=True)

    assert "grid-template-columns: repeat(3, minmax(0, 1fr))" in html
    assert "repeat(5, minmax(0, 1fr))" not in html


def test_no_fake_xp_or_level_anywhere_in_the_shell(client, db):
    _login(client, db)

    html = client.get("/dashboard").get_data(as_text=True)

    assert "LV " not in html
    assert "XP" not in html
    assert "THIS WEEK" not in html  # the sector widget - needs real sector data, which doesn't exist yet


# -- active-state highlighting ------------------------------------------------


def test_habits_nav_item_is_active_on_dashboard(client, db):
    _login(client, db)

    html = client.get("/dashboard").get_data(as_text=True)

    assert "text-accent" in _active_nav_classes(html, "/dashboard", "HABITS")


def test_habits_nav_item_is_active_on_habit_detail_too(client, db):
    user = _login(client, db)
    habit = _create_habit(db, user)

    html = client.get(f"/habits/{habit.id}").get_data(as_text=True)

    assert "text-accent" in _active_nav_classes(html, "/dashboard", "HABITS")


def test_commander_nav_item_is_active_on_the_commander_locker(client, db):
    # Phase 4b: "Commander" now points to avatar.commander_locker, not
    # auth.account_security (which stays reachable via a link on the
    # commander page itself - see tests/test_onboarding.py).
    _login(client, db)

    html = client.get("/commander").get_data(as_text=True)

    assert "text-accent" in _active_nav_classes(html, "/commander", "COMMANDER")


def test_fleet_nav_item_is_active_on_room_detail(client, db):
    user = _login(client, db)
    room = _create_room(db, user)

    html = client.get(f"/rooms/{room.id}").get_data(as_text=True)

    assert "text-accent" in _active_nav_classes(html, "/fleet", "FLEET")


# -- /fleet redirect -----------------------------------------------------


def test_fleet_index_redirects_to_dashboard_with_no_room(client, db):
    _login(client, db)

    response = client.get("/fleet")

    assert response.status_code == 302
    assert response.location == "/dashboard"


def test_fleet_index_redirects_to_the_users_room(client, db):
    user = _login(client, db)
    room = _create_room(db, user)

    response = client.get("/fleet")

    assert response.status_code == 302
    assert response.location == f"/rooms/{room.id}"


def test_fleet_index_redirects_to_fleet_list_with_several_rooms(client, db):
    # 2+ fleets used to guess (most recently joined) - now sent to the
    # "My fleets" list instead of picking one for the member.
    user = _login(client, db)
    _create_room(db, user, title="Night Owls")
    _create_room(db, user, title="Early Birds")

    response = client.get("/fleet")

    assert response.status_code == 302
    assert response.location == "/rooms"


def test_fleet_index_requires_login(client):
    response = client.get("/fleet")

    assert response.status_code == 302
    assert "/login" in response.location


def test_fleet_nav_item_is_active_on_fleet_list(client, db):
    user = _login(client, db)
    _create_room(db, user, title="Night Owls")
    _create_room(db, user, title="Early Birds")

    html = client.get("/rooms").get_data(as_text=True)

    assert "text-accent" in _active_nav_classes(html, "/fleet", "FLEET")


# -- real data, not placeholders ---------------------------------------------


def test_nav_streak_pill_reflects_a_real_streak(client, db):
    user = _login(client, db)
    habit = _create_habit(db, user, created_on=date(2026, 1, 1))
    db.session.add(Checkin(habit_id=habit.id, date=date(2026, 1, 1)))
    db.session.add(Checkin(habit_id=habit.id, date=date(2026, 1, 2)))
    db.session.add(Checkin(habit_id=habit.id, date=date(2026, 1, 3)))
    db.session.commit()

    html = client.get("/dashboard").get_data(as_text=True)

    assert "3d" in html


def test_nav_balance_pill_reflects_the_real_point_balance(client, db):
    import re

    user = _login(client, db)
    habit = _create_habit(db, user)
    # Through the real check-in route (not a raw Checkin insert) - that's
    # what actually writes the PointTransaction the balance pill reads.
    client.post(f"/habits/{habit.id}/checkin")

    html = client.get("/dashboard").get_data(as_text=True)

    # A fresh daily habit's first check-in = 5 balance (points.py) -
    # confirms the pill renders that real number, not an empty string
    # from a missing nav_balance key.
    m = re.search(r'text-phosphor">\s*<svg.*?</svg>\s*(\d+)\s*</span>', html, re.S)
    assert m is not None, "energy pill not found in rendered dashboard"
    assert m.group(1) == "5"


# -- logo/home link - owner report: clicking it landed on /dashboard --------
# (investigation: this didn't reproduce - habitual/__init__.py's home()
# route already redirects an authenticated GET / to colony.colony_home,
# since Phase 4a (test_base_layout.py's test_authenticated_user_redirected_
# from_home_to_colony already covers that, unchanged by this round) - and
# every logo <a> already points at url_for('home'), never at habits.
# dashboard directly. These tests cover the one thing that WAS missing:
# the logo element itself, and a regression guard that the real HABITS nav
# item is untouched.)


def test_sidebar_logo_links_to_the_home_route_which_goes_to_colony(client, db):
    _login(client, db)
    html = client.get("/dashboard").get_data(as_text=True)

    # The sidebar's own wordmark link - desktop only (see the next test for
    # why there's no phone equivalent to check).
    assert 'href="/" class="flex items-center gap-2.5 no-underline text-bone">' in html

    # And that target genuinely resolves to colony for this logged-in user -
    # not just a hopeful href, the real redirect chain a click follows.
    response = client.get("/")
    assert response.status_code == 302
    assert response.location == "/colony"


def test_phone_hud_has_no_separate_logo_element_to_check():
    # Investigation finding, not a bug: PhoneHud.dc.html (the mock
    # habitual/templates/partials/nav/phone_hud.html is ported 1:1 from)
    # never had a wordmark/logo of its own - the phone top bar is only the
    # commander avatar block (links to Commander, by design) plus the
    # Energy/streak pills. There is no second "logo" element on phone to
    # point at colony - the desktop sidebar's is the only one that exists.
    with open("habitual/templates/partials/nav/phone_hud.html") as f:
        source = f.read()
    assert "logo-mark" not in source
    assert "habitual" not in source.lower()  # no wordmark text either


def test_habits_nav_item_still_goes_to_dashboard_not_colony(client, db):
    # Regression guard: the logo means "home" (colony) now, but the
    # separate "HABITS" nav item must keep meaning "the habit list"
    # (/dashboard) - these are two different destinations, on purpose.
    import re

    _login(client, db)
    html = client.get("/colony").get_data(as_text=True)

    assert re.search(r'<a\s+href="/dashboard"[^>]*>\s*<svg.*?</svg>\s*HABITS', html, re.S) is not None


# -- Log out - owner report: no visible Log out button anywhere ------------
# (habitual.auth.logout already existed, POST-only, correct - it was just
# never linked anywhere. Round 1 moved it to the bottom of the persistent
# sidebar; round 2 feedback: that meant scrolling to the bottom of the
# page to find it. Now: the rightmost item in each page's OWN header row
# (habitual.templates._macros.log_out_button, one macro, called from
# every app_base.html page's header at the right spot - there's no single
# shared DOM position that's "after the existing buttons" on all of them
# at once, since every page's header layout genuinely differs), desktop
# only. Phone (top bar has no room, no drawer/menu exists) still reaches
# it from the Commander locker page only, unchanged from round 1.)


def _has_logout_form(html):
    return '<form method="post" action="/logout"' in html and 'name="csrf_token"' in html


def test_sidebar_no_longer_has_a_log_out_control(client, db):
    # Round 2 cleanup: exactly one control on desktop now (the header
    # one), not two.
    with open("habitual/templates/partials/nav/sidebar.html") as f:
        source = f.read()
    assert "/logout" not in source
    assert "Log out" not in source


def test_header_log_out_button_renders_on_colony_home(client, db):
    _login(client, db)
    html = client.get("/colony").get_data(as_text=True)
    assert _has_logout_form(html)


def test_header_log_out_button_renders_on_dashboard(client, db):
    _login(client, db)
    html = client.get("/dashboard").get_data(as_text=True)
    assert _has_logout_form(html)


def test_header_log_out_button_renders_on_fleet_list(client, db):
    _login(client, db)
    html = client.get("/rooms").get_data(as_text=True)
    assert _has_logout_form(html)


def test_header_log_out_button_renders_on_room_detail(client, db):
    user = _login(client, db)
    room = _create_room(db, user)
    html = client.get(f"/rooms/{room.id}").get_data(as_text=True)
    assert _has_logout_form(html)


def test_header_log_out_button_renders_on_habit_detail(client, db):
    user = _login(client, db)
    habit = _create_habit(db, user)
    html = client.get(f"/habits/{habit.id}").get_data(as_text=True)
    assert _has_logout_form(html)


def test_header_log_out_button_renders_on_account_security(client, db):
    _login(client, db)
    html = client.get("/account/security").get_data(as_text=True)
    assert _has_logout_form(html)


def test_header_log_out_button_renders_on_edit_planet(client, db):
    _login(client, db)
    html = client.get("/colony/edit").get_data(as_text=True)
    assert _has_logout_form(html)


def test_commander_locker_has_both_a_desktop_header_button_and_a_phone_only_one(client, db):
    # The one page with two forms on purpose: a desktop header button
    # (the shared macro, hidden below lg) and the original phone-only
    # text-link form from round 1 (lg:hidden now, so desktop never shows
    # both at once) - see avatar/editor.html's own comments.
    _login(client, db)
    html = client.get("/commander").get_data(as_text=True)

    assert html.count('action="/logout"') == 2
    assert html.count('name="csrf_token"') >= 2


def test_dashboard_header_log_out_sits_after_the_filter_tabs(client, db):
    # "goes after them without crowding or wrapping" - same flex row,
    # last child, not a separately-positioned element that could overlap
    # the tabs.
    _login(client, db)
    html = client.get("/dashboard").get_data(as_text=True)

    tabs_idx = html.index(">Ended<")
    logout_idx = html.index('action="/logout"')
    assert tabs_idx < logout_idx
