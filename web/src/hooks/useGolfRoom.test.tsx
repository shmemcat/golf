import { act, render, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { AuthProvider } from "@/context/AuthContext";
import { useGolfRoom } from "./useGolfRoom";
import { roomFixture } from "@/test/golfFixtures";
import type { RoomState } from "@/lib/golfApi";

const transport = vi.hoisted(() => ({ sockets: [] as any[], reply: null as any }));
vi.mock("socket.io-client", () => ({ io: (_url: string, options?: any) => {
  const handlers: Record<string, (...args: any[]) => void> = {};
  const socket = {
    handlers,
    options,
    on: (name: string, fn: (...args: any[]) => void) => { handlers[name] = fn; return socket; },
    connect: vi.fn(() => handlers.connect?.()),
    emit: vi.fn((_name: string, _payload: unknown, ack: (reply: unknown) => void) => ack(transport.reply)),
    disconnect: vi.fn(),
    removeAllListeners: vi.fn(),
  };
  transport.sockets.push(socket);
  return socket;
} }));

const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const signedIn = { id: "2", name: "Friend", profile_icon: "cat" };
let room: ReturnType<typeof useGolfRoom>;

function Probe() {
  room = useGolfRoom("ABC234");
  return null;
}

beforeEach(() => { transport.sockets = []; transport.reply = null; });

it("reconnects a sleeping phone with the saved room and fetches the latest state", async () => {
  const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
  transport.reply = { ok: true, state: lobby };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/account/session"
    ? response({ user: null, csrf_token: "shared" }) : response({ state: lobby })));
  const { unmount } = render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  const socket = transport.sockets.at(-1);
  const initialConnects = socket.connect.mock.calls.length;
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  act(() => document.dispatchEvent(new Event("visibilitychange")));
  expect(socket.connect).toHaveBeenCalledTimes(initialConnects);
  transport.reply = { ok: true, state: { ...lobby, revision: lobby.revision + 1 } };
  visibility.mockReturnValue("visible");
  act(() => document.dispatchEvent(new Event("visibilitychange")));
  expect(socket.disconnect).toHaveBeenCalledOnce();
  expect(socket.connect).toHaveBeenCalledTimes(initialConnects + 1);
  expect(room.state?.revision).toBe(lobby.revision + 1);
  expect(room.state?.mySeat).toBe(lobby.mySeat);
  unmount();
  act(() => window.dispatchEvent(new Event("online")));
  expect(socket.connect).toHaveBeenCalledTimes(initialConnects + 1);
});

it("resumes the same seat with the updated account after signing in from another tab", async () => {
  const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
  lobby.seats[1].name = "Guest";
  let account: typeof signedIn | null = null;
  let current = lobby;
  transport.reply = { ok: true, state: current };
  const fetcher = vi.fn(async (path: string) => {
    if (path === "/api/account/session") return response({ user: account, csrf_token: "shared" });
    return response({ state: current });
  });
  vi.stubGlobal("fetch", fetcher);
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  expect(room.state?.seats[1].name).toBe("Guest");
  const oldSocket = transport.sockets.at(-1);
  account = signedIn;
  current = { ...lobby, revision: lobby.revision + 1, seats: lobby.seats.map((seat, i) => i === 1 ? { ...seat, name: "Friend" } : seat) };
  transport.reply = { ok: true, state: current };
  act(() => window.dispatchEvent(new Event("focus")));
  await waitFor(() => {
    expect(oldSocket.disconnect).toHaveBeenCalled();
    expect(room.state?.seats[1].name).toBe("Friend");
  });
  expect(room.state?.mySeat).toBe(1);
  expect(room.state?.seats).toHaveLength(3);
  expect(room.needsJoin).toBe(false);
  expect(oldSocket.disconnect).toHaveBeenCalled();
  expect(fetcher.mock.calls.some(([path]) => path === "/api/golf/lobbies/join")).toBe(false);
});

it.each(["subscription", "notification"])("offers to rejoin an expired lobby seat after a %s", async source => {
  const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
  transport.reply = { ok: true, state: lobby };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/account/session"
    ? response({ user: null, csrf_token: "shared" }) : response({ state: lobby })));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  act(() => {
    const socket = transport.sockets.at(-1);
    if (source === "notification") socket.handlers["golf:removed"]({ reason: "disconnected" });
    else {
      transport.reply = { ok: false, code: "NOT_SEATED", reason: "disconnected", error: "You are not seated at this table." };
      socket.handlers.connect();
    }
  });
  expect(room.connected).toBe(false);
  expect(room.state).toBeNull();
  expect(room.needsJoin).toBe(true);
  expect(room.removedReason).toBeNull();
  expect(transport.sockets.at(-1).disconnect).toHaveBeenCalled();
});

it("keeps in-game disconnect removal final", async () => {
  const game = roomFixture();
  transport.reply = { ok: true, state: game };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/account/session"
    ? response({ user: null, csrf_token: "shared" }) : response({ state: game })));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  act(() => transport.sockets.at(-1).handlers["golf:removed"]({ reason: "disconnected" }));
  expect(room.removedReason).toBe("disconnected");
  expect(room.needsJoin).toBe(false);
});

it("sends the decision from the displayed board and preserves it after a lost response", async () => {
  const game = { ...roomFixture(), actionTokens: { advance: "completed-hole-1" } };
  transport.reply = { ok: true, state: game };
  const payloads: any[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (init?.method === "POST") {
      payloads.push(JSON.parse(init.body as string));
      if (payloads.length === 1) throw new TypeError("Lost response");
    }
    return response({ state: game });
  }));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  await act(async () => { expect(await room.command("advance")).toBe(true); });
  expect(payloads).toHaveLength(2);
  expect(payloads[0]).toMatchObject({ action: "advance", actionToken: "completed-hole-1", revision: game.revision });
  expect(payloads[1]).toEqual(payloads[0]);
});

it("does not rebase an old click onto a newer board or retry a stale decision", async () => {
  const old = { ...roomFixture(), actionTokens: { reveal: "first-hole" } };
  let current = old;
  transport.reply = { ok: true, state: old };
  const payloads: any[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (init?.method === "POST") {
      payloads.push(JSON.parse(init.body as string));
      return response({ error: "The table changed.", code: "STALE_STATE" }, 409);
    }
    return response({ state: current });
  }));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  const oldClick = room.command;
  current = { ...old, revision: old.revision + 1, actionTokens: { reveal: "second-hole" } };
  act(() => transport.sockets.at(-1).handlers["golf:state"](current));
  await act(async () => { expect(await oldClick("reveal", { index: 0 })).toBe(false); });
  expect(payloads).toHaveLength(1);
  expect(payloads[0]).toMatchObject({ actionToken: "first-hole", revision: old.revision });
  expect(room.state?.revision).toBe(current.revision);
  expect(room.error).toBe("The table changed.");
});

it("keeps command reference stable across non-state updates", async () => {
  const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
  transport.reply = { ok: true, state: lobby };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/account/session"
    ? response({ user: null, csrf_token: "shared" }) : response({ state: lobby })));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  const initialCommand = room.command;
  act(() => transport.sockets.at(-1).handlers.disconnect());
  expect(room.connected).toBe(false);
  expect(room.command).toBe(initialCommand);
});

it("recovers with backoff instead of hanging when socket auth fails on reconnect", async () => {
  vi.useFakeTimers();
  try {
    const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
    transport.reply = { ok: true, state: lobby };
    let sessionFailures = 1;
    vi.stubGlobal("fetch", vi.fn(async (path: string) => {
      if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
      if (path === "/api/golf/session") {
        if (sessionFailures > 0) {
          sessionFailures -= 1;
          return response({ error: "Accounts are temporarily unavailable." }, 503);
        }
        return response({ user: null, csrf_token: "fresh-csrf" });
      }
      return response({ state: lobby });
    }));
    const { unmount } = render(<AuthProvider><Probe /></AuthProvider>);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    const socket = transport.sockets.at(-1);
    expect(socket).toBeTruthy();
    const connectsBefore = socket.connect.mock.calls.length;

    const firstDone = vi.fn();
    await act(async () => {
      socket.options.auth(firstDone);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(firstDone).toHaveBeenCalledWith({});
    expect(room.connected).toBe(false);
    expect(room.error).toBe("Accounts are temporarily unavailable.");

    // Backoff fires socket.connect(), and the subsequent auth succeeds with fresh CSRF.
    act(() => { vi.advanceTimersByTime(1000); });
    expect(socket.connect).toHaveBeenCalledTimes(connectsBefore + 1);
    const secondDone = vi.fn();
    await act(async () => {
      socket.options.auth(secondDone);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(secondDone).toHaveBeenCalledWith({ csrf_token: "fresh-csrf" });
    expect(room.connected).toBe(true);

    // Unmounting clears any pending reconnect timer.
    act(() => { socket.handlers.connect_error(); });
    const connectsBeforeUnmount = socket.connect.mock.calls.length;
    unmount();
    act(() => { vi.advanceTimersByTime(15000); });
    expect(socket.connect).toHaveBeenCalledTimes(connectsBeforeUnmount);
  } finally {
    vi.useRealTimers();
  }
});

it.each([
  { autoJoin: false, expectedError: "You are not seated at this table.", expectedNeedsJoin: true },
  { autoJoin: true, expectedError: "This lobby has already started or is full.", expectedNeedsJoin: false },
])("does not connect Socket.IO or enter REMOVED FROM GAME on wake after initial load fails (autoJoin=$autoJoin)", async ({ autoJoin, expectedError, expectedNeedsJoin }) => {
  transport.reply = { ok: false, code: "NOT_SEATED", error: "You are not seated at this table." };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (path === "/api/golf/lobbies/join") {
      return response({ error: "This lobby has already started or is full.", code: "INVALID_MOVE" }, 400);
    }
    return response({ error: "You are not seated at this table.", code: "NOT_SEATED" }, 403);
  }));
  function ProbeMode() {
    room = useGolfRoom("ABC234", null, autoJoin);
    return null;
  }
  render(<AuthProvider><ProbeMode /></AuthProvider>);
  await waitFor(() => expect(room.error).toBe(expectedError));
  const socket = transport.sockets.at(-1);
  expect(socket.connect).not.toHaveBeenCalled();
  expect(room.removedReason).toBeNull();
  expect(room.needsJoin).toBe(expectedNeedsJoin);

  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  try {
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("focus"));
      window.dispatchEvent(new Event("online"));
      window.dispatchEvent(new Event("pageshow"));
    });
  } finally {
    visibility.mockRestore();
  }

  expect(socket.connect).not.toHaveBeenCalled();
  expect(socket.emit).not.toHaveBeenCalled();
  expect(room.removedReason).toBeNull();
  expect(room.error).toBe(expectedError);
  expect(room.needsJoin).toBe(expectedNeedsJoin);
});

it("does not reconnect or overwrite removedReason on wake after in-game removal", async () => {
  const game = roomFixture();
  transport.reply = { ok: true, state: game };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/account/session"
    ? response({ user: null, csrf_token: "shared" }) : response({ state: game })));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  const socket = transport.sockets.at(-1);
  const connectsBeforeRemoval = socket.connect.mock.calls.length;

  transport.reply = { ok: false, code: "NOT_SEATED", error: "You are not seated at this table." };
  act(() => socket.handlers["golf:removed"]({ reason: "idle" }));
  expect(room.removedReason).toBe("idle");
  expect(socket.disconnect).toHaveBeenCalledOnce();
  const emitsAfterRemoval = socket.emit.mock.calls.length;

  // Even if Socket.IO fires connect, connect_error, or a follow-up golf:removed after removal,
  // subscribe() and error handlers must not re-subscribe, schedule reconnects, or overwrite removedReason.
  act(() => {
    socket.handlers.connect();
    socket.handlers.connect_error();
    socket.handlers["golf:removed"]({ reason: "removed" });
  });
  expect(socket.emit).toHaveBeenCalledTimes(emitsAfterRemoval);
  expect(room.removedReason).toBe("idle");

  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  try {
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("focus"));
      window.dispatchEvent(new Event("online"));
    });
  } finally {
    visibility.mockRestore();
  }

  expect(socket.connect).toHaveBeenCalledTimes(connectsBeforeRemoval);
  expect(socket.emit).toHaveBeenCalledTimes(emitsAfterRemoval);
  expect(room.removedReason).toBe("idle");
});

it.each([
  { label: "golf:removed left", trigger: (socket: any) => socket.handlers["golf:removed"]({ reason: "left" }), expectedReason: "left" },
  { label: "golf:removed account_deleted", trigger: (socket: any) => socket.handlers["golf:removed"]({ reason: "account_deleted" }), expectedReason: "account_deleted" },
  { label: "golf:removed missing reason", trigger: (socket: any) => socket.handlers["golf:removed"]({}), expectedReason: "removed" },
  {
    label: "golf:subscribe NOT_SEATED left",
    trigger: (socket: any) => {
      transport.reply = { ok: false, code: "NOT_SEATED", reason: "left", error: "You are not seated at this table." };
      socket.handlers.connect();
    },
    expectedReason: "left",
  },
])("does not auto-rejoin a waiting lobby on $label (two-tab leave / non-disconnect removal)", async ({ trigger, expectedReason }) => {
  const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
  transport.reply = { ok: true, state: lobby };
  const fetcher = vi.fn(async (path: string) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    return response({ state: lobby });
  });
  vi.stubGlobal("fetch", fetcher);
  function AutoJoinProbe() {
    room = useGolfRoom("ABC234", null, true);
    return null;
  }
  render(<AuthProvider><AutoJoinProbe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  const initialRoomGets = fetcher.mock.calls.filter(([path]) => path === "/api/golf/rooms/ABC234").length;
  const socket = transport.sockets.at(-1);

  act(() => trigger(socket));

  expect(room.connected).toBe(false);
  expect(room.removedReason).toBe(expectedReason);
  expect(room.needsJoin).toBe(false);
  expect(socket.disconnect).toHaveBeenCalled();

  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  expect(fetcher.mock.calls.filter(([path]) => path === "/api/golf/lobbies/join")).toHaveLength(0);
  expect(fetcher.mock.calls.filter(([path]) => path === "/api/golf/rooms/ABC234")).toHaveLength(initialRoomGets);

  // Wake events after leaving must not reconnect or rejoin.
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  try {
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("focus"));
      window.dispatchEvent(new Event("online"));
    });
  } finally {
    visibility.mockRestore();
  }
  expect(fetcher.mock.calls.filter(([path]) => path === "/api/golf/lobbies/join")).toHaveLength(0);
});

it("auto-rejoins a waiting lobby when autoJoin is enabled and seat expired from disconnect", async () => {
  const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
  let seated = true;
  transport.reply = { ok: true, state: lobby };
  const fetcher = vi.fn(async (path: string) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (path === "/api/golf/lobbies/join") {
      seated = true;
      return response({ state: lobby });
    }
    return seated ? response({ state: lobby }) : response({ error: "You are not seated at this table.", code: "NOT_SEATED" }, 403);
  });
  vi.stubGlobal("fetch", fetcher);
  function AutoJoinProbe() {
    room = useGolfRoom("ABC234", null, true);
    return null;
  }
  render(<AuthProvider><AutoJoinProbe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));

  seated = false;
  act(() => transport.sockets.at(-1).handlers["golf:removed"]({ reason: "disconnected" }));
  await waitFor(() => expect(fetcher.mock.calls.filter(([path]) => path === "/api/golf/lobbies/join")).toHaveLength(1));
  await waitFor(() => expect(room.connected).toBe(true));
  expect(room.removedReason).toBeNull();
});

it.each(["ok", "lost_response_not_seated", "lost_response_unavailable"] as const)(
  "handles single-tab leave race when golf:removed arrives before POST /actions resolves (%s)",
  async mode => {
    const lobby: RoomState = { ...roomFixture(), game: null, stage: "lobby" };
    transport.reply = { ok: true, state: lobby };
    let resolveLeave!: (value: Response | PromiseLike<Response>) => void;
    let rejectLeave!: (reason?: unknown) => void;
    let postCalls = 0;
    const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
      if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
      if (path === "/api/golf/rooms/ABC234/actions" && init?.method === "POST") {
        postCalls += 1;
        if (postCalls === 1) {
          return await new Promise<Response>((resolve, reject) => {
            resolveLeave = resolve;
            rejectLeave = reject;
          });
        }
        if (mode === "lost_response_not_seated") {
          return response({ error: "You are not seated at this table.", code: "NOT_SEATED" }, 403);
        }
        throw new TypeError("Network lost");
      }
      return response({ state: lobby });
    });
    vi.stubGlobal("fetch", fetcher);
    function AutoJoinProbe() {
      room = useGolfRoom("ABC234", null, true);
      return null;
    }
    render(<AuthProvider><AutoJoinProbe /></AuthProvider>);
    await waitFor(() => expect(room.connected).toBe(true));
    const socket = transport.sockets.at(-1);

    let leavePromise!: Promise<boolean>;
    act(() => { leavePromise = room.command("leave"); });
    await waitFor(() => expect(postCalls).toBe(1));

    // Socket emits golf:removed { reason: "left" } before HTTP POST /actions settles.
    act(() => socket.handlers["golf:removed"]({ reason: "left" }));
    expect(socket.disconnect).toHaveBeenCalled();
    expect(room.connected).toBe(false);
    expect(room.state).not.toBeNull();
    expect(room.removedReason).toBeNull();
    expect(room.error).toBe("");
    expect(fetcher.mock.calls.filter(([path]) => path === "/api/golf/lobbies/join")).toHaveLength(0);

    let result = false;
    await act(async () => {
      if (mode === "ok") resolveLeave(response({ state: { left: true } }));
      else rejectLeave(new TypeError("Lost response"));
      result = await leavePromise;
    });
    expect(result).toBe(true);
    expect(fetcher.mock.calls.filter(([path]) => path === "/api/golf/lobbies/join")).toHaveLength(0);
  },
);

it.each([
  { status: 429, body: "<!doctype html><title>429 Too Many Requests</title>", expectedError: "Too many requests. Please wait a moment and try again." },
  { status: 413, body: "<!doctype html><title>413 Too Large</title>", expectedError: "That request couldn’t be completed. Please try again." },
  { status: 502, body: "<html>502 Bad Gateway</html>", expectedError: "Golf is temporarily unavailable. Please retry." },
])("does not blindly retry POST /actions on non-JSON HTTP $status errors", async ({ status, body, expectedError }) => {
  const initial = roomFixture();
  transport.reply = { ok: true, state: initial };
  let actionPosts = 0;
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (path === "/api/golf/rooms/ABC234/actions" && init?.method === "POST") {
      actionPosts += 1;
      return new Response(body, { status, headers: { "Content-Type": "text/html" } });
    }
    return response({ state: initial });
  }));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));

  let ok = true;
  await act(async () => { ok = await room.command("draw", { source: "deck" }); });
  expect(ok).toBe(false);
  expect(actionPosts).toBe(1);
  expect(room.error).toBe(expectedError);
});

it("never regresses spectators to a lower spectatorsVersion across HTTP actions, STALE_STATE recovery, or delayed socket events", async () => {
  const initial: RoomState = {
    ...roomFixture(),
    revision: 4,
    spectators: { users: [], guestCount: 0 },
    spectatorsVersion: 0,
  };
  transport.reply = { ok: true, state: initial };
  let resolveAction!: (value: Response) => void;
  let staleGetState: RoomState = {
    ...initial,
    revision: 6,
    spectators: { users: [], guestCount: 0 },
    spectatorsVersion: 0,
  };
  let postCount = 0;
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (path === "/api/golf/rooms/ABC234/actions" && init?.method === "POST") {
      postCount += 1;
      if (postCount === 1) {
        return await new Promise<Response>(resolve => { resolveAction = resolve; });
      }
      return response({ error: "The table changed.", code: "STALE_STATE" }, 409);
    }
    return response({ state: postCount >= 2 ? staleGetState : initial });
  }));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  const socket = transport.sockets.at(-1);

  // Start POST /actions; server emits golf:state rev 5 (v0), then a spectator joins -> golf:spectators (v1).
  let cmdPromise!: Promise<boolean>;
  act(() => { cmdPromise = room.command("draw", { source: "deck" }); });
  await waitFor(() => expect(resolveAction).toBeTypeOf("function"));
  const rev5StaleSpecs: RoomState = {
    ...initial,
    revision: 5,
    spectators: { users: [], guestCount: 0 },
    spectatorsVersion: 0,
  };
  const liveSpecs = { users: [{ name: "Milo", icon: "cat", you: false }], guestCount: 0 };
  act(() => {
    socket.handlers["golf:state"](rev5StaleSpecs);
    socket.handlers["golf:spectators"]({ code: "ABC234", spectators: liveSpecs, spectatorsVersion: 1 });
  });
  expect(room.state?.spectators).toEqual(liveSpecs);
  expect(room.state?.spectatorsVersion).toBe(1);

  // In-flight HTTP response with rev 5 and older spectatorsVersion 0 must not wipe liveSpecs.
  await act(async () => {
    resolveAction(response({ state: rev5StaleSpecs }));
    await cmdPromise;
  });
  expect(room.state?.revision).toBe(5);
  expect(room.state?.spectators).toEqual(liveSpecs);
  expect(room.state?.spectatorsVersion).toBe(1);

  // STALE_STATE GET returning newer board rev 6 with older spectatorsVersion 0 advances board without regressing spectators.
  await act(async () => {
    expect(await room.command("draw", { source: "deck" })).toBe(false);
  });
  expect(room.state?.revision).toBe(6);
  expect(room.state?.spectators).toEqual(liveSpecs);
  expect(room.state?.spectatorsVersion).toBe(1);

  // Newer golf:state updates spectatorsVersion to 2, then a delayed golf:spectators (v1) is ignored.
  const newerSpecs = { users: [{ name: "Milo", icon: "cat", you: false }], guestCount: 1 };
  act(() => {
    socket.handlers["golf:state"]({ ...staleGetState, revision: 7, spectators: newerSpecs, spectatorsVersion: 2 });
  });
  expect(room.state?.spectators).toEqual(newerSpecs);
  expect(room.state?.spectatorsVersion).toBe(2);

  act(() => {
    socket.handlers["golf:spectators"]({ code: "ABC234", spectators: liveSpecs, spectatorsVersion: 1 });
  });
  expect(room.state?.spectators).toEqual(newerSpecs);
  expect(room.state?.spectatorsVersion).toBe(2);
});

it("resets spectatorsVersion cleanly when switching to a different room code", async () => {
  const roomA: RoomState = {
    ...roomFixture(),
    code: "ROOMAA",
    revision: 4,
    spectators: { users: [{ name: "Milo", icon: "cat", you: false }], guestCount: 0 },
    spectatorsVersion: 5,
  };
  const roomB: RoomState = {
    ...roomFixture(),
    code: "ROOMBB",
    revision: 1,
    spectators: { users: [], guestCount: 0 },
    spectatorsVersion: 0,
  };
  transport.reply = { ok: true, state: roomA };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/rooms/ROOMBB") return response({ state: roomB });
    return response({ state: roomA });
  }));
  function SwitchProbe({ code }: { code: string }) {
    room = useGolfRoom(code);
    return null;
  }
  const view = render(<AuthProvider><SwitchProbe code="ROOMAA" /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  expect(room.state?.spectatorsVersion).toBe(5);

  transport.reply = { ok: true, state: roomB };
  view.rerender(<AuthProvider><SwitchProbe code="ROOMBB" /></AuthProvider>);
  await waitFor(() => expect(room.state?.code).toBe("ROOMBB"));
  expect(room.state?.spectators).toEqual({ users: [], guestCount: 0 });
  expect(room.state?.spectatorsVersion).toBe(0);

  const socketB = transport.sockets.at(-1);
  const specB = { users: [{ name: "Zara", icon: "dog", you: false }], guestCount: 0 };
  act(() => {
    socketB.handlers["golf:spectators"]({ code: "ROOMBB", spectators: specB, spectatorsVersion: 1 });
  });
  expect(room.state?.spectators).toEqual(specB);
  expect(room.state?.spectatorsVersion).toBe(1);
});

it("adopts restarted server spectators with a newer spectatorsEpoch and rejects stale pre-restart responses", async () => {
  const epoch1 = 1_700_000_000_000_000;
  const epoch2 = 1_700_000_005_000_000;
  const epoch3 = 1_700_000_010_000_000;
  const preRestartSpecs = { users: [{ name: "Milo", icon: "cat", you: false }], guestCount: 1 };
  const initial: RoomState = {
    ...roomFixture(),
    revision: 4,
    spectators: preRestartSpecs,
    spectatorsEpoch: epoch1,
    spectatorsVersion: 5,
  };
  transport.reply = { ok: true, state: initial };
  let resolveStaleAction!: (value: Response) => void;
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/api/account/session") return response({ user: null, csrf_token: "shared" });
    if (path === "/api/golf/session") return response({ user: null, csrf_token: "golf" });
    if (path === "/api/golf/rooms/ABC234/actions" && init?.method === "POST") {
      return await new Promise<Response>(resolve => { resolveStaleAction = resolve; });
    }
    return response({ state: initial });
  }));
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(room.connected).toBe(true));
  expect(room.state?.spectators).toEqual(preRestartSpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch1);
  expect(room.state?.spectatorsVersion).toBe(5);
  const socket = transport.sockets.at(-1);

  // Kick off an HTTP action against the pre-restart runtime before it restarts.
  let staleCmd!: Promise<boolean>;
  act(() => { staleCmd = room.command("draw", { source: "deck" }); });
  await waitFor(() => expect(resolveStaleAction).toBeTypeOf("function"));

  // Server restarts: spectators_epoch increases to epoch2 and spectatorsVersion resets to 0.
  const emptySpecs = { users: [], guestCount: 0 };
  const restartedState: RoomState = {
    ...initial,
    revision: 4,
    spectators: emptySpecs,
    spectatorsEpoch: epoch2,
    spectatorsVersion: 0,
  };
  transport.reply = { ok: true, state: restartedState };
  act(() => {
    socket.handlers.disconnect();
    socket.handlers.connect();
  });
  expect(room.state?.spectators).toEqual(emptySpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch2);
  expect(room.state?.spectatorsVersion).toBe(0);

  // Post-restart spectator joins at version 1 (< pre-restart version 5) -> immediately adopted.
  const postRestartSpecs = { users: [{ name: "Zara", icon: "dog", you: false }], guestCount: 0 };
  act(() => {
    socket.handlers["golf:spectators"]({
      code: "ABC234",
      spectators: postRestartSpecs,
      spectatorsEpoch: epoch2,
      spectatorsVersion: 1,
    });
  });
  expect(room.state?.spectators).toEqual(postRestartSpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch2);
  expect(room.state?.spectatorsVersion).toBe(1);

  // Within the restarted runtime (same epoch2), a lower version (0) is still rejected.
  act(() => {
    socket.handlers["golf:spectators"]({
      code: "ABC234",
      spectators: emptySpecs,
      spectatorsEpoch: epoch2,
      spectatorsVersion: 0,
    });
  });
  expect(room.state?.spectators).toEqual(postRestartSpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch2);
  expect(room.state?.spectatorsVersion).toBe(1);

  // Delayed in-flight HTTP response from dead pre-restart runtime (epoch1, higher version 7) is rejected for spectators.
  await act(async () => {
    resolveStaleAction(response({
      state: {
        ...initial,
        revision: 5,
        spectators: preRestartSpecs,
        spectatorsEpoch: epoch1,
        spectatorsVersion: 7,
      },
    }));
    await staleCmd;
  });
  expect(room.state?.revision).toBe(5);
  expect(room.state?.spectators).toEqual(postRestartSpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch2);
  expect(room.state?.spectatorsVersion).toBe(1);

  // Delayed golf:spectators from dead pre-restart runtime (epoch1, version 99) is also ignored.
  act(() => {
    socket.handlers["golf:spectators"]({
      code: "ABC234",
      spectators: preRestartSpecs,
      spectatorsEpoch: epoch1,
      spectatorsVersion: 99,
    });
  });
  expect(room.state?.spectators).toEqual(postRestartSpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch2);
  expect(room.state?.spectatorsVersion).toBe(1);

  // A direct golf:spectators from an even newer epoch (epoch3, version 0) is accepted.
  const thirdEpochSpecs = { users: [{ name: "Nova", icon: "star", you: false }], guestCount: 0 };
  act(() => {
    socket.handlers["golf:spectators"]({
      code: "ABC234",
      spectators: thirdEpochSpecs,
      spectatorsEpoch: epoch3,
      spectatorsVersion: 0,
    });
  });
  expect(room.state?.spectators).toEqual(thirdEpochSpecs);
  expect(room.state?.spectatorsEpoch).toBe(epoch3);
  expect(room.state?.spectatorsVersion).toBe(0);
});
