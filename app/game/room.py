import asyncio
import hashlib
import secrets
import time
from collections import Counter

from sqlalchemy import select

from app import config
from app.db.models import Round, RoundResult, SuperGame, User, WalletLedger
from app.game import logic
from app.services.ledger import InsufficientFunds, post_entry
from app.services.users import get_balance


class Room:
    """The live round for one stake. Run a single server process."""

    def __init__(self, Session, stake: int):
        self.Session, self.stake = Session, stake
        self.lock = asyncio.Lock()
        self.lines = 2 if stake in config.TWO_LINE_STAKES else 1
        self.reset()

    def reset(self):
        self.id, self.status, self.seed = None, "idle", ""
        self.taken, self.names = {}, {}  # card number -> telegram_id, telegram_id -> name
        self.drawn, self.winners = [], []
        self.starts_at, self.next_at, self.task = 0, 0, None

    @property
    def pot(self):
        return len(self.taken) * self.stake

    @property
    def prize(self):
        return self.pot * (100 - config.HOUSE_PERCENT) // 100

    async def recover(self):
        """Refund rounds that a restart interrupted (all stakes)."""
        async with self.Session.begin() as s:
            scheduled = select(SuperGame.round_id)  # these keep their tickets
            for r in (await s.scalars(select(Round).where(
                    Round.status == "waiting", Round.id.not_in(scheduled)))).all():
                joins = await s.scalars(select(WalletLedger)
                                        .where(WalletLedger.reference_id.like(f"join:{r.id}:%")))
                for e in joins.all():
                    await post_entry(s, e.user_id, -e.delta, "ADJUSTMENT",
                                     f"refund:{e.reference_id}")
                r.status = "cancelled"

    async def join(self, telegram_id: int, name: str, cards: list[int]) -> str | None:
        """Buy numbered cards. All or nothing. Returns an error message or None."""
        async with self.lock:
            if self.status in ("running", "finished"):
                return "A round is in progress. Join the next one."
            cards = sorted(set(cards))
            if not cards or cards[0] < 1 or cards[-1] > config.CARD_COUNT:
                return f"Choose card numbers from 1 to {config.CARD_COUNT}."
            if sum(t == telegram_id for t in self.taken.values()) + len(cards) > config.MAX_CARDS:
                return f"You can hold up to {config.MAX_CARDS} cards."
            if sold := [n for n in cards if n in self.taken]:
                return f"Card {sold[0]} is already taken."
            try:
                async with self.Session.begin() as s:
                    user = await s.scalar(select(User).where(User.telegram_id == telegram_id))
                    if user.blocked or not user.phone:
                        return "Account blocked." if user.blocked else "Send /start in the bot and share your phone."
                    if self.id is None:
                        row = Round(seed=secrets.token_hex(16))
                        s.add(row)
                        await s.flush()
                        round_id, seed = row.id, row.seed
                    else:
                        round_id, seed = self.id, self.seed
                    await post_entry(s, user.id, -self.stake * len(cards), "SPEND",
                                     f"join:{round_id}:{user.id}:{cards[0]}")
                    await self.bought(s, user, cards)
            except InsufficientFunds:
                return "Not enough balance."
            self.id, self.seed, self.status = round_id, seed, "waiting"
            self.taken.update(dict.fromkeys(cards, telegram_id))
            self.names[telegram_id] = name
            self.maybe_start()
            return None

    def maybe_start(self):
        if len(self.names) >= config.MIN_PLAYERS and not self.task:
            self.starts_at = time.time() + config.WAIT_SECONDS
            self.task = asyncio.create_task(self.run())

    async def bought(self, s, user, cards):
        """Hook: runs inside the purchase transaction."""

    async def closing(self, s):
        """Hook: runs inside the payout transaction."""

    async def run(self):
        await asyncio.sleep(config.WAIT_SECONDS)
        async with self.lock:
            self.status = "running"
        await self.draw()
        await asyncio.sleep(config.RESULT_SECONDS)
        async with self.lock:
            self.reset()

    async def draw(self):
        cards = {n: logic.card_for(n) for n in self.taken}
        for number in logic.draw_order(self.seed):
            await asyncio.sleep(config.DRAW_SECONDS)
            self.drawn.append(number)
            drawn = set(self.drawn)
            if winning := [n for n, card in cards.items() if logic.is_winner(card, drawn, self.lines)]:
                await self.finish(winning)
                break

    async def finish(self, winning: list[int]):
        """Split the prize between winning cards. Leftovers stay with the house."""
        share = self.prize // len(winning)
        payout = share * len(winning)
        owners = Counter(self.taken[n] for n in winning)
        async with self.Session.begin() as s:
            for telegram_id, count in owners.items():
                user_id = await s.scalar(select(User.id).where(User.telegram_id == telegram_id))
                await post_entry(s, user_id, share * count, "ADJUSTMENT", f"win:{self.id}:{user_id}")
            (await s.get(Round, self.id)).status = "finished"
            await self.closing(s)
            s.add(RoundResult(round_id=self.id, stake=self.stake, players=len(self.taken),
                              winners=len(winning), pot=self.pot, payout=payout,
                              fee=self.pot - payout))
        self.winners = [{"no": n, "name": self.names[self.taken[n]], "amount": share,
                         "card": logic.card_for(n)} for n in winning]
        self.status, self.next_at = "finished", time.time() + config.RESULT_SECONDS

    async def state(self, telegram_id: int) -> dict:
        return {
            "status": self.status, "round": self.id, "stake": self.stake,
            "balance": await get_balance(self.Session, telegram_id),
            "sold": len(self.taken), "players": len(self.names), "prize": self.prize,
            "taken": list(self.taken),
            "mine": [{"no": n, "card": logic.card_for(n)}
                     for n, t in self.taken.items() if t == telegram_id],
            "countdown": max(0, round(self.starts_at - time.time())),
            "next_in": max(0, round(self.next_at - time.time())),
            "drawn": self.drawn, "winners": self.winners,
            "min_players": config.MIN_PLAYERS, "max_cards": config.MAX_CARDS,
            "card_count": config.CARD_COUNT, "lines": self.lines, "house_percent": config.HOUSE_PERCENT,
            "seed_hash": hashlib.sha256(self.seed.encode()).hexdigest() if self.seed else "",
            "seed": self.seed if self.status == "finished" else "",
        }
