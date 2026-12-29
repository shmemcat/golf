import { useCallback, useEffect, useRef, useState } from "react";
import { io } from "socket.io-client";
import { GolfError, golfGet, golfPost, golfSession, newRequestId, roomPath, type RoomState, type SpectatorSummary } from "@/lib/golfApi";
import { useAuth } from "@/context/AuthContext";
import { resumeOnWake } from "@/lib/socketResume";

interface SpectatorCursor {
  epoch: number | null;
  version: number;
}

const EMPTY_SPECTATOR_CURSOR: SpectatorCursor = { epoch: null, version: -1 };

const finiteNumber = (value: unknown): number | undefined =>
  typeof value === "number" && Number.isFinite(value) ? value : undefined;

function spectatorCursorFromState(state: RoomState | null, code: string): SpectatorCursor {
  if (!state || state.code !== code || state.closed) return { ...EMPTY_SPECTATOR_CURSOR };
  return {
    epoch: finiteNumber(state.spectatorsEpoch) ?? null,
    version: finiteNumber(state.spectatorsVersion) ?? -1,
  };
}

function isStaleSpectatorUpdate(
  current: SpectatorCursor,
  incomingEpoch: number | undefined,
  incomingVersion: number | undefined,
): boolean {
  if (incomingEpoch !== undefined && current.epoch !== null && incomingEpoch !== current.epoch) {
    return incomingEpoch < current.epoch;
  }
  return incomingVersion !== undefined && current.version >= 0 && incomingVersion < current.version;
}

function advanceSpectatorCursor(
  current: SpectatorCursor,
  incomingEpoch: number | undefined,
  incomingVersion: number | undefined,
): SpectatorCursor {
  const epochChanged = incomingEpoch !== undefined && current.epoch !== null && incomingEpoch !== current.epoch;
  return {
    epoch: incomingEpoch !== undefined ? incomingEpoch : current.epoch,
    version: incomingVersion !== undefined ? incomingVersion : (epochChanged ? -1 : current.version),
  };
}

export function useGolfRoom(code: string, initialState: RoomState | null = null, autoJoin = false) {
  const { user, loading } = useAuth();
  const [state, setState] = useState<RoomState | null>(() => initialState?.code === code ? initialState : null);
  const latest = useRef(state);
  const spectatorCursor = useRef<SpectatorCursor>(spectatorCursorFromState(initialState, code));
  const accountId = useRef(user?.id);
  const [error, setError] = useState("");
  const [needsJoin, setNeedsJoin] = useState(false);
  const [removedReason, setRemovedReason] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [pending, setPending] = useState(false);
  const busy = useRef(false);
  const leaving = useRef(false);
  const deferredRemoval = useRef<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt(n => n + 1), []);
  const accept = useCallback((next: RoomState) => {
    const current = latest.current?.code === code ? latest.current : null;
    if (next.code !== code || (current && next.revision < current.revision)) return;
    const incomingEpoch = finiteNumber(next.spectatorsEpoch);
    const incomingVersion = finiteNumber(next.spectatorsVersion);
    const currentCursor = current ? spectatorCursor.current : EMPTY_SPECTATOR_CURSOR;
    let accepted = next;
    if (!next.closed && current && current.spectators && isStaleSpectatorUpdate(currentCursor, incomingEpoch, incomingVersion)) {
      accepted = {
        ...next,
        spectators: current.spectators,
        ...(currentCursor.epoch !== null ? { spectatorsEpoch: currentCursor.epoch } : {}),
        ...(currentCursor.version >= 0 ? { spectatorsVersion: currentCursor.version } : {}),
      };
    } else if (next.closed) {
      spectatorCursor.current = { ...EMPTY_SPECTATOR_CURSOR };
    } else if (incomingEpoch !== undefined || incomingVersion !== undefined) {
      spectatorCursor.current = advanceSpectatorCursor(currentCursor, incomingEpoch, incomingVersion);
    } else if (!current) {
      spectatorCursor.current = { ...EMPTY_SPECTATOR_CURSOR };
    }
    latest.current = accepted;
    setState(accepted);
  }, [code]);
  useEffect(() => {
    if (loading) return;
    let alive = true;
    if (latest.current?.code !== code || accountId.current !== user?.id) {
      latest.current = null;
      spectatorCursor.current = { ...EMPTY_SPECTATOR_CURSOR };
      setState(null);
    }
    accountId.current = user?.id;
    setConnected(false);
    setError("");
    setNeedsJoin(false);
    setRemovedReason(null);
    leaving.current = false;
    deferredRemoval.current = null;
    let removed = false;
    let retryTimer: number | undefined;
    let retryAttempt = 0;
    const clearRetry = () => {
      if (retryTimer !== undefined) {
        window.clearTimeout(retryTimer);
        retryTimer = undefined;
      }
    };
    const scheduleReconnect = () => {
      if (!alive || removed || retryTimer !== undefined) return;
      const delay = Math.min(1000 * 2 ** retryAttempt, 10000);
      retryAttempt = Math.min(retryAttempt + 1, 4);
      retryTimer = window.setTimeout(() => {
        retryTimer = undefined;
        if (alive && !removed) socket.connect();
      }, delay);
    };
    const socket = io("/golf", {
      path: "/golf/socket.io", withCredentials: true, autoConnect: false,
      auth: done => {
        void golfSession()
          .then(s => done({ csrf_token: s.csrf_token }))
          .catch(e => {
            done({});
            if (!alive || removed) return;
            setConnected(false);
            setError(e instanceof Error ? e.message : "Couldn’t connect to your table. Please retry.");
            scheduleReconnect();
          });
      },
    });
    const noLongerSeated = (reason: string, message = "You’re no longer seated at this table.") => {
      if (removed) return;
      removed = true;
      clearRetry();
      socket.disconnect();
      setConnected(false);
      if (latest.current && !latest.current.game && reason === "disconnected") {
        latest.current = null;
        spectatorCursor.current = { ...EMPTY_SPECTATOR_CURSOR };
        setState(null);
        setNeedsJoin(!autoJoin);
        setError(message);
        if (autoJoin) setAttempt(n => n + 1);
      } else if (leaving.current && reason === "left") {
        deferredRemoval.current = reason;
      } else {
        setError(message);
        setRemovedReason(reason);
      }
    };
    socket.on("golf:state", (next: RoomState) => { if (alive && !removed) accept(next); });
    socket.on("golf:spectators", (event: { code?: string; spectators?: SpectatorSummary; spectatorsEpoch?: number; spectatorsVersion?: number } = {}) => {
      if (!alive || removed || event.code !== code || !event.spectators || !latest.current || latest.current.code !== code || latest.current.closed) return;
      const incomingEpoch = finiteNumber(event.spectatorsEpoch);
      const incomingVersion = finiteNumber(event.spectatorsVersion);
      const currentCursor = spectatorCursor.current;
      if (isStaleSpectatorUpdate(currentCursor, incomingEpoch, incomingVersion)) return;
      if (incomingEpoch !== undefined || incomingVersion !== undefined) {
        spectatorCursor.current = advanceSpectatorCursor(currentCursor, incomingEpoch, incomingVersion);
      }
      const next: RoomState = {
        ...latest.current,
        spectators: event.spectators,
        ...(incomingEpoch !== undefined ? { spectatorsEpoch: incomingEpoch } : {}),
        ...(incomingVersion !== undefined ? { spectatorsVersion: incomingVersion } : {}),
      };
      latest.current = next;
      setState(next);
    });
    socket.on("golf:removed", (event: { reason?: string | null } = {}) => { if (alive && !removed) noLongerSeated(event.reason || "removed"); });
    const subscribe = () => {
      if (!alive || removed) return;
      clearRetry();
      retryAttempt = 0;
      socket.emit("golf:subscribe", { code }, (reply: { ok: boolean; state?: RoomState; error?: string; code?: string; reason?: string | null }) => {
        if (!alive || removed) return;
        if (reply.ok && reply.state) { accept(reply.state); setConnected(true); setError(""); }
        else if (reply.code === "NOT_SEATED") noLongerSeated(reply.reason || "removed", reply.error || "Couldn’t join the table.");
        else { setConnected(false); setError(reply.error || "Couldn’t join the table."); }
      });
    };
    socket.on("connect", subscribe);
    socket.on("disconnect", () => { if (alive) setConnected(false); });
    socket.on("connect_error", () => {
      if (!alive || removed) return;
      setConnected(false);
      setError(current => current || "Couldn’t connect to your table. Please retry.");
      scheduleReconnect();
    });
    if (latest.current) socket.connect();
    else void golfGet<{ state: RoomState }>(roomPath(code)).catch(e => {
      if (!alive || !autoJoin || !(e instanceof GolfError) || e.code !== "NOT_SEATED") throw e;
      return golfPost<{ state: RoomState }>("/lobbies/join", { code });
    }).then(({ state: next }) => {
      if (alive) { accept(next); socket.connect(); }
    }).catch(e => { if (alive) { setError(e.message); setNeedsJoin(e instanceof GolfError && e.code === "NOT_SEATED"); } });
    const stopWake = resumeOnWake(
      () => { if (!latest.current || removed) return; clearRetry(); socket.disconnect(); socket.connect(); },
      () => { if (!latest.current || removed) return; clearRetry(); if (socket.connected) subscribe(); else socket.connect(); },
    );
    return () => { alive = false; clearRetry(); stopWake(); socket.removeAllListeners(); socket.disconnect(); };
  }, [code, accept, attempt, user?.id, autoJoin, loading]);
  const command = useCallback(async (action: string, detail: Record<string, unknown> = {}) => {
    if (!state || busy.current) return false;
    if (state.mySeat === null) return action === "leave";
    busy.current = true;
    let left = false;
    if (action === "leave") {
      leaving.current = true;
      deferredRemoval.current = null;
    }
    setPending(true);
    setError("");
    // Keep the command bound to the board that rendered the clicked control.
    const payload = { ...detail, action, actionId: newRequestId(), revision: state.revision, actionToken: state.actionTokens?.[action] };
    try {
      // The same action ID can safely be retried after a lost response.
      let response: { state: RoomState | { left: true } };
      try { response = await golfPost(roomPath(code) + "/actions", payload); }
      catch (e) {
        if (!(e instanceof GolfError) || e.code !== "UNAVAILABLE") throw e;
        response = await golfPost(roomPath(code) + "/actions", payload);
      }
      if (!("left" in response.state)) accept(response.state);
      left = action === "leave";
      return true;
    } catch (e) {
      if (action === "leave" && (deferredRemoval.current === "left" || (e instanceof GolfError && e.code === "NOT_SEATED"))) {
        left = true;
        return true;
      }
      setError(e instanceof Error ? e.message : "Please try that move again.");
      if (e instanceof GolfError && e.code === "STALE_STATE") {
        try { accept((await golfGet<{ state: RoomState }>(roomPath(code))).state); } catch { /* Keep the original error visible. */ }
      }
      return false;
    } finally {
      if (action === "leave") {
        if (!left) leaving.current = false;
        deferredRemoval.current = null;
      }
      busy.current = false;
      setPending(false);
    }
  }, [code, state, accept]);
  return { state, error, connected, pending, command, retry, needsJoin, removedReason };
}
