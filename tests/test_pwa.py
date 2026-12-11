import json
from pathlib import Path

from habitual import game
from habitual.models import User

STATIC_DIR = Path(__file__).resolve().parent.parent / "habitual" / "static"
VALID_PASSWORD = "Sup3r$ecret"


def _login(client, db, username="aadhira"):
    user = User(name="Aadhira", username=username, timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    user.set_password(VALID_PASSWORD)
    db.session.add(user)
    db.session.commit()
    client.post("/login", data={"username": username, "password": VALID_PASSWORD, "next": ""})
    return user


def test_manifest_is_valid_json_with_required_fields_and_icons_exist(client):
    response = client.get("/static/manifest.webmanifest")

    assert response.status_code == 200
    manifest = json.loads(response.get_data(as_text=True))

    assert manifest["name"] == "Habitual"
    assert manifest["short_name"] == "Habitual"
    assert manifest["start_url"] == "/colony"
    assert manifest["scope"] == "/"
    assert manifest["display"] == "standalone"
    assert manifest["background_color"] == "#0C0F14"
    assert manifest["theme_color"] == "#0C0F14"

    assert len(manifest["icons"]) == 3
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert sizes == {"192x192", "512x512"}
    purposes = {icon["purpose"] for icon in manifest["icons"]}
    assert purposes == {"any", "maskable"}

    for icon in manifest["icons"]:
        assert icon["src"].startswith("/static/")
        icon_path = STATIC_DIR / icon["src"].removeprefix("/static/")
        assert icon_path.exists(), f"{icon['src']} listed in the manifest but missing on disk"


def test_manifest_is_served_with_the_manifest_content_type(client):
    response = client.get("/static/manifest.webmanifest")

    assert response.content_type.startswith("application/manifest+json")


def test_service_worker_returns_js_with_no_cache_not_no_store(client):
    response = client.get("/sw.js")

    assert response.status_code == 200
    assert "javascript" in response.content_type
    assert response.headers.get("Cache-Control") == "no-cache"


def test_service_worker_cache_name_is_versioned(client):
    body = client.get("/sw.js").get_data(as_text=True)

    assert "CACHE_NAME" in body
    # No VERCEL_GIT_COMMIT_SHA set in tests, so the version constant falls
    # back to "dev" - see habitual.service_worker.
    assert 'CACHE_VERSION = "dev"' in body
    assert 'CACHE_NAME = "habitual-static-" + CACHE_VERSION' in body


def test_service_worker_never_references_html_routes(client):
    # The worker must only ever list STATIC asset path prefixes and its
    # own offline/manifest files - never a real page route, which would
    # mean it's (mis)handling personalized HTML instead of leaving it to
    # the network every time.
    body = client.get("/sw.js").get_data(as_text=True)

    for route in ("/colony", "/dashboard", "/habits", "/rooms", "/login", "/signup", "/commander"):
        assert route not in body

    assert "/static/css/" in body
    assert "/static/offline.html" in body


def test_authenticated_pages_still_send_no_store(client, db):
    _login(client, db)

    response = client.get("/colony")

    assert response.headers.get("Cache-Control") == "no-store"


def test_sw_and_manifest_and_static_are_exempt_from_no_store_while_authenticated(client, db):
    _login(client, db)

    sw_response = client.get("/sw.js")
    manifest_response = client.get("/static/manifest.webmanifest")
    icon_response = client.get("/static/art/pwa_icon_192.png")

    assert sw_response.headers.get("Cache-Control") != "no-store"
    assert manifest_response.headers.get("Cache-Control") != "no-store"
    assert icon_response.headers.get("Cache-Control") != "no-store"


def test_commander_page_renders_the_install_hint(client, db):
    _login(client, db)

    html = client.get("/commander").get_data(as_text=True)

    assert 'data-pwa-install-banner' in html
    assert "beforeinstallprompt" in html
    assert "Tap Share, then Add to Home Screen" in html
    assert "Install app" in html
