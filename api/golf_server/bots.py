"""Public-information bot policy, mirrored by web/src/game/bots.ts."""
from .cards import RANKS, card_value

VALUES = tuple(map(card_value, RANKS))
ALL_RANKS = tuple(range(len(RANKS)))
FULL_COUNTS = (8,) * len(RANKS)
BLOCK_LEFT = (0, 1, 3, 4)
BLOCK_RIGHT = (1, 2, 4, 5)
BLOCK_ALL = (0, 1, 2, 3, 4, 5)


class BotPolicy:
    def __init__(self, game, bot_name=None):
        self._expected_cache = {}
        self._penalty_cache = {}
        self._value_cache = {}
        self._discard_cost_cache = {}
        self._stats_cache = {}
        self._chances_cache = {}
        self._after_draw_cache = {}
        self.boards = [tuple(RANKS.index(cell["card"]["rank"]) if cell["faceUp"] else -1
                             for cell in player["cards"]) for player in game["players"]]
        self.seat = game["turn"]
        self.final = game["finalTurns"] is not None
        next_seat = (self.seat + 1) % len(self.boards)
        self.next_board = self.boards[next_seat] if not self.final or next_seat in game["finalTurns"] else None
        self.chase_blocks = bot_name == "Sunny"
        counts = [8] * len(RANKS)
        for board in self.boards:
            for rank in board:
                if rank >= 0:
                    counts[rank] -= 1
        for card in game["discard"] + ([game["drawn"]["card"]] if game["drawn"] else []):
            counts[RANKS.index(card["rank"])] -= 1
        self.counts = tuple(max(0, count) for count in counts)
        # Opponents close to going out reduce the value of planning another turn.
        self.continuation = min((min(1, board.count(-1) / 2) for seat, board in enumerate(self.boards)
                                 if seat != self.seat), default=0) * 0.75

    @staticmethod
    def replace(board, index, rank):
        return board[:index] + (rank,) + board[index + 1:]

    def _after_draw(self, counts, rank):
        key = (counts, rank)
        cached = self._after_draw_cache.get(key)
        if cached is not None:
            return cached
        current = counts[rank]
        after = counts if current == 0 else counts[:rank] + (current - 1,) + counts[rank + 1:]
        self._after_draw_cache[key] = after
        return after

    def chances(self, counts):
        cached = self._chances_cache.get(counts)
        if cached is not None:
            return cached
        total = sum(counts)
        result = [(rank, count / total) for rank, count in enumerate(counts) if count] if total else [
            (rank, 1 / len(RANKS)) for rank in ALL_RANKS]
        self._chances_cache[counts] = result
        return result

    def _count_stats(self, counts):
        cached = self._stats_cache.get(counts)
        if cached is not None:
            return cached
        total = sum(counts)
        if not total:
            effective, total = FULL_COUNTS, 104
        else:
            effective = counts
        mean = sum(count * value for count, value in zip(effective, VALUES)) / total
        pair_reduction = (
            sum(2 * VALUES[rank] * count * (count - 1) / (total * (total - 1))
                for rank, count in enumerate(effective) if rank != 1)
            if total > 1 else 0
        )
        stats = (effective, total, mean, 2 * mean - pair_reduction)
        self._stats_cache[counts] = stats
        return stats

    def expected(self, board, counts):
        key = (board, counts)
        cached = self._expected_cache.get(key)
        if cached is not None:
            return cached
        effective, total, mean, hidden_col = self._count_stats(counts)

        def matching(indices):
            known = -1
            hidden = 0
            for index in indices:
                rank = board[index]
                if rank < 0:
                    hidden += 1
                elif known < 0:
                    known = rank
                elif rank != known:
                    return 0
            if known >= 0:
                chance = 1
                base = effective[known]
                for offset in range(hidden):
                    chance *= max(0, base - offset) / (total - offset) if total > offset else 0
                return chance
            probability = 0
            for rank in ALL_RANKS:
                chance = 1
                base = effective[rank]
                for offset in range(hidden):
                    chance *= max(0, base - offset) / (total - offset) if total > offset else 0
                probability += chance
            return probability

        score = 0
        for column in range(3):
            top, bottom = board[column], board[column + 3]
            if top >= 0 and bottom >= 0:
                score += 0 if top == bottom and top != 1 else VALUES[top] + VALUES[bottom]
            elif top >= 0 or bottom >= 0:
                rank = top if top >= 0 else bottom
                score += VALUES[rank] + mean - (2 * VALUES[rank] * effective[rank] / total if rank != 1 else 0)
            else:
                score += hidden_col
        # A block replaces two zero-point pairs with -20; twos earn the same extra -20.
        result = score - 20 * (matching(BLOCK_LEFT) + matching(BLOCK_RIGHT) - matching(BLOCK_ALL))
        self._expected_cache[key] = result
        return result

    def penalty(self, score, counts):
        key = (score, counts)
        cached = self._penalty_cache.get(key)
        if cached is not None:
            return cached
        safe = 1
        for seat, board in enumerate(self.boards):
            if seat == self.seat:
                continue
            # Give each opponent their final deck draw and best scoring replacement.
            spread = 5 * board.count(-1) ** 0.5
            risk = 0
            for rank, chance in self.chances(counts):
                after = self._after_draw(counts, rank)
                best = min(self.expected(board, after), *(self.expected(self.replace(board, i, rank), after) for i in range(6)))
                risk += chance * (float(best <= score) if not spread else max(0, min(1, 0.5 + (score - best) / (2 * spread))))
            safe *= 1 - risk
        result = 10 * (1 - safe)
        self._penalty_cache[key] = result
        return result

    @staticmethod
    def block_progress(board, counts):
        progress = 0
        for start in (0, 1):
            block = [board[i] for i in (start, start + 1, start + 3, start + 4)]
            for rank in set(block) - {-1}:
                matches = block.count(rank)
                if matches + counts[rank] >= 4:
                    progress = max(progress, matches)
        return progress

    def value(self, board, counts):
        key = (board, counts)
        cached = self._value_cache.get(key)
        if cached is not None:
            return cached
        score = self.expected(board, counts)
        if self.final:
            self._value_cache[key] = score
            return score
        if -1 not in board:
            result = score + self.penalty(score, counts)
        else:
            # One more draw values live pairs/blocks and the option to keep improving.
            future = 0
            for rank, chance in self.chances(counts):
                after = self._after_draw(counts, rank)
                best = min(self.expected(board, after), *(self.expected(self.replace(board, i, rank), after) for i in range(6)))
                future += chance * best
            result = score + self.continuation * (future - score)
        if self.chase_blocks:
            progress = self.block_progress(board, counts)
            # Sunny's Easter egg: block progress outweighs any ordinary score gain.
            result -= 100 * progress
            if -1 not in board and 2 <= progress < 4:
                result += 1000  # Keep playing while a block is still possible.
        self._value_cache[key] = result
        return result

    def discard_cost(self, rank, counts):
        """Point reduction an obvious replacement gives the next player."""
        key = (rank, counts)
        cached = self._discard_cost_cache.get(key)
        if cached is not None:
            return cached
        board = self.next_board
        if board is None:
            return 0  # The hole ends before anyone can use this discard.
        before = self.expected(board, counts)
        benefit = 0
        for index in range(6):
            opposite = (index + 3) % 6
            if board[index] != rank and (board[opposite] == rank or board[index] >= 0):
                # Expected scoring includes the full 2x2 bonus, paired twos,
                # visible high-card upgrades, and any pair/block lost by replacing.
                benefit = max(benefit, before - self.expected(self.replace(board, index, rank), counts))
        self._discard_cost_cache[key] = benefit
        return benefit

    def choose(self, rank, counts=None, must_use=False):
        counts = self.counts if counts is None else counts
        board = self.boards[self.seat]
        best_index, best_value = -1, self.value(board, counts) + self.discard_cost(rank, counts)
        # A face-down outgoing card has only a public-information distribution.
        hidden_cost = sum(chance * self.discard_cost(hidden_rank, counts) for hidden_rank, chance in self.chances(counts))
        for index in sorted(range(6), key=lambda i: (board[i] >= 0, i)):
            cost = hidden_cost if board[index] < 0 else self.discard_cost(board[index], counts)
            value = self.value(self.replace(board, index, rank), counts) + cost
            if value < best_value - 1e-9 or (must_use and best_index < 0):
                best_index, best_value = index, value
        return best_index, best_value

    def source(self, game):
        if not game["discard"]:
            return "deck"
        if not game["deck"]:
            return "discard"
        index, discard_value = self.choose(RANKS.index(game["discard"][-1]["rank"]))
        if index < 0:
            return "deck"  # Avoid repeatedly swapping identical safe discards.
        deck_value = 0
        for rank, chance in self.chances(self.counts):
            deck_value += chance * self.choose(rank, self._after_draw(self.counts, rank))[1]
        return "discard" if discard_value < deck_value - 1e-9 else "deck"
