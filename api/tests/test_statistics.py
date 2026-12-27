"""Only completed games contribute to account game statistics."""

from datetime import datetime, timedelta

import pytest

from golf_server.extensions import db
from golf_server.models import Result
from golf_server.statistics import summarize


def result(game_id, status="completed", won=False, mode="bot", day=0, score=10):
    started = datetime(2026, 10, 1) + timedelta(days=day)
    return Result(game_id=game_id, user_id=1, mode=mode, status=status,
                  won=won, score=score, started_at=started,
                  completed_at=None if status == "active" else started + timedelta(hours=1),
                  detail={"holes": [score], "shared_win": won})


@pytest.mark.parametrize("status", ["active", "abandoned", "cancelled"])
def test_unfinished_games_do_not_count_as_played_won_or_lost(status):
    stats = summarize([result("unfinished", status=status)])
    assert stats["games_started"] == 1
    assert stats["games_abandoned"] == int(status == "abandoned")
    for key in ("games_played", "games_completed", "games_won", "games_lost",
                "win_rate", "current_win_streak", "best_win_streak", "shared_wins"):
        assert stats[key] == 0
    assert stats["best_score"] is stats["worst_score"] is stats["average_score"] is None
    assert not stats["achievements"]["first_game"]


def test_only_completed_losses_break_streaks_and_affect_win_rate():
    rows = [result("loss", day=0, score=30), result("win-1", won=True, day=1, score=5),
            result("abandoned", status="abandoned", day=2, score=100),
            result("win-2", won=True, day=3, score=-5),
            result("cancelled", status="cancelled", day=4),
            result("active", status="active", day=5),
            result("later-abandonment", status="abandoned", day=6)]
    stats = summarize(list(reversed(rows)))
    assert stats["games_played"] == stats["games_completed"] == 3
    assert stats["games_won"] == stats["shared_wins"] == 2
    assert stats["games_lost"] == 1
    assert stats["win_rate"] == 66.7
    assert stats["current_win_streak"] == stats["best_win_streak"] == 2
    assert (stats["best_score"], stats["worst_score"], stats["average_score"]) == (-5, 30, 10)
    assert stats["games_abandoned"] == 2
    # Completed holes and their achievements still belong to the player.
    assert stats["negative_holes"] == 1
    assert stats["worst_hole"] == 100


def test_saved_results_are_recalculated_for_all_time_and_both_modes(app, clients):
    with app.app_context():
        for mode in ("bot", "multiplayer"):
            db.session.add_all([
                result(f"{mode}-win", mode=mode, won=True),
                result(f"{mode}-loss", mode=mode),
                result(f"{mode}-abandoned", mode=mode, status="abandoned"),
                result(f"{mode}-cancelled", mode=mode, status="cancelled"),
                result(f"{mode}-active", mode=mode, status="active"),
            ])
        db.session.commit()
    response = clients(1).get("/api/golf/stats")
    assert response.status_code == 200
    for category, count in (("all_time", 4), ("bot", 2), ("multiplayer", 2)):
        stats = response.json["statistics"][category]
        assert stats["games_played"] == stats["games_completed"] == count
        assert stats["games_won"] == stats["games_lost"] == stats["games_abandoned"] == count // 2
        assert stats["win_rate"] == 50
    with app.app_context():
        assert Result.query.count() == 10


def test_unverified_accounts_are_excluded_from_all_leaderboards(app, clients):
    from golf_server.models import AchievementUnlock
    from golf_server.time_utils import utcnow

    now = utcnow()
    last_month = now.replace(day=1) - timedelta(days=1)
    with app.app_context():
        for uid in (1, 2):
            for mode in ("bot", "multiplayer"):
                db.session.add(Result(
                    game_id=f"{mode}-month-{uid}", user_id=uid, mode=mode, status="completed",
                    won=True, score=0, started_at=now, completed_at=now, detail={"holes": [0]},
                ))
                db.session.add(Result(
                    game_id=f"{mode}-old-{uid}", user_id=uid, mode=mode, status="completed",
                    won=True, score=0, started_at=last_month, completed_at=last_month, detail={"holes": [0]},
                ))
            db.session.add(AchievementUnlock(user_id=uid, achievement_id="geezer"))
        db.session.commit()

    app.extensions["accounts"].unverified.add(2)
    guest = clients()
    for mode in ("bot", "multiplayer"):
        data = guest.get(f"/api/golf/leaderboard?mode={mode}").json
        assert [row["username"] for row in data["monthly"]] == ["Player 1"]
        assert [row["username"] for row in data["all_time"]] == ["Player 1"]

    ach = guest.get("/api/golf/leaderboard?mode=achievements").json
    assert ach["monthly"] == []
    assert [row["username"] for row in ach["all_time"]] == ["Player 1"]


def test_standalone_dev_mode_defaults_and_strict_default_safety(tmp_path, monkeypatch):
    from golf_server.account_remote import RemoteAccounts
    from golf_server.application import create_app

    for key in (
        "GOLF_STANDALONE_DEV",
        "GOLF_DATABASE_URL",
        "DATABASE_URL",
        "GOLF_SECRET_KEY",
        "CARDS_ACCOUNTS_URL",
        "CARDS_SERVICE_TOKEN",
        "CARDS_GAME_ACCOUNT_TOKENS",
    ):
        monkeypatch.delenv(key, raising=False)

    # Default (non-standalone) mode still rejects missing DB URL / secret key.
    with pytest.raises(ValueError, match="GOLF_SECRET_KEY"):
        create_app({"TESTING": True, "START_GOLF_WORKER": False})

    # Explicit standalone dev mode creates schema, supports guest-only play, and returns empty leaderboards.
    standalone = create_app({
        "TESTING": True,
        "START_GOLF_WORKER": False,
        "GOLF_STANDALONE_DEV": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///" + (tmp_path / "standalone.sqlite").as_posix(),
    })
    try:
        assert standalone.extensions["accounts"] is None
        client = standalone.test_client()
        assert client.get("/ready").status_code == 200
        sess = client.get("/api/golf/session")
        assert sess.status_code == 200 and sess.json["user"] is None
        headers = {"Origin": "http://localhost:3003", "X-Golf-CSRF": sess.json["csrf_token"]}
        created = client.post(
            "/api/golf/bots",
            json={"players": 2, "requestId": "standalone-guest-1"},
            headers=headers,
        )
        assert created.status_code == 200
        for mode in ("bot", "multiplayer", "achievements"):
            assert client.get(f"/api/golf/leaderboard?mode={mode}").json == {"monthly": [], "all_time": []}
    finally:
        with standalone.app_context():
            db.session.remove()
            db.engine.dispose()

    # Localhost dev origin allowlist covers ports 3000..3019.
    remote = RemoteAccounts("http://127.0.0.1:5100", "golf-game", "service-token-" * 4)
    from flask import Flask
    probe = Flask(__name__)
    probe.config["CARDS_PUBLIC_URL"] = "http://localhost:3000"
    with probe.test_request_context(headers={"Origin": "http://localhost:3019"}):
        assert remote.valid_origin() is True
    with probe.test_request_context(headers={"Origin": "http://localhost:3020"}):
        assert remote.valid_origin() is False


def test_remote_accounts_accepts_secure_and_host_session_cookies(monkeypatch):
    from flask import Flask
    from golf_server.account_remote import RemoteAccounts

    calls = []
    remote = RemoteAccounts("http://127.0.0.1:5100", "golf-game", "service-token-" * 4)

    def fake_call(path, data, browser=False):
        calls.append(path)
        return {
            "version": 1,
            "user": {
                "id": 7,
                "username": "Alice",
                "profile_icon": "crown",
                "email_verified": True,
            },
            "session": {"csrf_token": "tok"},
            "valid_origin": True,
            "valid_csrf": True,
        }

    monkeypatch.setattr(remote, "_call", fake_call)

    probe = Flask(__name__)
    probe.config["CARDS_COOKIE_SECURE"] = True

    with probe.test_request_context(headers={"Cookie": "__Secure-cards_session=s1"}):
        assert remote.cookie_user().username == "Alice"
    with probe.test_request_context(headers={"Cookie": "__Host-cards_session=s2"}):
        assert remote.cookie_user().username == "Alice"
    with probe.test_request_context(headers={"Cookie": "cards_session=s3"}):
        assert remote.cookie_user() is None
    assert len(calls) == 2

    probe.config["CARDS_COOKIE_NAME"] = "cards_session_3000"
    with probe.test_request_context(headers={"Cookie": "__Secure-cards_session=s1"}):
        assert remote.cookie_user() is None
    with probe.test_request_context(headers={"Cookie": "cards_session_3000=s4"}):
        assert remote.cookie_user().username == "Alice"
    assert len(calls) == 3
