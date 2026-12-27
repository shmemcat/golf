import { afterEach, expect, it, vi } from "vitest";
import { GolfError, golfGet, golfPost } from "./golfApi";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("sends the player's local UTC offset with game creation and lobby joins", async () => {
  vi.spyOn(Date.prototype, "getTimezoneOffset").mockReturnValue(420);
  const fetcher = vi.fn(async (url: string) => new Response(JSON.stringify(
    url.endsWith("/session") ? { csrf_token: "fresh-csrf" } : { state: {} },
  )));
  vi.stubGlobal("fetch", fetcher);
  await golfPost("/lobbies/join", { code: "ABC234" });
  const [url, init] = (fetcher.mock.calls as unknown as [string, RequestInit][])[1];
  expect(url).toBe("/api/golf/lobbies/join");
  expect(new Headers(init.headers).get("X-Golf-UTC-Offset")).toBe("420");
  expect(new Headers(init.headers).get("X-Golf-CSRF")).toBe("fresh-csrf");
});

it("classifies HTML 429 responses as RATE_LIMITED instead of UNAVAILABLE", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(
    "<!doctype html><title>429 Too Many Requests</title>",
    { status: 429, headers: { "Content-Type": "text/html" } },
  )));
  await expect(golfGet("/active")).rejects.toMatchObject({
    name: "Error",
    code: "RATE_LIMITED",
    status: 429,
    message: "Too many requests. Please wait a moment and try again.",
  });
});

it("classifies HTML 413 and other 4xx responses as non-retryable REQUEST_FAILED", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(
    "<!doctype html><title>413 Request Entity Too Large</title>",
    { status: 413, headers: { "Content-Type": "text/html" } },
  )));
  await expect(golfGet("/active")).rejects.toMatchObject({
    code: "REQUEST_FAILED",
    status: 413,
  });
});

it("classifies HTML 5xx and code-less JSON 5xx responses as SERVER_ERROR", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(
    "<html><body>502 Bad Gateway</body></html>",
    { status: 502, headers: { "Content-Type": "text/html" } },
  )));
  await expect(golfGet("/active")).rejects.toMatchObject({
    code: "SERVER_ERROR",
    status: 502,
    message: "Golf is temporarily unavailable. Please retry.",
  });

  vi.stubGlobal("fetch", vi.fn(async () => new Response(
    JSON.stringify({ error: "Upstream maintenance" }),
    { status: 503, headers: { "Content-Type": "application/json" } },
  )));
  await expect(golfGet("/active")).rejects.toMatchObject({
    code: "SERVER_ERROR",
    status: 503,
    message: "Upstream maintenance",
  });
});

it("rejects non-JSON 200 responses as SERVER_ERROR instead of returning null", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(
    "<html>not json</html>",
    { status: 200, headers: { "Content-Type": "text/html" } },
  )));
  await expect(golfGet("/active")).rejects.toMatchObject({
    code: "SERVER_ERROR",
    status: 200,
  });
});

it("classifies genuine network failures as UNAVAILABLE and preserves AbortError", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => {
    throw new TypeError("Failed to fetch");
  }));
  const netError = await golfGet("/active").catch((err) => err);
  expect(netError).toBeInstanceOf(GolfError);
  expect(netError.code).toBe("UNAVAILABLE");

  const abortError = new DOMException("Aborted", "AbortError");
  vi.stubGlobal("fetch", vi.fn(async () => {
    throw abortError;
  }));
  await expect(golfGet("/active")).rejects.toBe(abortError);
});
