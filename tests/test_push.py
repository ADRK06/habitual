import re
import sys

from habitual import game
from habitual.models import PushSubscription, RateLimit, User
from habitual.push import (
    MAX_REMINDER_MINUTES,
    MIN_REMINDER_MINUTES,
    PUSH_SUBSCRIBE_CAP_PER_HOUR,
    PUSH_TEST_CAP_PER_HOUR,
    user_reminder_allowed,
)

VALID_PASSWORD = "Sup3r$ecret"

VALID_FCM_ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"
VALID_KEYS = {"p256dh": "a" * 87, "auth": "b" * 22}


def _login(client, db, username="pushuser"):
    user = User(name="Push User", username=username, timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    user.set_password(VALID_PASSWORD)
    db.session.add(user)
    db.session.commit()
    client.post("/login", data={"username": username, "password": VALID_PASSWORD, "next": ""})
    return user


def _subscription_payload(endpoint=VALID_FCM_ENDPOINT, **overrides):
    payload = {"endpoint": endpoint, "keys": dict(VALID_KEYS)}
    payload.update(overrides)
    return payload


# -- user_reminder_allowed (the rollout gate) --------------------------------


def test_gate_denies_everyone_when_unset(monkeypatch):
    monkeypatch.delenv("REMINDER_ALLOWED_USER_IDS", raising=False)
    assert user_reminder_allowed(User(id=1)) is False


def test_gate_denies_everyone_when_empty(monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "   ")
    assert user_reminder_allowed(User(id=1)) is False


def test_gate_allows_only_listed_ids(monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "1, 3,5")
    assert user_reminder_allowed(User(id=1)) is True
    assert user_reminder_allowed(User(id=3)) is True
    assert user_reminder_allowed(User(id=2)) is False


def test_gate_all_value_allows_everyone(monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    assert user_reminder_allowed(User(id=999)) is True


def test_gate_fails_safe_on_malformed_value(monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "not-a-number")
    assert user_reminder_allowed(User(id=1)) is False


# -- gate applied to routes --------------------------------------------------


def test_subscribe_404s_when_gate_closed(client, db, monkeypatch):
    monkeypatch.delenv("REMINDER_ALLOWED_USER_IDS", raising=False)
    _login(client, db)
    response = client.post("/push/subscribe", json=_subscription_payload())
    assert response.status_code == 404
    assert PushSubscription.query.count() == 0


def test_settings_404s_when_gate_closed(client, db, monkeypatch):
    monkeypatch.delenv("REMINDER_ALLOWED_USER_IDS", raising=False)
    _login(client, db)
    response = client.post("/push/settings", json={"reminder_minutes_local": 1200})
    assert response.status_code == 404


def test_push_test_404s_when_gate_closed(client, db, monkeypatch):
    monkeypatch.delenv("REMINDER_ALLOWED_USER_IDS", raising=False)
    _login(client, db)
    response = client.post("/push/test", json={})
    assert response.status_code == 404


def test_unsubscribe_works_even_when_gate_closed(client, db, monkeypatch):
    # A stale subscription from before the gate tightened must always be
    # removable - unsubscribe is the one route that never checks the gate.
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    client.post("/push/subscribe", json=_subscription_payload())
    monkeypatch.delenv("REMINDER_ALLOWED_USER_IDS", raising=False)

    response = client.post("/push/unsubscribe", json={"endpoint": VALID_FCM_ENDPOINT})

    assert response.status_code == 200
    assert PushSubscription.query.filter_by(user_id=user.id).count() == 0


def test_subscribe_succeeds_when_gated_in(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)

    response = client.post("/push/subscribe", json=_subscription_payload())

    assert response.status_code == 200
    row = PushSubscription.query.filter_by(user_id=user.id).first()
    assert row is not None
    assert row.endpoint == VALID_FCM_ENDPOINT
    assert row.p256dh == VALID_KEYS["p256dh"]
    assert row.auth == VALID_KEYS["auth"]


# -- SSRF allowlist -----------------------------------------------------------


def test_subscribe_rejects_non_https_endpoint(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    response = client.post(
        "/push/subscribe", json=_subscription_payload(endpoint="http://fcm.googleapis.com/fcm/send/abc")
    )
    assert response.status_code == 400
    assert PushSubscription.query.count() == 0


def test_subscribe_rejects_unknown_host(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    for endpoint in [
        "https://evil.example.com/steal",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/push",
        "https://notfcm.googleapis.com.evil.com/fcm/send/abc",
    ]:
        response = client.post("/push/subscribe", json=_subscription_payload(endpoint=endpoint))
        assert response.status_code == 400, f"{endpoint} should have been rejected"
    assert PushSubscription.query.count() == 0


def test_subscribe_rejects_non_standard_port(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    response = client.post(
        "/push/subscribe", json=_subscription_payload(endpoint="https://fcm.googleapis.com:8443/fcm/send/abc")
    )
    assert response.status_code == 400


def test_subscribe_accepts_every_allowlisted_host(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    endpoints = [
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/abc",
        "https://some-id.push.apple.com/abc",
        "https://wns2-par02p.notify.windows.com/abc",
    ]
    for i, endpoint in enumerate(endpoints):
        response = client.post("/push/subscribe", json=_subscription_payload(endpoint=endpoint))
        assert response.status_code == 200, f"{endpoint} should have been accepted"
    assert PushSubscription.query.count() == len(endpoints)


def test_subscribe_rejects_malformed_payload(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    for bad_payload in [
        {},
        {"endpoint": VALID_FCM_ENDPOINT},  # missing keys
        {"endpoint": VALID_FCM_ENDPOINT, "keys": {"p256dh": "x"}},  # missing auth
        {"endpoint": VALID_FCM_ENDPOINT, "keys": {"p256dh": "", "auth": "y"}},  # empty p256dh
        {"endpoint": 12345, "keys": dict(VALID_KEYS)},  # endpoint not a string
    ]:
        response = client.post("/push/subscribe", json=bad_payload)
        assert response.status_code == 400
    assert PushSubscription.query.count() == 0


def test_subscribe_rejects_oversized_body(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    huge_payload = _subscription_payload(junk="x" * 20_000)
    response = client.post("/push/subscribe", json=huge_payload)
    assert response.status_code == 413
    assert PushSubscription.query.count() == 0


# -- upsert / reassignment / cap ----------------------------------------------


def test_subscribe_same_endpoint_twice_is_an_upsert_not_an_error(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)

    client.post("/push/subscribe", json=_subscription_payload())
    response = client.post("/push/subscribe", json=_subscription_payload(keys={"p256dh": "c" * 87, "auth": "d" * 22}))

    assert response.status_code == 200
    rows = PushSubscription.query.filter_by(endpoint=VALID_FCM_ENDPOINT).all()
    assert len(rows) == 1
    assert rows[0].user_id == user.id
    assert rows[0].p256dh == "c" * 87  # updated, not duplicated


def test_subscribe_reassigns_shared_device_endpoint_to_new_user(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user_a = _login(client, db, username="device_user_a")
    client.post("/push/subscribe", json=_subscription_payload())
    client.post("/logout")  # not asserting on this - just dropping the session

    user_b = User(name="B", username="device_user_b", timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    user_b.set_password(VALID_PASSWORD)
    db.session.add(user_b)
    db.session.commit()
    client.post("/login", data={"username": "device_user_b", "password": VALID_PASSWORD, "next": ""})

    response = client.post("/push/subscribe", json=_subscription_payload())

    assert response.status_code == 200
    row = PushSubscription.query.filter_by(endpoint=VALID_FCM_ENDPOINT).first()
    assert row.user_id == user_b.id
    assert row.user_id != user_a.id
    assert PushSubscription.query.count() == 1  # reassigned in place, not duplicated


def test_subscribe_enforces_ten_subscription_cap(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    for n in range(10):
        db.session.add(PushSubscription(
            user_id=user.id, endpoint=f"https://fcm.googleapis.com/fcm/send/preexisting-{n}",
            p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
        ))
    db.session.commit()

    response = client.post("/push/subscribe", json=_subscription_payload(endpoint="https://fcm.googleapis.com/fcm/send/eleventh"))

    assert response.status_code == 400
    assert PushSubscription.query.filter_by(user_id=user.id).count() == 10


def test_subscribe_reassignment_never_counts_against_the_cap(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    for n in range(9):
        db.session.add(PushSubscription(
            user_id=user.id, endpoint=f"https://fcm.googleapis.com/fcm/send/preexisting-{n}",
            p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
        ))
    db.session.add(PushSubscription(
        user_id=user.id, endpoint=VALID_FCM_ENDPOINT, p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
    ))
    db.session.commit()
    assert PushSubscription.query.filter_by(user_id=user.id).count() == 10

    # Re-subscribing an EXISTING endpoint at the cap must still succeed.
    response = client.post("/push/subscribe", json=_subscription_payload())

    assert response.status_code == 200
    assert PushSubscription.query.filter_by(user_id=user.id).count() == 10


# -- unsubscribe ---------------------------------------------------------------


def test_unsubscribe_only_deletes_the_current_users_own_subscription(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    victim = User(name="V", username="victim", timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
    victim.set_password(VALID_PASSWORD)
    db.session.add(victim)
    db.session.commit()
    db.session.add(PushSubscription(
        user_id=victim.id, endpoint=VALID_FCM_ENDPOINT, p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
    ))
    db.session.commit()

    _login(client, db, username="attacker")
    response = client.post("/push/unsubscribe", json={"endpoint": VALID_FCM_ENDPOINT})

    assert response.status_code == 200  # no error either way - just doesn't touch someone else's row
    assert PushSubscription.query.filter_by(user_id=victim.id).count() == 1


# -- settings -------------------------------------------------------------------


def test_settings_updates_within_range(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)

    response = client.post("/push/settings", json={"reminder_minutes_local": 1200})

    assert response.status_code == 200
    assert db.session.get(User, user.id).reminder_minutes_local == 1200


def test_settings_rejects_out_of_range(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    for bad_value in [MIN_REMINDER_MINUTES - 1, MAX_REMINDER_MINUTES + 1, -1, 9999]:
        response = client.post("/push/settings", json={"reminder_minutes_local": bad_value})
        assert response.status_code == 400
    assert db.session.get(User, user.id).reminder_minutes_local is None


def test_settings_rejects_non_integer(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    for bad_value in ["1200", 1200.5, True]:
        response = client.post("/push/settings", json={"reminder_minutes_local": bad_value})
        assert response.status_code == 400


def test_settings_allows_turning_off_with_null(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    client.post("/push/settings", json={"reminder_minutes_local": 1200})

    response = client.post("/push/settings", json={"reminder_minutes_local": None})

    assert response.status_code == 200
    assert db.session.get(User, user.id).reminder_minutes_local is None


# -- /push/test -----------------------------------------------------------------


def test_push_test_sends_to_every_subscription(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    for n in range(3):
        db.session.add(PushSubscription(
            user_id=user.id, endpoint=f"https://fcm.googleapis.com/fcm/send/dev-{n}",
            p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
        ))
    db.session.commit()

    calls = []
    monkeypatch.setattr("habitual.push.send_push", lambda subscription, payload: (calls.append(subscription.endpoint), True)[1])

    response = client.post("/push/test", json={})

    assert response.status_code == 200
    data = response.get_json()
    assert data == {"ok": True, "sent": 3, "of": 3}
    assert len(calls) == 3


def test_push_test_with_no_subscriptions(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)
    response = client.post("/push/test", json={})
    assert response.status_code == 400
    assert response.get_json()["reason"] == "no_subscriptions"


def test_push_test_rate_limited_after_cap(client, db, monkeypatch):
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    user = _login(client, db)
    db.session.add(PushSubscription(
        user_id=user.id, endpoint=VALID_FCM_ENDPOINT, p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
    ))
    db.session.commit()
    monkeypatch.setattr("habitual.push.send_push", lambda subscription, payload: True)

    for _ in range(PUSH_TEST_CAP_PER_HOUR):
        response = client.post("/push/test", json={})
        assert response.status_code == 200

    response = client.post("/push/test", json={})
    assert response.status_code == 429


# -- subscribe rate limit -------------------------------------------------------


def test_subscribe_rate_limited_after_cap(client, db, monkeypatch):
    # Re-subscribes the SAME endpoint repeatedly (the reassignment/upsert
    # path - see above) so this exercises only the rate limiter, never the
    # separate 10-distinct-subscription cap.
    monkeypatch.setenv("REMINDER_ALLOWED_USER_IDS", "all")
    _login(client, db)

    for _ in range(PUSH_SUBSCRIBE_CAP_PER_HOUR):
        response = client.post("/push/subscribe", json=_subscription_payload())
        assert response.status_code == 200

    response = client.post("/push/subscribe", json=_subscription_payload())
    assert response.status_code == 429


# -- CSRF (needs a real app with WTF_CSRF_ENABLED, not the default client fixture) --


def test_subscribe_requires_csrf_token():
    from habitual import create_app, db as _db
    from habitual.config import TestConfigWithCSRF

    app = create_app(TestConfigWithCSRF)
    with app.app_context():
        _db.create_all()
        client = app.test_client()

        html = client.get("/").get_data(as_text=True)
        token = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)

        username = "csrfuser"
        user = User(name="C", username=username, timezone="Asia/Kolkata", avatar=dict(game.DEFAULT_AVATAR))
        user.set_password(VALID_PASSWORD)
        _db.session.add(user)
        _db.session.commit()
        client.post(
            "/login", data={"username": username, "password": VALID_PASSWORD, "next": ""},
            headers={"X-CSRFToken": token},
        )

        import os
        os.environ["REMINDER_ALLOWED_USER_IDS"] = "all"
        try:
            rejected = client.post("/push/subscribe", json=_subscription_payload())
            assert rejected.status_code == 400
            assert PushSubscription.query.count() == 0

            accepted = client.post("/push/subscribe", json=_subscription_payload(), headers={"X-CSRFToken": token})
            assert accepted.status_code == 200
        finally:
            del os.environ["REMINDER_ALLOWED_USER_IDS"]

        _db.drop_all()


# -- lazy import (Stage 0 amendment) --------------------------------------------


def test_importing_habitual_push_does_not_import_pywebpush_or_aiohttp():
    for module_name in list(sys.modules):
        if module_name == "pywebpush" or module_name.startswith("pywebpush.") or \
           module_name == "aiohttp" or module_name.startswith("aiohttp."):
            del sys.modules[module_name]

    import importlib
    import habitual.push
    importlib.reload(habitual.push)

    assert "pywebpush" not in sys.modules
    assert "aiohttp" not in sys.modules


def test_send_push_returns_false_without_raising_when_vapid_unset(db, monkeypatch):
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("VAPID_CLAIMS_SUB", raising=False)
    from habitual.push import send_push

    subscription = PushSubscription(
        user_id=1, endpoint=VALID_FCM_ENDPOINT, p256dh=VALID_KEYS["p256dh"], auth=VALID_KEYS["auth"],
    )
    result = send_push(subscription, {"title": "x", "body": "y"})
    assert result is False
