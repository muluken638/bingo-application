from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import DATABASE_URL
from app.db.models import Base

engine = create_async_engine(DATABASE_URL)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def init_db(bind=None) -> None:
    async with (bind or engine).begin() as conn:
        # An old database has no wallets, so every balance would look empty.
        if await conn.run_sync(lambda c: inspect(c).has_table("ledger")):
            raise RuntimeError("Old database found. Set DATABASE_URL in .env to a new file.")
        await conn.run_sync(Base.metadata.create_all)
