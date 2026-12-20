import { RANKS, SUITS, cardValue, type GolfCard, type GridCard } from "./cards";
import { BotPolicy } from "./bots";
export { RANKS, SUITS, cardValue, type Rank, type Suit, type GolfCard, type GridCard } from "./cards";
export type DrawSource = "deck" | "discard";
export interface Player { cards: GridCard[]; score: number }
export interface CompletedHole {
  hole: number;
  wentOut: number | null;
  players: {
    cards: GolfCard[]; score: number; penalty?: number;
    name?: string; isBot?: boolean; icon?: string;
  }[];
}
export interface Game {
  id: string;
  players: Player[];
  deck: GolfCard[];
  discard: GolfCard[];
  drawn: { card: GolfCard; source: DrawSource } | null;
  hole: number;
  starter: number;
  turn: number;
  phase: "opening" | "draw" | "replace" | "round-over" | "game-over";
  finalTurns: number[] | null;
  wentOut?: number | null;
  history: number[][];
  holeRecords?: CompletedHole[];
}

export function shuffle<T>(cards: readonly T[], random = Math.random): T[] {
  const result = [...cards];
  for (let i = result.length - 1; i > 0; i--) {
    const j = Math.floor(random() * (i + 1));
    [result[i], result[j]] = [result[j], result[i]];
  }
  return result;
}

function deal(id: string, count: number, hole: number, starter: number, scores: number[], history: number[][], holeRecords: CompletedHole[] = []): Game {
  const deck = shuffle([0, 1].flatMap(deckIndex => SUITS.flatMap(suit =>
    RANKS.map(rank => ({ id: `${deckIndex}-${rank}${suit}`, rank, suit }))
  )));
  const players = Array.from({ length: count }, (_, seat) => ({ cards: [] as GridCard[], score: scores[seat] ?? 0 }));
  for (let card = 0; card < 6; card++) {
    for (const player of players) player.cards.push({ card: deck.pop()!, faceUp: false });
  }
  return { id, players, deck, discard: [], drawn: null, hole, starter, turn: starter, phase: "opening", finalTurns: null, history, holeRecords };
}

export function createGame(count: number): Game {
  if (!Number.isInteger(count) || count < 2 || count > 6) throw new Error("Choose two to six players.");
  return deal(crypto.randomUUID(), count, 1, Math.floor(Math.random() * count), [], []);
}

export function canOpen(game: Game, index: number): boolean {
  const cards = game.players[0].cards;
  const open = cards.flatMap((card, i) => card.faceUp ? [i] : []);
  return game.phase === "opening" && !!cards[index] && !cards[index].faceUp && open.length < 2 &&
    open.every(i => Math.floor(i / 3) !== Math.floor(index / 3) && i % 3 !== index % 3);
}

export function openCard(game: Game, index: number): Game {
  if (!canOpen(game, index)) return game;
  return { ...game, players: game.players.map((player, seat) => seat ? player : {
    ...player, cards: player.cards.map((card, i) => i === index ? { ...card, faceUp: true } : card),
  }) };
}

export function openOpponents(game: Game): Game {
  if (game.phase !== "opening" || game.players[0].cards.filter(card => card.faceUp).length !== 2) return game;
  return { ...game, players: game.players.map((player, seat) => {
    if (!seat || player.cards.some(card => card.faceUp)) return player;
    const columns = shuffle([0, 1, 2]).slice(0, 2);
    const indices = [columns[0], columns[1] + 3];
    return { ...player, cards: player.cards.map((card, index) => ({ ...card, faceUp: indices.includes(index) })) };
  }) };
}

export function turnUpDeck(game: Game): Game {
  if (game.phase !== "opening" || game.discard.length || game.players.some(player => player.cards.filter(card => card.faceUp).length !== 2)) return game;
  return { ...game, deck: game.deck.slice(0, -1), discard: [game.deck[game.deck.length - 1]] };
}

export function startPlay(game: Game): Game {
  return game.phase === "opening" && game.discard.length ? { ...game, phase: "draw" } : game;
}

export function scoreGrid(cards: readonly GridCard[]): number {
  const rank = (i: number) => cards[i].card.rank;
  const column = (i: number) => rank(i) === rank(i + 3) && rank(i) !== "2"
    ? 0 : cardValue(rank(i)) + cardValue(rank(i + 3));
  // Overlapping 2×2 blocks share a column, so at most one block earns a bonus.
  for (const start of [0, 1]) {
    if ([start + 1, start + 3, start + 4].every(i => rank(i) === rank(start))) {
      return (rank(start) === "2" ? -28 : -20) + column(start === 0 ? 2 : 0);
    }
  }
  return column(0) + column(1) + column(2);
}

// Also recovers the current completed board from saves made before records existed.
export function completedHoleRecords(game: Game): CompletedHole[] {
  const records = game.holeRecords ?? [];
  if (!["round-over", "game-over"].includes(game.phase) || records.some(record => record.hole === game.hole)) return records;
  const scores = game.history.at(-1);
  if (!scores || scores.length !== game.players.length) return records;
  return [...records, {
    hole: game.hole, wentOut: game.wentOut !== undefined ? game.wentOut : (game.turn + 1) % game.players.length,
    players: game.players.map((player, seat) => ({
      cards: player.cards.map(cell => ({ ...cell.card })), score: scores[seat],
      penalty: scores[seat] > scoreGrid(player.cards) ? scores[seat] - scoreGrid(player.cards) : undefined,
    })),
  }];
}

export function drawCard(game: Game, source: DrawSource): Game {
  if (game.phase !== "draw" || !game[source].length) return game;
  const pile = game[source];
  return { ...game, [source]: pile.slice(0, -1), drawn: { card: pile[pile.length - 1], source }, phase: "replace" };
}

function finishTurn(game: Game): Game {
  let finalTurns = game.finalTurns;
  let wentOut = game.wentOut;
  if (finalTurns) finalTurns = finalTurns.filter(seat => seat !== game.turn);
  else if (game.players[game.turn].cards.every(card => card.faceUp)) {
    finalTurns = Array.from({ length: game.players.length - 1 }, (_, i) => (game.turn + 1 + i) % game.players.length);
    wentOut = game.turn;
  }
  if (finalTurns?.length === 0) {
    const scores = game.players.map(player => scoreGrid(player.cards));
    // The last final turn is immediately before the player who went out.
    const outSeat = wentOut !== undefined ? wentOut : (game.turn + 1) % game.players.length;
    if (outSeat !== null && scores.some((score, seat) => seat !== outSeat && score <= scores[outSeat])) scores[outSeat] += 10;
    const finished: Game = {
      ...game, drawn: null, finalTurns, wentOut: outSeat,
      phase: game.hole === 9 ? "game-over" : "round-over",
      history: [...game.history, scores],
      players: game.players.map((player, seat) => ({
        score: player.score + scores[seat], cards: player.cards.map(card => ({ ...card, faceUp: true, revealedAtEnd: !card.faceUp })),
      })),
    };
    return { ...finished, holeRecords: completedHoleRecords(finished) };
  }
  let deck = game.deck;
  let discard = game.discard;
  if (!deck.length && discard.length > 1) {
    deck = shuffle(discard.slice(0, -1));
    discard = discard.slice(-1);
  }
  return { ...game, deck, discard, drawn: null, finalTurns, ...(wentOut !== undefined ? { wentOut } : {}), phase: "draw", turn: (game.turn + 1) % game.players.length };
}

export function replaceCard(game: Game, index: number): Game {
  if (game.phase !== "replace" || !game.drawn || !game.players[game.turn].cards[index]) return game;
  const drawn = game.drawn.card;
  const old = game.players[game.turn].cards[index].card;
  return finishTurn({ ...game, discard: [...game.discard, old], players: game.players.map((player, seat) => seat !== game.turn ? player : {
    ...player, cards: player.cards.map((card, i) => i === index ? { card: drawn, faceUp: true } : card),
  }) });
}

export function discardDraw(game: Game): Game {
  if (game.phase !== "replace" || game.drawn?.source !== "deck") return game;
  return finishTurn({ ...game, discard: [...game.discard, game.drawn.card] });
}

export function nextHole(game: Game): Game {
  if (game.phase !== "round-over") return game;
  return deal(game.id, game.players.length, game.hole + 1, (game.starter + 1) % game.players.length,
    game.players.map(player => player.score), game.history, completedHoleRecords(game));
}

export function replacementIndex(game: Game, drawn: GolfCard, botName?: string): number {
  return new BotPolicy(game, botName).choose(RANKS.indexOf(drawn.rank), undefined, game.drawn?.source === "discard")[0];
}

export function botSource(game: Game, botName?: string): DrawSource {
  return new BotPolicy(game, botName).source(game);
}
