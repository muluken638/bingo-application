"""Scheduled Super Bingo games. Tickets are stored, so games survive a restart."""
import asyncio
import time
from datetime import datetime, timezone

from sqlalchemy import select, update

from app import config
from app.db.models import Round, SuperGame, SuperTicket, User, WalletLedger
from app.game.room import Room, secrets
from app.services.ledger import post_entry

KEEP_RESULT_SECONDS = 600


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SuperRoom(Room):
    def __init__(self, Session, game: SuperGame, seed: str):
        super().__init__(Session, game.price)
        self.id, self.seed, self.status, self.lines = game.round_id, seed, "waiting", game.lines
        self.fixed, self.min_tickets = game.prize, game.min_tickets
        self.starts_at = game.starts_at.replace(tzinfo=timezone.utc).timestamp()

    @property
    def prize(self):
        return self.fixed or super().prize

    async def join(self, telegram_id, name, cards):
        if time.time() >= self.starts_at or self.status != "waiting":
            return "Ticket sales are closed."
        return await super().join(telegram_id, name, cards)

    def maybe_start(self):
        pass  # starts on schedule, not when players arrive

    async def bought(self, s, user, cards):
        s.add_all(SuperTicket(game_id=self.id, card_no=n, user_id=user.id) for n in cards)

    async def closing(self, s):
        (await s.get(SuperGame, self.id)).status = "finished"

    async def load(self):
        async with self.Session() as s:
            rows = await s.execute(
                select(SuperTicket.card_no, User.telegram_id, User.full_name)
                .join(User, User.id == SuperTicket.user_id).where(SuperTicket.game_id == self.id))
            for card, telegram_id, name in rows:
                self.taken[card], self.names[telegram_id] = telegram_id, name or "Player"

    async def refund(self):
        """Cancel and return every ticket price, at most once."""
        async with self.Session.begin() as s:
            done = await s.execute(update(SuperGame).where(
                SuperGame.round_id == self.id, SuperGame.status == "scheduled")
                .values(status="cancelled"))
            if done.rowcount != 1:
                return
            joins = await s.scalars(select(WalletLedger)
                                    .where(WalletLedger.reference_id.like(f"join:{self.id}:%")))
            for e in joins.all():
                await post_entry(s, e.user_id, -e.delta, "ADJUSTMENT", f"refund:{e.reference_id}")
            (await s.get(Round, self.id)).status = "cancelled"
        self.status = "cancelled"

    async def run(self):
        await asyncio.sleep(max(0, self.starts_at - time.time()))
        async with self.lock:
            if len(self.taken) < self.min_tickets:
                return await self.refund()
            self.status = "running"
        await self.draw()


class SuperManager:
    def __init__(self, Session):
        self.Session, self.rooms = Session, {}

    async def load(self):
        async with self.Session() as s:
            games = (await s.scalars(select(SuperGame).where(SuperGame.status == "scheduled"))).all()
        for game in games:
            await self.add(game)

    async def add(self, game: SuperGame):
        async with self.Session() as s:
            seed = (await s.get(Round, game.round_id)).seed
        room = SuperRoom(self.Session, game, seed)
        await room.load()
        self.rooms[room.id] = room
        room.task = asyncio.create_task(self._play(room))

    async def _play(self, room):
        await room.run()
        await asyncio.sleep(KEEP_RESULT_SECONDS)
        self.rooms.pop(room.id, None)

    async def create(self, starts_at: datetime, price: int, prize: int | None,
                     lines: int, min_tickets: int, admin: str) -> int:
        """starts_at is naive UTC."""
        if starts_at <= utcnow():
            raise ValueError("The start time must be in the future.")
        async with self.Session.begin() as s:
            row = Round(seed=secrets.token_hex(16))
            s.add(row)
            await s.flush()
            game = SuperGame(round_id=row.id, starts_at=starts_at, price=price, prize=prize,
                             lines=lines, min_tickets=min_tickets, created_by=admin)
            s.add(game)
        await self.add(game)
        return game.round_id

    async def cancel(self, game_id: int):
        room = self.rooms.get(game_id)
        if not room:
            raise ValueError("No such scheduled game.")
        async with room.lock:
            if room.status != "waiting" or time.time() >= room.starts_at:
                raise ValueError("This game can no longer be cancelled.")
            room.task.cancel()
            await room.refund()
        self.rooms.pop(game_id, None)

    def listing(self) -> list[dict]:
        return [{"id": r.id, "starts_at": r.starts_at, "price": r.stake, "prize": r.prize,
                 "guaranteed": bool(r.fixed), "lines": r.lines, "sold": len(r.taken),
                 "status": r.status}
                for r in sorted(self.rooms.values(), key=lambda r: r.starts_at)
                if r.status != "cancelled"]
