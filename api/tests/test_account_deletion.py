"""Regression tests for Wave 1 account deletion, token checks, and remote HTTP errors."""
import copy
import http.client
import io
import json
import time
import urllib.error
import urllib.request

import pytest
from sqlalchemy.exc import OperationalError

from golf_server import engine
from golf_server.account_contracts import AccountsUnavailable
from golf_server.account_remote import RemoteAccounts
from golf_server.application import create_app
from golf_server.extensions import db
from golf_server.models import AchievementUnlock, DeletedUser, Result, Room
from golf_server.storage_cleanup import RETENTION_SECONDS
from test_golf import action, create, post, state, tick
from test_hole_transition import finish_hole

DELETE_PATH = "/_internal/games/v1/golf/delete-user"


def delete_headers(app):
    return {
        "X-Cards-Service": "accounts",
        "Authorization": "Bearer " + app.config["GAME_ACCOUNT_TOKENS"]["golf"],
    }


def connect_socket(app, client, code):
    socket = app.extensions["socketio"].test_client(
        app,
        namespace="/golf",
        flask_test_client=client,
        auth={"csrf_token": client.golf_token},
        headers={"Origin": "http://localhost:3003"},
    )
    assert socket.is_connected("/golf")
    reply = socket.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)
    assert reply["ok"]
    socket.get_received("/golf")
    return socket


def test_remote_accounts_startup_requires_strong_deletion_callback_token(tmp_path):
    base = {
        "TESTING": True,
        "SECRET_KEY": "test-golf-secret-" * 4,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///" + (tmp_path / "golf.sqlite").as_posix(),
        "START_GOLF_WORKER": False,
        "CARDS_ACCOUNTS_URL": "http://127.0.0.1:5100",
        "CARDS_SERVICE_TOKEN": "service-token-" * 4,
    }
    for bad in ({}, {"golf": ""}, {"golf": "too-short"}, {"golf": None}, "invalid"):
        with pytest.raises(ValueError, match="callback key"):
            create_app({**base, "GAME_ACCOUNT_TOKENS": bad})
    good = create_app({**base, "GAME_ACCOUNT_TOKENS": {"golf": "callback-token-" * 4}})
    with good.app_context():
        db.session.remove()
        db.engine.dispose()


def test_ready_requires_valid_deletion_callback_token(app):
    client = app.test_client()
    assert client.get("/ready").status_code == 200
    original = app.config["GAME_ACCOUNT_TOKENS"]
    try:
        app.config["GAME_ACCOUNT_TOKENS"] = {}
        assert client.get("/ready").status_code == 503
        app.config["GAME_ACCOUNT_TOKENS"] = {"golf": "short"}
        assert client.get("/ready").status_code == 503
        app.config["GAME_ACCOUNT_TOKENS"] = original
        assert client.get("/ready").status_code == 200
    finally:
        app.config["GAME_ACCOUNT_TOKENS"] = original


def test_remote_accounts_catches_http_exception_and_retries_interrupted_read(monkeypatch):
    remote = RemoteAccounts("http://127.0.0.1:5100", "golf-game", "service-token-" * 4)
    monkeypatch.setattr("golf_server.account_remote.time.sleep", lambda _s: None)

    calls = []

    class BadStatusOpener:
        def open(self, outbound, timeout=2):
            calls.append(outbound.full_url)
            raise http.client.BadStatusLine("garbage")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: BadStatusOpener())
    with pytest.raises(AccountsUnavailable):
        remote.public_profiles([1])
    assert len(calls) == 1

    attempts = []

    class FlakyIncompleteReadOpener:
        def open(self, outbound, timeout=2):
            attempts.append(outbound.full_url)
            if len(attempts) == 1:
                raise http.client.IncompleteRead(b'{"version": 1')
            payload = json.dumps({
                "version": 1,
                "profiles": [{
                    "id": 1,
                    "username": "Alice",
                    "profile_icon": "user",
                    "email_verified": True,
                    "golf_card_back": "argyle",
                }],
            }).encode()
            return io.BytesIO(payload)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: FlakyIncompleteReadOpener())
    profiles = remote.public_profiles([1])
    assert len(attempts) == 2
    assert profiles[1].username == "Alice"

    exhausted = []

    class AlwaysIncompleteReadOpener:
        def open(self, outbound, timeout=2):
            exhausted.append(outbound.full_url)
            raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: AlwaysIncompleteReadOpener())
    with pytest.raises(AccountsUnavailable):
        remote.public_profiles([1])
    assert len(exhausted) == 3

    http_errors = []

    class Http500Opener:
        def open(self, outbound, timeout=2):
            http_errors.append(outbound.full_url)
            raise urllib.error.HTTPError(outbound.full_url, 500, "err", {}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: Http500Opener())
    with pytest.raises(AccountsUnavailable):
        remote.public_profiles([1])
    assert len(http_errors) == 1


@pytest.mark.parametrize("bad_uid", [0, -1, 2**63, 2**64, True, "1", None])
def test_delete_user_validates_bigint_user_id(app, bad_uid):
    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": bad_uid, "request_id": "req-invalid-uid"},
        headers=delete_headers(app),
    )
    assert response.status_code == 400


def test_delete_user_rolls_back_on_sqlalchemy_error_and_short_circuits_retry(app, clients, monkeypatch):
    person = clients(1)
    code = create(person)["code"]
    runtime = app.extensions["golf_runtime"]

    def fail_scrub(_row, _uid):
        raise OperationalError("UPDATE golf_rooms", {}, Exception("db down"))

    monkeypatch.setattr(runtime, "scrub_deleted_user", fail_scrub)
    failed = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 1, "request_id": "req-fail-once"},
        headers=delete_headers(app),
    )
    assert failed.status_code == 503
    with app.app_context():
        assert db.session.get(DeletedUser, 1) is None
        assert db.session.get(Room, code).data["seats"][0]["userId"] == 1

    monkeypatch.undo()
    succeeded = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 1, "request_id": "req-retry-ok"},
        headers=delete_headers(app),
    )
    assert succeeded.status_code == 200
    assert succeeded.json == {"version": 1, "deleted": True, "request_id": "req-retry-ok"}

    def forbid_room_scan(_row, _uid):
        raise AssertionError("idempotent retry must O(1) short-circuit without scanning rooms")

    monkeypatch.setattr(runtime, "scrub_deleted_user", forbid_room_scan)
    retry = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 1, "request_id": "req-retry-again"},
        headers=delete_headers(app),
    )
    assert retry.status_code == 200
    assert retry.json == {"version": 1, "deleted": True, "request_id": "req-retry-again"}


@pytest.mark.parametrize("delete_host", [False, True])
def test_waiting_two_player_lobby_deletion_removes_seat_and_allows_new_join_and_start(app, clients, delete_host):
    host, guest, newcomer = clients(1), clients(2), clients(3)
    code = create(host, 2, "multiplayer")["code"]
    assert post(guest, "/lobbies/join", {"code": code}).status_code == 200
    removed_uid = 1 if delete_host else 2
    survivor = guest if delete_host else host

    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": removed_uid, "request_id": "req-lobby-2p"},
        headers=delete_headers(app),
    )
    assert response.status_code == 200

    view = state(survivor, code)
    assert not view["closed"]
    assert view["stage"] == "lobby"
    assert view["capacity"] == 2
    assert len(view["seats"]) == 1
    assert view["isHost"] and view["mySeat"] == 0
    assert action(survivor, code, "start").status_code == 400
    assert post(newcomer, "/lobbies/join", {"code": code}).status_code == 200
    assert action(survivor, code, "start").status_code == 200
    started = state(survivor, code)
    assert started["game"] is not None and len(started["seats"]) == 2
    with app.app_context():
        assert f"account:{removed_uid}" not in str(db.session.get(Room, code).data)


def test_waiting_solo_lobby_deletion_closes_empty_room(app, clients):
    host = clients(1)
    code = create(host, 2, "multiplayer")["code"]
    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 1, "request_id": "req-lobby-1p"},
        headers=delete_headers(app),
    )
    assert response.status_code == 200
    with app.app_context():
        data = db.session.get(Room, code).data
        assert data["closed"] and data["closedReason"] == "empty"
        assert data["seats"] == []
        assert "account:1" not in str(data)


def test_active_three_player_opening_deletion_finishes_opening_without_deadlock(app, clients):
    people = [clients(1), clients(2), clients(3)]
    code = create(people[0], 3, "multiplayer")["code"]
    for person in people[1:]:
        assert post(person, "/lobbies/join", {"code": code}).status_code == 200
    assert action(people[0], code, "start").status_code == 200
    tick(app)
    for person in (people[0], people[2]):
        assert action(person, code, "reveal", index=0).status_code == 200
        assert action(person, code, "reveal", index=4).status_code == 200
    assert state(people[0], code)["stage"] == "opening"

    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 2, "request_id": "req-3p-opening"},
        headers=delete_headers(app),
    )
    assert response.status_code == 200
    after = state(people[0], code)
    assert not after["closed"]
    assert len(after["seats"]) == 2
    assert after["stage"] == "opponents"
    tick(app, 5)
    playing = state(people[0], code)
    assert playing["stage"] == "playing" and playing["game"]["phase"] == "draw"


@pytest.mark.parametrize("phase", ["draw", "replace"])
def test_active_three_player_turn_deletion_advances_turn_and_schedules_bot(app, clients, phase):
    people = [clients(1), clients(2), clients(3)]
    code = create(people[0], 4, "multiplayer")["code"]
    for person in people[1:]:
        assert post(person, "/lobbies/join", {"code": code}).status_code == 200
    assert action(people[0], code, "start", fillBots=True).status_code == 200
    with app.app_context():
        runtime = app.extensions["golf_runtime"]
        row = db.session.get(Room, code)
        data = copy.deepcopy(row.data)
        game = data["game"]
        for i in range(4):
            engine.open_bot(game, i)
        game["discard"].append(game["deck"].pop())
        game.update(phase="draw", turn=2, starter=0)
        if phase == "replace":
            engine.draw(game, "deck")
        data.update(stage="playing", motion=None, next=None)
        runtime.save(row, data, "test_setup")

    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 3, "request_id": f"req-3p-{phase}"},
        headers=delete_headers(app),
    )
    assert response.status_code == 200
    after = state(people[0], code)
    assert not after["closed"]
    assert len(after["seats"]) == 3
    # Seat 2 is now the bot (Clover); deletion must schedule its turn rather than deadlocking.
    assert after["seats"][2]["isBot"]
    assert after["game"]["turn"] == 2
    assert after["game"]["phase"] == "draw"
    tick(app, 10)
    progressed = state(people[0], code)
    assert progressed["game"]["turn"] == 0
    assert progressed["game"]["phase"] == "draw"
    assert action(people[0], code, "draw", source="deck").status_code == 200


def test_live_socket_receives_golf_removed_and_is_cleared_from_runtime_connections(app, clients):
    people = [clients(1), clients(2), clients(3)]
    spectator = clients(4)
    code = create(people[0], 3, "multiplayer")["code"]
    for person in people[1:]:
        assert post(person, "/lobbies/join", {"code": code}).status_code == 200
    assert action(people[0], code, "start").status_code == 200
    tick(app)

    s_host = connect_socket(app, people[0], code)
    s_deleted = connect_socket(app, people[1], code)
    s_spectator = connect_socket(app, spectator, code)
    try:
        runtime = app.extensions["golf_runtime"]
        assert any(actor == "account:2" for _, actor in runtime.connections.values())
        assert any(actor == "account:4" for _, actor in runtime.spectators.values())

        assert app.test_client().post(
            DELETE_PATH,
            json={"user_id": 2, "request_id": "req-live-player"},
            headers=delete_headers(app),
        ).status_code == 200

        deleted_events = s_deleted.get_received("/golf")
        removed = [e["args"][0] for e in deleted_events if e["name"] == "golf:removed"]
        states = [e["args"][0] for e in deleted_events if e["name"] == "golf:state"]
        assert removed == [{"code": code, "reason": "account_deleted"}]
        assert states == []
        assert not any(actor == "account:2" for _, actor in runtime.connections.values())
        assert not any(actor == "account:2" for _, actor in runtime.spectators.values())

        # Subsequent events on the old socket are rejected and later moves never leak state to it.
        rejoin = s_deleted.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)
        assert rejoin["ok"] is False and rejoin["code"] == "SIGNED_OUT"
        assert action(people[0], code, "reveal", index=0).status_code == 200
        assert s_deleted.get_received("/golf") == []

        host_events = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:state"]
        assert host_events and len(host_events[-1]["seats"]) == 2
        with app.app_context():
            assert "account:2" not in str(db.session.get(Room, code).data)

        assert app.test_client().post(
            DELETE_PATH,
            json={"user_id": 4, "request_id": "req-live-spectator"},
            headers=delete_headers(app),
        ).status_code == 200
        spec_events = s_spectator.get_received("/golf")
        assert [e["args"][0] for e in spec_events if e["name"] == "golf:removed"] == [
            {"code": code, "reason": "account_deleted"}
        ]
        assert not any(actor == "account:4" for _, actor in runtime.spectators.values())
        assert action(people[0], code, "reveal", index=4).status_code == 200
        assert s_spectator.get_received("/golf") == []
    finally:
        for sock in (s_host, s_deleted, s_spectator):
            if sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


def test_solo_bot_game_deletion_closes_room_clears_socket_and_compacts_cleanly(app, clients):
    person = clients(1)
    code = create(person, 2, "bot")["code"]
    tick(app)
    sock = connect_socket(app, person, code)
    try:
        with app.app_context():
            db.session.add(AchievementUnlock(user_id=1, achievement_id="geezer"))
            db.session.commit()
        response = app.test_client().post(
            DELETE_PATH,
            json={"user_id": 1, "request_id": "req-solo-bot"},
            headers=delete_headers(app),
        )
        assert response.status_code == 200
        events = sock.get_received("/golf")
        assert [e["args"][0] for e in events if e["name"] == "golf:removed"] == [
            {"code": code, "reason": "account_deleted"}
        ]
        with app.app_context():
            runtime = app.extensions["golf_runtime"]
            assert not runtime.connections
            data = db.session.get(Room, code).data
            assert data["closed"] and data["stage"] == "closed"
            assert data["next"] is None and data["motion"] is None
            assert "account:1" not in str(data)
            assert Result.query.count() == 0
            assert AchievementUnlock.query.count() == 0
            now = time.time() + RETENTION_SECONDS + 10
            compacted = runtime.cleanup_storage(now)
            assert compacted["rooms_compacted"] == 1
            assert db.session.get(Room, code).data["_storage_pruned"] is True
    finally:
        if sock.is_connected("/golf"):
            sock.disconnect(namespace="/golf")


def test_active_two_player_game_deletion_closes_and_cancels_survivor_result(app, clients):
    host, guest = clients(1), clients(2)
    code = create(host, 2, "multiplayer")["code"]
    assert post(guest, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)

    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 1, "request_id": "req-active-2p"},
        headers=delete_headers(app),
    )
    assert response.status_code == 200
    view = state(guest, code)
    assert view["closed"] and view["closedReason"] == "one_player"
    assert len(view["seats"]) == 1
    with app.app_context():
        assert Result.query.filter_by(user_id=1).count() == 0
        assert Result.query.filter_by(user_id=2).one().status == "cancelled"
        assert "account:1" not in str(db.session.get(Room, code).data)


def test_active_three_player_round_over_deletion_keeps_next_hole_progressing(app, clients):
    people = [clients(1), clients(2), clients(3)]
    code = create(people[0], 3, "multiplayer")["code"]
    for person in people[1:]:
        assert post(person, "/lobbies/join", {"code": code}).status_code == 200
    assert action(people[0], code, "start").status_code == 200
    finish_hole(app, code)
    assert action(people[0], code, "advance").status_code == 200
    tick(app)
    assert action(people[2], code, "advance").status_code == 200
    for person in (people[0], people[2]):
        assert action(person, code, "reveal", index=0).status_code == 200
        assert action(person, code, "reveal", index=4).status_code == 200

    response = app.test_client().post(
        DELETE_PATH,
        json={"user_id": 2, "request_id": "req-3p-round-over"},
        headers=delete_headers(app),
    )
    assert response.status_code == 200
    after = state(people[0], code)
    assert not after["closed"]
    assert after["game"]["hole"] == 2
    assert after["stage"] == "opponents"
    tick(app, 5)
    playing = state(people[0], code)
    assert playing["stage"] == "playing" and playing["game"]["phase"] == "draw"

