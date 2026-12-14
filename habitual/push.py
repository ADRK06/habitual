"""Web push reminders (Phase 10) - subscribe/unsubscribe/settings/test
backend only (Stage 2 of the approved plan). No decision logic, no
scheduler, no UI yet - those are Stage 3/4. `pywebpush` is imported
lazily, inside send_push only, never at this module's top level (Stage 0
amendment on the approved plan): an import failure there can only ever
break one send attempt, never importing habitual.push itself, so any page
that merely checks user_reminder_allowed (or anything else in this
module) pays nothing for pywebpush's own non-trivial import cost
(aiohttp, cryptography) - see tests/test_push.py's import-isolation test.
"""
import json
import os
from datetime import datetime, timezone as dt_timezone
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from habitual import db
from habitual.auth import _check_rate_limit
from habitual.models import PushSubscription

push = Blueprint("push", __name__)

MAX_SUBSCRIPTIONS_PER_USER = 10
MAX_ENDPOINT_LENGTH = 512
MAX_KEY_LENGTH = 256  # p256dh/auth are short base64url strings in practice (~87/22 chars)
MAX_TIMEZONE_LENGTH = 50
MAX_BODY_BYTES = 8 * 1024  # generous - a real subscription JSON is well under 1KB

MIN_REMINDER_MINUTES = 480  # 08:00 local
MAX_REMINDER_MINUTES = 1290  # 21:30 local - this range IS the quiet-hours enforcement

RL_SCOPE_PUSH_SUBSCRIBE = "push_subscribe"
RL_SCOPE_PUSH_UNSUBSCRIBE = "push_unsubscribe"
RL_SCOPE_PUSH_TEST = "push_test"

PUSH_SUBSCRIBE_CAP_PER_HOUR = 20
PUSH_UNSUBSCRIBE_CAP_PER_HOUR = 20
PUSH_TEST_CAP_PER_HOUR = 3

TEST_PAYLOAD = {
    "title": "Habitual",
    "body": "Test notification - reminders are working.",
    "icon": "/static/art/pwa_icon_192.png",
    "badge": "/static/art/pwa_icon_192.png",
    "tag": "habitual-test",
}

# SSRF allowlist: the real push-service hosts browsers actually hand back
# from pushManager.subscribe(). A subscribe payload's `endpoint` is a URL
# THE CLIENT supplies and we go on to make outbound HTTP requests to it on
# a schedule forever - without this, a malicious client could register an
# endpoint pointing at an internal service or an attacker's own server.
_EXACT_ALLOWED_HOSTS = {
    "fcm.googleapis.com",  # Chrome/Chromium/Edge/Samsung Internet (FCM)
    "updates.push.services.mozilla.com",  # Firefox (Mozilla autopush)
    "web.push.apple.com",  # Safari/iOS/macOS
}
_ALLOWED_HOST_SUFFIXES = (
    ".push.apple.com",  # Apple spreads some subscriptions across subdomains of this
    ".notify.windows.com",  # legacy Edge/WNS, e.g. wns2-par02p.notify.windows.com
)


def _endpoint_host_allowed(hostname):
    if not hostname:
        return False
    hostname = hostname.lower()
    if hostname in _EXACT_ALLOWED_HOSTS:
        return True
    return any(hostname.endswith(suffix) for suffix in _ALLOWED_HOST_SUFFIXES)


def _validate_subscription_payload(data):
    """Returns (endpoint, p256dh, auth, browser_timezone) if `data` looks
    like a real browser PushSubscription.toJSON() (plus our own optional
    browser_timezone field), else None. https-only, default port only,
    host must be on the allowlist above - never trusts a caller-supplied
    endpoint blindly."""
    if not isinstance(data, dict):
        return None
    endpoint = data.get("endpoint")
    keys = data.get("keys")
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > MAX_ENDPOINT_LENGTH:
        return None
    if not isinstance(keys, dict):
        return None

    parsed = urlsplit(endpoint)
    if parsed.scheme != "https":
        return None
    if parsed.port is not None and parsed.port != 443:
        return None
    if not _endpoint_host_allowed(parsed.hostname):
        return None

    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not isinstance(p256dh, str) or not isinstance(auth, str):
        return None
    if not p256dh or not auth or len(p256dh) > MAX_KEY_LENGTH or len(auth) > MAX_KEY_LENGTH:
        return None

    browser_timezone = data.get("browser_timezone")
    if not isinstance(browser_timezone, str) or len(browser_timezone) > MAX_TIMEZONE_LENGTH:
        browser_timezone = None

    return endpoint, p256dh, auth, browser_timezone


def user_reminder_allowed(user):
    """Single source of truth for the Phase 10 rollout gate - read from
    REMINDER_ALLOWED_USER_IDS fresh on every call (never cached), so an
    env var flip takes effect on the very next request after a redeploy.
    Unset/empty -> nobody. The literal value "all" -> everyone. Otherwise
    a comma-separated list of user ids -> only those. Used identically by
    every route below, the Commander UI (Stage 3), and the scheduler
    (Stage 4) - one helper, so the UI and backend can never drift out of
    sync with each other."""
    raw = (os.environ.get("REMINDER_ALLOWED_USER_IDS") or "").strip()
    if not raw:
        return False
    if raw.lower() == "all":
        return True
    try:
        allowed_ids = {int(part.strip()) for part in raw.split(",") if part.strip()}
    except ValueError:
        return False
    return user.id in allowed_ids


def _require_reminder_access():
    if not user_reminder_allowed(current_user):
        abort(404)


def _enforce_rate_limit(scope, cap):
    now = datetime.now(dt_timezone.utc)
    allowed = _check_rate_limit(f"user:{current_user.id}", scope, cap, 0, now)
    db.session.commit()
    if not allowed:
        abort(429)


def _reject_oversized_body():
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        abort(413)


@push.post("/push/subscribe")
@login_required
def subscribe():
    _require_reminder_access()
    _enforce_rate_limit(RL_SCOPE_PUSH_SUBSCRIBE, PUSH_SUBSCRIBE_CAP_PER_HOUR)
    _reject_oversized_body()

    parsed = _validate_subscription_payload(request.get_json(silent=True))
    if parsed is None:
        abort(400)
    endpoint, p256dh, auth, browser_timezone = parsed

    def _reassign(existing):
        existing.user_id = current_user.id
        existing.p256dh = p256dh
        existing.auth = auth
        existing.browser_timezone = browser_timezone

    existing = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if existing is not None:
        # Upsert by endpoint, with reassignment - a shared device where a
        # different user logs in and also turns reminders on takes over
        # the row instead of being rejected as a conflict. Never counts
        # against the 10-subscription cap below (nothing new is created).
        _reassign(existing)
        db.session.commit()
        return jsonify({"ok": True}), 200

    if PushSubscription.query.filter_by(user_id=current_user.id).count() >= MAX_SUBSCRIPTIONS_PER_USER:
        abort(400)

    db.session.add(PushSubscription(
        user_id=current_user.id, endpoint=endpoint, p256dh=p256dh, auth=auth, browser_timezone=browser_timezone,
    ))
    try:
        db.session.commit()
    except IntegrityError:
        # A near-simultaneous duplicate insert of the same endpoint (two
        # tabs subscribing at once) - fall back to the reassignment path
        # instead of erroring.
        db.session.rollback()
        existing = PushSubscription.query.filter_by(endpoint=endpoint).first()
        if existing is None:
            raise
        _reassign(existing)
        db.session.commit()
    return jsonify({"ok": True}), 200


@push.post("/push/unsubscribe")
@login_required
def unsubscribe():
    # Deliberately NOT gated by user_reminder_allowed - a user outside the
    # rollout who somehow still holds a stale subscription (e.g. the gate
    # was tightened after they'd already subscribed) must always be able
    # to remove it.
    _enforce_rate_limit(RL_SCOPE_PUSH_UNSUBSCRIBE, PUSH_UNSUBSCRIBE_CAP_PER_HOUR)
    _reject_oversized_body()

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    endpoint = data.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > MAX_ENDPOINT_LENGTH:
        abort(400)

    PushSubscription.query.filter_by(endpoint=endpoint, user_id=current_user.id).delete()
    db.session.commit()
    return jsonify({"ok": True}), 200


@push.post("/push/settings")
@login_required
def settings():
    _require_reminder_access()
    _reject_oversized_body()

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "reminder_minutes_local" not in data:
        abort(400)
    value = data["reminder_minutes_local"]
    if value is not None:
        # bool is an int subclass in Python - explicitly excluded so
        # {"reminder_minutes_local": true} doesn't silently become 1.
        if not isinstance(value, int) or isinstance(value, bool):
            abort(400)
        if not (MIN_REMINDER_MINUTES <= value <= MAX_REMINDER_MINUTES):
            abort(400)

    current_user.reminder_minutes_local = value
    db.session.commit()
    return jsonify({"ok": True, "reminder_minutes_local": value}), 200


@push.post("/push/test")
@login_required
def test():
    _require_reminder_access()
    _enforce_rate_limit(RL_SCOPE_PUSH_TEST, PUSH_TEST_CAP_PER_HOUR)

    subscriptions = PushSubscription.query.filter_by(user_id=current_user.id).all()
    if not subscriptions:
        return jsonify({"ok": False, "reason": "no_subscriptions"}), 400

    sent = sum(1 for subscription in subscriptions if send_push(subscription, TEST_PAYLOAD))
    return jsonify({"ok": True, "sent": sent, "of": len(subscriptions)}), 200


def send_push(subscription, payload, timeout=5):
    """Sends one Web Push message to `subscription`. Never raises - same
    contract as habitual.mailer.send_email. On a 404/410 (the push
    service itself reports the subscription is dead) the row is deleted
    here, same auto-cleanup idea as an undeliverable email just getting
    logged and dropped. Logs a short fixed reason code only, never the
    payload or subscription keys."""
    private_key = os.environ.get("VAPID_PRIVATE_KEY")
    claims_sub = os.environ.get("VAPID_CLAIMS_SUB")
    if not private_key or not claims_sub:
        current_app.logger.error("push send failed: reason=vapid_not_configured")
        return False

    try:
        from pywebpush import WebPushException, webpush  # deliberately lazy - see module docstring
    except ImportError:
        current_app.logger.error("push send failed: reason=pywebpush_import_error")
        return False

    try:
        webpush(
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
            },
            data=json.dumps(payload),
            vapid_private_key=private_key,
            vapid_claims={"sub": claims_sub},
            timeout=timeout,
        )
    except WebPushException as e:
        status_code = getattr(getattr(e, "response", None), "status_code", None)
        if status_code in (404, 410):
            db.session.delete(subscription)
            db.session.commit()
            current_app.logger.info("push send: reason=dead_subscription_removed")
        else:
            current_app.logger.error(f"push send failed: reason=webpush_exception status={status_code}")
        return False
    except Exception:
        current_app.logger.error("push send failed: reason=unexpected_error")
        return False

    subscription.last_notified_at = datetime.now(dt_timezone.utc)
    db.session.commit()
    return True
