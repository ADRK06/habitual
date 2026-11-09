import re

from flask import flash

from habitual import create_app, db
from habitual.config import TestConfigWithCSRF
from habitual.models import User


def test_home_renders_base_layout(client):
    response = client.get("/")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'name="csrf-token"' in html
    assert "htmx.min.js" in html
    assert "alpinejs" in html
    assert "Habitual" in html


def test_landing_page_has_ctas_and_sections(client):
    html = client.get("/").get_data(as_text=True)

    assert "Create account" in html
    assert html.count("Start your streak") >= 2
    assert "Log in" in html
    assert "daily crown" in html.lower()
    assert "Know your patterns" in html
    assert "level" not in html.lower()
    assert "Play your habits." in html
    assert "aadhira" not in html.lower()


def test_authenticated_user_redirected_from_home_to_colony(client, db):
    # /colony replaced /dashboard as the post-login home in Phase 4a -
    # /dashboard itself is unchanged, still reachable from the HABITS nav
    # item, just no longer where a logged-in visit to "/" lands.
    user = User(name="Aadhira", username="redirecttest")
    user.set_password("Sup3r$ecret")
    db.session.add(user)
    db.session.commit()

    client.post("/login", data={"username": "redirecttest", "password": "Sup3r$ecret", "next": ""})
    response = client.get("/")

    assert response.status_code == 302
    assert response.location == "/colony"


def test_authenticated_pages_are_marked_no_store_not_bfcache_eligible(client, db):
    # Caught live in the browser while verifying logout: Chrome's bfcache
    # restores a page's exact rendered DOM (name, avatar, nav) on Back
    # without recontacting the server - after logout, that can show a
    # stale "still logged in"-looking page even though the session is
    # genuinely gone. no-store on every authenticated response is what
    # makes Back re-fetch for real instead of restoring that snapshot.
    user = User(name="Aadhira", username="cachecheck")
    user.set_password("Sup3r$ecret")
    db.session.add(user)
    db.session.commit()
    client.post("/login", data={"username": "cachecheck", "password": "Sup3r$ecret", "next": ""})

    response = client.get("/colony")

    assert response.headers.get("Cache-Control") == "no-store"


def test_logged_out_pages_are_not_marked_no_store(client):
    # Landing/login aren't personalized - no reason to defeat the
    # browser's own caching for them.
    response = client.get("/")
    assert response.headers.get("Cache-Control") != "no-store"


def test_flashed_message_with_quotes_does_not_break_page(app, client):
    @app.get("/__test_flash")
    def _test_flash():
        # A double-quote in the message used to break x-init="..." (tojson's
        # output is a raw double-quoted JSON string, embedded in a
        # double-quoted HTML attribute).
        flash('Say "hello" to htmx', "success")
        return "set"

    client.get("/__test_flash")
    html = client.get("/").get_data(as_text=True)

    assert 'id="flashed-messages"' in html
    assert 'Say \\"hello\\" to htmx' in html
    # The rest of the document must still be intact, not swallowed into a
    # broken attribute.
    assert "</body>" in html
    assert "htmx.min.js" in html


def test_htmx_header_satisfies_csrf():
    app = create_app(TestConfigWithCSRF)

    @app.post("/__test_csrf_echo")
    def _csrf_echo():
        return "ok"

    with app.app_context():
        db.create_all()

        client = app.test_client()

        # Real page load: this is what actually issues the session-bound token,
        # the same way base.html's meta tag would for a real HTMX request.
        html = client.get("/").get_data(as_text=True)
        token = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)

        rejected = client.post("/__test_csrf_echo")
        assert rejected.status_code == 400

        accepted = client.post("/__test_csrf_echo", headers={"X-CSRFToken": token})
        assert accepted.status_code == 200

        db.drop_all()
