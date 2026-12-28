"""The only code allowed to change a balance."""
from sqlalchemy import update

from app.db.models import Wallet, WalletLedger


class InsufficientFunds(Exception):
    pass


async def post_entry(session, user_id: int, delta: int, entry_type: str, reference_id: str) -> None:
    """Write one ledger row and move the balance, inside the caller's transaction.

    Raises IntegrityError for a repeated reference_id and InsufficientFunds for an
    overdraft. Let either one propagate out of `Session.begin()` to roll back.
    """
    session.add(WalletLedger(user_id=user_id, delta=delta, entry_type=entry_type,
                             reference_id=reference_id))
    await session.flush()
    # One conditional UPDATE, so concurrent spends cannot both pass a balance check.
    result = await session.execute(
        update(Wallet)
        .where(Wallet.user_id == user_id, Wallet.balance + delta >= 0)
        .values(balance=Wallet.balance + delta))
    if result.rowcount != 1:
        raise InsufficientFunds
