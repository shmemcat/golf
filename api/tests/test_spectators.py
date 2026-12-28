import copy
import uuid

from golf_server.account_contracts import AccountIdentity
from golf_server.extensions import db
from golf_server.models import Room
from test_golf import create, action, post, state, tick


def connect_socket(app, client, code):
    socketio = app.extensions["socketio"]
    sock = socketio.test_client(
        app,
        namespace="/golf",
        flask_test_client=client,
        auth={"csrf_token": client.golf_token},
        headers={"Origin": "http://localhost:3003"},
    )
    assert sock.is_connected("/golf")
    reply = sock.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)
    return sock, reply


def test_started_invite_is_live_read_only_and_not_a_saved_seat(app, clients):
    host, friend, spectator = clients(1), clients(2), clients()
    code = create(host, mode="multiplayer")["code"]
    assert post(friend, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)
    with app.app_context():
        before = copy.deepcopy(db.session.get(Room, code).data)
    view = state(spectator, code)
    assert view["mySeat"] is None and view["spectating"] and not view["isHost"]
    assert view["actionTokens"] == {}
    assert all(set(cell["card"]) == {"id"} for p in view["game"]["players"] for cell in p["cards"])
    assert "deck" not in view["game"]
    assert spectator.get("/api/golf/active").json == {"rooms": []}
    assert post(spectator, "/lobbies/join", {"code": code}).json["state"]["spectating"]
    socketio = app.extensions["socketio"]
    socket = socketio.test_client(app, namespace="/golf", flask_test_client=spectator,
        auth={"csrf_token": spectator.golf_token}, headers={"Origin": "http://localhost:3003"})
    assert socket.is_connected("/golf")
    reply = socket.emit("golf:subscribe", {"code": code}, namespace="/golf", callback=True)
    assert reply["ok"] and reply["state"]["spectating"]
    for verb in ("reveal", "advance", "restart", "leave", "close"):
        rejected = post(spectator, f"/rooms/{code}/actions", {
            "action": verb, "index": 0, "actionId": str(uuid.uuid4()), "revision": view["revision"]})
        assert rejected.status_code == 403 and rejected.json["code"] == "NOT_SEATED"
    with app.app_context():
        assert db.session.get(Room, code).data == before
    assert action(host, code, "reveal", index=0).status_code == 200
    events = socket.get_received("/golf")
    live = [e["args"][0] for e in events if e["name"] == "golf:state"][-1]
    assert live["spectating"] and live["revision"] > view["revision"]
    assert state(host, code)["mySeat"] == 0
    socket.disconnect(namespace="/golf")
    with app.app_context():
        assert not app.extensions["golf_runtime"].lobby_departures


def test_practice_tables_stay_private(app, clients):
    host, spectator = clients(1), clients()
    code = create(host)["code"]
    assert state(host, code)["spectators"] == {"users": [], "guestCount": 0}
    assert spectator.get("/api/golf/rooms/" + code).json["code"] == "NOT_SEATED"


def test_spectator_presence_broadcasts_profiles_you_flag_guests_and_dedupes_tabs(app, clients, monkeypatch):
    accounts = app.extensions["accounts"]
    custom = {
        3: AccountIdentity(3, "Zara", "cat", True, "argyle"),
        4: AccountIdentity(4, "Alice", "dog", True, "argyle"),
    }
    orig_identity = accounts.identity
    monkeypatch.setattr(accounts, "identity", lambda uid: custom.get(uid) or orig_identity(uid))

    host, friend = clients(1), clients(2)
    spec3, spec4 = clients(3), clients(4)
    guest1, guest2 = clients(), clients()

    created = create(host, mode="multiplayer")
    code = created["code"]
    assert created["spectators"] == {"users": [], "guestCount": 0}
    assert post(friend, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)

    with app.app_context():
        before = copy.deepcopy(db.session.get(Room, code).data)

    s_host, host_reply = connect_socket(app, host, code)
    assert host_reply["ok"] and host_reply["state"]["spectators"] == {"users": [], "guestCount": 0}
    s_host.get_received("/golf")

    s_spec3_a = s_spec3_b = s_spec4 = s_guest1_a = s_guest1_b = s_guest2 = None
    try:
        s_spec3_a, reply3 = connect_socket(app, spec3, code)
        assert reply3["ok"]
        assert reply3["state"]["spectators"] == {
            "users": [{"name": "Zara", "icon": "cat", "you": True}],
            "guestCount": 0,
        }
        host_events = s_host.get_received("/golf")
        assert [e for e in host_events if e["name"] == "golf:state"] == []
        spec_updates = [e["args"][0] for e in host_events if e["name"] == "golf:spectators"]
        assert spec_updates == [{
            "code": code,
            "spectators": {"users": [{"name": "Zara", "icon": "cat", "you": False}], "guestCount": 0},
        }]

        # Opening a second tab for the same signed-in spectator does not duplicate them.
        s_spec3_b, reply3b = connect_socket(app, spec3, code)
        assert reply3b["state"]["spectators"] == {
            "users": [{"name": "Zara", "icon": "cat", "you": True}],
            "guestCount": 0,
        }
        s_host.get_received("/golf")
        s_spec3_a.get_received("/golf")

        # Second signed-in spectator: sorted with `you` first for each spectator, alphabetically for players.
        s_spec4, reply4 = connect_socket(app, spec4, code)
        assert reply4["state"]["spectators"] == {
            "users": [
                {"name": "Alice", "icon": "dog", "you": True},
                {"name": "Zara", "icon": "cat", "you": False},
            ],
            "guestCount": 0,
        }
        host_latest = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:spectators"][-1]
        assert host_latest["spectators"] == {
            "users": [
                {"name": "Alice", "icon": "dog", "you": False},
                {"name": "Zara", "icon": "cat", "you": False},
            ],
            "guestCount": 0,
        }
        spec3_latest = [e["args"][0] for e in s_spec3_a.get_received("/golf") if e["name"] == "golf:spectators"][-1]
        assert spec3_latest["spectators"] == {
            "users": [
                {"name": "Zara", "icon": "cat", "you": True},
                {"name": "Alice", "icon": "dog", "you": False},
            ],
            "guestCount": 0,
        }

        # Two tabs from guest1 count as 1 guest; guest2 brings guestCount to 2.
        s_guest1_a, _ = connect_socket(app, guest1, code)
        s_guest1_b, _ = connect_socket(app, guest1, code)
        s_guest2, reply_g2 = connect_socket(app, guest2, code)
        assert reply_g2["state"]["spectators"] == {
            "users": [
                {"name": "Alice", "icon": "dog", "you": False},
                {"name": "Zara", "icon": "cat", "you": False},
            ],
            "guestCount": 2,
        }
        s_host.get_received("/golf")

        # Closing only one of Zara's two tabs keeps Zara watching.
        s_spec3_b.disconnect(namespace="/golf")
        after_one_tab = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:spectators"][-1]
        assert [u["name"] for u in after_one_tab["spectators"]["users"]] == ["Alice", "Zara"]
        assert after_one_tab["spectators"]["guestCount"] == 2

        # Closing Zara's remaining tab removes Zara and notifies the table.
        s_spec3_a.disconnect(namespace="/golf")
        after_zara = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:spectators"][-1]
        assert after_zara["spectators"] == {
            "users": [{"name": "Alice", "icon": "dog", "you": False}],
            "guestCount": 2,
        }

        # Disconnecting the remaining spectators clears the count back to zero.
        s_spec4.disconnect(namespace="/golf")
        s_guest1_a.disconnect(namespace="/golf")
        s_guest1_b.disconnect(namespace="/golf")
        s_guest2.disconnect(namespace="/golf")
        cleared = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:spectators"][-1]
        assert cleared == {"code": code, "spectators": {"users": [], "guestCount": 0}}

        # Room.data is never mutated by spectator presence.
        with app.app_context():
            assert db.session.get(Room, code).data == before
            runtime = app.extensions["golf_runtime"]
            assert runtime.spectators == {}
            assert runtime.spectator_profiles == {}
    finally:
        for sock in (s_host, s_spec3_a, s_spec3_b, s_spec4, s_guest1_a, s_guest1_b, s_guest2):
            if sock is not None and sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


def test_deleting_live_spectator_account_broadcasts_spectators_update(app, clients):
    host, friend, spectator = clients(1), clients(2), clients(4)
    code = create(host, mode="multiplayer")["code"]
    assert post(friend, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)

    s_host, _ = connect_socket(app, host, code)
    s_spec, _ = connect_socket(app, spectator, code)
    try:
        s_host.get_received("/golf")
        s_spec.get_received("/golf")

        token = app.config["GAME_ACCOUNT_TOKENS"]["golf"]
        resp = app.test_client().post(
            "/_internal/games/v1/golf/delete-user",
            json={"user_id": 4, "request_id": "req-spec-del"},
            headers={"Authorization": f"Bearer {token}", "X-Cards-Service": "accounts"},
        )
        assert resp.status_code == 200

        spec_events = s_spec.get_received("/golf")
        assert [e["args"][0] for e in spec_events if e["name"] == "golf:removed"] == [
            {"code": code, "reason": "account_deleted"}
        ]
        host_updates = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:spectators"]
        assert host_updates == [{"code": code, "spectators": {"users": [], "guestCount": 0}}]
        runtime = app.extensions["golf_runtime"]
        assert runtime.spectators == {}
        assert runtime.spectator_profiles == {}
    finally:
        for sock in (s_host, s_spec):
            if sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")
