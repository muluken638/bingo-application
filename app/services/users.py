from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import WELCOME_POINTS
from app.db.models import Referral, User, Wallet
from app.services.ledger import post_entry


async def register(Session, telegram_id: int, username: str | None,
                   referrer: int | None = None) -> bool:
    """Create the user, wallet and bonus. Returns False if already registered."""
    try:
        async with Session.begin() as session:
            user = User(telegram_id=telegram_id, username=username)
            session.add(user)
            await session.flush()
            session.add(Wallet(user_id=user.id, balance=0))
            await session.flush()
            # Only brand-new users can be referred, and never by themselves.
            if referrer and referrer != telegram_id:
                inviter = await session.scalar(select(User.id).where(User.telegram_id == referrer))
                if inviter:
                    session.add(Referral(user_id=user.id, referrer_id=inviter))
            if WELCOME_POINTS:
                await post_entry(session, user.id, WELCOME_POINTS, "ADJUSTMENT", f"welcome:{user.id}")
        return True
    except IntegrityError:
        return False


async def get_balance(Session, telegram_id: int) -> int | None:
    """Return the balance, or None if the user is not registered."""
    query = (select(Wallet.balance).join(User, User.id == Wallet.user_id)
             .where(User.telegram_id == telegram_id))
    async with Session() as session:
        return await session.scalar(query)
