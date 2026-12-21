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


def test_publish_evicts_removed_sockets_from_connections_and_spectators(app, clients):
    host, p2, p3, spectator = clients(1), clients(2), clients(3), clients(4)
    code = create(host, 3, "multiplayer")["code"]
    assert post(p2, "/lobbies/join", {"code": code}).status_code == 200
    assert post(p3, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)

    s_host = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=host,
        auth={"csrf_token": host.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    s_p2 = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=p2,
        auth={"csrf_token": p2.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    s_p3 = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=p3,
        auth={"csrf_token": p3.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    s_spec = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=spectator,
        auth={"csrf_token": spectator.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    try:
        for sock in (s_host, s_p2, s_p3, s_spec):
            assert sock.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)["ok"]
        s_p2.get_received("/golf")

        # p2 leaves via another tab while s_p2 stays open on the socket.
        assert action(p2, code, "leave").status_code == 200
        removed_events = [e["args"][0] for e in s_p2.get_received("/golf") if e["name"] == "golf:removed"]
        assert removed_events == [{"code": code, "reason": "left"}]

        runtime = app.extensions["golf_runtime"]
        assert not any(c == code and actor == "account:2" for c, actor in runtime.connections.values())
        assert not any(c == code and actor == "account:2" for c, actor in runtime.spectators.values())

        # Later room updates must not re-emit golf:removed to the evicted socket.
        assert action(host, code, "reveal", index=0).status_code == 200
        assert s_p2.get_received("/golf") == []

        # If a spectator becomes rejected (e.g. room pruned), publish also evicts them from spectators.
        with app.app_context():
            row = db.session.get(Room, code)
            data = dict(row.data)
            data["_storage_pruned"] = True
            runtime.publish(data)
        spec_removed = [e["args"][0] for e in s_spec.get_received("/golf") if e["name"] == "golf:removed"]
        assert len(spec_removed) == 1
        assert not any(c == code and actor == "account:4" for c, actor in runtime.spectators.values())
    finally:
        for sock in (s_host, s_p2, s_p3, s_spec):
            if sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


def test_evicted_socket_does_not_block_storage_cleanup_or_empty_lobby_detection(app, clients, monkeypatch):
    from golf_server.storage_cleanup import RETENTION_SECONDS, cleanup_closed_games

    # 1) Closed bot game where the player leaves while their socket stays open can still be compacted.
    solo = clients(1)
    bot_code = create(solo, 2, "bot")["code"]
    s_solo = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=solo,
        auth={"csrf_token": solo.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    try:
        assert s_solo.emit("golf:subscribe", {"code": bot_code}, namespace="/golf", callback=True)["ok"]
        s_solo.get_received("/golf")
        assert action(solo, bot_code, "leave").status_code == 200
        solo_removed = [e["args"][0] for e in s_solo.get_received("/golf") if e["name"] == "golf:removed"]
        assert solo_removed == [{"code": bot_code, "reason": "left"}]
        runtime = app.extensions["golf_runtime"]
        assert not any(c == bot_code for c, _ in runtime.connections.values())
        with app.app_context():
            row = db.session.get(Room, bot_code)
            closed_at = row.data["_closed_at"]
            summary = cleanup_closed_games(runtime, now=closed_at + RETENTION_SECONDS + 1)
            assert summary["rooms_compacted"] == 1
            assert db.session.get(Room, bot_code).data["_storage_pruned"] is True
    finally:
        if s_solo.is_connected("/golf"):
            s_solo.disconnect(namespace="/golf")

    # 2) In a waiting lobby, once a departed player's socket is evicted, the last seated player's
    #    disconnect marks the lobby as empty.
    host, guest = clients(2), clients(3)
    lobby_code = create(host, 2, "multiplayer")["code"]
    assert post(guest, "/lobbies/join", {"code": lobby_code}).status_code == 200
    s_host = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=host,
        auth={"csrf_token": host.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    s_guest = app.extensions["socketio"].test_client(
        app, namespace="/golf", flask_test_client=guest,
        auth={"csrf_token": guest.golf_token}, headers={"Origin": "http://localhost:3003"},
    )
    scheduled = []
    monkeypatch.setattr(app.extensions["socketio"], "start_background_task", lambda fn, *a, **k: scheduled.append(fn))
    try:
        assert s_host.emit("golf:subscribe", {"code": lobby_code}, namespace="/golf", callback=True)["ok"]
        assert s_guest.emit("golf:subscribe", {"code": lobby_code}, namespace="/golf", callback=True)["ok"]
        # Guest leaves via HTTP while s_guest stays connected.
        assert action(guest, lobby_code, "leave").status_code == 200
        # Host disconnects -> lobby must be detected as empty even though s_guest never disconnected.
        s_host.disconnect(namespace="/golf")
        runtime = app.extensions["golf_runtime"]
        assert lobby_code in runtime.empty_lobbies
        assert scheduled
    finally:
        for sock in (s_host, s_guest):
            if sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


@pytest.mark.parametrize("bad_offset", [
    "-1",
    "-99999999999999999999999999999",
    str(2**63),
    "99999999999999999999999999999",
    "abc",
    "1.5",
    "9" * 5000,
])
def test_results_endpoint_rejects_out_of_range_and_invalid_offsets(clients, bad_offset):
    person = clients(1)
    resp = person.get(f"/api/golf/results?offset={bad_offset}")
    assert resp.status_code == 400
    assert resp.json["error"] == "Invalid results page."


def test_results_endpoint_accepts_valid_offsets(clients):
    person = clients(1)
    for valid in ("0", "25", str(2**63 - 1)):
        resp = person.get(f"/api/golf/results?offset={valid}")
        assert resp.status_code == 200
        assert resp.json == {"results": [], "next_offset": None}
