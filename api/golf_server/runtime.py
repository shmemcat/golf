"""One Golf runtime owns its independent socket, durable rooms, and move clock."""
import copy
import hashlib
import json
import secrets
import threading
import time
from datetime import timezone
from flask import request
from . import engine
from .extensions import db
from .models import Room, Event, DeletedUser
from .statistics import save_results, count_hole
from .storage_cleanup import CLEANUP_INTERVAL_SECONDS, cleanup_closed_games, mark_terminal
from .game_limits import check_creation, ensure_capacity, open_games
from .time_utils import utcnow

BOT_NAMES = ("Clover", "Birdie", "Sunny", "Maple", "Robin")
NAMESPACE = "/golf"
SOCKET_PATH = "golf/socket.io"
LOBBY_RECONNECT_SECONDS = 120
ACTIONS = ("start", "close", "leave", "reveal", "advance", "restart", "draw", "replace", "toss")

_SPECTATORS_EPOCH_LOCK = threading.Lock()
_LAST_SPECTATORS_EPOCH = 0


def _next_spectators_epoch():
    global _LAST_SPECTATORS_EPOCH
    with _SPECTATORS_EPOCH_LOCK:
        epoch = max(time.time_ns() // 1_000, _LAST_SPECTATORS_EPOCH + 1)
        _LAST_SPECTATORS_EPOCH = epoch
        return epoch


class Rejected(ValueError):
    def __init__(self, message, code="INVALID_MOVE", reason=None):
        super().__init__(message)
        self.code = code
        self.reason = reason


class GolfRuntime:
    def __init__(self, app, socketio):
        self.app, self.socketio = app, socketio
        self.lock = threading.RLock()
        self.connections = {}  # sid -> (room code, actor key)
        self.spectators = {}  # read-only subscriptions, excluded from player presence
        self.spectator_profiles = {}  # sid -> {"name": str, "icon": str} | None
        self.spectators_epoch = _next_spectators_epoch()
        self.spectator_versions = {}  # room code -> monotonic int for spectator updates
        self.worker = None
        self.recovered = False
        self.started_at = time.time()
        self.empty_lobbies = {}
        self.lobby_departures = {}
        self.claimed_guests = {}
        self.next_storage_cleanup = time.monotonic() + CLEANUP_INTERVAL_SECONDS

    def cleanup_storage(self, now=None):
        with self.lock:
            result = cleanup_closed_games(self, now)
            self.next_storage_cleanup = time.monotonic() + CLEANUP_INTERVAL_SECONDS
            return result

    def delay(self, name):
        return self.app.config["GOLF_TIMINGS"][name]

    def schedule(self, data, kind, delay, **extra):
        data["next"] = {"kind": kind, "at": time.time() + delay, **extra}

    def person(self, actor, name=None):
        user = actor["user"]
        if name is not None and (not isinstance(name, str) or len(name) > 24):
            raise Rejected("Use a name of up to 24 characters.")
        try:
            utc_offset = int(request.headers.get("X-Golf-UTC-Offset", "0"))
        except ValueError:
            raise Rejected("Use a valid local time offset.")
        if not -840 <= utc_offset <= 720:
            raise Rejected("Use a valid local time offset.")
        return {"actor": actor["key"], "userId": user.id if user else None,
                "name": user.username if user else (name or "Guest").strip() or "Guest",
                "utcOffsetMinutes": utc_offset,
                "profileIcon": user.profile_icon if user else "user", "cardBack": user.golf_card_back if user else "argyle", "isBot": False, "left": False}

    def refresh_appearance(self, data, actor):
        person = data["seats"][self.seat(data, actor["key"])]
        card_back = actor["user"].golf_card_back if actor["user"] else "argyle"
        changed = person.get("cardBack", "argyle") != card_back
        person["cardBack"] = card_back
        return changed

    def state(self, actor, code):
        with self.lock:
            row = self.get(code)
            data = copy.deepcopy(row.data)
            if data.get("_storage_pruned"):
                self.seat(data, actor["key"])
                return self.view(data, actor["key"])
            mine = self.viewer_seat(data, actor["key"])
            if mine is not None and self.refresh_appearance(data, actor):
                self.save(row, data, "appearance")
            return self.view(data, actor["key"])

    def get(self, code):
        row = db.session.get(Room, str(code).upper())
        if not row:
            raise Rejected("This lobby was not found.", "NOT_FOUND")
        return row

    def removed_reason(self, data, actor):
        return data.get("removed", {}).get(actor) or next(
            (p.get("removedReason") for p in data["seats"] if p["actor"] == actor),
            None,
        )

    def seat(self, data, actor):
        for i, person in enumerate(data["seats"]):
            if person["actor"] == actor and not person.get("left"):
                return i
        raise Rejected("You are not seated at this table.", "NOT_SEATED", reason=self.removed_reason(data, actor))

    def reviewing_hole(self, data, seat):
        return bool(data.get("previousHole")) and seat not in data["ready"]

    def viewer_seat(self, data, actor):
        try:
            return self.seat(data, actor)
        except Rejected:
            if (data["mode"] == "multiplayer" and data.get("game")
                    and not data.get("_storage_pruned")
                    and actor not in data.get("removed", {})
                    and not any(p["actor"] == actor for p in data["seats"])):
                return None
            raise

    def action_token(self, data, seat, action):
        """Bind a command to its decision, independent of other players' updates."""
        game = data.get("game")
        context = [data["code"], data["seats"][seat]["actor"], action]
        if action == "leave":
            pass  # Leaving remains valid while the game continues.
        elif action == "start":
            roster = [p["actor"] for p in data["seats"] if not p.get("left")]
            context += [data["host"], data.get("closed", False), game["id"] if game else None, roster]
        elif action == "close":
            context += [data["host"], data.get("closed", False), game["id"] if game else None]
        else:
            # A late Next Hole click still refers to this player's completed
            # board, even when other players are already opening the next one.
            visible = data["previousHole"] if action == "advance" and self.reviewing_hole(data, seat) else game
            context += [visible["id"], visible["hole"], visible["phase"]] if visible else [None]
            if game and action == "reveal":
                context += [data["stage"], self.reviewing_hole(data, seat),
                            [[c["card"]["id"], c["faceUp"]] for c in game["players"][seat]["cards"]]]
            elif game and action in ("draw", "replace", "toss"):
                context += [data["stage"], game["turn"], data.get("turnSerial", 0), data["motion"],
                            game["drawn"], game["deck"][-1]["id"] if game["deck"] else None,
                            game["discard"][-1]["id"] if game["discard"] else None]
            elif action == "restart":
                context += [data["host"]]
        return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()

    def bump_spectator_version(self, code):
        version = self.spectator_versions.get(code, 0) + 1
        self.spectator_versions[code] = version
        return version

    def spectators_view(self, data, viewer_actor):
        if (data.get("mode") != "multiplayer" or not data.get("game")
                or data.get("closed") or data.get("_storage_pruned")):
            return {"users": [], "guestCount": 0}
        code = data["code"]
        seated = {p["actor"] for p in data["seats"]}
        seen_users = {}
        guest_keys = set()
        for sid, (room_code, actor_key) in self.spectators.items():
            if room_code != code or actor_key in seated:
                continue
            profile = self.spectator_profiles.get(sid)
            if actor_key.startswith("account:") and profile:
                seen_users[actor_key] = {
                    "name": profile["name"],
                    "icon": profile["icon"],
                    "you": actor_key == viewer_actor,
                }
            else:
                guest_keys.add(actor_key)
        users = sorted(
            seen_users.values(),
            key=lambda item: (not item["you"], item["name"].casefold(), item["name"]),
        )
        return {"users": users, "guestCount": len(guest_keys)}

    def view(self, data, actor):
        mine = self.viewer_seat(data, actor)
        self.record_completed_holes(data)
        reviewing = mine is not None and self.reviewing_hole(data, mine)
        seats = [{"name": p["name"], "profileIcon": p["profileIcon"], "isBot": p["isBot"] or p.get("left", False),
                  "cardBack": p.get("cardBack", "argyle"),
                  "connected": any(code == data["code"] and key == p["actor"] for code, key in self.connections.values())}
                 for p in data["seats"]]
        game = copy.deepcopy(data["previousHole"] if reviewing else data.get("game"))
        motion = None if reviewing else data.get("motion")
        hole_records = []
        if game:
            # Historical boards have their own roster, including departed players.
            # Put this viewer first without exposing internal actor identifiers.
            for record in data.get("holeRecords", []):
                if record["hole"] > game["hole"]:
                    continue
                players = record["players"]
                first = next((i for i, player in enumerate(players) if player["actor"] == actor), 0)
                order = [(first + i) % len(players) for i in range(len(players))]
                hole_records.append({
                    "hole": record["hole"],
                    "wentOut": order.index(record["wentOut"]) if record["wentOut"] is not None else None,
                    "players": [copy.deepcopy({key: value for key, value in players[i].items() if key != "actor"}) for i in order],
                })
            game["deckCount"] = len(game.pop("deck"))
            for seat, player in enumerate(game["players"]):
                for index, cell in enumerate(player["cards"]):
                    # The outgoing card has already reached the discard pile
                    # during the placement flight, even if its grid cell was hidden.
                    outgoing = motion and motion["kind"] == "place" and motion["seat"] == seat and motion["index"] == index
                    if not cell["faceUp"] and not outgoing:
                        cell["card"] = {"id": cell["card"]["id"]}
        return {"code": data["code"], "mode": data["mode"], "capacity": data["capacity"], "revision": data["revision"],
                "actionTokens": {action: self.action_token(data, mine, action) for action in ACTIONS} if mine is not None else {},
                "closed": data.get("closed", False),
                "closedReason": data.get("closedReason"),
                "lobbyReason": data.get("lobbyReason"),
                "mySeat": mine, "spectating": mine is None, "isHost": mine is not None and data["host"] == actor, "seats": seats,
                "stage": "playing" if reviewing else data.get("stage", "lobby"), "game": game, "motion": motion,
                "holeRecords": hole_records,
                "ready": data.get("ready", []), "rematchReady": data.get("rematchReady", []),
                "spectators": self.spectators_view(data, actor),
                "spectatorsEpoch": self.spectators_epoch,
                "spectatorsVersion": self.spectator_versions.get(data["code"], 0),
                "idleWarning": False}

    def publish(self, data):
        code = data["code"]
        closing = bool(data.get("closed") or data.get("_storage_pruned"))
        if closing and code in self.spectator_versions:
            self.bump_spectator_version(code)
        for sid, (room_code, actor) in [*self.connections.items(), *self.spectators.items()]:
            if room_code != code:
                continue
            try:
                self.socketio.emit("golf:state", self.view(data, actor), to=sid, namespace=NAMESPACE)
            except Rejected:
                self.connections.pop(sid, None)
                removed_spec = self.spectators.pop(sid, None)
                self.spectator_profiles.pop(sid, None)
                if removed_spec and not closing:
                    self.bump_spectator_version(code)
                reason = self.removed_reason(data, actor)
                self.socketio.emit("golf:removed", {"code": room_code, "reason": reason}, to=sid, namespace=NAMESPACE)
        if closing:
            self.spectator_versions.pop(code, None)

    def publish_spectators(self, code, data=None):
        if data is None:
            row = db.session.get(Room, code)
            if not row:
                self.spectator_versions.pop(code, None)
                return
            data = row.data
        if (data.get("mode") != "multiplayer" or not data.get("game")
                or data.get("closed") or data.get("_storage_pruned")):
            self.spectator_versions.pop(code, None)
            return
        version = self.spectator_versions.get(code, 0)
        for sid, (room_code, actor_key) in [*self.connections.items(), *self.spectators.items()]:
            if room_code != code:
                continue
            self.socketio.emit(
                "golf:spectators",
                {
                    "code": code,
                    "spectators": self.spectators_view(data, actor_key),
                    "spectatorsEpoch": self.spectators_epoch,
                    "spectatorsVersion": version,
                },
                to=sid,
                namespace=NAMESPACE,
            )

    def active_rooms(self, actor):
        with self.lock:
            rooms = []
            rows = Room.query.filter(
                Room.data["_storage_pruned"].as_boolean().is_not(True),
                Room.data["closed"].as_boolean().is_not(True),
                Room.data[("game", "phase")].as_string().is_not(None),
                Room.data[("game", "phase")].as_string() != "game-over",
            ).order_by(Room.updated_at.desc(), Room.code).all()
            for row in rows:
                data = row.data
                try:
                    self.seat(data, actor["key"])
                    rooms.append(self.state(actor, data["code"]))
                except Rejected as error:
                    if error.code != "NOT_SEATED":
                        raise
            return rooms

    def _clear_claimed_guest(self, guest_key):
        for pair in [pair for pair in self.claimed_guests if pair[1] == guest_key]:
            self.claimed_guests.pop(pair, None)

    def transfer_guest_lobbies(self, actor, guest_key):
        """Claim only waiting seats owned by this browser's signed guest cookie."""
        with self.lock:
            pair = (actor["key"], guest_key)
            if pair in self.claimed_guests:
                return
            rows = Room.query.filter(
                Room.data["_storage_pruned"].as_boolean().is_not(True),
                Room.data["closed"].as_boolean().is_not(True),
                Room.data["mode"].as_string() == "multiplayer",
                Room.data[("game", "phase")].as_string().is_(None),
            ).all()
            for row in rows:
                data = copy.deepcopy(row.data)
                if data.get("closed") or data.get("game"):
                    continue
                guest = next((p for p in data["seats"] if p["actor"] == guest_key and not p.get("left")), None)
                if guest is None:
                    continue
                existing = next((p for p in data["seats"] if p["actor"] == actor["key"]), None)
                person = existing if existing is not None else guest
                if existing is not None:
                    data["seats"].remove(guest)
                user = actor["user"]
                person.update(actor=actor["key"], userId=user.id, name=user.username, profileIcon=user.profile_icon, cardBack=user.golf_card_back)
                if data["host"] == guest_key:
                    data["host"] = actor["key"]
                    # The lobby displays the host first, including when merging
                    # a duplicate seat left by an older client.
                    data["seats"].remove(person)
                    data["seats"].insert(0, person)
                receipts = data["receipts"].pop(guest_key, [])
                data["receipts"].setdefault(actor["key"], []).extend(receipts)
                if data.get("createRequest", [None])[0] == guest_key:
                    data["createRequest"][0] = actor["key"]
                # A socket authenticated as a guest must not inherit an account
                # seat. Its replacement reconnects with the current cookies.
                old_sids = [sid for sid, (code, key) in self.connections.items() if code == row.code and key == guest_key]
                for sid in old_sids:
                    self.connections.pop(sid, None)
                self.save(row, data, "signed_in")
                for sid in old_sids:
                    self.socketio.server.disconnect(sid, namespace=NAMESPACE)
            if len(self.claimed_guests) >= 4096:
                self.claimed_guests.pop(next(iter(self.claimed_guests)))
            self.claimed_guests[pair] = True

    def record_completed_holes(self, data):
        """Archive only finished boards; never include a live hole's hidden cards."""
        if data.get("_storage_pruned"):
            return
        records = data.setdefault("holeRecords", [])
        for game in (data.get("previousHole"), data.get("game")):
            if (not game or game["phase"] not in ("round-over", "game-over")
                    or any(record["hole"] == game["hole"] for record in records)
                    or not game["history"] or len(game["history"][-1]) != len(game["players"])):
                continue
            scores = game["history"][-1]
            players = []
            for seat, (person, player) in enumerate(zip(data["seats"], game["players"])):
                penalty = scores[seat] - engine.score_grid(player["cards"])
                players.append({
                    "actor": person["actor"], "name": person["name"], "icon": person["profileIcon"],
                    "isBot": person["isBot"] or person.get("left", False),
                    "cards": copy.deepcopy([cell["card"] for cell in player["cards"]]), "score": scores[seat],
                    **({"penalty": penalty} if penalty > 0 else {}),
                })
            records.append({"hole": game["hole"], "wentOut": game.get("wentOut", (game["turn"] + 1) % len(players)), "players": players})
        records.sort(key=lambda record: record["hole"])

    def stage_save(self, row, data, kind, seat=None, detail=None):
        self.record_completed_holes(data)
        self.clear_legacy_deadlines(data)
        mark_terminal(data)
        data["revision"] += 1
        row.data = copy.deepcopy(data)
        row.updated_at = utcnow()
        if data.get("game"):
            db.session.add(Event(game_id=data["game"]["id"], revision=data["revision"], seat=seat, kind=kind, detail=detail or {}))
        db.session.add(row)

    def save(self, row, data, kind, seat=None, detail=None):
        self.stage_save(row, data, kind, seat, detail)
        db.session.commit()
        self.publish(data)

    def scrub_deleted_user(self, row, uid):
        """Transition or scrub one room for a deleted account without committing."""
        data = copy.deepcopy(row.data)
        old_key = f"account:{uid}"
        changed = False
        pruned = bool(data.get("_storage_pruned"))
        if not pruned:
            self.record_completed_holes(data)
        if data["mode"] == "multiplayer" and not data.get("closed") and not pruned:
            while True:
                seat = next(
                    (i for i, person in enumerate(data["seats"])
                     if (person.get("userId") == uid or person.get("actor") == old_key)
                     and (not person.get("left") or not data.get("game"))),
                    None,
                )
                if seat is None:
                    break
                self.remove_participant(data, seat, "account_deleted")
                changed = True
        for person in data["seats"]:
            if person.get("userId") == uid or person.get("actor") == old_key:
                person.update(userId=None, name="Deleted player", profileIcon="user", cardBack="argyle", left=True,
                              actor="deleted:" + secrets.token_hex(8))
                changed = True
                if data["mode"] == "bot" and not pruned and not data.get("closed"):
                    data.update(closed=True, closedReason=data.get("closedReason") or "empty",
                                stage="closed", next=None, motion=None)
        if old_key in data.get("removed", {}):
            data["removed"].pop(old_key)
            changed = True
        for record in data.get("holeRecords", []):
            for player in record["players"]:
                if player["actor"] == old_key:
                    player.update(actor="deleted:" + secrets.token_hex(8), name="Deleted player", icon="user")
                    changed = True
        if old_key in data.get("receipts", {}):
            data["receipts"].pop(old_key, None)
            changed = True
        if data.get("host") == old_key:
            data["host"] = next((p["actor"] for p in data["seats"] if not p.get("left") and not p["isBot"]), "deleted")
            changed = True
        if data.get("createRequest") and data["createRequest"][0] == old_key:
            data["createRequest"] = ["deleted", "deleted"]
            changed = True
        if not changed:
            return None
        self.stage_save(row, data, "account_deleted")
        return data

    def finish_deleted_user(self, uid, updates):
        """Notify and clear live sockets after an atomic account-deletion commit."""
        old_key = f"account:{uid}"
        for membership in list(self.lobby_departures):
            if membership[1] == old_key:
                self.lobby_departures.pop(membership, None)
        removed_sids = []
        affected_spectated_codes = set()
        for sid, (code, key) in list(self.connections.items()):
            if key == old_key:
                self.connections.pop(sid, None)
                removed_sids.append((sid, code))
        for sid, (code, key) in list(self.spectators.items()):
            if key == old_key:
                self.spectators.pop(sid, None)
                self.spectator_profiles.pop(sid, None)
                self.bump_spectator_version(code)
                removed_sids.append((sid, code))
                affected_spectated_codes.add(code)
        for sid, code in removed_sids:
            self.socketio.emit("golf:removed", {"code": code, "reason": "account_deleted"}, to=sid, namespace=NAMESPACE)
        updated_codes = set()
        for data in updates:
            updated_codes.add(data["code"])
            self.publish(data)
        for code in affected_spectated_codes - updated_codes:
            self.publish_spectators(code)

    def create(self, actor, count, mode, request_id, name=None):
        if type(count) is not int or not 2 <= count <= 6 or mode not in ("bot", "multiplayer"):
            raise Rejected("Choose two to six players.")
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 64:
            raise Rejected("A game request ID is required.")
        with self.lock:
            existing = Room.query.filter(
                Room.data[("createRequest", 0)].as_string() == actor["key"],
                Room.data[("createRequest", 1)].as_string() == request_id,
            ).first()
            if existing is not None:
                return self.state(actor, existing.code)
            check_creation(actor["key"], open_games(actor["key"]))
            code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
            while db.session.get(Room, code):
                code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
            data = {"code": code, "mode": mode, "capacity": count, "host": actor["key"], "seats": [self.person(actor, name)],
                    "revision": 0, "game": None, "motion": None, "next": None, "receipts": {}, "createRequest": [actor["key"], request_id]}
            if mode == "bot":
                self.fill_bots(data)
                self.begin(data)
            elif actor["key"].startswith("guest:"):
                self._clear_claimed_guest(actor["key"])
            row = Room(code=code, data=data)
            self.save(row, data, "created")
            return self.view(data, actor["key"])

    def fill_bots(self, data):
        while len(data["seats"]) < data["capacity"]:
            i = sum(p["isBot"] for p in data["seats"])
            data["seats"].append({"actor": f"bot:{i}", "userId": None, "name": BOT_NAMES[i], "profileIcon": "robot", "cardBack": "argyle", "isBot": True, "left": False})

    def begin(self, data):
        for person in data["seats"]:
            if not person["isBot"] and not person.get("left"):
                ensure_capacity(open_games(person["actor"]), player=person["name"])
        if data.get("game") and data["game"]["phase"] == "game-over":
            check_creation(data["host"])
        data.pop("removed", None)
        data.pop("lobbyReason", None)
        # Convert legacy departed seats saved before multiplayer seats were removed.
        if data["mode"] == "multiplayer":
            data["seats"] = [p for p in data["seats"] if not p.get("left")]
            data["capacity"] = len(data["seats"])
        # A departed account must not acquire results in later rematches.
        used_names = {p["name"] for p in data["seats"] if p["isBot"] and not p.get("left")}
        for person in data["seats"]:
            if not person.get("left"):
                continue
            old_actor = person["actor"]
            name = next(name for name in BOT_NAMES if name not in used_names)
            used_names.add(name)
            person.update(actor="bot:" + secrets.token_hex(8), userId=None, name=name, profileIcon="robot", cardBack="argyle", isBot=True, left=False)
            data["receipts"].pop(old_actor, None)
            if data.get("createRequest", [None])[0] == old_actor:
                data["createRequest"] = ["left", "left"]
        if not any(p["actor"] == data["host"] and not p["isBot"] for p in data["seats"]):
            data["host"] = next(p["actor"] for p in data["seats"] if not p["isBot"])
        data.update(game=engine.deal(len(data["seats"])), holeRecords=[], stage="dealing", motion=None, previousHole=None, ready=[], rematchReady=[],
                    startedAt=time.time(), humanCount=sum(not p["isBot"] for p in data["seats"]),
                    metrics=[{} for _ in data["seats"]], revealBusy={}, turnSerial=0, lastAutoplay=None)
        self.schedule(data, "opening", self.delay("deal"))
        save_results(data)

    def join(self, actor, code, name=None):
        with self.lock:
            row = self.get(code)
            data = copy.deepcopy(row.data)
            if data.get("closed"):
                raise Rejected(self.closed_message(data), "LOBBY_CLOSED")
            try:
                self.seat(data, actor["key"])
                return self.state(actor, code)
            except Rejected:
                pass
            if data["game"]:
                return self.view(data, actor["key"])
            if data["mode"] == "multiplayer":
                data["seats"] = [p for p in data["seats"] if not p.get("left")]
            if len(data["seats"]) >= data["capacity"]:
                raise Rejected("This lobby has already started or is full.")
            ensure_capacity(open_games(actor["key"]))
            if not data["seats"]:
                data["host"] = actor["key"]
            data.get("removed", {}).pop(actor["key"], None)
            data["seats"].append(self.person(actor, name))
            if actor["key"].startswith("guest:"):
                self._clear_claimed_guest(actor["key"])
            self.save(row, data, "joined")
            return self.view(data, actor["key"])

    def subscribe(self, sid, actor, code):
        with self.lock:
            row = self.get(code)
            mine = self.viewer_seat(row.data, actor["key"])
            if mine is None:
                previous_spec = self.spectators.pop(sid, None)
                self.spectator_profiles.pop(sid, None)
                if sid in self.connections:
                    self.disconnect(sid)
                self.spectators[sid] = (row.code, actor["key"])
                user = actor["user"]
                self.spectator_profiles[sid] = (
                    {"name": user.username, "icon": user.profile_icon or "user"} if user else None
                )
                if previous_spec and previous_spec[0] != row.code:
                    self.bump_spectator_version(previous_spec[0])
                    self.publish_spectators(previous_spec[0])
                data = copy.deepcopy(row.data)
                if not data.get("closed") and not data.get("_storage_pruned"):
                    self.bump_spectator_version(row.code)
                self.publish_spectators(row.code, data)
                return self.view(data, actor["key"])
            previous_spec = self.spectators.pop(sid, None)
            self.spectator_profiles.pop(sid, None)
            if previous_spec:
                self.bump_spectator_version(previous_spec[0])
                self.publish_spectators(previous_spec[0])
            if sid in self.connections and self.connections[sid][0] != row.code:
                self.disconnect(sid)
            was_connected = any(c == row.code and k == actor["key"] for c, k in self.connections.values())
            self.connections[sid] = (row.code, actor["key"])
            self.empty_lobbies.pop(row.code, None)
            self.lobby_departures.pop((row.code, actor["key"]), None)
            data = copy.deepcopy(row.data)
            if self.refresh_appearance(data, actor):
                self.save(row, data, "appearance")
            elif not was_connected:
                self.publish(data)
            else:
                self.socketio.emit("golf:state", self.view(data, actor["key"]), to=sid, namespace=NAMESPACE)
            return self.view(data, actor["key"])

    def disconnect(self, sid):
        with self.lock:
            previous_spec = self.spectators.pop(sid, None)
            self.spectator_profiles.pop(sid, None)
            if previous_spec:
                self.bump_spectator_version(previous_spec[0])
                self.publish_spectators(previous_spec[0])
            previous = self.connections.pop(sid, None)
            if previous:
                code, actor_key = previous
                row = db.session.get(Room, code)
                if row:
                    if not any(c == code and k == actor_key for c, k in self.connections.values()):
                        self.publish(copy.deepcopy(row.data))
                    self.schedule_lobby_disconnect(row.code, actor_key)

    def schedule_lobby_disconnect(self, code, actor_key):
        row = db.session.get(Room, code)
        if not row or row.data["mode"] != "multiplayer" or row.data.get("closed"):
            return
        if row.data.get("game") and row.data["game"]["phase"] != "game-over":
            return
        membership = (code, actor_key)
        if membership in self.connections.values():
            return
        marker = object()
        self.lobby_departures[membership] = marker
        if not any(value[0] == code for value in self.connections.values()):
            self.empty_lobbies[code] = marker
        def close_empty():
            self.socketio.sleep(LOBBY_RECONNECT_SECONDS)
            with self.app.app_context(), self.lock:
                if self.lobby_departures.get(membership) is not marker:
                    return
                self.lobby_departures.pop(membership, None)
                last_departure = self.empty_lobbies.get(code) is marker
                if last_departure:
                    self.empty_lobbies.pop(code, None)
                current = db.session.get(Room, code)
                if not current or current.data.get("closed") or membership in self.connections.values():
                    return
                data = copy.deepcopy(current.data)
                if data.get("game") and data["game"]["phase"] != "game-over":
                    return
                if last_departure and not any(value[0] == code for value in self.connections.values()):
                    data.update(closed=True, stage="closed", next=None, motion=None)
                    self.save(current, data, "lobby_closed")
                    return
                seat = next((i for i, person in enumerate(data["seats"]) if person["actor"] == actor_key and not person.get("left")), None)
                if seat is not None:
                    self.remove_participant(data, seat, "disconnected")
                    self.save(current, data, "lobby_disconnected", seat)
        self.socketio.start_background_task(close_empty)

    def bump(self, data, seat, key):
        metrics = data["metrics"][seat]
        metrics[key] = metrics.get(key, 0) + 1

    def open_for(self, data, seat):
        cards = data["game"]["players"][seat]["cards"]
        before = sum(cell["faceUp"] for cell in cards)
        engine.open_bot(data["game"], seat)
        for _ in range(sum(cell["faceUp"] for cell in cards) - before):
            self.bump(data, seat, "cards_revealed")

    def finish_opening(self, data):
        if all(p["isBot"] or p.get("left") or sum(c["faceUp"] for c in data["game"]["players"][i]["cards"]) == 2 for i, p in enumerate(data["seats"])):
            for i, person in enumerate(data["seats"]):
                if person["isBot"] or person.get("left"):
                    self.open_for(data, i)
            data["stage"] = "opponents"
            self.schedule(data, "upcard", self.delay("opponents"))

    def begin_motion(self, data, kind, seat, index=-1, source="deck"):
        game = data["game"]
        if kind == "draw":
            if source not in ("deck", "discard") or not game[source]:
                raise Rejected("Choose an available draw pile.")
            card, origin, target, flip = game[source][-1], source, f"drawn-{seat}", source == "deck"
        elif kind == "discard":
            cell = game["players"][seat]["cards"][index]
            card, origin, target, flip = cell["card"], f"card-{seat}-{index}", "discard", not cell["faceUp"]
            source = game["drawn"]["source"]
        elif kind == "toss":
            card, origin, target, flip = game["drawn"]["card"], f"drawn-{seat}", "discard", False
        elif kind == "upcard":
            card, origin, target, flip = game["deck"][-1], "deck", "discard", True
        else:
            raise Rejected("Unknown animation.")
        data["motion"] = {"kind": kind, "card": copy.deepcopy(card), "from": origin, "to": target,
                          "flip": flip, "seat": seat, "index": index, "source": source}
        self.schedule(data, "arrival", self.delay("flight"))

    def next_turn(self, data):
        game = data["game"]
        data["motion"] = None
        data["next"] = None
        if game["phase"] in ("round-over", "game-over"):
            count_hole(data)
            save_results(data, terminal=game["phase"] == "game-over")
            data["ready"] = []
            data["previousHole"] = None
            return
        person = data["seats"][game["turn"]]
        automatic = person["isBot"] or person.get("left")
        if automatic:
            self.schedule(data, "bot", self.delay("bot_draw" if game["phase"] == "draw" else "bot_replace"))

    def resume_ready(self, data):
        game = data["game"]
        if game["phase"] != "round-over":
            return
        humans = [i for i, p in enumerate(data["seats"]) if not p["isBot"] and not p.get("left")]
        if not any(i in data["ready"] for i in humans):
            return
        # Each player keeps the completed board until choosing the next hole.
        self.record_completed_holes(data)
        data.update(previousHole=game, game=engine.next_hole(game), stage="dealing", motion=None, revealBusy={})
        self.schedule(data, "opening", self.delay("deal"))

    def command(self, actor, code, payload):
        if not isinstance(payload, dict):
            raise Rejected("Invalid game command.")
        action_id = payload.get("actionId")
        if not isinstance(action_id, str) or not 8 <= len(action_id) <= 64:
            raise Rejected("An action ID is required.")
        with self.lock:
            row = self.get(code)
            data = copy.deepcopy(row.data)
            if data.get("_storage_pruned"):
                self.seat(data, actor["key"])
                if payload.get("action") == "leave":
                    return {"left": True}
                raise Rejected(self.closed_message(data), "LOBBY_CLOSED")
            seat = self.seat(data, actor["key"])
            appearance_changed = self.refresh_appearance(data, actor)
            receipts = data["receipts"].setdefault(actor["key"], [])
            if action_id in receipts:
                if appearance_changed:
                    self.save(row, data, "appearance")
                return self.view(data, actor["key"])
            action = payload.get("action")
            revision = payload.get("revision")
            # Older clients retain the exact-revision guard. New clients carry
            # the decision they displayed; never rebase an outdated move.
            current = revision == data["revision"]
            if "actionToken" in payload:
                current = isinstance(payload["actionToken"], str) and payload["actionToken"] == self.action_token(data, seat, action)
            if type(revision) is not int or not 0 <= revision <= data["revision"] or not current:
                raise Rejected("The table changed. Please try that move again.", "STALE_STATE")
            game = data["game"]
            if data.get("closed") and action not in ("close", "leave"):
                raise Rejected(self.closed_message(data), "LOBBY_CLOSED")
            if action == "close":
                if game or data["host"] != actor["key"]:
                    raise Rejected("Only the host can close a waiting lobby.")
                data.update(closed=True, stage="closed", next=None)
                receipts.append(action_id)
                self.save(row, data, "closed", seat)
                return self.view(data, actor["key"])
            if action == "leave":
                if data["mode"] == "multiplayer":
                    self.remove_participant(data, seat, "left")
                    self.save(row, data, "left", seat)
                    return {"left": True}
                person = data["seats"][seat]
                if game:
                    if game["phase"] == "game-over":
                        save_results(data, terminal=True)
                    person["left"] = True
                    humans = [p for p in data["seats"] if not p["isBot"] and not p.get("left")]
                    if data["host"] == actor["key"] and humans:
                        data["host"] = humans[0]["actor"]
                    save_results(data)
                    if not humans:
                        finished = game["phase"] == "game-over"
                        save_results(data, terminal=True, abandoned=not finished)
                        data.update(
                            closed=True,
                            closedReason="completed" if finished else "empty",
                            stage="closed",
                            motion=None,
                            next=None,
                        )
                    elif game["phase"] == "game-over":
                        pass
                    elif data["stage"] == "opening":
                        self.open_for(data, seat)
                        self.finish_opening(data)
                    elif not data["motion"] and game["phase"] in ("draw", "replace"):
                        self.next_turn(data)
                    elif game["phase"] in ("round-over", "game-over"):
                        self.resume_ready(data)
                else:
                    data["seats"].pop(seat)
                    if data["host"] == actor["key"] and data["seats"]:
                        data["host"] = data["seats"][0]["actor"]
                    if not any(not p["isBot"] and not p.get("left") for p in data["seats"]):
                        data.update(closed=True, closedReason="empty", stage="closed", motion=None, next=None)
                data.setdefault("removed", {})[actor["key"]] = "left"
                data["receipts"].pop(actor["key"], None)
                self.save(row, data, "left", seat)
                return {"left": True}
            if action == "start":
                if game or data["host"] != actor["key"]:
                    raise Rejected("Only the host can start this lobby.")
                if data["mode"] == "multiplayer":
                    data["seats"] = [p for p in data["seats"] if not p.get("left")]
                if len(data["seats"]) < 2:
                    raise Rejected("Wait for at least one other player.")
                data.setdefault("lobbyCapacity", data["capacity"])
                if len(data["seats"]) < data["capacity"]:
                    if payload.get("fillBots") is True:
                        self.fill_bots(data)
                    else:
                        data["capacity"] = len(data["seats"])
                self.begin(data)
            elif not game:
                raise Rejected("The host has not started this game yet.")
            elif action == "reveal":
                index = payload.get("index")
                if self.reviewing_hole(data, seat):
                    raise Rejected("Continue to the next hole before flipping a card.")
                if data["stage"] != "opening":
                    raise Rejected("Starting cards can only be flipped at the start of a hole.")
                engine.reveal(game, seat, index)
                self.bump(data, seat, "cards_revealed")
                self.finish_opening(data)
            elif action in ("advance", "restart"):
                expected = "round-over" if action == "advance" else "game-over"
                visible_game = data["previousHole"] if self.reviewing_hole(data, seat) else game
                if visible_game["phase"] != expected:
                    raise Rejected("Finish the current game or hole first.")
                if action == "restart":
                    if data["host"] != actor["key"]:
                        raise Rejected("Only the host can start a new game.")
                    if data["mode"] == "multiplayer" and sum(not p["isBot"] and not p.get("left") for p in data["seats"]) < 2:
                        raise Rejected("A multiplayer game needs two people. Create a new table to invite friends.")
                    self.begin(data)
                else:
                    if seat not in data["ready"]:
                        data["ready"].append(seat)
                    self.resume_ready(data)
            else:
                if data["stage"] != "playing" or data["motion"] or game["turn"] != seat:
                    raise Rejected("Wait for your turn and the current card to arrive.")
                if action == "draw" and game["phase"] == "draw":
                    self.begin_motion(data, "draw", seat, source=payload.get("source"))
                elif action == "replace" and game["phase"] == "replace":
                    index = payload.get("index")
                    if type(index) is not int or not 0 <= index < 6:
                        raise Rejected("Choose a card on your board.")
                    self.begin_motion(data, "discard", seat, index)
                elif action == "toss" and game["phase"] == "replace" and game["drawn"]["source"] == "deck":
                    self.begin_motion(data, "toss", seat)
                else:
                    raise Rejected("That move is not available now.")
            receipts.append(action_id)
            del receipts[:-100]
            self.save(row, data, action, seat)
            return self.view(data, actor["key"])

    def step(self, data, kind):
        # Discard saved deadlines from the old automatic-human-move policy.
        if kind in ("opening_timeout", "turn_timeout", "round_timeout"):
            return
        game = data["game"]
        if kind == "opening":
            data["stage"] = "opening"
        elif kind == "upcard":
            data["stage"] = "upcard"
            self.begin_motion(data, "upcard", game["starter"])
        elif kind == "playing":
            game["phase"], data["stage"] = "draw", "playing"
            self.next_turn(data)
        elif kind == "bot":
            seat = game["turn"]
            person = data["seats"][seat]
            bot_name = person["name"] if person["isBot"] else None
            if game["phase"] == "draw":
                self.begin_motion(data, "draw", seat, source=engine.bot_source(game, bot_name))
            elif game["phase"] == "replace":
                index = engine.replacement_index(game, game["drawn"]["card"], game["drawn"]["source"] == "discard", bot_name)
                self.begin_motion(data, "toss" if index < 0 else "discard", seat, index)
        elif kind == "arrival":
            motion = data["motion"]
            seat = motion["seat"]
            if motion["kind"] == "draw":
                engine.draw(game, motion["source"])
                self.bump(data, seat, "deck_draws" if motion["source"] == "deck" else "discard_draws")
                self.next_turn(data)
            elif motion["kind"] == "discard":
                data["motion"] = {**motion, "kind": "place", "card": game["drawn"]["card"], "from": f"drawn-{seat}", "to": f"card-{seat}-{motion['index']}", "flip": False}
                self.schedule(data, "arrival", self.delay("flight"))
            elif motion["kind"] == "place":
                if not game["players"][seat]["cards"][motion["index"]]["faceUp"]:
                    self.bump(data, seat, "cards_revealed")
                engine.replace(game, motion["index"])
                data["turnSerial"] = data.get("turnSerial", 0) + 1
                self.bump(data, seat, "replacements")
                self.next_turn(data)
            elif motion["kind"] == "toss":
                engine.toss(game)
                data["turnSerial"] = data.get("turnSerial", 0) + 1
                self.bump(data, seat, "discarded_draws")
                self.next_turn(data)
            elif motion["kind"] == "upcard":
                game["discard"].append(game["deck"].pop())
                self.step(data, "playing")

    def clear_legacy_deadlines(self, data):
        self.close_if_no_opponents(data)
        data["lobbyDisconnects"] = {}
        data["lobbyDisconnectAt"] = None
        data["inactivity"] = {}
        data["inactivityAt"] = None

    def close_if_no_opponents(self, data):
        if data["mode"] != "multiplayer" or data.get("closed"):
            return
        humans = [p for p in data["seats"] if not p["isBot"] and not p.get("left")]
        game = data.get("game")
        unfinished = game and game["phase"] != "game-over"
        if not humans or (unfinished and len(humans) == 1):
            if unfinished:
                save_results(data, cancelled=True)
            data.update(closed=True, closedReason="one_player" if humans else "empty", stage="closed", next=None, motion=None)

    def closed_message(self, data):
        if data.get("closedReason") == "completed":
            return "This game has finished. Start a new game to play again."
        if data.get("closedReason") == "one_player":
            return "Everyone else conceded. This game has closed."
        if data.get("closedReason") == "empty":
            return "Everyone left this lobby. It has closed."
        if data.get("closedReason") == "not_enough_players":
            return "There aren’t enough players to continue. The lobby has closed."
        return "The host closed this lobby."

    def remove_participant(self, data, seat, reason="removed"):
        """Keep every seat-indexed board, animation and timer aligned after a departure."""
        self.record_completed_holes(data)
        person = data["seats"][seat]
        self.lobby_departures.pop((data["code"], person["actor"]), None)
        game = data.get("game")
        finished = game and game["phase"] == "game-over"
        if finished:
            save_results(data, terminal=True)
        person["left"] = True
        save_results(data)
        # Departed players keep the existing removal flow rather than silently
        # turning their old playing connection into a spectator connection.
        data.setdefault("removed", {})[person["actor"]] = reason
        data["seats"].pop(seat)
        data["receipts"].pop(person["actor"], None)
        if data.get("createRequest", [None])[0] == person["actor"]:
            data["createRequest"] = ["left", "left"]
        humans = [p for p in data["seats"] if not p["isBot"] and not p.get("left")]
        if humans and data["host"] == person["actor"]:
            data["host"] = humans[0]["actor"]

        def remap(index):
            return index - (index > seat)

        for key in ("ready", "rematchReady"):
            data[key] = [remap(index) for index in data.get(key, []) if index != seat]
        for key in ("revealBusy", "inactivity"):
            data[key] = {str(remap(int(index))): value for index, value in data.get(key, {}).items() if int(index) != seat}
        if game:
            phase = game["phase"]
            engine.remove_player(game, seat)
            if data.get("previousHole"):
                engine.remove_player(data["previousHole"], seat)
            data["metrics"].pop(seat)
            data["humanCount"] = len(humans)
            data["capacity"] = len(data["seats"])
            motion = data.get("motion")
            if motion:
                if motion["seat"] == seat and motion["kind"] != "upcard":
                    data.update(motion=None, next=None)
                else:
                    motion["seat"] = game["starter"] if motion["kind"] == "upcard" else remap(motion["seat"])
                    for key in ("from", "to"):
                        anchor = motion[key].split("-")
                        if anchor[0] in ("card", "drawn"):
                            anchor[1] = str(remap(int(anchor[1])))
                            motion[key] = "-".join(anchor)
        if (game and len(humans) <= 1) or len(data["seats"]) < 2 or not humans:
            if game and not finished:
                save_results(data, cancelled=True)
            if not humans or game:
                reason = "empty" if not humans else ("completed" if finished else "one_player")
                data.update(closed=True, closedReason=reason, stage="closed", next=None, motion=None)
            return
        if not game or finished:
            return
        if phase in ("draw", "replace") and game["phase"] in ("round-over", "game-over"):
            self.next_turn(data)
        elif data["stage"] == "opening":
            self.finish_opening(data)
        elif game["phase"] == "round-over":
            self.resume_ready(data)
        elif data["stage"] == "playing" and not data["motion"]:
            self.next_turn(data)

    def tick(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            if time.monotonic() >= self.next_storage_cleanup:
                self.cleanup_storage()
            if not self.recovered:
                # Waiting lobbies also need recovery, including older rooms
                # saved before lobby disconnect clocks existed.
                for row in Room.query.filter(
                    Room.data["_storage_pruned"].as_boolean().is_not(True),
                    Room.data["closed"].as_boolean().is_not(True),
                    Room.data["mode"].as_string() == "multiplayer",
                ).all():
                    data = copy.deepcopy(row.data)
                    if (not data.get("game") or data["game"]["phase"] == "game-over") and row.updated_at.replace(tzinfo=timezone.utc).timestamp() < self.started_at and not any(value[0] == row.code for value in self.connections.values()):
                        data.update(closed=True, stage="closed", next=None, motion=None)
                    self.clear_legacy_deadlines(data)
                    if data != row.data:
                        self.save(row, data, "recovered")
                self.recovered = True
            rows = Room.query.filter(
                Room.data["_storage_pruned"].as_boolean().is_not(True),
                Room.data["closed"].as_boolean().is_not(True),
                db.or_(
                    Room.data[("next", "at")].as_float() <= now,
                    Room.data["inactivityAt"].as_float() <= now,
                    Room.data["lobbyDisconnectAt"].as_float() <= now,
                ),
            ).order_by(Room.updated_at).limit(100).all()
            for row in rows:
                db.session.refresh(row)
                data = copy.deepcopy(row.data)
                self.clear_legacy_deadlines(data)
                changed = False
                event = data.get("next")
                if event and event["at"] <= now:
                    data["next"] = None
                    self.step(data, event["kind"])
                    changed = True
                if changed or data != row.data:
                    self.save(row, data, event["kind"] if event and event["at"] <= now else "inactivity")

    def start(self):
        if self.worker:
            return
        def work():
            with self.app.app_context():
                try:
                    self.cleanup_storage()
                except Exception:
                    db.session.rollback()
                    self.app.logger.exception("Golf storage cleanup failed")
            while True:
                with self.app.app_context():
                    try:
                        self.tick()
                    except Exception:
                        db.session.rollback()
                        self.app.logger.exception("Golf clock step failed")
                    finally:
                        db.session.remove()
                self.socketio.sleep(0.1)
        self.worker = self.socketio.start_background_task(work)
