from datetime import datetime, timedelta, timezone as dt_timezone

from habitual import game
from habitual.auth import _aware_utc, safe_next_path
from habitual.models import User

VALID_PASSWORD = "Tangerine7!Comet"


def _signup_payload(**overrides):
    payload = {
        "name": "Aadhira",
        "username": "aadhira",
        "email": "aadhira@example.com",
        "password": VALID_PASSWORD,
        "confirm_password": VALID_PASSWORD,
        "timezone": "Asia/Kolkata",
    }
    payload.update(overrides)
    return payload


def _create_user(db, username="aadhira", password=VALID_PASSWORD):
    # avatar set (not the Phase 4b onboarding NULL sentinel) - this
    # helper is for tests exercising login/redirect behavior, not
    # onboarding itself; _signup_payload below goes through the real
    # /signup route instead, which deliberately leaves avatar NULL.
    user = User(name="Aadhira", username=username, timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user


# -- safe next= redirect -----------------------------------------------------

def test_safe_next_path_allows_relative():
    assert safe_next_path("/join/abc123") == "/join/abc123"


def test_safe_next_path_rejects_external_url():
    assert safe_next_path("https://evil.com/phish") is None
    assert safe_next_path("//evil.com/phish") is None
    assert safe_next_path("javascript:alert(1)") is None
    assert safe_next_path("evil.com/phish") is None
    assert safe_next_path("") is None
    assert safe_next_path(None) is None


def test_login_redirects_to_safe_next(client, db):
    _create_user(db)
    response = client.post(
        "/login?next=/join/abc123",
        data={"username": "aadhira", "password": VALID_PASSWORD, "next": "/join/abc123"},
    )
    assert response.status_code == 302
    assert response.location == "/join/abc123"


def test_login_ignores_external_next(client, db):
    _create_user(db)
    response = client.post(
        "/login",
        data={"username": "aadhira", "password": VALID_PASSWORD, "next": "https://evil.com"},
    )
    assert response.status_code == 302
    assert response.location == "/colony"


# -- signup -------------------------------------------------------------------

def test_signup_creates_user_and_logs_in(client, db):
    # Signup redirects to the "check your email" interstitial (email-based
    # recovery) instead of straight to the dashboard - already logged in.
    response = client.post("/signup", data=_signup_payload())
    assert response.status_code == 302
    assert response.location == "/check-email"
    assert User.query.filter_by(username="aadhira").count() == 1
    assert client.sent_emails[-1]["to"] == "aadhira@example.com"

    # Phase 4b: a brand-new signup's avatar is NULL (the onboarding
    # sentinel - see habitual.avatar.onboarding_redirect_or_none), so
    # /dashboard redirects to the commander step instead of rendering -
    # see tests/test_onboarding.py for the dedicated gate coverage.
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 302
    assert dashboard.location == "/commander?onboarding=1"


def test_signup_password_mismatch_rejected(client, db):
    response = client.post("/signup", data=_signup_payload(confirm_password="Different1!"))
    assert response.status_code == 200
    assert b"Passwords must match" in response.data
    assert User.query.count() == 0


def test_signup_invalid_timezone_falls_back(client, db):
    client.post("/signup", data=_signup_payload(timezone="Not/ARealZone"))
    user = User.query.filter_by(username="aadhira").first()
    assert user.timezone == "Asia/Kolkata"


def test_signup_stores_browser_detected_timezone(client, db):
    client.post("/signup", data=_signup_payload(timezone="America/New_York"))
    user = User.query.filter_by(username="aadhira").first()
    assert user.timezone == "America/New_York"


def test_signup_page_renders_exactly_one_timezone_field(client):
    # Regression: form.hidden_tag() auto-renders every HiddenField (including
    # "timezone" and "next"), which previously duplicated the explicitly
    # re-rendered, JS-populated timezone input. The browser then submitted
    # both, and the first (empty, JS never touches it) value always won,
    # silently discarding the real browser-detected timezone.
    response = client.get("/signup")
    assert response.data.count(b'name="timezone"') == 1
    assert response.data.count(b'name="next"') == 1


def test_signup_duplicate_username_rejected(client, db):
    _create_user(db)
    response = client.post("/signup", data=_signup_payload(name="Someone Else"))
    assert response.status_code == 200
    assert b"taken" in response.data
    assert User.query.count() == 1


# -- login: distinct errors + lockouts ----------------------------------------

def test_login_wrong_password_message(client, db):
    _create_user(db)
    response = client.post("/login", data={"username": "aadhira", "password": "wrong", "next": ""})
    assert b"Incorrect password" in response.data
    assert b"No account found" not in response.data


def test_login_unknown_username_message_links_to_signup(client, db):
    response = client.post("/login", data={"username": "ghost", "password": "whatever", "next": ""})
    assert b"No account found with that username" in response.data
    assert b'href="/signup' in response.data


def test_login_locks_after_five_failures(client, db):
    _create_user(db)
    for _ in range(5):
        client.post("/login", data={"username": "aadhira", "password": "wrong", "next": ""})

    user = User.query.filter_by(username="aadhira").first()
    assert user.failed_login_attempts == 5
    assert user.locked_until is not None
    assert _aware_utc(user.locked_until) > datetime.now(dt_timezone.utc)


def test_login_lockout_checked_before_password(client, db):
    user = _create_user(db)
    user.locked_until = datetime.now(dt_timezone.utc) + timedelta(minutes=10)
    db.session.commit()

    # Correct password, but still locked - lockout must be checked first.
    response = client.post("/login", data={"username": "aadhira", "password": VALID_PASSWORD, "next": ""})
    assert b"Too many failed attempts" in response.data


def test_successful_login_resets_lockout_counters(client, db):
    user = _create_user(db)
    user.failed_login_attempts = 3
    db.session.commit()

    client.post("/login", data={"username": "aadhira", "password": VALID_PASSWORD, "next": ""})

    user = User.query.filter_by(username="aadhira").first()
    assert user.failed_login_attempts == 0
    assert user.locked_until is None


# -- login: per-IP failure cap (covers unknown-username guessing) ------------

def test_login_ip_cap_blocks_after_twenty_failures_from_unknown_usernames(client, db):
    for i in range(20):
        response = client.post(
            "/login", data={"username": f"ghost{i}", "password": "whatever", "next": ""},
            headers={"X-Forwarded-For": "9.9.9.9"},
        )
    assert b"No account found" in response.data

    # The 21st attempt from the same IP is blocked outright, even with the
    # right username/password for an existing account.
    user = _create_user(db)
    response = client.post(
        "/login", data={"username": user.username, "password": VALID_PASSWORD, "next": ""},
        headers={"X-Forwarded-For": "9.9.9.9"},
    )
    assert b"Too many failed logins from this network" in response.data
    assert response.status_code == 200


def test_login_ip_cap_counts_wrong_passwords_too(client, db):
    # One real account with a wrong password, repeated past its own
    # 5-failure account lockout - once THAT lockout kicks in, the account
    # branch short-circuits before reaching the IP counter, so use fresh
    # usernames per attempt to isolate the IP cap on its own.
    for i in range(19):
        _create_user(db, username=f"user{i}")
        client.post(
            "/login", data={"username": f"user{i}", "password": "wrong", "next": ""},
            headers={"X-Forwarded-For": "8.8.8.8"},
        )
    from habitual.models import RateLimit
    row = RateLimit.query.filter_by(key="8.8.8.8", scope="login_ip").first()
    assert row.attempts == 19
    assert row.locked_until is None


def test_login_ip_failures_are_independent_per_ip(client, db):
    for i in range(20):
        client.post(
            "/login", data={"username": f"ghost{i}", "password": "whatever", "next": ""},
            headers={"X-Forwarded-For": "1.1.1.1"},
        )

    response = client.post(
        "/login", data={"username": "someoneelse", "password": "whatever", "next": ""},
        headers={"X-Forwarded-For": "2.2.2.2"},
    )
    assert b"No account found" in response.data  # not IP-limited, different IP


# -- misc routes ----------------------------------------------------------------

def test_check_username_reports_taken(client, db):
    _create_user(db)
    response = client.get("/auth/check-username?username=aadhira")
    assert b"taken" in response.data


def test_check_username_reports_available(client, db):
    response = client.get("/auth/check-username?username=freshname")
    assert b"available" in response.data


def test_logout_requires_login(client):
    response = client.post("/logout")
    assert response.status_code == 302
    assert "/login" in response.location


def test_logout_redirects_to_the_public_home_route(client, db):
    _create_user(db)
    client.post("/login", data={"username": "aadhira", "password": VALID_PASSWORD, "next": ""})

    response = client.post("/logout")

    assert response.status_code == 302
    assert response.location == "/"


def test_logout_clears_the_session(client, db):
    _create_user(db)
    client.post("/login", data={"username": "aadhira", "password": VALID_PASSWORD, "next": ""})
    assert client.get("/colony").status_code == 200  # confirms we were actually logged in

    client.post("/logout")

    # Every page behind @login_required must now bounce to login, not
    # render - the session itself is gone, not just this one request's
    # view of it.
    protected = client.get("/colony")
    assert protected.status_code == 302
    assert "/login" in protected.location


def test_logout_get_is_not_allowed(client, db):
    # The route is registered POST-only (habitual/auth.py) - Werkzeug's
    # own routing already 405s a GET before the view (or its
    # @login_required) ever runs, confirmed here for both an
    # authenticated and an anonymous request so this can't silently
    # regress into a 500 either way.
    _create_user(db)
    client.post("/login", data={"username": "aadhira", "password": VALID_PASSWORD, "next": ""})
    assert client.get("/logout").status_code == 405

    client.post("/logout")  # back to logged-out
    assert client.get("/logout").status_code == 405


def test_logout_without_csrf_token_is_rejected():
    # The app fixture's default TestConfig disables CSRF - needs its own
    # app instance with it enabled, same pattern test_base_layout.py's
    # test_htmx_header_satisfies_csrf already uses. CSRFProtect is global
    # (habitual/__init__.py), so logging in ALSO needs a real token here -
    # fetched from a real page the same way the browser's own meta tag
    # would issue one - to isolate the one thing under test (logout's own
    # CSRF check) from that.
    import re

    from habitual import create_app, db as _db
    from habitual.config import TestConfigWithCSRF

    app = create_app(TestConfigWithCSRF)
    with app.app_context():
        _db.create_all()
        user = User(name="Aadhira", username="aadhira", timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
        user.set_password(VALID_PASSWORD)
        _db.session.add(user)
        _db.session.commit()

        client = app.test_client()
        login_page = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', login_page).group(1)
        login_resp = client.post(
            "/login", data={"username": "aadhira", "password": VALID_PASSWORD, "next": "", "csrf_token": token},
        )
        assert login_resp.status_code == 302  # confirms we're actually logged in before the real check below

        rejected = client.post("/logout")  # no csrf_token field this time
        assert rejected.status_code == 400
