import hashlib
import random
import secrets

FREE = 0


def new_card(rng=None) -> list[list[int]]:
    """5x5 card as rows; columns are B 1-15, I 16-30, N, G, O 61-75."""
    rng = rng or secrets.SystemRandom()
    cols = [rng.sample(range(i * 15 + 1, i * 15 + 16), 5) for i in range(5)]
    rows = [list(row) for row in zip(*cols)]
    rows[2][2] = FREE
    return rows


def card_for(number: int) -> list[list[int]]:
    """A numbered card always has the same layout, so players can preview it."""
    return new_card(random.Random(f"card:{number}"))


def draw_order(seed: str) -> list[int]:
    """Anyone holding the seed can reproduce this order."""
    return sorted(range(1, 76), key=lambda n: hashlib.sha256(f"{seed}:{n}".encode()).digest())


def has_line(card: list[list[int]], drawn: set[int]) -> bool:
    marked = drawn | {FREE}
    lines = card + [list(c) for c in zip(*card)]
    lines.append([card[i][i] for i in range(5)])
    lines.append([card[i][4 - i] for i in range(5)])
    return any(all(n in marked for n in line) for line in lines)


def is_winner(card: list[list[int]], drawn: set[int], need: int) -> bool:
    """need=1: any line. Otherwise count lines plus four corners (13 means full house)."""
    if need == 1:
        return has_line(card, drawn)
    marked = drawn | {FREE}
    lines = card + [list(c) for c in zip(*card)]
    lines.append([card[i][i] for i in range(5)])
    lines.append([card[i][4 - i] for i in range(5)])
    lines.append([card[0][0], card[0][4], card[4][0], card[4][4]])
    return sum(all(n in marked for n in line) for line in lines) >= need
