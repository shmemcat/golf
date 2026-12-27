"""Regression tests for socket connection cap, flask.g account cache, and JSON 429 responses."""
import http.client
import json
import threading
import time
import pytest
import simple_websocket
from flask import Flask
from werkzeug.serving import make_server
from werkzeug.test import EnvironBuilder

from golf_server.account_contracts import AccountsUnavailable
from golf_server.account_remote import RemoteAccounts
from golf_server.application import TIMINGS, create_app
from golf_server.extensions import db
from golf_server.schema import upgrade_schema
from conftest import Accounts
from test_golf import create, post


def _base_config(tmp_path, name="conn.sqlite"):
    return {
        "TESTING": True,
        "SECRET_KEY": "test-golf-secret-" * 4,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///" + (tmp_path / name).as_posix(),
        "START_GOLF_WORKER": False,
        "GOLF_TIMINGS": {key: 0 for key in TIMINGS},
        "GAME_ACCOUNT_TOKENS": {"golf": "deletion-token-" * 4},
    }


def _connect(app, client, *, token=None, origin="http://localhost:3003"):
    return app.extensions["socketio"].test_client(
        app,
        namespace="/golf",
        flask_test_client=client,
        auth={"csrf_token": client.golf_token if token is None else token},
        headers={"Origin": origin} if origin is not None else {},
    )


def test_max_socket_connections_config_validation_and_env(tmp_path, monkeypatch):
    base = _base_config(tmp_path)
    for bad in (0, -1, "96", True):
        with pytest.raises(ValueError, match="MAX_SOCKET_CONNECTIONS"):
            create_app({**base, "MAX_SOCKET_CONNECTIONS": bad}, accounts=Accounts())

    default_app = create_app(base, accounts=Accounts())
    assert default_app.config["MAX_SOCKET_CONNECTIONS"] == 96
    with default_app.app_context():
        db.session.remove()
        db.engine.dispose()

    monkeypatch.setenv("GOLF_MAX_SOCKET_CONNECTIONS", "48")
    env_app = create_app(_base_config(tmp_path, "env.sqlite"), accounts=Accounts())
    assert env_app.config["MAX_SOCKET_CONNECTIONS"] == 48
    with env_app.app_context():
        db.session.remove()
        db.engine.dispose()


def test_socket_connection_cap_rejects_excess_and_frees_on_disconnect(app, clients):
    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    active = app.extensions["active_socket_sids"]
    p1, p2, p3, p4 = clients(1), clients(2), clients(3), clients(4)

    s1 = _connect(app, p1)
    s2 = _connect(app, p2)
    s3 = None
    s4 = None
    try:
        assert s1.is_connected("/golf")
        assert s2.is_connected("/golf")
        assert len(active) == 2

        # Third connection is refused while cap is full, without affecting active count or HTTP APIs.
        s3 = _connect(app, p3)
        assert not s3.is_connected("/golf")
        assert len(active) == 2
        assert app.test_client().get("/ready").status_code == 200
        assert p3.get("/api/golf/session").status_code == 200

        # Disconnecting one frees a slot for a subsequent connection.
        s1.disconnect(namespace="/golf")
        assert len(active) == 1

        s4 = _connect(app, p4)
        assert s4.is_connected("/golf")
        assert len(active) == 2
    finally:
        for sock in (s1, s2, s3, s4):
            if sock is not None and sock.is_connected("/golf"):
                sock.disconnect(namespace="/golf")
    assert len(active) == 0


def test_failed_socket_auth_does_not_leak_connection_slot(app, clients, monkeypatch):
    app.config["MAX_SOCKET_CONNECTIONS"] = 1
    active = app.extensions["active_socket_sids"]
    person = clients(1)

    bad_csrf = _connect(app, person, token="wrong-token")
    assert not bad_csrf.is_connected("/golf")
    assert len(active) == 0

    bad_origin = _connect(app, person, origin="https://evil.example")
    assert not bad_origin.is_connected("/golf")
    assert len(active) == 0

    def fail_accounts():
        raise AccountsUnavailable("outage")

    monkeypatch.setattr(app.extensions["accounts"], "cookie_user", fail_accounts)
    outage_sock = _connect(app, person)
    assert not outage_sock.is_connected("/golf")
    assert len(active) == 0

    monkeypatch.undo()
    good = _connect(app, person)
    try:
        assert good.is_connected("/golf")
        assert len(active) == 1
    finally:
        if good.is_connected("/golf"):
            good.disconnect(namespace="/golf")
    assert len(active) == 0


def test_remote_accounts_uses_flask_g_without_mutating_shared_environ(monkeypatch):
    probe = Flask("remote_accounts_concurrency_test")
    probe.config["CARDS_COOKIE_SECURE"] = True
    remote = RemoteAccounts("http://127.0.0.1:5100", "golf-game", "service-token-" * 4)

    barrier = threading.Barrier(4)
    call_count = 0
    call_lock = threading.Lock()

    def fake_call(path, data, browser=False):
        nonlocal call_count
        with call_lock:
            call_count += 1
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

    shared_environ = EnvironBuilder(
        path="/golf/socket.io",
        headers={"Cookie": "__Secure-cards_session=s1"},
    ).get_environ()
    snapshot_before = dict(shared_environ)

    errors = []
    results = []

    def worker():
        try:
            with probe.request_context(shared_environ):
                barrier.wait(timeout=2)
                remote.refresh()
                first = remote.cookie_user()
                # Second call inside the same request context reuses flask.g cache.
                second = remote.cookie_user()
                results.append((first.username, second.username))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert results == [("Alice", "Alice")] * 4
    assert call_count == 4
    # Shared Socket.IO handshake environ never receives remote_accounts cache keys.
    assert "cards.remote_accounts" not in shared_environ
    assert {k: v for k, v in shared_environ.items() if k != "werkzeug.request"} == snapshot_before


def test_flask_limiter_returns_json_429_and_preserves_game_limit_429(tmp_path):
    cfg = _base_config(tmp_path, "limiter.sqlite")
    cfg["TESTING"] = False
    limited_app = create_app(cfg, accounts=Accounts())
    with limited_app.app_context():
        upgrade_schema()
        try:
            client = limited_app.test_client()
            # Trigger real Flask-Limiter 300/min limit on /health.
            last = None
            for _ in range(301):
                last = client.get("/health")
                if last.status_code == 429:
                    break
            assert last is not None and last.status_code == 429
            assert last.is_json
            assert last.get_json() == {
                "error": "Too many requests. Please wait a moment and try again.",
                "code": "RATE_LIMITED",
            }
        finally:
            db.session.remove()
            db.engine.dispose()


def test_game_limit_429_still_returns_creation_rate_limit(app, clients):
    one = clients(1)
    for _ in range(5):
        create(one)
    blocked = post(one, "/lobbies", {"players": 2, "requestId": "sixth-request-id"})
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"
    assert blocked.json["code"] == "CREATION_RATE_LIMIT"


def _eio_polling_open(client, *, origin=None):
    headers = {"Origin": origin} if origin is not None else {}
    res = client.get("/golf/socket.io/?EIO=4&transport=polling", headers=headers)
    if res.status_code != 200:
        return res, None
    text = res.get_data(as_text=True)
    assert text.startswith("0")
    return res, json.loads(text[1:])["sid"]


def _eio_polling_send(client, eio_sid, payload, *, origin=None):
    headers = {"Origin": origin} if origin is not None else {}
    return client.post(
        f"/golf/socket.io/?EIO=4&transport=polling&sid={eio_sid}",
        data=payload,
        content_type="text/plain; charset=utf-8",
        headers=headers,
    )


def _close_all_eio(eio):
    for sid, sock in list(eio.sockets.items()):
        eio.sockets.pop(sid, None)
        sock.close(wait=False, abort=True)


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_default_and_unknown_namespaces_rejected_and_close_eio_session(app, clients):
    eio = app.extensions["socketio"].server.eio
    active = app.extensions["active_socket_sids"]
    person = clients(1)

    try:
        # 1. Flask-SocketIO test client on default "/" namespace is rejected cleanly.
        default_test = app.extensions["socketio"].test_client(
            app,
            namespace="/",
            flask_test_client=person,
            headers={"Origin": "http://localhost:3003"},
        )
        assert not default_test.is_connected("/")
        assert len(active) == 0
        assert len(eio.sockets) == 0

        # 2. Raw Engine.IO polling connect to "/" rejects and closes the EIO session.
        res, eio_sid = _eio_polling_open(person, origin="http://localhost:3003")
        assert res.status_code == 200
        assert eio_sid in eio.sockets
        send_res = _eio_polling_send(person, eio_sid, "40", origin="http://localhost:3003")
        assert send_res.status_code == 200
        assert len(active) == 0
        assert len(eio.sockets) == 0
        # Subsequent polling on that closed EIO session is rejected.
        after = _eio_polling_send(person, eio_sid, "2", origin="http://localhost:3003")
        assert after.status_code == 400

        # 3. Unknown namespace "/other" also rejects and closes the EIO session.
        res, eio_sid = _eio_polling_open(person, origin="http://localhost:3003")
        assert res.status_code == 200
        assert len(eio.sockets) == 1
        _eio_polling_send(person, eio_sid, "40/other,", origin="http://localhost:3003")
        assert len(active) == 0
        assert len(eio.sockets) == 0
    finally:
        _close_all_eio(eio)
        eio.shutdown()


def test_rejected_golf_connect_closes_eio_session_without_dropping_valid_session(app, clients):
    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    eio = app.extensions["socketio"].server.eio
    active = app.extensions["active_socket_sids"]
    p1, p2 = clients(1), clients(2)

    try:
        # Bad CSRF on /golf closes the underlying Engine.IO session immediately.
        res, bad_sid = _eio_polling_open(p1, origin="http://localhost:3003")
        assert res.status_code == 200
        assert len(eio.sockets) == 1
        _eio_polling_send(
            p1,
            bad_sid,
            '40/golf,{"csrf_token":"wrong-token"}',
            origin="http://localhost:3003",
        )
        assert len(active) == 0
        assert len(eio.sockets) == 0

        # Valid /golf connect succeeds and remains active even if client probes "/".
        res, good_sid = _eio_polling_open(p1, origin="http://localhost:3003")
        assert res.status_code == 200
        _eio_polling_send(
            p1,
            good_sid,
            f'40/golf,{json.dumps({"csrf_token": p1.golf_token})}',
            origin="http://localhost:3003",
        )
        assert len(active) == 1
        assert len(eio.sockets) == 1

        _eio_polling_send(p1, good_sid, "40", origin="http://localhost:3003")
        assert len(active) == 1
        assert len(eio.sockets) == 1

        # Lower cap below active /golf count: second EIO session connects while cap=2
        # then fails /golf connect when cap=1 and must close its underlying EIO session.
        res, over_sid = _eio_polling_open(p2, origin="http://localhost:3003")
        assert res.status_code == 200
        assert len(eio.sockets) == 2
        app.config["MAX_SOCKET_CONNECTIONS"] = 1
        _eio_polling_send(
            p2,
            over_sid,
            f'40/golf,{json.dumps({"csrf_token": p2.golf_token})}',
            origin="http://localhost:3003",
        )
        assert len(active) == 1
        assert len(eio.sockets) == 1
        assert over_sid not in eio.sockets
        assert good_sid in eio.sockets
    finally:
        _close_all_eio(eio)
        eio.shutdown()


@pytest.mark.parametrize(
    "payload",
    [
        "40\x1e40/golf,",
        "40/other,\x1e40/golf,",
        '40/golf,{"csrf_token":"x"}\x1e40/golf,',
        "1\x1e40/golf,",
    ],
)
def test_batched_polling_post_after_closing_packet_does_not_error_or_leak_sids(app, clients, payload):
    sio = app.extensions["socketio"].server
    eio = sio.eio
    manager = sio.manager
    active = app.extensions["active_socket_sids"]
    person = clients(1)

    orig_handle_connect = sio._handle_connect
    handler_errors = []

    def tracking_handle_connect(eio_sid, namespace, data):
        try:
            return orig_handle_connect(eio_sid, namespace, data)
        except BaseException as exc:
            handler_errors.append(exc)
            raise

    sio._handle_connect = tracking_handle_connect
    try:
        res, eio_sid = _eio_polling_open(person, origin="http://localhost:3003")
        assert res.status_code == 200
        assert eio_sid in eio.sockets
        assert eio_sid in sio.environ

        post_res = _eio_polling_send(person, eio_sid, payload, origin="http://localhost:3003")
        assert post_res.status_code == 200
        assert handler_errors == []
        assert eio_sid not in eio.sockets
        assert eio_sid not in sio.environ
        assert manager.sid_from_eio_sid(eio_sid, "/golf") is None
        assert len(active) == 0
        golf_rooms = manager.rooms.get("/golf", {})
        assert all(not members for members in golf_rooms.values())
    finally:
        sio._handle_connect = orig_handle_connect
        _close_all_eio(eio)
        eio.shutdown()


def test_raw_eio_handshakes_beyond_cap_return_503_and_bound_eio_sockets(app, clients):
    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    eio = app.extensions["socketio"].server.eio
    p1, p2, p3 = clients(1), clients(2), clients(3)

    try:
        r1, sid1 = _eio_polling_open(p1)
        r2, sid2 = _eio_polling_open(p2)
        assert r1.status_code == 200 and sid1 in eio.sockets
        assert r2.status_code == 200 and sid2 in eio.sockets
        assert len(eio.sockets) == 2

        # Third raw Engine.IO handshake is rejected with HTTP 503 before creating a session.
        r3, sid3 = _eio_polling_open(p3)
        assert r3.status_code == 503
        assert sid3 is None
        assert r3.is_json
        assert r3.get_json()["code"] == "CONNECTION_LIMIT"
        assert len(eio.sockets) == 2

        # Health/readiness HTTP routes remain unaffected.
        assert app.test_client().get("/ready").status_code == 200

        # Closing one Engine.IO session via client CLOSE packet immediately frees the slot.
        _eio_polling_send(p1, sid1, "1")
        assert len(eio.sockets) == 1

        r4, sid4 = _eio_polling_open(p3)
        assert r4.status_code == 200 and sid4 in eio.sockets
        assert len(eio.sockets) == 2

        # Concurrent burst of raw Engine.IO handshakes never exceeds MAX_SOCKET_CONNECTIONS.
        _close_all_eio(eio)
        assert len(eio.sockets) == 0
        barrier = threading.Barrier(8)
        statuses = []
        status_lock = threading.Lock()

        def attempt():
            barrier.wait(timeout=2)
            resp = app.test_client().get("/golf/socket.io/?EIO=4&transport=polling")
            with status_lock:
                statuses.append(resp.status_code)

        workers = [threading.Thread(target=attempt) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=5)

        assert statuses.count(200) == 2
        assert statuses.count(503) == 6
        assert len(eio.sockets) == 2
    finally:
        _close_all_eio(eio)
        eio.shutdown()


def test_live_websocket_rejects_default_namespace_bad_csrf_and_enforces_cap(app):
    app.config["MAX_SOCKET_CONNECTIONS"] = 1
    eio = app.extensions["socketio"].server.eio
    active = app.extensions["active_socket_sids"]
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ws_url = f"ws://127.0.0.1:{port}/golf/socket.io/?EIO=4&transport=websocket"

    try:
        # 1. Live WebSocket connecting to "/" receives CONNECT_ERROR and closes EIO session.
        ws_default = simple_websocket.Client.connect(ws_url)
        try:
            open_pkt = ws_default.receive(timeout=2)
            assert open_pkt.startswith("0")
            ws_default.send("40")
            reply = ws_default.receive(timeout=2)
            assert reply.startswith("44")
            with pytest.raises(simple_websocket.ConnectionClosed):
                ws_default.receive(timeout=2)
        finally:
            if ws_default.connected:
                ws_default.close()
        assert _wait_for(lambda: len(eio.sockets) == 0)
        assert len(active) == 0

        # 2. Live WebSocket rejected on /golf (bad CSRF) closes EIO session immediately.
        ws_bad = simple_websocket.Client.connect(ws_url)
        try:
            open_pkt = ws_bad.receive(timeout=2)
            assert open_pkt.startswith("0")
            ws_bad.send('40/golf,{"csrf_token":"wrong"}')
            reply = ws_bad.receive(timeout=2)
            assert reply.startswith("44/golf")
            with pytest.raises(simple_websocket.ConnectionClosed):
                ws_bad.receive(timeout=2)
        finally:
            if ws_bad.connected:
                ws_bad.close()
        assert _wait_for(lambda: len(eio.sockets) == 0)
        assert len(active) == 0

        # 3. Live WebSocket beyond MAX_SOCKET_CONNECTIONS=1 is rejected at handshake (HTTP 503).
        ws_held = simple_websocket.Client.connect(ws_url)
        try:
            open_pkt = ws_held.receive(timeout=2)
            assert open_pkt.startswith("0")
            assert len(eio.sockets) == 1

            with pytest.raises(simple_websocket.ConnectionError) as exc_info:
                simple_websocket.Client.connect(ws_url)
            assert exc_info.value.status_code == 503
            assert len(eio.sockets) == 1
        finally:
            if ws_held.connected:
                ws_held.close()
        assert _wait_for(lambda: len(eio.sockets) == 0)
    finally:
        _close_all_eio(eio)
        eio.shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _raw_http_get(port, path, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def test_malformed_websocket_upgrade_returns_400_and_never_leaks_eio_sessions(app):
    app.config["MAX_SOCKET_CONNECTIONS"] = 2
    sio = app.extensions["socketio"].server
    eio = sio.eio
    active = app.extensions["active_socket_sids"]
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ws_path = "/golf/socket.io/?EIO=4&transport=websocket"
    polling_path = "/golf/socket.io/?EIO=4&transport=polling"
    ws_url = f"ws://127.0.0.1:{port}{ws_path}"

    try:
        # 1. WSGI check: Upgrade: websocket without Connection: Upgrade returns 400 with no session leak.
        wsgi_resp = app.test_client().get(ws_path, headers={"Upgrade": "websocket"})
        assert wsgi_resp.status_code == 400
        assert len(eio.sockets) == 0
        assert len(sio.environ) == 0

        # 2. Live server: repeated malformed WebSocket GETs missing Connection: Upgrade return 400 and do not leak.
        for headers in (
            {"Upgrade": "websocket"},
            {"Upgrade": "websocket", "Connection": "keep-alive"},
        ):
            status, _body = _raw_http_get(port, ws_path, headers)
            assert status == 400
            assert len(eio.sockets) == 0
            assert len(sio.environ) == 0
            assert len(active) == 0

        # 3. Live server: repeated Upgrade: websocket + Connection: Upgrade without valid Sec-WebSocket-* headers
        #    return 400 (not 500) and close any newly created EIO session immediately.
        for headers in (
            {"Upgrade": "websocket", "Connection": "Upgrade"},
            {"Upgrade": "websocket", "Connection": "keep-alive, Upgrade", "Sec-WebSocket-Version": "13"},
            {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
            {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "99",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
        ):
            status, _body = _raw_http_get(port, ws_path, headers)
            assert status == 400
            assert len(eio.sockets) == 0
            assert len(sio.environ) == 0
            assert len(active) == 0

        # 4. Under MAX_SOCKET_CONNECTIONS=2, subsequent legitimate polling + WebSocket connects both succeed.
        poll_status, poll_body = _raw_http_get(port, polling_path, {})
        assert poll_status == 200
        assert poll_body.startswith(b"0")
        assert len(eio.sockets) == 1

        ws_client = simple_websocket.Client.connect(ws_url)
        try:
            open_pkt = ws_client.receive(timeout=2)
            assert open_pkt.startswith("0")
            assert len(eio.sockets) == 2
        finally:
            if ws_client.connected:
                ws_client.close()
        assert _wait_for(lambda: len(eio.sockets) == 1)
    finally:
        _close_all_eio(eio)
        eio.shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _raw_http_get_with_headers(port, path, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


def test_existing_sid_malformed_and_duplicate_websocket_upgrades_return_400(app):
    app.config["MAX_SOCKET_CONNECTIONS"] = 4
    sio = app.extensions["socketio"].server
    eio = sio.eio
    active = app.extensions["active_socket_sids"]
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # Obtain a valid session cookie and CSRF token for end-to-end Socket.IO upgrade verification.
        sess_status, sess_headers, sess_body = _raw_http_get_with_headers(port, "/api/golf/session", {})
        assert sess_status == 200
        csrf_token = json.loads(sess_body.decode("utf-8"))["csrf_token"]
        cookie_header = sess_headers.get("Set-Cookie", "").split(";", 1)[0]
        assert cookie_header

        # Open an Engine.IO polling session.
        poll_status, poll_body = _raw_http_get(
            port,
            "/golf/socket.io/?EIO=4&transport=polling",
            {"Origin": "http://localhost:3003", "Cookie": cookie_header},
        )
        assert poll_status == 200
        assert poll_body.startswith(b"0")
        poll_sid = json.loads(poll_body[1:].decode("utf-8"))["sid"]
        assert poll_sid in eio.sockets
        assert not eio.sockets[poll_sid].upgraded

        ws_sid_path = f"/golf/socket.io/?EIO=4&transport=websocket&sid={poll_sid}"
        poll_sid_path = f"/golf/socket.io/?EIO=4&transport=polling&sid={poll_sid}"

        # Trigger C: transport=websocket on existing sid without Connection: Upgrade returns 400 immediately
        # (never falls through to polling/200) and leaves the healthy polling session intact.
        for headers in (
            {"Upgrade": "websocket"},
            {"Upgrade": "websocket", "Connection": "keep-alive"},
            {},
        ):
            status, resp_headers, _body = _raw_http_get_with_headers(port, ws_sid_path, headers)
            assert status == 400
            assert resp_headers.get("Cache-Control") == "no-store"
            assert resp_headers.get("X-Content-Type-Options") == "nosniff"
            assert poll_sid in eio.sockets
            assert not eio.sockets[poll_sid].closed
            assert not eio.sockets[poll_sid].upgraded

        # Trigger A: malformed WebSocket upgrade headers on existing polling sid (both transport=websocket
        # and transport=polling) return 400 (never 500) and preserve the existing polling session.
        malformed_upgrade_headers = (
            {"Upgrade": "websocket", "Connection": "Upgrade"},
            {"Upgrade": "websocket", "Connection": "keep-alive, Upgrade", "Sec-WebSocket-Version": "13"},
            {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
            {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "99",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
        )
        for path in (ws_sid_path, poll_sid_path):
            for headers in malformed_upgrade_headers:
                status, resp_headers, _body = _raw_http_get_with_headers(port, path, headers)
                assert status == 400
                assert resp_headers.get("Cache-Control") == "no-store"
                assert resp_headers.get("X-Content-Type-Options") == "nosniff"
                assert poll_sid in eio.sockets
                assert not eio.sockets[poll_sid].closed
                assert not eio.sockets[poll_sid].upgraded

        # Normal polling-to-WebSocket upgrade on that same sid still succeeds cleanly.
        upgrade_url = f"ws://127.0.0.1:{port}{ws_sid_path}"
        ws_upgraded = simple_websocket.Client.connect(
            upgrade_url,
            headers={"Origin": "http://localhost:3003", "Cookie": cookie_header},
        )
        try:
            ws_upgraded.send("2probe")
            assert ws_upgraded.receive(timeout=2) == "3probe"
            ws_upgraded.send("5")
            assert _wait_for(lambda: poll_sid in eio.sockets and eio.sockets[poll_sid].upgraded)

            # Confirm Socket.IO /golf authentication succeeds over the upgraded WebSocket.
            ws_upgraded.send(f'40/golf,{json.dumps({"csrf_token": csrf_token})}')
            reply = ws_upgraded.receive(timeout=2)
            if reply == "6":
                reply = ws_upgraded.receive(timeout=2)
            assert reply.startswith("40/golf,")
            assert _wait_for(lambda: len(active) == 1)

            # Trigger B (upgraded polling sid): duplicate WebSocket upgrade on an already-upgraded sid
            # returns 400 (never 500) and does not disrupt the active WebSocket session.
            valid_upgrade_headers = {
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            }
            for dup_path in (ws_sid_path, poll_sid_path):
                status, resp_headers, _body = _raw_http_get_with_headers(port, dup_path, valid_upgrade_headers)
                assert status == 400
                assert resp_headers.get("Cache-Control") == "no-store"
                assert resp_headers.get("X-Content-Type-Options") == "nosniff"

            with pytest.raises(simple_websocket.ConnectionError) as exc_info:
                simple_websocket.Client.connect(upgrade_url)
            assert exc_info.value.status_code == 400
            assert poll_sid in eio.sockets
            assert eio.sockets[poll_sid].upgraded
            assert len(active) == 1

            # Trigger B (direct WebSocket sid): duplicate upgrade on a direct WebSocket sid also returns 400.
            direct_ws_url = f"ws://127.0.0.1:{port}/golf/socket.io/?EIO=4&transport=websocket"
            ws_direct = simple_websocket.Client.connect(direct_ws_url)
            try:
                open_pkt = ws_direct.receive(timeout=2)
                assert open_pkt.startswith("0")
                direct_sid = json.loads(open_pkt[1:])["sid"]
                assert _wait_for(lambda: direct_sid in eio.sockets and eio.sockets[direct_sid].upgraded)

                direct_dup_path = f"/golf/socket.io/?EIO=4&transport=websocket&sid={direct_sid}"
                status, _resp_headers, _body = _raw_http_get_with_headers(
                    port, direct_dup_path, valid_upgrade_headers
                )
                assert status == 400
                assert direct_sid in eio.sockets
                assert eio.sockets[direct_sid].upgraded
            finally:
                if ws_direct.connected:
                    ws_direct.close()
        finally:
            if ws_upgraded.connected:
                ws_upgraded.close()
        assert _wait_for(lambda: len(eio.sockets) == 0)
        assert _wait_for(lambda: len(active) == 0)
    finally:
        _close_all_eio(eio)
        eio.shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
