"""Regression tests for Wave 3 ProxyFix, room-scan optimizations, and leaderboard alignment."""
import pytest
from sqlalchemy import event

from golf_server.account_contracts import AccountIdentity
from golf_server.application import TIMINGS, create_app
from golf_server.extensions import db
from golf_server.game_limits import open_games
from golf_server.models import AchievementUnlock, Event, Result, Room
from golf_server.schema import upgrade_schema
from golf_server.time_utils import utcnow
from test_golf import action, create, post, state, tick


def test_trusted_proxy_hops_validation_and_proxy_fix(tmp_path):
    base = {
        "TESTING": True,
        "SECRET_KEY": "test-golf-secret-" * 4,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///" + (tmp_path / "proxy.sqlite").as_posix(),
        "START_GOLF_WORKER": False,
        "GOLF_TIMINGS": {key: 0 for key in TIMINGS},
        "GAME_ACCOUNT_TOKENS": {"golf": "deletion-token-" * 4},
    }
    from conftest import Accounts

    for bad in (-1, 4, "1", True):
        with pytest.raises(ValueError, match="TRUSTED_PROXY_HOPS"):
            create_app({**base, "TRUSTED_PROXY_HOPS": bad}, accounts=Accounts())

    proxied = create_app({**base, "TRUSTED_PROXY_HOPS": 1}, accounts=Accounts())
    with proxied.app_context():
        upgrade_schema()
        captured = []

        @proxied.get("/_test_ip")
        def test_ip():
            from flask import request
            captured.append(request.remote_addr)
            return {"ip": request.remote_addr}

        client = proxied.test_client()
        resp = client.get("/_test_ip", headers={"X-Forwarded-For": "203.0.113.42"})
        assert resp.status_code == 200
        assert captured == ["203.0.113.42"]
        db.session.remove()
        db.engine.dispose()


def test_benign_subscribe_and_disconnect_avoid_revision_bumps_and_event_inserts(app, clients):
    host, guest = clients(1), clients(2)
    code = create(host, 2, "multiplayer")["code"]
    assert post(guest, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)
    with app.app_context():
        before_rev = db.session.get(Room, code).data["revision"]
        before_events = Event.query.count()

    s_host = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=host,
        auth={"csrf_token": host.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    s_guest = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=guest,
        auth={"csrf_token": guest.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    try:
        assert s_host.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)["ok"]
        assert s_guest.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)["ok"]
        host_events = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:state"]
        assert host_events and host_events[-1]["seats"][1]["connected"] is True

        # Re-subscribing while already connected emits state only to that socket with no DB write.
        assert s_guest.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)["ok"]
        assert s_host.get_received("/golf") == []

        s_guest.disconnect(namespace="/golf")
        after_disconnect = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:state"]
        assert after_disconnect and after_disconnect[-1]["seats"][1]["connected"] is False

        with app.app_context():
            assert db.session.get(Room, code).data["revision"] == before_rev
            assert Event.query.count() == before_events
    finally:
        for sock in (s_host, s_guest):
            if sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


def test_transfer_guest_lobbies_caches_claimed_guest_and_resets_on_new_guest_lobby(app, clients):
    browser = clients()
    lobby = create(browser, 2, "multiplayer")["code"]
    browser.set_cookie("test_account", "1")

    sock = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=browser,
        auth={"csrf_token": browser.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    try:
        assert sock.emit("golf:subscribe", {"code": lobby}, namespace="/golf", callback=True)["ok"]
        queries = []

        def track(_conn, _cursor, statement, *_args):
            if "FROM golf_rooms" in statement and "mode" in statement:
                queries.append(statement)

        with app.app_context():
            event.listen(db.engine, "before_cursor_execute", track)
            try:
                # Repeated socket events under manage_session=False must not re-scan multiplayer rooms.
                for _ in range(3):
                    assert sock.emit("golf:subscribe", {"code": lobby}, namespace="/golf", callback=True)["ok"]
                assert queries == []
            finally:
                event.remove(db.engine, "before_cursor_execute", track)
    finally:
        if sock.is_connected("/golf"):
            sock.disconnect(namespace="/golf")

    # Signing out, creating a new guest lobby, and signing back in still transfers the new seat.
    browser.delete_cookie("test_account")
    second = create(browser, 2, "multiplayer")["code"]
    browser.set_cookie("test_account", "1")
    view = state(browser, second)
    assert view["mySeat"] == 0 and view["seats"][0]["name"] == "Player 1"


def test_open_games_and_active_rooms_skip_closed_and_finished_rooms(app, clients):
    person = clients(1)
    active_code = create(person, 2, "bot", rid="req-open-1")["code"]
    closed_code = create(person, 2, "bot", rid="req-open-2")["code"]
    assert action(person, closed_code, "leave").status_code == 200
    lobby_code = create(person, 2, "multiplayer", rid="req-open-3")["code"]
    assert action(person, lobby_code, "close").status_code == 200

    loaded_open = []
    loaded_active = []
    with app.app_context():
        assert db.session.get(Room, closed_code).data["closed"] is True
        db.session.expunge_all()
        listener = lambda target, _ctx: loaded_open.append(target.code)
        event.listen(Room, "load", listener)
        try:
            assert open_games("account:1") == 1
        finally:
            event.remove(Room, "load", listener)
        assert loaded_open == [active_code]

        db.session.expunge_all()
        active_listener = lambda target, _ctx: loaded_active.append(target.code)
        event.listen(Room, "load", active_listener)
        try:
            rooms = person.get("/api/golf/active").json["rooms"]
        finally:
            event.remove(Room, "load", active_listener)
    assert [room["code"] for room in rooms] == [active_code]
    assert loaded_active == [active_code]
    assert create(person, 2, "bot", rid="req-open-1")["code"] == active_code


def test_non_ascii_csrf_bearer_and_socket_tokens_are_rejected_without_500(app, clients):
    person = clients(1)
    csrf_resp = person.post(
        "/api/golf/bots",
        json={"players": 2, "requestId": "non-ascii-csrf-req"},
        headers={"Origin": "http://localhost:3003", "X-Golf-CSRF": "\u00e9"},
    )
    assert csrf_resp.status_code == 403
    assert csrf_resp.json["code"] == "CSRF_INVALID"

    delete_resp = app.test_client().post(
        "/_internal/games/v1/golf/delete-user",
        json={"user_id": 1, "request_id": "non-ascii-bearer-req"},
        headers={"X-Cards-Service": "accounts", "Authorization": "Bearer \u00e9"},
    )
    assert delete_resp.status_code == 401

    for bad_token in ("\u00e9", "\U0001f680", "\ud800"):
        sock = app.extensions["socketio"].test_client(
            app,
            namespace="/golf",
            flask_test_client=person,
            auth={"csrf_token": bad_token},
            headers={"Origin": "http://localhost:3003"},
        )
        assert not sock.is_connected("/golf")


def test_wins_leaderboard_tie_breaker_matches_achievements_and_skips_active_rows(app, clients, monkeypatch):
    names = {1: "Zebra", 2: "alpha", 3: "Beta"}
    monkeypatch.setattr(
        app.extensions["accounts"],
        "identity",
        lambda uid: AccountIdentity(uid, names[uid], "user", True, "argyle"),
    )
    now = utcnow()
    with app.app_context():
        for uid in (1, 2, 3):
            db.session.add(Result(
                game_id=f"win-{uid}", user_id=uid, mode="bot", status="completed",
                won=True, score=0, started_at=now, completed_at=now, detail={"holes": [0]},
            ))
        # Active row must not affect achievements leaderboard.
        db.session.add(Result(
            game_id="active-only", user_id=3, mode="bot", status="active",
            won=False, score=-10, started_at=now, completed_at=None, detail={"holes": [-10]},
        ))
        db.session.add(AchievementUnlock(user_id=2, achievement_id="geezer"))
        db.session.commit()

    wins = clients().get("/api/golf/leaderboard?mode=bot").json["all_time"]
    assert [row["username"] for row in wins] == ["alpha", "Beta", "Zebra"]

    ach = clients().get("/api/golf/leaderboard?mode=achievements").json["all_time"]
    assert ach[0]["username"] == "alpha"
    assert [row["username"] for row in ach[1:]] == ["Beta", "Zebra"]
