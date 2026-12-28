"""Super admin actions that change money or wipe history."""
import sqlite3
from datetime import datetime

from sqlalchemy import delete, select, update

from app.db.models import (BalanceAdjustment, DepositHolder, DepositRequest, Payment, Referral,
                           Round, RoundResult, SuperGame, SuperTicket, User, Wallet,
                           WalletLedger, WithdrawHolder)
from app.services.ledger import post_entry


async def adjust_balance(Session, user_id: int, delta: int, reason: str, admin: str):
    """Add (or, if negative, remove) money, with a permanent note of who and why."""
    async with Session.begin() as s:
        if not await s.get(User, user_id):
            raise LookupError("No such user.")
        note = BalanceAdjustment(user_id=user_id, delta=delta, reason=reason, admin=admin)
        s.add(note)
        await s.flush()
        await post_entry(s, user_id, delta, "ADJUSTMENT", f"admin:{note.id}:{user_id}")


def backup(path: str) -> str:
    target = f"{path}.backup-{datetime.now():%Y%m%d-%H%M%S-%f}"
    source, copy = sqlite3.connect(path), sqlite3.connect(target)
    with copy:
        source.backup(copy)
    source.close()
    copy.close()
    return target


async def reset_all(Session) -> str:
    """Delete every transaction and game and zero all balances. Returns the backup path.

    Users, invitations, payment accounts and providers are kept.
    """
    engine = Session.kw["bind"]
    if not engine.url.drivername.startswith("sqlite"):
        raise ValueError("Reset is supported for SQLite only.")
    async with Session() as s:
        if await s.scalar(select(SuperGame.round_id).where(SuperGame.status == "scheduled")):
            raise ValueError("Cancel the scheduled Super Bingo games first.")
    saved = backup(engine.url.database)
    async with engine.begin() as conn:
        for model in (DepositHolder, WithdrawHolder, DepositRequest, Payment, SuperTicket,
                      SuperGame, RoundResult, Round, BalanceAdjustment):
            await conn.execute(delete(model))
        await conn.execute(update(Referral).values(commission=None, paid_at=None))
        await conn.execute(update(Wallet).values(balance=0))
        # The ledger refuses DELETE, so it is rebuilt (with its triggers).
        await conn.run_sync(WalletLedger.__table__.drop)
        await conn.run_sync(WalletLedger.__table__.create)
    return saved
