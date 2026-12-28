import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base
from app.services.users import get_balance, register


def test_registration_gives_bonus_once(tmp_path, monkeypatch):
    # independent of WELCOME_POINTS in .env
    monkeypatch.setattr("app.services.users.WELCOME_POINTS", 100)

    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine)
        assert await get_balance(Session, 1) is None
        assert await register(Session, 1, "abebe") is True
        assert await register(Session, 1, "abebe") is False
        assert await get_balance(Session, 1) == 100
        await engine.dispose()

    asyncio.run(run())
