import asyncio
from pathlib import Path
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import config
from app.api import admin
from app.db.models import DepositRequest, WalletLedger
from app.db.session import init_db
from app.game import logic
from app.game.room import Room
from app.game.superbingo import SuperManager, utcnow
from app.services import admin_tools, holders, users, wallet
from app.services.ledger import InsufficientFunds
from app.services.users import get_balance, register

DepositError = wallet.DepositError


def run(tmp_path, scenario):
    """Fresh database with two registered users (telegram ids 1 and 2)."""
    async def main():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
        await init_db(engine)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        for uid in (1, 2):
            await register(Session, uid, f"u{uid}")
            await wallet.save_profile(Session, uid, f"User {uid}", f"09000000{uid:02}")
        try:
            await scenario(Session)
        finally:
            await engine.dispose()
    asyncio.run(main())


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(users, "WELCOME_POINTS", 100)
    for name, value in {"PAYMENT_PROVIDERS": ["Telebirr"], "MIN_DEPOSIT": 10,
                        "MAX_DEPOSIT": 10000, "MAX_PENDING_DEPOSITS": 3,
                        "ENTRY_POINTS": 10, "MIN_PLAYERS": 2,
                        "HOUSE_PERCENT": 20,
                        "CARD_COUNT": 799, "MAX_CARDS": 10, "TWO_LINE_STAKES": [5]}.items():
        monkeypatch.setattr(config, name, value)


async def count(Session, model, *where):
    async with Session() as s:
        return await s.scalar(select(func.count()).select_from(model).where(*where))


def submit(Session, uid=1, ref="CAB1234567", amount=100, provider="Telebirr"):
    return wallet.submit_deposit(Session, uid, provider, amount, ref)


def test_pending_does_not_credit(tmp_path):
    async def scenario(Session):
        assert await submit(Session) == 1
        assert await get_balance(Session, 1) == 100
        assert await count(Session, WalletLedger, WalletLedger.entry_type == "DEPOSIT_APPROVAL") == 0
    run(tmp_path, scenario)


def test_duplicate_tx_ref_is_blocked_across_users_and_spellings(tmp_path):
    async def scenario(Session):
        await submit(Session)
        for uid, ref, provider in [(1, "CAB1234567", "Telebirr"), (2, " cab-123 4567 ", " telebirr ")]:
            with pytest.raises(DepositError, match="already submitted"):
                await submit(Session, uid, ref, provider=provider)
        assert await count(Session, DepositRequest) == 1
    run(tmp_path, scenario)


def test_approval_credits_verified_amount_and_audits(tmp_path):
    async def scenario(Session):
        ticket = await submit(Session, amount=500)
        result = await wallet.approve_deposit(Session, ticket, "sara", 100)
        assert (result["claimed_amount"], result["verified_amount"]) == (500, 100)
        assert await get_balance(Session, 1) == 200
        async with Session() as s:
            d = await s.get(DepositRequest, ticket)
            assert d.status == "APPROVED" and d.reviewed_by == "sara" and d.reviewed_at
            assert await s.scalar(select(func.sum(WalletLedger.delta))
                                  .where(WalletLedger.user_id == d.user_id)) == 200
    run(tmp_path, scenario)


def test_concurrent_double_approval_credits_once(tmp_path):
    async def scenario(Session):
        ticket = await submit(Session)
        results = await asyncio.gather(
            *[wallet.approve_deposit(Session, ticket, f"a{i}", 100) for i in range(8)],
            return_exceptions=True)
        assert sum(isinstance(r, dict) for r in results) == 1
        assert sum(isinstance(r, DepositError) for r in results) == 7
        assert await get_balance(Session, 1) == 200
        assert await count(Session, WalletLedger,
                           WalletLedger.reference_id == f"deposit:{ticket}") == 1
    run(tmp_path, scenario)


def test_rejection_is_final_and_keeps_tx_ref_used(tmp_path):
    async def scenario(Session):
        ticket = await submit(Session)
        with pytest.raises(DepositError, match="reason"):
            await wallet.reject_deposit(Session, ticket, "sara", "  ")
        await wallet.reject_deposit(Session, ticket, "sara", "Not in statement")
        with pytest.raises(DepositError, match="Already rejected"):
            await wallet.approve_deposit(Session, ticket, "sara", 100)
        with pytest.raises(DepositError, match="already submitted"):
            await submit(Session)
        assert await get_balance(Session, 1) == 100
    run(tmp_path, scenario)


def test_failed_credit_rolls_back_the_approval(tmp_path, monkeypatch):
    async def scenario(Session):
        ticket = await submit(Session)

        async def boom(*args):
            raise RuntimeError("disk full")
        monkeypatch.setattr(wallet, "post_entry", boom)
        with pytest.raises(RuntimeError):
            await wallet.approve_deposit(Session, ticket, "sara", 100)
        async with Session() as s:
            assert (await s.get(DepositRequest, ticket)).status == "PENDING"
    run(tmp_path, scenario)


def test_input_limits(tmp_path):
    async def scenario(Session):
        for bad in [dict(amount=5), dict(ref="abc"), dict(provider="Other")]:
            with pytest.raises(DepositError):
                await submit(Session, **bad)
        for i in range(3):
            await submit(Session, ref=f"REF00000{i}")
        with pytest.raises(DepositError, match="too many"):
            await submit(Session, ref="REF000009")
    run(tmp_path, scenario)


def test_ledger_is_append_only(tmp_path):
    async def scenario(Session):
        for sql in ("UPDATE wallet_ledger SET delta = 9999", "DELETE FROM wallet_ledger"):
            with pytest.raises(DBAPIError, match="append-only"):
                async with Session.begin() as s:
                    await s.execute(text(sql))
    run(tmp_path, scenario)


def test_withdraw_cannot_overdraw_and_refunds_once(tmp_path):
    async def scenario(Session):
        results = await asyncio.gather(*[wallet.withdraw(Session, 1, 80) for _ in range(2)])
        assert sorted(results, key=str) == [None, "Not enough balance."]
        assert await get_balance(Session, 1) == 20
        assert await wallet.decide(Session, 1, False) is True
        assert await wallet.decide(Session, 1, False) is False
        assert await get_balance(Session, 1) == 100
    run(tmp_path, scenario)


def test_game_spend_and_restart_refund(tmp_path):
    async def scenario(Session):
        room = Room(Session, 10)
        assert await room.join(1, "a", [1]) is None
        assert await get_balance(Session, 1) == 90
        await Room(Session, 10).recover()
        await Room(Session, 10).recover()
        assert await get_balance(Session, 1) == 100
    run(tmp_path, scenario)


def test_admin_api_auth_roles_and_status_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_USER", "boss")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "s3cret-pass")
    monkeypatch.setattr(config, "REVIEWERS", {"sara": "other-pass"})
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/api.db")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(admin, "Session", Session)

    async def seed():
        await init_db(engine)
        await register(Session, 1, "a")
        await wallet.save_profile(Session, 1, "A", "0911111111")
        await submit(Session)
        await engine.dispose()
    asyncio.run(seed())

    app = FastAPI()
    app.include_router(admin.router)
    app.state.bot = None
    sara, header, body = ("sara", "other-pass"), {"X-Admin": "1"}, {"verified_amount": 100}
    url = "/admin/deposits/1/approve"
    with TestClient(app) as http:
        assert http.get("/admin/data").status_code == 401
        assert http.post(url, json=body, headers=header, auth=("sara", "no")).status_code == 401
        assert http.post(url, json=body, auth=sara).status_code == 403  # no X-Admin
        assert http.post("/admin/users/1/block", headers=header, auth=sara).status_code == 403
        assert http.get("/admin/data", auth=sara).json()["users"] == []
        assert http.post(url, json=body, headers=header, auth=sara).status_code == 200
        assert http.post(url, json=body, headers=header,
                         auth=("boss", "s3cret-pass")).status_code == 409
        data = http.get("/admin/data", auth=("boss", "s3cret-pass")).json()
        assert data["deposits"][0]["reviewed_by"] == "sara"
        assert data["users"][0]["balance"] == 200


def test_cards_prize_fee_and_stats(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        room = Room(Session, 5)
        assert await room.join(1, "a", [7, 799]) is None
        assert "already taken" in await room.join(2, "b", [7])
        assert "from 1 to 799" in await room.join(2, "b", [800])
        assert await room.join(1, "a", [8]) is None  # buy more in the same round
        assert await room.join(2, "b", [9]) is None
        room.task.cancel()
        assert (room.pot, room.prize) == (20, 16)
        await room.finish([7])
        assert (await get_balance(Session, 1), await get_balance(Session, 2)) == (101, 95)
        s = await admin.stats()
        assert s["total_profit"] == 4 and s["winners"][0]["won"] == 16
    run(tmp_path, scenario)


def test_restart_refunds_every_purchase(tmp_path):
    async def scenario(Session):
        room = Room(Session, 5)
        await room.join(1, "a", [1])
        await room.join(1, "a", [2])
        await Room(Session, 5).recover()
        assert await get_balance(Session, 1) == 100
    run(tmp_path, scenario)


def test_report_filters_by_phone_type_and_status(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        await wallet.approve_deposit(Session, await submit(Session), "sara", 100)
        await submit(Session, uid=2, ref="ZZZ999999")
        await wallet.withdraw(Session, 1, 50)
        full = await admin.report()
        assert full["users"] == 2 and full["count"] == 3
        assert full["totals"]["deposit_approved"] == {"count": 1, "amount": 100}
        one = await admin.report(phone="0900000001", kind="withdraw", status="pending")
        assert [t["amount"] for t in one["transactions"]] == [50]
        assert one["phones"][0]["deposited"] == 100
    run(tmp_path, scenario)


def test_referral_paid_once_on_first_approved_deposit(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        monkeypatch.setattr(config, "REFERRAL_PERCENT", 10)
        await register(Session, 3, "c", referrer=1)
        await register(Session, 3, "c", referrer=2)  # existing users cannot be re-referred
        await wallet.save_profile(Session, 3, "C", "0900000003")
        first = await submit(Session, uid=3, ref="FIRST0001", amount=500)
        second = await submit(Session, uid=3, ref="SECOND001", amount=500)
        assert await get_balance(Session, 1) == 100  # nothing until approval
        results = await asyncio.gather(wallet.approve_deposit(Session, first, "a", 500),
                                       wallet.approve_deposit(Session, second, "a", 500))
        assert sum(bool(r["referral"]) for r in results) == 1
        assert (await get_balance(Session, 1), await get_balance(Session, 2)) == (150, 100)
        report = await admin.report()
        assert (report["referred"], report["referral_paid"]) == (1, 50)
    run(tmp_path, scenario)


def test_two_pattern_rule():
    card = [[1, 16, 31, 46, 61], [2, 17, 32, 47, 62], [3, 18, 0, 48, 63],
            [4, 19, 34, 49, 64], [5, 20, 35, 50, 65]]
    top, corners = {1, 16, 31, 46, 61}, {1, 61, 5, 65}
    assert logic.is_winner(card, top, 1) and not logic.is_winner(card, top, 2)
    assert not logic.is_winner(card, corners, 1) and not logic.is_winner(card, corners, 2)
    assert logic.is_winner(card, top | corners, 2)
    assert not logic.is_winner(card, top | corners, 13)


def test_super_bingo_survives_restart_pays_once_and_refunds(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(config, "DRAW_SECONDS", 0)
        soon = utcnow() + timedelta(hours=1)
        manager = SuperManager(Session)
        game = await manager.create(soon, 30, 150, 13, 2, "admin")
        assert await manager.rooms[game].join(1, "a", [1]) is None
        assert await manager.rooms[game].join(2, "b", [2]) is None
        manager.rooms[game].task.cancel()
        await Room(Session, 5).recover()  # a restart must not refund scheduled tickets
        assert await get_balance(Session, 1) == 70
        restarted = SuperManager(Session)
        await restarted.load()
        room = restarted.rooms[game]
        room.task.cancel()
        room.starts_at = 0
        assert "closed" in await room.join(1, "a", [3])
        await room.run()
        assert room.status == "finished"
        assert await get_balance(Session, 1) + await get_balance(Session, 2) == 140 + 150

        other = await restarted.create(soon, 10, None, 13, 2, "admin")
        before = await get_balance(Session, 1)
        await restarted.rooms[other].join(1, "a", [9])
        await restarted.cancel(other)
        assert await get_balance(Session, 1) == before
    run(tmp_path, scenario)


def test_holders_decide_only_their_own_requests(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        for n, chat in ((1, 111), (2, 222)):
            await admin.holder_save(admin.Account(holder_name=f"H{n}", account_name="main",
                provider="telebirr", account_number=f"09110000{n}", telegram_chat_id=chat))
        a, b = await holders.ids_for_chat(Session, 111), await holders.ids_for_chat(Session, 222)
        with pytest.raises(DepositError, match="Choose the account"):
            await submit(Session)
        ticket = await wallet.submit_deposit(Session, 1, "Telebirr", 100, "OWN000001",
                                             holder_id=min(a))
        for wrong in (b, {None}, set()):
            with pytest.raises(DepositError, match="another account"):
                await wallet.approve_deposit(Session, ticket, "x", 100, wrong)
            with pytest.raises(DepositError, match="another account"):
                await wallet.reject_deposit(Session, ticket, "x", "no", wrong)
        assert await get_balance(Session, 1) == 100
        await wallet.approve_deposit(Session, ticket, "h1", 100, a)
        assert await wallet.withdraw(Session, 1, 60) is None  # goes to H1, who holds the money
        assert not await wallet.decide(Session, 1, True, b, "h2")
        assert not await wallet.decide(Session, 1, True, {None}, "boss")
        assert await wallet.decide(Session, 1, True, a, "h1")
        data = await admin.holder_list()
        assert [h["holding"] for h in data["holders"]] == [40, 0]
        rows = (await admin.report(account=min(a)))["transactions"]
        assert {t["reviewed_by"] for t in rows} == {"h1"} and len(rows) == 2
    run(tmp_path, scenario)


def test_providers_are_managed_in_the_database(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        with pytest.raises(DepositError, match="Unknown"):
            await submit(Session, provider="CBE Birr")
        await admin.provider_save(admin.ProviderIn(name="CBE Birr"))
        await admin.provider_save(admin.ProviderIn(name="cbe  birr"))  # same provider
        data = await admin.holder_list()
        assert data["providers"] == ["CBE Birr", "Telebirr"]
        await submit(Session, provider="cbe birr")
        await admin.provider_save(admin.ProviderIn(name="CBE Birr", active=False))
        with pytest.raises(DepositError, match="Unknown"):
            await submit(Session, ref="NEW000001", provider="CBE Birr")
    run(tmp_path, scenario)


def test_accounts_rotate_after_each_deposit(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        for n in (1, 2, 3):
            await admin.holder_save(admin.Account(holder_name=f"H{n}", provider="Telebirr",
                account_number=f"09110000{n}", telegram_chat_id=n * 111))

        async def shown(uid):
            async with Session() as s:
                return (await holders.next_account(s, uid, "Telebirr")).id

        seen = []
        for i in range(4):
            seen.append(await shown(1))
            assert await shown(1) == seen[-1]  # stays the same until a deposit is submitted
            await wallet.submit_deposit(Session, 1, "Telebirr", 100, f"ROT00000{i}",
                                        holder_id=seen[-1])
            await wallet.approve_deposit(Session, i + 1, "h", 100)
        assert seen == [1, 2, 3, 1]
        assert await shown(2) == 2  # a new user gets the longest-waiting account
    run(tmp_path, scenario)


def test_web_super_admin_can_decide_assigned_requests(tmp_path, monkeypatch):
    async def scenario(Session):
        monkeypatch.setattr(admin, "Session", Session)
        await admin.holder_save(admin.Account(holder_name="H", provider="Telebirr",
            account_number="091100001", telegram_chat_id=111))
        ticket = await wallet.submit_deposit(Session, 1, "Telebirr", 100, "WEB000001", holder_id=1)
        boss = admin.web_scope({"role": "admin"})
        await wallet.approve_deposit(Session, ticket, "boss", 100, boss)
        assert await get_balance(Session, 1) == 200
        await wallet.withdraw(Session, 1, 50)
        assert await get_balance(Session, 1) == 150  # held when requested
        assert await wallet.decide(Session, 1, True, boss, "boss")
        assert await get_balance(Session, 1) == 150  # not taken a second time
        assert (await admin.holder_list())["holders"][0]["holding"] == 50
    run(tmp_path, scenario)


def test_adjust_provider_changes_and_reset(tmp_path):
    async def scenario(Session):
        await admin_tools.adjust_balance(Session, 1, 50, "bonus", "boss")
        assert await get_balance(Session, 1) == 150
        with pytest.raises(InsufficientFunds):
            await admin_tools.adjust_balance(Session, 1, -500, "oops", "boss")
        await submit(Session)
        await holders.save_provider(Session, "CBE", True)
        await holders.rename_provider(Session, "Telebirr", "Tele Birr")
        with pytest.raises(DepositError, match="already submitted"):
            await submit(Session, provider="Tele Birr")
        await holders.delete_provider(Session, "Tele Birr")
        with pytest.raises(ValueError, match="last one"):
            await holders.delete_provider(Session, "CBE")
        saved = await admin_tools.reset_all(Session)
        assert (await get_balance(Session, 1), await get_balance(Session, 2)) == (0, 0)
        assert await count(Session, DepositRequest) == 0 == await count(Session, WalletLedger)
        assert Path(saved).exists()
        with pytest.raises(DBAPIError, match="append-only"):  # protection is back
            await admin_tools.adjust_balance(Session, 1, 5, "new", "boss")
            async with Session.begin() as s:
                await s.execute(text("DELETE FROM wallet_ledger"))
    run(tmp_path, scenario)
