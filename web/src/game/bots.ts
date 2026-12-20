// Public-information policy, mirrored by api/golf_server/bots.py.
import { RANKS, cardValue } from "./cards";
import type { DrawSource, Game } from "./engine";

const VALUES = RANKS.map(cardValue);
const FULL_COUNTS: readonly number[] = RANKS.map(() => 8);
const BLOCK_LEFT = [0, 1, 3, 4] as const;
const BLOCK_RIGHT = [1, 2, 4, 5] as const;
const BLOCK_ALL = [0, 1, 2, 3, 4, 5] as const;
const BOARD_STRIDE = 1 << 24;
type Board = readonly number[];
type Counts = readonly number[];

function boardKey(board: Board): number {
  return (board[0] + 1)
    | ((board[1] + 1) << 4)
    | ((board[2] + 1) << 8)
    | ((board[3] + 1) << 12)
    | ((board[4] + 1) << 16)
    | ((board[5] + 1) << 20);
}

interface CountStats {
  effective: Counts;
  total: number;
  mean: number;
  hiddenCol: number;
}

export class BotPolicy {
  private readonly boards: Board[];
  private readonly seat: number;
  private readonly final: boolean;
  private readonly nextBoard: Board | null;
  private readonly chaseBlocks: boolean;
  private readonly counts: Counts;
  private readonly continuation: number;
  private nextCountsId = 0;
  private readonly countsIds = new Map<Counts, number>();
  private readonly afterDrawCache = new Map<number, Counts>();
  private readonly chancesCache = new Map<number, [number, number][]>();
  private readonly statsCache = new Map<number, CountStats>();
  private readonly expectedCache = new Map<number, number>();
  private readonly penaltyCache = new Map<string, number>();
  private readonly valueCache = new Map<number, number>();
  private readonly discardCostCache = new Map<number, number>();

  constructor(game: Game, botName?: string) {
    this.boards = game.players.map(player => player.cards.map(cell => cell.faceUp ? RANKS.indexOf(cell.card.rank) : -1));
    this.seat = game.turn;
    this.final = game.finalTurns !== null;
    const nextSeat = (this.seat + 1) % this.boards.length;
    this.nextBoard = !this.final || game.finalTurns!.includes(nextSeat) ? this.boards[nextSeat] : null;
    this.chaseBlocks = botName === "Sunny";
    const counts = RANKS.map(() => 8);
    for (const board of this.boards) for (const rank of board) if (rank >= 0) counts[rank]--;
    for (const card of [...game.discard, ...(game.drawn ? [game.drawn.card] : [])]) counts[RANKS.indexOf(card.rank)]--;
    this.counts = counts.map(count => Math.max(0, count));
    // Opponents close to going out reduce the value of planning another turn.
    this.continuation = Math.min(...this.boards.filter((_, seat) => seat !== this.seat)
      .map(board => Math.min(1, board.filter(rank => rank < 0).length / 2))) * 0.75;
  }

  private countsId(counts: Counts): number {
    let id = this.countsIds.get(counts);
    if (id === undefined) {
      id = this.nextCountsId++;
      this.countsIds.set(counts, id);
    }
    return id;
  }

  private replace(board: Board, index: number, rank: number): Board {
    const next = board.slice();
    next[index] = rank;
    return next;
  }

  private chances(counts: Counts): [number, number][] {
    const cid = this.countsId(counts);
    const cached = this.chancesCache.get(cid);
    if (cached !== undefined) return cached;
    let total = 0;
    for (let i = 0; i < counts.length; i++) total += counts[i];
    const result: [number, number][] = [];
    if (total) {
      for (let rank = 0; rank < counts.length; rank++) {
        if (counts[rank]) result.push([rank, counts[rank] / total]);
      }
    } else {
      for (let rank = 0; rank < RANKS.length; rank++) result.push([rank, 1 / RANKS.length]);
    }
    this.chancesCache.set(cid, result);
    return result;
  }

  private afterDraw(counts: Counts, rank: number): Counts {
    const key = this.countsId(counts) * 16 + rank;
    const cached = this.afterDrawCache.get(key);
    if (cached !== undefined) return cached;
    const next = counts[rank] === 0 ? counts : counts.map((count, i) => i === rank ? count - 1 : count);
    this.afterDrawCache.set(key, next);
    return next;
  }

  private countStats(counts: Counts): CountStats {
    const cid = this.countsId(counts);
    const cached = this.statsCache.get(cid);
    if (cached !== undefined) return cached;
    let total = 0;
    for (let i = 0; i < counts.length; i++) total += counts[i];
    const effective = total ? counts : FULL_COUNTS;
    if (!total) total = 104;
    let sumValues = 0;
    let pairReduction = 0;
    for (let rank = 0; rank < effective.length; rank++) {
      const count = effective[rank];
      sumValues += count * VALUES[rank];
      if (total > 1 && rank !== 1) pairReduction += 2 * VALUES[rank] * count * (count - 1) / (total * (total - 1));
    }
    const mean = sumValues / total;
    const stats: CountStats = { effective, total, mean, hiddenCol: 2 * mean - pairReduction };
    this.statsCache.set(cid, stats);
    return stats;
  }

  private expected(board: Board, originalCounts: Counts): number {
    const key = this.countsId(originalCounts) * BOARD_STRIDE + boardKey(board);
    const cached = this.expectedCache.get(key);
    if (cached !== undefined) return cached;
    const { effective, total, mean, hiddenCol } = this.countStats(originalCounts);
    const matching = (indices: readonly number[]): number => {
      let known = -1;
      let hidden = 0;
      for (let i = 0; i < indices.length; i++) {
        const rank = board[indices[i]];
        if (rank < 0) hidden++;
        else if (known < 0) known = rank;
        else if (rank !== known) return 0;
      }
      if (known >= 0) {
        let chance = 1;
        const base = effective[known];
        for (let offset = 0; offset < hidden; offset++) {
          chance *= total > offset ? Math.max(0, base - offset) / (total - offset) : 0;
        }
        return chance;
      }
      let probability = 0;
      for (let rank = 0; rank < RANKS.length; rank++) {
        let chance = 1;
        const base = effective[rank];
        for (let offset = 0; offset < hidden; offset++) {
          chance *= total > offset ? Math.max(0, base - offset) / (total - offset) : 0;
        }
        probability += chance;
      }
      return probability;
    };
    let score = 0;
    for (let column = 0; column < 3; column++) {
      const top = board[column];
      const bottom = board[column + 3];
      if (top >= 0 && bottom >= 0) score += top === bottom && top !== 1 ? 0 : VALUES[top] + VALUES[bottom];
      else if (top >= 0 || bottom >= 0) {
        const rank = top >= 0 ? top : bottom;
        score += VALUES[rank] + mean - (rank !== 1 ? 2 * VALUES[rank] * effective[rank] / total : 0);
      } else {
        score += hiddenCol;
      }
    }
    // A block replaces two zero-point pairs with -20; twos earn the same extra -20.
    score -= 20 * (matching(BLOCK_LEFT) + matching(BLOCK_RIGHT) - matching(BLOCK_ALL));
    this.expectedCache.set(key, score);
    return score;
  }

  private penalty(score: number, counts: Counts): number {
    const key = `${score}|${this.countsId(counts)}`;
    const cached = this.penaltyCache.get(key);
    if (cached !== undefined) return cached;
    let safe = 1;
    const drawChances = this.chances(counts);
    this.boards.forEach((board, seat) => {
      if (seat === this.seat) return;
      // Give each opponent their final deck draw and best scoring replacement.
      let hiddenCount = 0;
      for (let i = 0; i < 6; i++) if (board[i] < 0) hiddenCount++;
      const spread = 5 * Math.sqrt(hiddenCount);
      let risk = 0;
      for (const [rank, chance] of drawChances) {
        const after = this.afterDraw(counts, rank);
        let best = this.expected(board, after);
        for (let i = 0; i < 6; i++) {
          const candidate = this.expected(this.replace(board, i, rank), after);
          if (candidate < best) best = candidate;
        }
        risk += chance * (spread ? Math.max(0, Math.min(1, 0.5 + (score - best) / (2 * spread))) : Number(best <= score));
      }
      safe *= 1 - risk;
    });
    const result = 10 * (1 - safe);
    this.penaltyCache.set(key, result);
    return result;
  }

  private value(board: Board, counts: Counts): number {
    const key = this.countsId(counts) * BOARD_STRIDE + boardKey(board);
    const cached = this.valueCache.get(key);
    if (cached !== undefined) return cached;
    const score = this.expected(board, counts);
    let result = score;
    if (!this.final && !board.includes(-1)) result += this.penalty(score, counts);
    else if (!this.final) {
      // One more draw values live pairs/blocks and the option to keep improving.
      let future = 0;
      for (const [rank, chance] of this.chances(counts)) {
        const after = this.afterDraw(counts, rank);
        let best = this.expected(board, after);
        for (let i = 0; i < 6; i++) {
          const candidate = this.expected(this.replace(board, i, rank), after);
          if (candidate < best) best = candidate;
        }
        future += chance * best;
      }
      result += this.continuation * (future - score);
    }
    if (this.chaseBlocks && !this.final) {
      const progress = this.blockProgress(board, counts);
      // Sunny's Easter egg: block progress outweighs any ordinary score gain.
      result -= 100 * progress;
      if (!board.includes(-1) && progress >= 2 && progress < 4) result += 1000; // Keep chasing a possible block.
    }
    this.valueCache.set(key, result);
    return result;
  }

  private blockProgress(board: Board, counts: Counts): number {
    let progress = 0;
    for (const start of [0, 1]) {
      const block = [start, start + 1, start + 3, start + 4].map(index => board[index]);
      for (const rank of new Set(block.filter(rank => rank >= 0))) {
        const matches = block.filter(current => current === rank).length;
        if (matches + counts[rank] >= 4) progress = Math.max(progress, matches);
      }
    }
    return progress;
  }

  private discardCost(rank: number, counts: Counts): number {
    const key = this.countsId(counts) * 16 + rank;
    const cached = this.discardCostCache.get(key);
    if (cached !== undefined) return cached;
    const board = this.nextBoard;
    if (!board) return 0; // The hole ends before anyone can use this discard.
    const before = this.expected(board, counts);
    let benefit = 0;
    for (let index = 0; index < 6; index++) {
      const opposite = (index + 3) % 6;
      if (board[index] !== rank && (board[opposite] === rank || board[index] >= 0)) {
        // Include the full 2x2 bonus, paired twos, visible high-card upgrades, and any lost pair/block.
        benefit = Math.max(benefit, before - this.expected(this.replace(board, index, rank), counts));
      }
    }
    this.discardCostCache.set(key, benefit);
    return benefit;
  }

  choose(rank: number, counts: Counts = this.counts, mustUse = false): [number, number] {
    const board = this.boards[this.seat];
    let bestIndex = -1;
    let bestValue = this.value(board, counts) + this.discardCost(rank, counts);
    // A face-down outgoing card has only a public-information distribution.
    const hiddenCost = this.chances(counts).reduce((sum, [hiddenRank, chance]) => sum + chance * this.discardCost(hiddenRank, counts), 0);
    const indices = board.map((_, i) => i).sort((a, b) => Number(board[a] >= 0) - Number(board[b] >= 0) || a - b);
    for (const index of indices) {
      const cost = board[index] < 0 ? hiddenCost : this.discardCost(board[index], counts);
      const value = this.value(this.replace(board, index, rank), counts) + cost;
      if (value < bestValue - 1e-9 || (mustUse && bestIndex < 0)) {
        bestIndex = index;
        bestValue = value;
      }
    }
    return [bestIndex, bestValue];
  }

  source(game: Game): DrawSource {
    if (!game.discard.length) return "deck";
    if (!game.deck.length) return "discard";
    const [index, discardValue] = this.choose(RANKS.indexOf(game.discard[game.discard.length - 1].rank));
    if (index < 0) return "deck"; // Avoid repeatedly swapping identical safe discards.
    let deckValue = 0;
    for (const [rank, chance] of this.chances(this.counts)) deckValue += chance * this.choose(rank, this.afterDraw(this.counts, rank))[1];
    return discardValue < deckValue - 1e-9 ? "discard" : "deck";
  }
}
