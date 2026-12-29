import copy
import uuid

from golf_server import runtime as runtime_module
from golf_server.account_contracts import AccountIdentity
from golf_server.application import create_app
from golf_server.extensions import db
from golf_server.models import Room
from golf_server.statistics import save_results
from golf_server.storage_cleanup import RETENTION_SECONDS, cleanup_closed_games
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

    epoch = app.extensions["golf_runtime"].spectators_epoch
    assert isinstance(epoch, int) and 0 < epoch < 2**53

    s_host, host_reply = connect_socket(app, host, code)
    assert host_reply["ok"] and host_reply["state"]["spectators"] == {"users": [], "guestCount": 0}
    assert host_reply["state"]["spectatorsEpoch"] == epoch
    assert host_reply["state"]["spectatorsVersion"] == 0
    s_host.get_received("/golf")

    s_spec3_a = s_spec3_b = s_spec4 = s_guest1_a = s_guest1_b = s_guest2 = None
    try:
        s_spec3_a, reply3 = connect_socket(app, spec3, code)
        assert reply3["ok"]
        assert reply3["state"]["spectatorsEpoch"] == epoch
        assert reply3["state"]["spectatorsVersion"] == 1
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
            "spectatorsEpoch": epoch,
            "spectatorsVersion": 1,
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
        assert cleared == {
            "code": code,
            "spectators": {"users": [], "guestCount": 0},
            "spectatorsEpoch": epoch,
            "spectatorsVersion": 12,
        }
        assert state(host, code)["spectatorsEpoch"] == epoch
        assert state(host, code)["spectatorsVersion"] == 12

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
        epoch = app.extensions["golf_runtime"].spectators_epoch
        host_updates = [e["args"][0] for e in s_host.get_received("/golf") if e["name"] == "golf:spectators"]
        assert host_updates == [{
            "code": code,
            "spectators": {"users": [], "guestCount": 0},
            "spectatorsEpoch": epoch,
            "spectatorsVersion": 2,
        }]
        runtime = app.extensions["golf_runtime"]
        assert runtime.spectators == {}
        assert runtime.spectator_profiles == {}
    finally:
        for sock in (s_host, s_spec):
            if sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


def test_spectators_version_is_monotonic_per_room_and_cleans_up_on_close_and_prune(app, clients):
    host1, friend1, host2, friend2, spec = clients(1), clients(2), clients(3), clients(4), clients(5)
    code1 = create(host1, mode="multiplayer")["code"]
    assert post(friend1, "/lobbies/join", {"code": code1}).status_code == 200
    assert action(host1, code1, "start").status_code == 200
    code2 = create(host2, mode="multiplayer")["code"]
    assert post(friend2, "/lobbies/join", {"code": code2}).status_code == 200
    assert action(host2, code2, "start").status_code == 200
    tick(app)

    assert state(host1, code1)["spectatorsVersion"] == 0
    assert state(host2, code2)["spectatorsVersion"] == 0

    s_host1, _ = connect_socket(app, host1, code1)
    s_host2, _ = connect_socket(app, host2, code2)
    s_spec = None
    try:
        s_host1.get_received("/golf")
        s_host2.get_received("/golf")

        # Subscribing to room 1 increments room 1 only.
        s_spec, reply1 = connect_socket(app, spec, code1)
        assert reply1["ok"] and reply1["state"]["spectatorsVersion"] == 1
        assert state(host1, code1)["spectatorsVersion"] == 1
        assert state(host2, code2)["spectatorsVersion"] == 0

        # Switching the same socket to room 2 increments both room 1 (remove) and room 2 (add).
        reply2 = s_spec.emit("golf:subscribe", {"code": code2}, namespace="/golf", callback=True)
        assert reply2["ok"] and reply2["state"]["spectatorsVersion"] == 1
        room1_updates = [e["args"][0] for e in s_host1.get_received("/golf") if e["name"] == "golf:spectators"]
        assert [u["spectatorsVersion"] for u in room1_updates] == [1, 2]
        assert room1_updates[-1]["spectators"] == {"users": [], "guestCount": 0}
        room2_updates = [e["args"][0] for e in s_host2.get_received("/golf") if e["name"] == "golf:spectators"]
        assert [u["spectatorsVersion"] for u in room2_updates] == [1]

        # Closing room 2 publishes a strictly newer spectatorsVersion and clears runtime.spectator_versions[code2].
        assert action(friend2, code2, "leave").status_code == 200
        host2_states = [e["args"][0] for e in s_host2.get_received("/golf") if e["name"] == "golf:state"]
        assert host2_states[-1]["closed"] is True
        assert host2_states[-1]["spectators"] == {"users": [], "guestCount": 0}
        assert host2_states[-1]["spectatorsVersion"] == 2
        runtime = app.extensions["golf_runtime"]
        assert code2 not in runtime.spectator_versions

        # Disconnecting the spectator from closed room 2 must not leak code2 back into spectator_versions.
        s_spec.disconnect(namespace="/golf")
        assert code2 not in runtime.spectator_versions

        # Pruning room 1 removes its spectator_versions entry too.
        s_host1.disconnect(namespace="/golf")
        s_host2.disconnect(namespace="/golf")
        with app.app_context():
            assert code1 in runtime.spectator_versions
            row = db.session.get(Room, code1)
            data = copy.deepcopy(row.data)
            data["game"]["phase"] = "game-over"
            data["_finished_game"] = data["game"]["id"]
            data["_finished_at"] = 1.0
            save_results(data, terminal=True)
            row.data = data
            db.session.commit()
            result = cleanup_closed_games(runtime, now=1.0 + RETENTION_SECONDS + 10)
            assert result["rooms_compacted"] >= 1
            assert code1 not in runtime.spectator_versions
    finally:
        for sock in (s_host1, s_host2, s_spec):
            if sock is not None and sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")


def test_spectators_epoch_advances_across_server_restart_and_frozen_clock(app, clients, monkeypatch):
    host, friend, spec1, spec2 = clients(1), clients(2), clients(3), clients(4)
    code = create(host, mode="multiplayer")["code"]
    assert post(friend, "/lobbies/join", {"code": code}).status_code == 200
    assert action(host, code, "start").status_code == 200
    tick(app)

    epoch1 = app.extensions["golf_runtime"].spectators_epoch
    assert isinstance(epoch1, int) and 0 < epoch1 < 2**53

    s_host, host_reply = connect_socket(app, host, code)
    s_spec1 = s_spec2 = None
    try:
        assert host_reply["state"]["spectatorsEpoch"] == epoch1
        assert host_reply["state"]["spectatorsVersion"] == 0
        s_spec1, reply1 = connect_socket(app, spec1, code)
        s_spec2, reply2 = connect_socket(app, spec2, code)
        assert reply1["state"]["spectatorsEpoch"] == epoch1
        assert reply1["state"]["spectatorsVersion"] == 1
        assert reply2["state"]["spectatorsEpoch"] == epoch1
        assert reply2["state"]["spectatorsVersion"] == 2
        pre_restart_state = state(host, code)
        assert pre_restart_state["spectatorsEpoch"] == epoch1
        assert pre_restart_state["spectatorsVersion"] == 2
    finally:
        for sock in (s_host, s_spec1, s_spec2):
            if sock is not None and sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")

    # Simulate an immediate restart against the same database, even with a frozen wall clock.
    frozen_ns = epoch1 * 1_000
    monkeypatch.setattr(runtime_module.time, "time_ns", lambda: frozen_ns)
    recreated = create_app({**app.config, "START_GOLF_WORKER": False}, accounts=app.extensions["accounts"])
    s_re_host = s_re_spec = None
    try:
        epoch2 = recreated.extensions["golf_runtime"].spectators_epoch
        assert isinstance(epoch2, int) and epoch1 < epoch2 < 2**53

        re_host = recreated.test_client()
        re_host.set_cookie("test_account", "1")
        re_host.golf_token = re_host.get("/api/golf/session").json["csrf_token"]
        re_spec = recreated.test_client()
        re_spec.set_cookie("test_account", "3")
        re_spec.golf_token = re_spec.get("/api/golf/session").json["csrf_token"]

        s_re_host, re_reply = connect_socket(recreated, re_host, code)
        assert re_reply["ok"]
        assert re_reply["state"]["spectators"] == {"users": [], "guestCount": 0}
        assert re_reply["state"]["spectatorsEpoch"] == epoch2
        assert re_reply["state"]["spectatorsVersion"] == 0
        s_re_host.get_received("/golf")

        s_re_spec, re_spec_reply = connect_socket(recreated, re_spec, code)
        assert re_spec_reply["ok"]
        assert re_spec_reply["state"]["spectatorsEpoch"] == epoch2
        assert re_spec_reply["state"]["spectatorsVersion"] == 1
        updates = [e["args"][0] for e in s_re_host.get_received("/golf") if e["name"] == "golf:spectators"]
        assert updates == [{
            "code": code,
            "spectators": {"users": [{"name": "Player 3", "icon": "user", "you": False}], "guestCount": 0},
            "spectatorsEpoch": epoch2,
            "spectatorsVersion": 1,
        }]
        post_restart_state = state(re_host, code)
        assert post_restart_state["spectatorsEpoch"] == epoch2
        assert post_restart_state["spectatorsVersion"] == 1

        # A third runtime instantiated under the exact same frozen timestamp advances again.
        epoch3 = runtime_module._next_spectators_epoch()
        assert epoch2 < epoch3 < 2**53
    finally:
        for sock in (s_re_host, s_re_spec):
            if sock is not None and sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")
        with recreated.app_context():
            db.session.remove()
            db.engine.dispose()
