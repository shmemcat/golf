import type { CompletedHole, Game, GolfCard } from "@/game/engine";
import type { Stage, TableMotion } from "@/hooks/useGolfTable";

export type GolfMode = "bot" | "multiplayer";
export interface Participant { name: string; profileIcon: string; isBot: boolean; connected: boolean; cardBack?: string }
export interface SpectatorUser { name: string; icon: string; you?: boolean }
export interface SpectatorSummary { users: SpectatorUser[]; guestCount: number }
export interface RoomState {
  code: string; mode: GolfMode; capacity: number; revision: number; mySeat: number | null; isHost: boolean; spectating?: boolean;
  actionTokens?: Record<string, string>;
  seats: Participant[]; stage: Stage | "lobby" | "closed"; closed?: boolean; closedReason?: "not_enough_players" | "one_player" | "empty" | "completed" | null;
  lobbyReason?: "not_enough_players" | null;
  holeRecords?: CompletedHole[];
  game: (Omit<Game, "deck" | "players" | "holeRecords"> & { deckCount: number; players: { score: number; cards: { faceUp: boolean; revealedAtEnd?: boolean; card: Pick<GolfCard, "id"> & Partial<GolfCard> }[] }[] }) | null;
  motion: TableMotion | null; ready: number[]; rematchReady: number[]; idleWarning?: boolean;
  spectators?: SpectatorSummary;
  spectatorsEpoch?: number;
  spectatorsVersion?: number;
}
export interface Statistics {
  games_started: number; games_played: number; games_completed: number; games_won: number; games_lost: number;
  games_abandoned: number; win_rate: number; current_win_streak: number; best_win_streak: number;
  holes_played: number; best_score: number | null; worst_score: number | null; average_score: number | null;
  best_hole: number | null; worst_hole: number | null; negative_holes: number; zero_holes: number;
  pairs: number; bonus_blocks: number; shared_wins: number; deck_draws: number; discard_draws: number;
  replacements: number; discarded_draws: number; cards_revealed: number; autoplay_turns: number;
  achievements: Record<string, boolean>;
}
export type AccountStatistics = Record<"all_time" | GolfMode, Statistics>;
export type Leader = { rank: number; username: string; profile_icon: string } & ({ games_won: number } | { achievement_count: number });
export interface Rankings { monthly: Leader[]; all_time: Leader[] }
export class GolfError extends Error {
  constructor(
    message: string,
    public code = "UNAVAILABLE",
    public status?: number,
  ) {
    super(message);
  }
}
export async function golfGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  return golfRequest<T>(path, { signal });
}
function defaultHttpError(status: number): { message: string; code: string } {
  if (status === 429) {
    return {
      message: "Too many requests. Please wait a moment and try again.",
      code: "RATE_LIMITED",
    };
  }
  if (status >= 400 && status < 500) {
    return {
      message: "That request couldn’t be completed. Please try again.",
      code: "REQUEST_FAILED",
    };
  }
  return {
    message: "Golf is temporarily unavailable. Please retry.",
    code: "SERVER_ERROR",
  };
}
async function golfRequest<T>(path: string, init: RequestInit): Promise<T> {
  try {
    const response = await fetch(`/api/golf${path}`, { credentials: "include", cache: "no-store", ...init });
    const data = await response.json().catch(() => null);
    const body = data && typeof data === "object" ? (data as { error?: unknown; code?: unknown }) : null;
    if (!response.ok) {
      const fallback = defaultHttpError(response.status);
      const message = typeof body?.error === "string" && body.error ? body.error : fallback.message;
      const code = typeof body?.code === "string" && body.code ? body.code : fallback.code;
      throw new GolfError(message, code, response.status);
    }
    if (!body) {
      throw new GolfError("Golf returned an unexpected response. Please try again.", "SERVER_ERROR", response.status);
    }
    return data as T;
  } catch (error) {
    if (error instanceof GolfError || (typeof error === "object" && error !== null && "name" in error && error.name === "AbortError")) throw error;
    throw new GolfError("Couldn’t reach Golf. Check your connection and try again.", "UNAVAILABLE");
  }
}
export const golfSession = () => golfGet<{ csrf_token: string; user: { id: string; name: string } | null }>("/session");
export async function golfPost<T>(path: string, body: unknown, expectedUserId?: string): Promise<T> {
  const session = await golfSession();
  if (expectedUserId !== undefined && session.user?.id !== expectedUserId) {
    throw new GolfError("Your account changed. Please refresh and try again.", "SIGNED_OUT");
  }
  return golfRequest<T>(path, { method: "POST", headers: {
    "Content-Type": "application/json", "X-Golf-CSRF": session.csrf_token,
    "X-Golf-UTC-Offset": String(new Date().getTimezoneOffset()),
  }, body: JSON.stringify(body) });
}
export const newRequestId = () => crypto.randomUUID();
export const roomPath = (code: string) => `/rooms/${encodeURIComponent(code)}`;
