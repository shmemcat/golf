"""Regression tests for socket connection cap, flask.g account cache, and JSON 429 responses."""
import threading
import pytest
from flask import Flask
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
