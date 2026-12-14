import mimetypes
import os

from flask import Flask, redirect, render_template, request, url_for
from flask_login import LoginManager, current_user
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect

from habitual import points
from habitual.config import Config

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
csrf = CSRFProtect()

# Not every platform's mimetypes database already knows this extension -
# registering it explicitly means /manifest.webmanifest always gets served
# with the right content type regardless of environment, instead of relying
# on whatever happens to be installed.
mimetypes.add_type("application/manifest+json", ".webmanifest")


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)
    login_manager.login_view = "auth.login"

    from habitual import models  # noqa: F401 registers models with SQLAlchemy/Migrate
    from habitual.auth import auth as auth_blueprint
    from habitual.avatar import avatar as avatar_blueprint
    from habitual.colony import colony as colony_blueprint
    from habitual.habits import habits as habits_blueprint
    from habitual.push import push as push_blueprint
    from habitual.rooms import rooms as rooms_blueprint
    from habitual.cli import admin_reset_password, dev_backdate, send_test_email
    from habitual.errors import forbidden, not_found, rate_limited, server_error

    app.register_blueprint(auth_blueprint)
    app.register_blueprint(avatar_blueprint)
    app.register_blueprint(colony_blueprint)
    app.register_blueprint(habits_blueprint)
    app.register_blueprint(push_blueprint)
    app.register_blueprint(rooms_blueprint)

    if app.config.get("HABITUAL_DEV"):
        from habitual.dev import dev as dev_blueprint

        app.register_blueprint(dev_blueprint)
    app.cli.add_command(dev_backdate)
    app.cli.add_command(admin_reset_password)
    app.cli.add_command(send_test_email)
    app.register_error_handler(404, not_found)
    app.register_error_handler(403, forbidden)
    app.register_error_handler(429, rate_limited)
    app.register_error_handler(500, server_error)

    @app.context_processor
    def inject_freeze_constants():
        # So templates never hard-code the price/cap as a copy of the
        # numbers in points.py (the single source of truth) that could
        # silently drift from them - available in every template, not just
        # the handful that happen to pass them explicitly.
        return {"FREEZE_COST": points.FREEZE_COST, "MAX_UNUSED_FREEZES": points.MAX_UNUSED_FREEZES}

    @app.context_processor
    def inject_avatar_layers():
        # The header avatar (sidebar.html/phone_hud.html) needs this on
        # EVERY authenticated page - computed here, not threaded through
        # each route's own context dict, since nav_balance/nav_streak
        # already shows that approach is easy to miss at some call sites
        # (habits._dashboard_context and a few room views set those two
        # independently, bypassing habits.nav_shell_context entirely).
        # A context processor is always correct regardless of which
        # route rendered the page.
        if not current_user.is_authenticated:
            return {}
        from habitual import game
        from habitual.avatar import avatar_layer_filenames
        return {"nav_avatar_layers": avatar_layer_filenames(current_user.avatar or game.DEFAULT_AVATAR)}

    @app.get("/")
    def home():
        if current_user.is_authenticated:
            return redirect(url_for("colony.colony_home"))
        return render_template("landing.html")

    @app.get("/sw.js")
    def service_worker():
        # Must be served from the site root, not /static/js/, so its
        # default scope covers the whole app ("/") without also needing a
        # Service-Worker-Allowed response header. Rendered as a template
        # (not a plain static file) only so CACHE_VERSION can be baked in -
        # VERCEL_GIT_COMMIT_SHA is set automatically by Vercel on every
        # deploy, so the cache name changes, and the old one gets swept on
        # "activate", with zero new env var/config to maintain. "dev" is
        # only ever seen locally, where there's no deploy to key off of.
        response = app.make_response(
            render_template("sw.js", cache_version=os.environ.get("VERCEL_GIT_COMMIT_SHA", "dev"))
        )
        response.mimetype = "application/javascript"
        # Deliberately no-cache, not no-store: the browser must always
        # revalidate with the server before using its own copy, so a new
        # deploy's worker (and its new CACHE_VERSION) is picked up on the
        # very next load instead of being stuck on a stale cached worker -
        # but no-store would also strip this from the disable_bfcache
        # hook's exemption list in spirit, since no-store already implies
        # "never cache", which isn't what this route wants to say.
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.after_request
    def disable_bfcache_for_authenticated_pages(response):
        # Chrome's back-forward cache restores a page's exact rendered DOM
        # (name, avatar, nav - everything) when the user hits Back, without
        # re-contacting the server at all - so after logout, Back can show
        # that stale snapshot even though the session itself is genuinely
        # gone (any real click/submit from it correctly bounces to login;
        # this is a pure visual leak, not an auth bypass, but a real one on
        # a shared/public computer). no-store makes a page ineligible for
        # bfcache, forcing Back to re-fetch from the server instead, which
        # then sees the cleared session and redirects to login for real.
        # Global, like inject_avatar_layers above, not threaded per-route -
        # a per-route header is exactly the kind of thing that's easy to
        # miss on a new page (same lesson nav_balance/nav_streak taught).
        # Skips static files (css/fonts/art/manifest.webmanifest, all
        # served via the "static" endpoint) and /sw.js itself - none of
        # those are sensitive, and no-store would both waste the browser's
        # own cache for them and stomp the service worker route's own
        # deliberate no-cache header (see service_worker above) with a
        # stricter one it didn't ask for.
        if current_user.is_authenticated and request.endpoint not in ("static", "service_worker"):
            response.headers["Cache-Control"] = "no-store"
        return response

    return app
