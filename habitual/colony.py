from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy import func
from wtforms import HiddenField, StringField
from wtforms.validators import DataRequired, Length, ValidationError

from habitual import db, game
from habitual.habits import (
    CATEGORY_DISPLAY_NAME, _best_current_streak, _habit_view, _header_stats, _is_ended_fleet_habit, _user_habits,
    nav_shell_context,
)
from habitual.models import Checkin, Colony, Habit
from habitual.utils.time import local_today

colony = Blueprint("colony", __name__)


def _get_or_create_colony(user):
    """One colony per user, auto-created on first visit rather than a
    migration backfill, so a user created before this phase shipped gets
    one the moment they load the page, same idea as every other lazily-
    computed thing in this app. `look` is set explicitly to the starter
    default (same explicitness the pre-4b code used for planet_type, now
    legacy - see Colony's docstring) rather than relying solely on the
    column's own default."""
    existing = Colony.query.filter_by(user_id=user.id).first()
    if existing is not None:
        return existing
    new_colony = Colony(
        user_id=user.id, name=f"{user.name}'s Colony", created_on=local_today(user), look=dict(game.DEFAULT_LOOK),
    )
    db.session.add(new_colony)
    db.session.commit()
    return new_colony


def _category_checkin_counts(user):
    """{category: lifetime check-in count} for every habit this user has
    ever had - active, archived, solo or fleet - in one grouped query
    (not N+1). Archived habits count (same reasoning as the daily Energy
    cap and badges' lifetime achievement counting: archiving must never
    look like progress lost, and must never be a way to "reset" a
    building's level either). Fleet habits count too, for free - they're
    normal Habit rows with a category copied from their room at join/
    create time (see rooms.py), so this query doesn't need to know or
    care whether a habit is solo or fleet."""
    rows = (
        db.session.query(Habit.category, func.count(Checkin.id))
        .join(Checkin, Checkin.habit_id == Habit.id)
        .filter(Habit.user_id == user.id)
        .group_by(Habit.category)
        .all()
    )
    return {category: count for category, count in rows}


def level_up_for_checkin(habit, user):
    """(building_type, old_level, new_level) for the building `habit`'s
    category powers, comparing habitual.game.level_for_checkins just
    before and after the check-in that was just committed. Must only be
    called once, right after habits.checkin() commits a genuinely NEW
    Checkin row (never on a duplicate/suppressed attempt, and never from
    a GET route/page load - decision 4) - that guarantee is what lets
    this derive "before" as count-1 instead of re-querying a snapshot
    from before the commit.

    Every building, Custom Module included, reads only its OWN category's
    count - a check-in always advances exactly one building, the one for
    its habit's category (Custom Module's is "other" - see game.py's
    BUILDING_TYPE_FOR_CATEGORY)."""
    building_type = game.BUILDING_TYPE_FOR_CATEGORY.get(habit.category, game.CUSTOM_MODULE)
    category_counts = _category_checkin_counts(user)
    count_after = category_counts.get(habit.category, 0)
    return building_type, game.level_for_checkins(count_after - 1), game.level_for_checkins(count_after)


# Display only (not a game rule, so it lives here rather than game.py).
BUILDING_DISPLAY_NAME = {
    game.DEFENSE_TOWER: "Defense Tower",
    game.RESEARCH_LAB: "Research Lab",
    game.POWER_REACTOR: "Power Reactor",
    game.BIODOME: "Biodome",
    game.OBSERVATORY: "Observatory",
    game.CUSTOM_MODULE: "Custom Module",
}

# CATEGORY_DISPLAY_NAME (imported above, from habitual.habits) is the
# label shown on a still-locked tile ("Fitness 7/10"), not the building's
# own name (it isn't built yet).

# One-line "what it will do" note for the tile's hover/tap card - no
# building has any gameplay effect yet (Phase 4a is visuals-only), so
# every note is future-tensed and tagged "(coming soon)". Wording drawn
# from docs/COLONIES_GAME_PLAN.md's building table, not invented here.
BUILDING_EFFECT_NOTE = {
    game.DEFENSE_TOWER: "Will block storm damage (coming soon)",
    game.RESEARCH_LAB: "Will unlock new building designs (coming soon)",
    game.POWER_REACTOR: "Will give a small Energy bonus on every check-in (coming soon)",
    game.BIODOME: "Will grow your colony's population (coming soon)",
    game.OBSERVATORY: "Will reveal rare events and new planets (coming soon)",
    game.CUSTOM_MODULE: "Purely cosmetic - you'll pick its design (coming soon)",
}

# Native pixel size of planet_render_rust_clean.png (and the sprites
# below) - habitual/templates/partials/colony_panel.html displays it at
# an exact 5x (240px), the PLANET_SCALE every slot position/size here
# assumes.
PLANET_NATIVE_SIZE = 48
PLANET_SCALE = 5

# Fixed (left, top, width, height) in planet_render_rust_clean.png's own
# 48x48 pixel grid for each building's cluster sprite (habitual/static/
# art/planet_building_<type>_lv<N>.png) - round 3 of the Phase 4a planet-
# buildings follow-up. These decompose the ORIGINAL planet_render_rust.
# png's own baked decorations (antenna, green dome, two window blocks, a
# far-rim block) into per-building clusters, so built up to LV3 the
# planet reproduces that original bake - see scripts/make_sprites.py's
# PLANET_CLUSTER_PIXELS docstring for the exact mapping/rationale. Each
# value here is CLUSTER_ANCHORS[type] + _cluster_bbox_offset(type) (that
# script's own helpers) - a fixed box that's the same size at every
# level (LV1/LV2 just leave more of it transparent), which is what lets
# this dict be static: no Pillow dependency here (dev-only, see
# requirements-dev.txt), so this can't read the PNGs or recompute these
# itself. Keep in sync if that art changes.
#
# Round 4 (approved LV1-readability fix) enlarged biodome's and custom_
# module's full clusters (7->10px and 5->10px) so their LV1 alone is
# readable - CLUSTER_ANCHORS didn't move, but their bounding boxes grew,
# so those two rows below changed; the other four are untouched.
BUILDING_SLOTS = {
    game.DEFENSE_TOWER: (21, 0, 2, 12),
    game.BIODOME: (25, 8, 6, 3),
    game.RESEARCH_LAB: (13, 9, 6, 5),
    game.POWER_REACTOR: (9, 14, 5, 5),
    game.OBSERVATORY: (31, 11, 7, 5),
    game.CUSTOM_MODULE: (23, 6, 3, 4),
}

# Phase 4b: same shape as BUILDING_SLOTS, for the single starter moon
# overlay (habitual/static/art/planet_moon_one.png) - a static mirror
# of scripts/make_sprites.py's MOON_PREVIEW_ANCHOR, chosen there to
# clear every box above with margin (proven with the all-six-at-LV3 +
# moon composites reviewed at /dev/styleguide). Shown only when
# colony.look["moons"] != "none".
MOON_SLOT = (40, 5, 6, 6)


def _building_tile_context(building_type, category_checkins):
    """Level is DERIVED from check-in counts, never stored - no Build
    menu, no Energy spend, no construction timer (see game.py's module
    docstring for why this phase dropped all of that). Every building,
    Custom Module included, reads only its own mapped category's count -
    Custom Module's category is "other" (everything not in the five named
    categories), never the total across every category."""
    category = game.CATEGORY_FOR_BUILDING_TYPE[building_type]
    level = game.level_for_checkins(category_checkins)
    target = game.next_threshold(category_checkins)
    slot_left, slot_top, slot_width, slot_height = BUILDING_SLOTS[building_type]

    return {
        "type": building_type,
        "name": BUILDING_DISPLAY_NAME[building_type],
        "category": category,
        "category_name": CATEGORY_DISPLAY_NAME[category],
        "level": level,
        "checkins": category_checkins,
        "next_threshold": target,
        "maxed": target is None,
        "slot_left": slot_left,
        "slot_top": slot_top,
        "slot_width": slot_width,
        "slot_height": slot_height,
        "effect_note": BUILDING_EFFECT_NOTE[building_type],
    }


def _colony_context(user):
    colony_row = _get_or_create_colony(user)

    category_counts = _category_checkin_counts(user)

    building_tiles = [
        _building_tile_context(building_type, category_counts.get(game.CATEGORY_FOR_BUILDING_TYPE[building_type], 0))
        for building_type in game.BUILDING_TYPES
    ]

    header = _header_stats(user)
    today = local_today(user)
    # "Today" is a current/actionable list - an ended Fleet habit
    # (rooms.member_ended) moves out of it and its "x / y done" counter
    # entirely, same as the dashboard's own ALL/FLEET filters (see
    # habits._dashboard_context). Building progress (_category_checkin_
    # counts above) is unfiltered on purpose - it counts every check-in
    # this user has ever made, ended fleet or not, same as it already
    # does for archived habits.
    #
    # habit_rows is kept (not just inlined into habit_cards below) so the
    # nav shell pills below can reuse it - same fix as habits._dashboard_
    # context's own nav_balance/nav_freezes_held/nav_streak lines, per
    # nav_shell_context's docstring: this used to call that helper
    # instead, which reloaded _header_stats and _user_habits a second
    # time every /colony load.
    habit_rows = [h for h in _user_habits(user) if not _is_ended_fleet_habit(h, user)]
    habit_cards = [_habit_view(h, today, header["freezes_held"]) for h in habit_rows]
    return {
        "colony": colony_row,
        "colony_level": game.colony_level(header["earned_points"]),
        "building_tiles": building_tiles,
        "habit_cards": habit_cards,
        "building_type_for_category": game.BUILDING_TYPE_FOR_CATEGORY,
        "planet_scale": PLANET_SCALE,
        "moon_slot": MOON_SLOT,
        "nav_balance": header["balance"],
        "nav_freezes_held": header["freezes_held"],
        "nav_streak": _best_current_streak(habit_rows, today),
        **header,
    }


@colony.get("/colony")
@login_required
def colony_home():
    from habitual import avatar  # local import avoids a circular import with avatar.py
    gate = avatar.onboarding_redirect_or_none(current_user)
    if gate is not None:
        return gate

    # _colony_context already includes nav_balance/nav_freezes_held/
    # nav_streak (see its own comment) - no separate nav_shell_context
    # call needed here any more.
    context = _colony_context(current_user)
    return render_template("colony/home.html", **context)


# -- Phase 4b: planet look editor --------------------------------------------

# Every value a slot can show in the picker grid, starter and locked
# alike (same "visible and try-on-able, blocked from saving" design as
# habitual.avatar.AVATAR_CATALOG - see that dict's comment for why both
# exist alongside game.py's starter-only validation constants).
# Transcribed from docs/COLONIES_GAME_PLAN.md's table, not invented.
PLANET_LOOK_CATALOG = {
    "world": [
        ("rust", "Rust", None), ("dust", "Dust", None), ("verdant", "Verdant", None),
        ("lava", "Lava", "400 Energy"), ("ice", "Ice", "30-day streak"), ("ringed_giant", "Ringed Giant", "Season 1"),
    ],
    "atmosphere": [
        ("steel", "Steel", None),
        ("amber", "Amber", "100 Energy"), ("signal", "Signal", "Observatory LV 1"),
    ],
    "ring": [
        ("none", "None", None), ("ring", "Ring", "Colony LV 10"),
    ],
    "moons": [
        ("none", "None", None), ("one", "One", None), ("two", "Two", "Observatory LV 2"),
    ],
}
PLANET_LOOK_SLOT_LABELS = {"world": "World", "atmosphere": "Atmosphere", "ring": "Ring", "moons": "Moons"}

# Picker-grid swatch per (slot, value) - explicit, not built from a
# prefix + value (the three asset families involved - planet_world_*,
# planet_atmo_*, planet_deco_* - don't share one naming scheme, and an
# explicit table is itself an allowlist: every filename here is one we
# wrote ourselves, never assembled from a request value - see
# PLANET_LOOK_CATALOG's comment and habitual.avatar's same pattern).
# None means that value draws no swatch thumbnail (a bare "off" state).
PLANET_LOOK_SWATCHES = {
    ("world", "rust"): "planet_world_rust.png", ("world", "dust"): "planet_world_dust.png",
    ("world", "verdant"): "planet_world_verdant.png", ("world", "lava"): "planet_world_lava.png",
    ("world", "ice"): "planet_world_ice.png", ("world", "ringed_giant"): "planet_world_ringed_giant.png",
    ("atmosphere", "steel"): "planet_atmo_steel.png", ("atmosphere", "amber"): "planet_atmo_amber.png",
    ("atmosphere", "signal"): "planet_atmo_signal.png",
    ("ring", "none"): None, ("ring", "ring"): "planet_deco_ring_front.png",
    ("moons", "none"): None, ("moons", "one"): "planet_deco_moon_1.png", ("moons", "two"): "planet_deco_moon_2.png",
}


# Phase 4b-fixes: the editor's live world preview swaps to whichever
# world is selected, including locked ones (try-on, not save - same
# design as the picker-grid swatches above). Only Rust/Dust/Verdant
# ever got a "_clean" (antenna/debris-free) render drawn for them -
# Lava/Ice/Ringed Giant never did, and this round draws no new art.
# This editor never composites buildings over the world (see this
# module's edit_planet() docstring), so a locked world's plain
# (non-clean) render is a safe stand-in here - nothing it still carries
# can collide with anything else on this page. None means literally no
# art exists for that world yet - the template must show a labelled
# placeholder then, never an <img> pointing at a missing file. Every
# filename below confirmed to exist in habitual/static/art/ - same
# allowlist discipline as PLANET_LOOK_SWATCHES, not computed from
# request input or probed from disk at runtime.
PLANET_WORLD_PREVIEW = {
    "rust": "planet_render_rust_clean.png",
    "dust": "planet_render_dust_clean.png",
    "verdant": "planet_render_verdant_clean.png",
    "lava": "planet_render_lava.png",
    "ice": "planet_render_ice.png",
    "ringed_giant": "planet_render_ringed_giant.png",
}


class CSRFOnlyForm(FlaskForm):
    """Mirrors habitual.auth.CSRFOnlyForm/habitual.avatar.CSRFOnlyForm -
    see either's comment for why this is duplicated, not imported."""


def _validate_known_look_value(slot):
    """Same two-layer design as habitual.avatar._validate_known_avatar_
    value: accept anything in this slot's FULL catalog here (so a
    legitimate "try on a locked look" submission doesn't hard-fail at
    the form layer) - habitual.game.validate_look_payload, called in
    edit_planet() below, is the SEPARATE, authoritative starter-only
    check that actually decides whether a save is allowed."""
    known_values = {value for value, _, _ in PLANET_LOOK_CATALOG[slot]}

    def validator(form, field):
        if field.data not in known_values:
            raise ValidationError("Pick a known option.")
    return validator


class PlanetLookForm(FlaskForm):
    world = HiddenField(default=lambda: game.DEFAULT_LOOK["world"], validators=[DataRequired(), _validate_known_look_value("world")])
    atmosphere = HiddenField(default=lambda: game.DEFAULT_LOOK["atmosphere"], validators=[DataRequired(), _validate_known_look_value("atmosphere")])
    ring = HiddenField(default=lambda: game.DEFAULT_LOOK["ring"], validators=[DataRequired(), _validate_known_look_value("ring")])
    moons = HiddenField(default=lambda: game.DEFAULT_LOOK["moons"], validators=[DataRequired(), _validate_known_look_value("moons")])
    # Rendered in IBM Plex Sans, the user's own case, everywhere it's
    # shown (colony_panel.html, this form's own title/input) - same
    # rule usernames already get; never forced through the Silkscreen/
    # uppercase treatment static labels around it get.
    name = StringField("Planet name", validators=[DataRequired(), Length(max=60)])


def _edit_planet_success_redirect(onboarding: bool):
    if not onboarding:
        flash("Planet saved.", "success")
        return redirect(url_for("colony.edit_planet"))
    if Habit.active().filter_by(user_id=current_user.id).first() is None:
        return redirect(url_for("habits.dashboard", open="create-habit", onboarding=1))
    return redirect(url_for("colony.colony_home"))


@colony.route("/colony/edit", methods=["GET", "POST"])
@login_required
def edit_planet():
    onboarding = bool(request.args.get("onboarding"))
    colony_row = _get_or_create_colony(current_user)
    current_look = colony_row.look
    form = PlanetLookForm(data={**current_look, "name": colony_row.name})

    if form.validate_on_submit():
        payload = {slot: getattr(form, slot).data for slot in game.LOOK_SLOTS}
        ok, failing_slot = game.validate_look_payload(payload)
        if ok:
            colony_row.name = form.name.data.strip()
            colony_row.look = payload
            db.session.commit()
            return _edit_planet_success_redirect(onboarding)
        # Soft block, not a hard error - same reasoning as habitual.
        # avatar.commander_locker: keep showing exactly what they tried
        # on, not their last-saved look.
        current_look = payload
        flash(
            f"\"{PLANET_LOOK_SLOT_LABELS.get(failing_slot, failing_slot)}\" isn't unlocked yet - "
            "use unlocked looks or pick a different option to save.",
            "info",
        )

    return render_template(
        "colony/edit_planet.html",
        form=form,
        skip_form=CSRFOnlyForm(),
        onboarding=onboarding,
        colony=colony_row,
        look=current_look,
        look_catalog=PLANET_LOOK_CATALOG,
        look_slot_labels=PLANET_LOOK_SLOT_LABELS,
        look_swatches=PLANET_LOOK_SWATCHES,
        world_preview=PLANET_WORLD_PREVIEW,
        moon_slot=MOON_SLOT,
        planet_scale=PLANET_SCALE,
        **nav_shell_context(current_user),
    )


@colony.post("/colony/edit/skip")
@login_required
def skip_planet_step():
    if not CSRFOnlyForm().validate_on_submit():
        abort(400)
    if current_user.avatar is None:
        current_user.avatar = dict(game.DEFAULT_AVATAR)
        db.session.commit()
    return _edit_planet_success_redirect(onboarding=True)
