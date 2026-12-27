"""Locale and translations API routes."""

import json

from flask import Blueprint, jsonify, session

from locales import available_languages, current_language, LOCALES_DIR

from web.auth import get_user_settings

bp = Blueprint("locale", __name__)


def _language() -> str:
    """The language this user chose, or else that of the installation."""
    username = session.get("username")
    return (get_user_settings(username)["language"] if username else "") or current_language()


@bp.route("/api/locale/current", methods=["GET"])
def locale_current():
    """Return the currently active language code."""
    return jsonify({"language": _language()})


@bp.route("/api/locale/languages", methods=["GET"])
def locale_languages():
    """Return all available languages as [{code, name}, ...]."""
    return jsonify([
        {"code": code, "name": name}
        for code, name in available_languages()
    ])


@bp.route("/api/translations", methods=["GET"])
def get_translations():
    """Return the full translation dict for the current language."""
    lang = _language()
    path = LOCALES_DIR / f"{lang}.json"
    if not path.exists():
        path = LOCALES_DIR / "en.json"
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return jsonify(data)
