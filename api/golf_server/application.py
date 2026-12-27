"""Golf's own HTTP API and Socket.IO transport. No Hearts/Euchre game imports."""
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import parse_qs
from flask import Flask, jsonify, request, session
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_socketio import ConnectionRefusedError, SocketIO
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.middleware.proxy_fix import ProxyFix
from wsproto.utilities import ProtocolError as WebSocketProtocolError
from .account_contracts import AccountsUnavailable
from .account_remote import RemoteAccounts
from .extensions import db
from .models import AchievementUnlock, DeletedUser, Result, Room
from .runtime import GolfRuntime, Rejected, NAMESPACE, SOCKET_PATH
from .schema import schema_ready, upgrade_schema
from .statistics import account_statistics, leaderboard

TIMINGS = {"deal": .9, "flip": .56, "flight": .6, "opponents": .75,
           "bot_draw": 1., "bot_replace": .8}


def create_app(config=None, *, accounts=None):
    app = Flask("golf_server")
    standalone_dev = bool(
        (config or {}).get(
            "GOLF_STANDALONE_DEV",
            os.environ.get("GOLF_STANDALONE_DEV") == "1",
        )
    )
    default_db_url = os.environ.get("GOLF_DATABASE_URL", os.environ.get("DATABASE_URL", ""))
    default_secret = os.environ.get("GOLF_SECRET_KEY", "")
    default_accounts_url = os.environ.get(
        "CARDS_ACCOUNTS_URL", "" if standalone_dev else "http://127.0.0.1:5100"
    )
    if standalone_dev:
        local = Path(__file__).resolve().parents[1] / ".local"
        local.mkdir(parents=True, exist_ok=True)
        if not default_db_url and not (config and config.get("SQLALCHEMY_DATABASE_URI")):
            default_db_url = f"sqlite:///{(local / 'golf.sqlite').as_posix()}"
        if not default_secret and not (config and config.get("SECRET_KEY")):
            secret_file = local / "session-secret"
            if not secret_file.exists():
                try:
                    with secret_file.open("x", encoding="utf-8") as handle:
                        handle.write(secrets.token_hex(32))
                except FileExistsError:
                    pass
            stored = secret_file.read_text(encoding="utf-8").strip()
            if len(stored) < 32:
                stored = secrets.token_hex(32)
                secret_file.write_text(stored, encoding="utf-8")
            default_secret = stored
    app.config.from_mapping(
        SQLALCHEMY_DATABASE_URI=default_db_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SECRET_KEY=default_secret, SESSION_COOKIE_NAME="golf_session",
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=False,
        CARDS_PUBLIC_URL=os.environ.get("CARDS_PUBLIC_URL", "http://localhost:3000"),
        CARDS_ACCOUNTS_URL=default_accounts_url,
        CARDS_SERVICE_ID="golf-game", CARDS_SERVICE_TOKEN=os.environ.get("CARDS_SERVICE_TOKEN", ""),
        GAME_ACCOUNT_TOKENS=json.loads(os.environ.get("CARDS_GAME_ACCOUNT_TOKENS", "{}")),
        TRUSTED_PROXY_HOPS=int(os.environ.get("TRUSTED_PROXY_HOPS", "0")),
        MAX_SOCKET_CONNECTIONS=int(os.environ.get("GOLF_MAX_SOCKET_CONNECTIONS", "96")),
        CORS_ORIGINS=os.environ.get("CORS_ORIGINS", "http://localhost:3000,http://localhost:3003,http://127.0.0.1:3003"),
        GOLF_TIMINGS=TIMINGS.copy(), START_GOLF_WORKER=True, MAX_CONTENT_LENGTH=16384,
        GOLF_STANDALONE_DEV=standalone_dev, AUTO_CREATE_SCHEMA=standalone_dev,
    )
    app.config.update(config or {})
    if not app.config["SQLALCHEMY_DATABASE_URI"] or len(app.config["SECRET_KEY"] or "") < 32:
        raise ValueError("Golf requires its own database URL and a strong GOLF_SECRET_KEY.")
    uri = make_url(app.config["SQLALCHEMY_DATABASE_URI"])
    if uri.drivername == "postgresql":
        uri = uri.set(drivername="postgresql+psycopg2")
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    app.config["CARDS_COOKIE_SECURE"] = app.config["CARDS_PUBLIC_URL"].startswith("https://")
    app.config["SESSION_COOKIE_SECURE"] = app.config["CARDS_COOKIE_SECURE"]
    hops = app.config["TRUSTED_PROXY_HOPS"]
    if type(hops) is not int or not 0 <= hops <= 3:
        raise ValueError("TRUSTED_PROXY_HOPS must be between 0 and 3")
    max_sockets = app.config["MAX_SOCKET_CONNECTIONS"]
    if type(max_sockets) is not int or max_sockets < 1:
        raise ValueError("MAX_SOCKET_CONNECTIONS must be a positive integer")
    if hops:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops)
    origins = app.config["CORS_ORIGINS"]
    if isinstance(origins, str):
        origins = [o.strip() for o in origins.split(",") if o.strip()]
    app.config["GOLF_ORIGINS"] = set(origins)
    if accounts is not None:
        provider = accounts
    elif standalone_dev and not app.config["CARDS_ACCOUNTS_URL"]:
        provider = None
    else:
        provider = RemoteAccounts(app.config["CARDS_ACCOUNTS_URL"], "golf-game", app.config["CARDS_SERVICE_TOKEN"])

    def deletion_token_ready():
        tokens = app.config.get("GAME_ACCOUNT_TOKENS")
        callback = tokens.get("golf") if isinstance(tokens, dict) else None
        return isinstance(callback, str) and len(callback) >= 32

    if getattr(provider, "remote", False) and not deletion_token_ready():
        raise ValueError("Configure a separate accounts-to-Golf callback key")
    app.extensions["accounts"] = provider
    db.init_app(app)
    if app.config["AUTO_CREATE_SCHEMA"]:
        with app.app_context():
            upgrade_schema()
    CORS(app, origins=origins, supports_credentials=True)
    Limiter(key_func=get_remote_address, app=app, default_limits=["300 per minute"], storage_uri="memory://", enabled=not app.testing)
    socketio = SocketIO(app, path=SOCKET_PATH, namespaces=[NAMESPACE], cors_allowed_origins=origins,
                        async_mode="threading", manage_session=False, max_http_buffer_size=16384,
                        logger=False, engineio_logger=False)
    runtime = GolfRuntime(app, socketio)
    app.extensions["golf_runtime"] = runtime
    app.extensions["cleanup_storage"] = runtime.cleanup_storage
    app.extensions["socketio"] = socketio
    socket_lock = threading.Lock()
    active_sids = set()
    accepted_eio_sids = set()
    pending_eio_connects = 0
    pending_connect_local = threading.local()
    socket_limits = defaultdict(deque)
    app.extensions["active_socket_sids"] = active_sids

    eio = socketio.server.eio

    def prune_closed_eio_sockets():
        for dead_sid, sock in list(eio.sockets.items()):
            if sock.closed:
                eio.sockets.pop(dead_sid, None)
        accepted_eio_sids.intersection_update(eio.sockets)

    def release_pending_eio_connect():
        nonlocal pending_eio_connects
        if getattr(pending_connect_local, "reserved", False):
            pending_connect_local.reserved = False
            with socket_lock:
                pending_eio_connects = max(0, pending_eio_connects - 1)

    def close_eio_session(eio_sid):
        with socket_lock:
            accepted_eio_sids.discard(eio_sid)
            sock = eio.sockets.pop(eio_sid, None)
        if sock is not None:
            # Close without wait=True so polling clients never deadlock on queue.join().
            sock.close(wait=False, abort=True, reason=eio.reason.SERVER_DISCONNECT)
        else:
            socketio.server.environ.pop(eio_sid, None)

    orig_eio_connect = eio.handlers["connect"]

    def guarded_eio_connect(eio_sid, environ):
        nonlocal pending_eio_connects
        with socket_lock:
            if getattr(pending_connect_local, "reserved", False):
                pending_connect_local.reserved = False
                pending_eio_connects = max(0, pending_eio_connects - 1)
                pending_connect_local.eio_sid = eio_sid
            accepted_eio_sids.add(eio_sid)
        return orig_eio_connect(eio_sid, environ)

    orig_eio_disconnect = eio.handlers["disconnect"]

    def guarded_eio_disconnect(eio_sid, reason):
        with socket_lock:
            accepted_eio_sids.discard(eio_sid)
            eio.sockets.pop(eio_sid, None)
        return orig_eio_disconnect(eio_sid, reason)

    eio.on("connect", guarded_eio_connect)
    eio.on("disconnect", guarded_eio_disconnect)

    def bad_websocket_request(message="Invalid websocket upgrade"):
        bad = eio._bad_request(message)
        bad["headers"] = [
            *bad["headers"],
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        return bad

    def send_bad_websocket_request(environ, start_response, message="Invalid websocket upgrade"):
        bad = bad_websocket_request(message)
        cors_headers = []
        if eio.cors_allowed_origins != []:
            origin = environ.get("HTTP_ORIGIN")
            allowed_origins = eio._cors_allowed_origins(environ) if origin else None
            if not origin or allowed_origins is None or origin in allowed_origins:
                cors_headers = eio._cors_headers(environ)
        start_response(bad["status"], bad["headers"] + cors_headers)
        return [bad["response"]]

    def has_websocket_upgrade_headers(environ):
        upgrade = (environ.get("HTTP_UPGRADE") or "").lower()
        connections = [
            part.strip().lower()
            for part in (environ.get("HTTP_CONNECTION") or "").split(",")
        ]
        return upgrade == "websocket" and "upgrade" in connections

    orig_eio_handle_request = eio.handle_request

    def guarded_eio_handle_request(environ, start_response):
        if environ.get("REQUEST_METHOD") == "GET":
            query = parse_qs(environ.get("QUERY_STRING", ""))
            sid = query["sid"][0] if "sid" in query else None
            transport = query.get("transport", ["polling"])[0]
            if sid is not None:
                if transport == "websocket" and not has_websocket_upgrade_headers(environ):
                    return send_bad_websocket_request(environ, start_response)
                upgrade_header = (environ.get("HTTP_UPGRADE") or "").lower()
                if has_websocket_upgrade_headers(environ) or upgrade_header == "websocket":
                    with socket_lock:
                        sock = eio.sockets.get(sid)
                    if sock is not None and (
                        getattr(sock, "upgraded", False)
                        or getattr(sock, "upgrading", False)
                    ):
                        return send_bad_websocket_request(environ, start_response)
        response_started = False

        def tracking_start_response(*args, **kwargs):
            nonlocal response_started
            response_started = True
            return start_response(*args, **kwargs)

        try:
            return orig_eio_handle_request(environ, tracking_start_response)
        except WebSocketProtocolError:
            if response_started:
                raise
            return send_bad_websocket_request(environ, start_response)

    eio.handle_request = guarded_eio_handle_request

    orig_eio_handle_connect = eio._handle_connect

    def guarded_eio_handle_connect(environ, start_response, transport, jsonp_index=None):
        nonlocal pending_eio_connects
        if transport == "websocket" and not has_websocket_upgrade_headers(environ):
            return bad_websocket_request()
        limit = app.config["MAX_SOCKET_CONNECTIONS"]
        with socket_lock:
            prune_closed_eio_sockets()
            if max(len(eio.sockets), len(accepted_eio_sids) + pending_eio_connects) >= limit:
                payload = json.dumps({
                    "error": "Too many active connections. Please retry shortly.",
                    "code": "CONNECTION_LIMIT",
                }).encode("utf-8")
                return {
                    "status": "503 SERVICE UNAVAILABLE",
                    "headers": [
                        ("Content-Type", "application/json"),
                        ("Cache-Control", "no-store"),
                        ("X-Content-Type-Options", "nosniff"),
                    ],
                    "response": payload,
                }
            pending_eio_connects += 1
            pending_connect_local.reserved = True
            pending_connect_local.eio_sid = None
        failed = False
        try:
            return orig_eio_handle_connect(environ, start_response, transport, jsonp_index)
        except WebSocketProtocolError:
            failed = True
            if transport == "websocket":
                return bad_websocket_request()
            raise
        except BaseException:
            failed = True
            raise
        finally:
            eio_sid = getattr(pending_connect_local, "eio_sid", None)
            pending_connect_local.eio_sid = None
            release_pending_eio_connect()
            if eio_sid is not None and (transport == "websocket" or failed):
                with socket_lock:
                    still_tracked = eio_sid in eio.sockets or eio_sid in accepted_eio_sids
                if still_tracked:
                    close_eio_session(eio_sid)

    eio._handle_connect = guarded_eio_handle_connect

    orig_sio_handle_connect = socketio.server._handle_connect

    def guarded_sio_handle_connect(eio_sid, namespace, data):
        if eio_sid not in socketio.server.environ:
            return
        target_ns = namespace or "/"
        orig_sio_handle_connect(eio_sid, namespace, data)
        manager = socketio.server.manager
        if manager.sid_from_eio_sid(eio_sid, target_ns) is None:
            still_connected = any(
                manager.sid_from_eio_sid(eio_sid, ns) is not None
                for ns in list(manager.get_namespaces())
            )
            if not still_connected:
                close_eio_session(eio_sid)

    socketio.server._handle_connect = guarded_sio_handle_connect

    def body():
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise Rejected("Submit a JSON object.")
        return value

    def actor():
        if provider is not None:
            provider.refresh()
            user = provider.cookie_user()
        else:
            user = None
        if user and db.session.get(DeletedUser, user.id):
            raise Rejected("This account is no longer available.", "SIGNED_OUT")
        if user:
            who = {"key": f"account:{user.id}", "user": user}
            if session.get("guest") and not session.get("guest_lobbies_claimed"):
                runtime.transfer_guest_lobbies(who, "guest:" + session["guest"])
                session["guest_lobbies_claimed"] = True
            return who
        if session.get("guest_lobbies_claimed"):
            session.pop("guest_lobbies_claimed")
        if not session.get("guest"):
            session["guest"] = secrets.token_urlsafe(32)
        return {"key": "guest:" + session["guest"], "user": None}

    def equal_tokens(expected, supplied):
        if not isinstance(expected, str) or not isinstance(supplied, str):
            return False
        try:
            return secrets.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))
        except UnicodeEncodeError:
            return False

    def guard(token=None):
        origin = request.headers.get("Origin")
        # A same-origin polling GET can omit Origin. Socket authentication still
        # requires the unguessable Golf CSRF token bound to the signed cookie.
        # Browsers include Origin on cross-origin requests; those must match.
        if origin not in app.config["GOLF_ORIGINS"] and not (token is not None and origin is None):
            raise Rejected("This request did not come from the Golf site.", "ORIGIN_INVALID")
        supplied = token if token is not None else request.headers.get("X-Golf-CSRF", "")
        expected = session.get("golf_csrf", "")
        if not expected or not isinstance(supplied, str) or len(supplied) > 128 or not equal_tokens(expected, supplied):
            raise Rejected("Refresh Golf and try again.", "CSRF_INVALID")

    def require_user():
        identity = actor()["user"]
        if not identity:
            raise Rejected("Sign in to see your account statistics.", "SIGNED_OUT")
        return identity

    @app.errorhandler(Rejected)
    @app.errorhandler(ValueError)
    def invalid(error):
        code = getattr(error, "code", "INVALID_REQUEST")
        status = 401 if code == "SIGNED_OUT" else 404 if code == "NOT_FOUND" else 403 if code in ("NOT_SEATED", "CSRF_INVALID", "ORIGIN_INVALID") else 409 if code == "STALE_STATE" else 400
        return jsonify(error=str(error), code=code), status

    @app.errorhandler(AccountsUnavailable)
    def unavailable(error):
        return jsonify(error="Accounts are temporarily unavailable. Please retry.", code="ACCOUNTS_UNAVAILABLE"), 503

    @app.errorhandler(429)
    def rate_limited(_error):
        return jsonify(error="Too many requests. Please wait a moment and try again.", code="RATE_LIMITED"), 429

    @app.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/health")
    def health():
        return jsonify(status="ok", component="golf-game", socket_path="/golf/socket.io", namespace=NAMESPACE,
                       version=os.environ.get("GOLF_SERVER_VERSION", "development"),
                       revision=os.environ.get("GOLF_SOURCE_REVISION", "unknown"))

    @app.get("/ready")
    def ready():
        good = schema_ready() and (provider is None or deletion_token_ready())
        return jsonify(status="ready" if good else "not-ready", component="golf-game"), 200 if good else 503

    @app.get("/api/golf/session")
    def game_session():
        identity = actor()["user"]
        if not session.get("golf_csrf"):
            session["golf_csrf"] = secrets.token_urlsafe(32)
        return jsonify(csrf_token=session["golf_csrf"], user={"id": str(identity.id), "name": identity.username, "profile_icon": identity.profile_icon} if identity else None)

    @app.post("/api/golf/bots")
    def bots():
        guard()
        value, who = body(), actor()
        return jsonify(state=runtime.create(who, value.get("players"), "bot", value.get("requestId"), value.get("name")))

    @app.get("/api/golf/active")
    def active_games():
        return jsonify(rooms=runtime.active_rooms(actor()))

    @app.post("/api/golf/lobbies")
    def create_lobby():
        guard()
        value, who = body(), actor()
        return jsonify(state=runtime.create(who, value.get("players"), "multiplayer", value.get("requestId"), value.get("name")))

    @app.post("/api/golf/lobbies/join")
    def join_lobby():
        guard()
        value, who = body(), actor()
        code = value.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z2-9]{6}", code):
            raise Rejected("Enter the six-character lobby code.")
        return jsonify(state=runtime.join(who, code, value.get("name")))

    @app.get("/api/golf/rooms/<code>")
    def get_room(code):
        who = actor()
        return jsonify(state=runtime.state(who, code))

    @app.post("/api/golf/rooms/<code>/actions")
    def action(code):
        guard()
        value, who = body(), actor()
        return jsonify(state=runtime.command(who, code, value))

    @app.get("/api/golf/stats")
    def stats():
        identity = require_user()
        with runtime.lock:
            return jsonify(statistics=account_statistics(identity.id))

    @app.post("/api/golf/achievements")
    def unlock_achievement():
        guard()
        identity = require_user()
        if body().get("id") != "geezer":
            raise Rejected("This achievement is earned by playing Golf.")
        with runtime.lock:
            key = (identity.id, "geezer")
            if not db.session.get(AchievementUnlock, key):
                db.session.add(AchievementUnlock(user_id=identity.id, achievement_id="geezer"))
                db.session.commit()
        return jsonify(unlocks=["geezer"])

    @app.get("/api/golf/results")
    def results():
        identity = require_user()
        try:
            offset = int(request.args.get("offset", "0"))
        except ValueError:
            raise Rejected("Invalid results page.")
        if not 0 <= offset < 2**63:
            raise Rejected("Invalid results page.")
        rows = Result.query.filter(Result.user_id == identity.id, Result.status.in_(("completed", "abandoned"))).order_by(Result.completed_at.desc()).offset(offset).limit(25).all()
        return jsonify(results=[{"id": r.game_id, "mode": r.mode, "status": r.status, "won": r.won, "score": r.score,
                                "finishedAt": r.completed_at.isoformat() + "Z", **r.detail} for r in rows], next_offset=offset + 25 if len(rows) == 25 else None)

    @app.get("/api/golf/leaderboard")
    def leaders():
        mode = request.args.get("mode", "bot")
        if mode not in ("bot", "multiplayer", "achievements"):
            raise Rejected("Choose Bot, Multiplayer, or Achievements.")
        # Remote profile lookup is never made while a Golf mutation gate is held.
        return jsonify(leaderboard(mode, provider))

    @app.post("/_internal/games/v1/golf/delete-user")
    def delete_user():
        tokens = app.config.get("GAME_ACCOUNT_TOKENS")
        expected = tokens.get("golf") if isinstance(tokens, dict) else None
        supplied = request.headers.get("Authorization", "")
        if (not isinstance(expected, str) or len(expected) < 32
                or request.headers.get("X-Cards-Service") != "accounts"
                or not isinstance(supplied, str) or len(supplied) > 1024
                or not equal_tokens("Bearer " + expected, supplied)):
            return jsonify(error="Unauthorized"), 401
        value = body()
        uid, rid = value.get("user_id"), value.get("request_id")
        if type(uid) is not int or not 0 < uid < 2**63 or not isinstance(rid, str) or not 1 <= len(rid) <= 64:
            raise Rejected("Invalid deletion request.")
        try:
            with runtime.lock:
                if db.session.get(DeletedUser, uid):
                    return jsonify(version=1, deleted=True, request_id=rid)
                db.session.add(DeletedUser(user_id=uid, request_id=rid))
                db.session.flush()
                Result.query.filter_by(user_id=uid).delete()
                AchievementUnlock.query.filter_by(user_id=uid).delete()
                updates = []
                for row in Room.query.all():
                    updated = runtime.scrub_deleted_user(row, uid)
                    if updated is not None:
                        updates.append(updated)
                db.session.commit()
                runtime.finish_deleted_user(uid, updates)
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify(error="Cleanup will retry"), 503
        return jsonify(version=1, deleted=True, request_id=rid)

    def socket_actor():
        # Flask-SocketIO reuses the handshake environ: never cache account checks
        # across messages, or logout/deletion would leave an old socket usable.
        if provider is not None:
            provider.refresh()
        return actor()

    def socket_guard():
        with socket_lock:
            queue = socket_limits[request.sid]
            now = time.monotonic()
            while queue and queue[0] < now - 10:
                queue.popleft()
            if len(queue) >= 100:
                raise Rejected("Please slow down and try again.", "RATE_LIMITED")
            queue.append(now)

    @socketio.on("connect", namespace="/")
    def reject_default_namespace(_auth=None):
        return False

    @socketio.on("connect", namespace=NAMESPACE)
    def connect(auth):
        sid = request.sid
        limit = app.config["MAX_SOCKET_CONNECTIONS"]
        with socket_lock:
            if sid not in active_sids and len(active_sids) >= limit:
                raise ConnectionRefusedError("Too many active connections. Please retry shortly.")
            active_sids.add(sid)
        try:
            guard(auth.get("csrf_token") if isinstance(auth, dict) else "")
            socket_actor()
            return True
        except (Rejected, AccountsUnavailable):
            with socket_lock:
                active_sids.discard(sid)
            return False
        except Exception:
            with socket_lock:
                active_sids.discard(sid)
            raise

    @socketio.on("golf:subscribe", namespace=NAMESPACE)
    def subscribe(value):
        try:
            socket_guard()
            if not isinstance(value, dict):
                raise Rejected("Invalid subscription.")
            who = socket_actor()
            return {"ok": True, "state": runtime.subscribe(request.sid, who, value.get("code", ""))}
        except (Rejected, AccountsUnavailable) as error:
            reply = {"ok": False, "error": str(error), "code": getattr(error, "code", "ACCOUNTS_UNAVAILABLE")}
            if getattr(error, "reason", None):
                reply["reason"] = error.reason
            return reply

    @socketio.on("golf:action", namespace=NAMESPACE)
    def socket_action(value):
        try:
            socket_guard()
            who = socket_actor()
            if not isinstance(value, dict):
                raise Rejected("Invalid move.")
            state = runtime.command(who, value.get("code", ""), value)
            return {"ok": True, "state": state}
        except (Rejected, AccountsUnavailable, ValueError) as error:
            return {"ok": False, "error": str(error), "code": getattr(error, "code", "ACCOUNTS_UNAVAILABLE" if isinstance(error, AccountsUnavailable) else "INVALID_MOVE")}

    @socketio.on("disconnect", namespace=NAMESPACE)
    def disconnect():
        with socket_lock:
            active_sids.discard(request.sid)
            socket_limits.pop(request.sid, None)
        runtime.disconnect(request.sid)

    if app.config["START_GOLF_WORKER"]:
        runtime.start()
    from .game_limits import register_limits
    register_limits(app)
    return app
