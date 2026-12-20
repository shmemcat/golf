"""Per-player creation and unfinished-game limits for this single worker."""

import time
from flask import current_app, jsonify


class GameLimit(ValueError):
    def __init__(self, message, code="GAME_LIMIT", status=409):
        super().__init__(message)
        self.code, self.status = code, status


def ensure_capacity(count, *, player=None):
    limit = current_app.config.get("MAX_IN_PROGRESS_GAMES", 20)
    if count >= limit:
        subject = f"{player} has" if player else "You have"
        raise GameLimit(
            f"{subject} {limit} games in progress. Finish or concede one to make room."
        )


def check_creation(key, count=0):
    ensure_capacity(count)
    now = time.monotonic()
    recent = current_app.extensions.setdefault("game_creation_times", {})
    for owner in list(recent):
        recent[owner] = [t for t in recent[owner] if t > now - 60]
        if not recent[owner]:
            del recent[owner]
    times = recent.setdefault(key, [])
    limit = current_app.config.get("GAME_CREATIONS_PER_MINUTE", 5)
    if len(times) >= limit:
        raise GameLimit(
            f"Please wait a minute before creating another game or lobby. You can create up to {limit} per minute.",
            "CREATION_RATE_LIMIT",
            429,
        )
    times.append(now)


def register_limits(app):
    @app.errorhandler(GameLimit)
    def rejected(error):
        response = jsonify(error=str(error), code=error.code)
        if error.status == 429:
            response.headers["Retry-After"] = "60"
        return response, error.status


def open_games(key):
    from .models import Room

    rows = Room.query.filter(
        Room.data["_storage_pruned"].as_boolean().is_not(True),
        Room.data["closed"].as_boolean().is_not(True),
        Room.data[("game", "phase")].as_string().is_not(None),
        Room.data[("game", "phase")].as_string() != "game-over",
    ).all()
    return sum(
        any(p["actor"] == key and not p.get("left") for p in row.data["seats"])
        for row in rows
    )
