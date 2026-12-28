import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import config
from app.bot import notify
from app.db.models import DepositHolder, DepositRequest, Holder, Payment, Referral, Round, RoundResult, SuperGame, SuperTicket, User, WithdrawHolder, Wallet, WalletLedger
from app.db.session import Session
from app.services import admin_tools, holders, wallet
from app.services.ledger import InsufficientFunds
from app.services.gateway import normalize_provider

log = logging.getLogger(__name__)
WEAK = ("", "change-me")


def staff(request: Request, c: HTTPBasicCredentials = Depends(HTTPBasic())) -> dict:
    """Log in the admin or a deposit reviewer. Returns their name and role."""
    accounts = {name: (password, "reviewer") for name, password in config.REVIEWERS.items()}
    accounts[config.ADMIN_USER] = (config.ADMIN_PASSWORD, "admin")
    password, role = accounts.get(c.username, ("", None))
    local = request.url.hostname in ("localhost", "127.0.0.1")
    if config.ADMIN_PASSWORD in WEAK and not local:
        raise HTTPException(403, "Set a strong ADMIN_PASSWORD first")
    ok = secrets.compare_digest(c.password.encode(), password.encode())
    if not (role and ok):
        raise HTTPException(401, "Wrong login", {"WWW-Authenticate": "Basic"})
    if password in WEAK and not local:
        raise HTTPException(403, "This account needs a stronger password")
    return {"name": c.username, "role": role}


def web_scope(who: dict):
    """The super admin may decide anything; reviewers only requests with no account."""
    return None if who["role"] == "admin" else {None}


def admin_only(who: dict = Depends(staff)):
    if who["role"] != "admin":
        raise HTTPException(403, "Admins only")


router = APIRouter(prefix="/admin", dependencies=[Depends(staff)])


def rows(result):
    return [dict(r._mapping) for r in result]


@router.get("")
async def page():
    return FileResponse("webapp/admin.html")


EAT = timedelta(hours=3)  # Ethiopian time; the database stores UTC
DAYS = 14


@router.get("/stats", dependencies=[Depends(admin_only)])
async def stats():
    today = (datetime.now(timezone.utc) + EAT).date()
    days = {today - timedelta(n): {"deposits": 0, "withdrawals": 0, "profit": 0,
                                   "payout": 0, "rounds": 0} for n in range(DAYS)}
    since = datetime.combine(min(days), datetime.min.time()) - EAT
    d, p, r = DepositRequest, Payment, RoundResult

    def add(at, **values):
        day = days.get((at + EAT).date())
        if day:
            for key, value in values.items():
                day[key] += value

    async with Session() as s:
        for at, amount in await s.execute(select(d.reviewed_at, d.verified_amount)
                .where(d.status == "APPROVED", d.reviewed_at >= since)):
            add(at, deposits=amount)
        # Payments store only the request time, so withdrawals are dated by request.
        for at, amount in await s.execute(select(p.created_at, p.amount)
                .where(p.kind == "withdraw", p.status == "paid", p.created_at >= since)):
            add(at, withdrawals=amount)
        for at, fee, payout in await s.execute(
                select(r.created_at, r.fee, r.payout).where(r.created_at >= since)):
            add(at, profit=fee, payout=payout, rounds=1)

        async def pending(amount, *where):
            row = (await s.execute(select(func.count(), func.coalesce(func.sum(amount), 0))
                                   .where(*where))).one()
            return {"count": row[0], "amount": row[1]}

        winners = await s.execute(
            select(r.round_id, r.created_at, User.full_name, User.phone, r.stake, r.pot,
                   WalletLedger.delta, r.fee)
            .join(WalletLedger, WalletLedger.reference_id.like(
                "win:" + func.cast(r.round_id, WalletLedger.reference_id.type) + ":%"))
            .join(User, User.id == WalletLedger.user_id)
            .order_by(r.round_id.desc()).limit(1000))
        return {
            "percent": config.HOUSE_PERCENT,
            "days": [{"date": str(day), **days[day]} for day in sorted(days)],
            "total_profit": await s.scalar(select(func.coalesce(func.sum(r.fee), 0))),
            "balances": await s.scalar(select(func.coalesce(func.sum(Wallet.balance), 0))),
            "pending_deposits": await pending(d.claimed_amount, d.status == "PENDING"),
            "pending_withdrawals": await pending(p.amount, p.kind == "withdraw",
                                                 p.status == "pending"),
            "winners": [{"round": w.round_id, "time": str(w.created_at + EAT)[:16],
                         "winner": w.full_name, "phone": w.phone, "stake": w.stake,
                         "pot": w.pot, "won": w.delta, "house fee (round)": w.fee}
                        for w in winners],
        }


@router.get("/report", dependencies=[Depends(admin_only)])
async def report(start: date | None = None, end: date | None = None, phone: str = "",
                 kind: str = "", status: str = "", account: int = 0):
    end = end or (datetime.now(timezone.utc) + EAT).date()
    start = start or end - timedelta(29)
    low = datetime.combine(start, datetime.min.time()) - EAT
    high = datetime.combine(end, datetime.min.time()) + timedelta(1) - EAT
    d, p, r = DepositRequest, Payment, RoundResult
    who = [User.phone.contains(phone.strip(), autoescape=True)] if phone.strip() else []
    tx = []

    def row(at, type_, ident, name, number, amount, state, **extra):
        tx.append({"time": str(at + EAT)[:16], "type": type_, "id": ident, "name": name,
                   "phone": number, "amount": amount, "status": state,
                   "provider": "", "reference": "", "reviewed_by": "", **extra})

    async with Session() as s:
        names = {h.id: h.holder_name for h in await s.scalars(select(Holder))}
        dep_link = dict((await s.execute(
            select(DepositHolder.deposit_id, DepositHolder.holder_id))).all())
        pay_link = {x.payment_id: x for x in await s.scalars(select(WithdrawHolder))}
        for x, name, number in await s.execute(
                select(d, User.full_name, User.phone).join(User, User.id == d.user_id)
                .where(d.created_at >= low, d.created_at < high, *who)):
            row(x.created_at, "deposit", x.id, name, number,
                x.verified_amount or x.claimed_amount, x.status.lower(),
                provider=x.provider, reference=x.tx_ref, reviewed_by=x.reviewed_by or "",
                account=names.get(dep_link.get(x.id), ""), account_id=dep_link.get(x.id, 0))
        for x, name, number in await s.execute(
                select(p, User.full_name, User.phone).join(User, User.id == p.user_id)
                .where(p.kind == "withdraw", p.created_at >= low, p.created_at < high, *who)):
            row(x.created_at, "withdraw", x.id, name, number, x.amount,
                "approved" if x.status == "paid" else x.status, reference=x.reference,
                reviewed_by=(link := pay_link.get(x.id)) and link.decided_by or "",
                account=names.get(link.holder_id, "") if link else "",
                account_id=link.holder_id if link else 0)
        balances = dict((await s.execute(
            select(User.phone, Wallet.balance).join(Wallet, Wallet.user_id == User.id)
            .where(*who))).all())
        profit = await s.scalar(select(func.coalesce(func.sum(r.fee), 0))
                                .where(r.created_at >= low, r.created_at < high))
        users = await s.scalar(select(func.count()).select_from(User))
        new_users = await s.scalar(select(func.count()).select_from(User)
                                   .where(User.created_at >= low, User.created_at < high))

        f = Referral
        in_range = (f.created_at >= low) & (f.created_at < high)
        paid_in_range = (f.paid_at >= low) & (f.paid_at < high)
        referrals = [
            {"phone": number, "name": name, "invited": invited, "rewarded": rewarded,
             "earned": earned}
            for number, name, invited, rewarded, earned in await s.execute(
                select(User.phone, User.full_name,
                       func.count().filter(in_range), func.count().filter(paid_in_range),
                       func.coalesce(func.sum(f.commission).filter(paid_in_range), 0))
                .join(User, User.id == f.referrer_id).where(*who)
                .group_by(User.id))
            if invited or rewarded]
        referrals.sort(key=lambda x: (-x["earned"], -x["invited"]))
    if account:
        tx = [t for t in tx if t["account_id"] == account]
    totals, phones = {}, {}
    for t in tx:
        total = totals.setdefault(f"{t['type']}_{t['status']}", {"count": 0, "amount": 0})
        total["count"] += 1
        total["amount"] += t["amount"]
        line = phones.setdefault(t["phone"], {"phone": t["phone"], "name": t["name"],
            "deposited": 0, "withdrawn": 0, "pending": 0, "balance": balances.get(t["phone"], 0)})
        if t["status"] == "pending":
            line["pending"] += t["amount"]
        elif t["status"] == "approved":
            line["deposited" if t["type"] == "deposit" else "withdrawn"] += t["amount"]
    shown = [t for t in tx if kind in ("", t["type"]) and status in ("", t["status"])]
    shown.sort(key=lambda t: t["time"], reverse=True)
    return {"start": str(start), "end": str(end), "totals": totals, "profit": profit,
            "users": users, "new_users": new_users, "count": len(shown),
            "referrals": referrals,
            "referred": sum(x["invited"] for x in referrals),
            "referral_paid": sum(x["earned"] for x in referrals),
            "transactions": shown[:10000],
            "phones": sorted(phones.values(), key=lambda x: -x["deposited"])}


@router.get("/data")
async def data(who: dict = Depends(staff)):
    async with Session() as s:
        d = DepositRequest
        deposits = await s.execute(
            select(d.id, User.full_name, User.phone, d.provider, d.tx_ref, d.claimed_amount,
                   d.verified_amount, d.status, d.proof_file_id.is_not(None).label("has_proof"),
                   d.created_at, d.reviewed_by, d.reviewed_at, d.reject_reason)
            .join(User, User.id == d.user_id)
            .order_by((d.status == "PENDING").desc(), d.id.desc()).limit(2000))
        result = {"role": who["role"], "deposits": rows(deposits),
                  "users": [], "payments": [], "rounds": []}
        if who["role"] != "admin":
            return result
        users = await s.execute(
            select(User.id, User.full_name, User.phone, User.blocked, Wallet.balance)
            .join(Wallet, Wallet.user_id == User.id))
        payments = await s.execute(
            select(Payment.id, Payment.user_id, Payment.kind, Payment.amount, Payment.status)
            .order_by((Payment.status == "pending").desc(), Payment.id.desc()).limit(2000))
        rounds = await s.execute(
            select(Round.id, Round.status).order_by(Round.id.desc()).limit(2000))
        result.update(users=rows(users), payments=rows(payments), rounds=rows(rounds))
        return result


def from_page(x_admin: str = Header("")):
    # Blocks other websites from using the browser's saved admin login.
    if x_admin != "1":
        raise HTTPException(403, "Bad request")


class Approval(BaseModel):
    verified_amount: int = Field(strict=True)


class Rejection(BaseModel):
    reason: str = Field(min_length=1, max_length=200)


async def review(action) -> dict:
    try:
        return await action
    except LookupError as e:
        raise HTTPException(404, str(e))
    except wallet.DepositError as e:
        raise HTTPException(409 if str(e).startswith("Already") else 400, str(e))


@router.post("/deposits/{deposit_id}/approve", dependencies=[Depends(from_page)])
async def approve_deposit(deposit_id: int, body: Approval, request: Request,
                          who: dict = Depends(staff)):
    d = await review(wallet.approve_deposit(Session, deposit_id, who["name"], body.verified_amount, web_scope(who)))
    return {"ok": True, "notified": await notify.deposit_result(request.app.state.bot, d)}


@router.post("/deposits/{deposit_id}/reject", dependencies=[Depends(from_page)])
async def reject_deposit(deposit_id: int, body: Rejection, request: Request,
                         who: dict = Depends(staff)):
    d = await review(wallet.reject_deposit(Session, deposit_id, who["name"], body.reason, web_scope(who)))
    return {"ok": True, "notified": await notify.deposit_result(request.app.state.bot, d)}


@router.get("/deposits/{deposit_id}/proof")
async def proof(deposit_id: int, request: Request):
    async with Session() as s:
        deposit = await s.get(DepositRequest, deposit_id)
    if not deposit or not deposit.proof_file_id:
        raise HTTPException(404, "No proof attached")
    bot = request.app.state.bot
    if not bot:
        raise HTTPException(503, "Bot is not running")
    try:
        content = (await bot.download(deposit.proof_file_id)).read()
    except Exception:
        log.exception("Could not download proof for deposit %s", deposit_id)
        raise HTTPException(502, "Could not fetch the file from Telegram")
    # Only known-safe types are shown inline; the sniffing header stops HTML tricks.
    mime = deposit.proof_mime if deposit.proof_mime in wallet.PROOF_TYPES else "application/octet-stream"
    return Response(content, media_type=mime, headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.post("/payments/{payment_id}/{action}",
             dependencies=[Depends(from_page), Depends(admin_only)])
async def decide(payment_id: int, action: str, request: Request, who: dict = Depends(staff)):
    if action not in ("approve", "reject"):
        raise HTTPException(404)
    if not await wallet.decide(Session, payment_id, action == "approve",
                               web_scope(who), who["name"]):
        raise HTTPException(400, "Already decided")
    await notify.withdrawal_result(request.app.state.bot, Session, payment_id)
    return {"ok": True}


@router.post("/users/{user_id}/block", dependencies=[Depends(from_page), Depends(admin_only)])
async def block(user_id: int):
    async with Session.begin() as s:
        user = await s.get(User, user_id)
        if not user:
            raise HTTPException(404)
        user.blocked = not user.blocked
    return {"ok": True}


class NewGame(BaseModel):
    starts_at: datetime  # Ethiopian time, as typed by the admin
    price: int = Field(ge=1, le=100000)
    prize: int | None = Field(None, ge=1, le=10000000)
    lines: Literal[1, 2, 13] = 13
    min_tickets: int = Field(2, ge=1)


@router.get("/super", dependencies=[Depends(admin_only)])
async def super_list():
    async with Session() as s:
        sold = (select(func.count()).where(SuperTicket.game_id == SuperGame.round_id)
                .scalar_subquery())
        games = await s.execute(select(SuperGame, sold)
                                .order_by(SuperGame.starts_at.desc()).limit(500))
        return [{"id": g.round_id, "starts": str(g.starts_at + EAT)[:16], "price": g.price,
                 "prize": g.prize, "lines": g.lines, "min_tickets": g.min_tickets,
                 "sold": count, "status": g.status} for g, count in games]


@router.post("/super", dependencies=[Depends(from_page), Depends(admin_only)])
async def super_create(body: NewGame, request: Request, who: dict = Depends(staff)):
    try:
        game = await request.app.state.supers.create(
            body.starts_at.replace(tzinfo=None) - EAT, body.price, body.prize,
            body.lines, body.min_tickets, who["name"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": game}


@router.post("/super/{game_id}/cancel", dependencies=[Depends(from_page), Depends(admin_only)])
async def super_cancel(game_id: int, request: Request):
    try:
        await request.app.state.supers.cancel(game_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


class Account(BaseModel):
    holder_name: str = Field(min_length=1, max_length=60)
    provider: str
    account_number: str = Field(pattern=r"^\d{6,20}$")
    telegram_chat_id: int = Field(gt=0)
    active: bool = True


class Move(BaseModel):
    kind: Literal["deposit", "withdraw"]
    id: int
    holder_id: int


@router.get("/holders", dependencies=[Depends(admin_only)])
async def holder_list():
    async with Session() as s:
        items = [{"id": h.id, **{f: getattr(h, f) for f in Account.model_fields},
                  **await holders.totals(s, h.id)}
                 for h in await s.scalars(select(Holder).order_by(Holder.id))]
        enabled = await holders.providers(s)
        every = await holders.providers(s, True)
    return {"providers": enabled, "holders": items,
            "all_providers": [{"name": n, "active": n in enabled} for n in every]}


@router.post("/holders", dependencies=[Depends(from_page), Depends(admin_only)])
@router.post("/holders/{holder_id}", dependencies=[Depends(from_page), Depends(admin_only)])
async def holder_save(body: Account, holder_id: int | None = None):
    async with Session() as s:
        provider = normalize_provider(body.provider, await holders.providers(s, True))
    if not provider:
        raise HTTPException(400, "Unknown provider. Add it first.")
    try:
        async with Session.begin() as s:
            holder = await s.get(Holder, holder_id) if holder_id else Holder()
            if not holder:
                raise HTTPException(404, "No such account")
            for key, value in (body.model_dump() | {"provider": provider}).items():
                setattr(holder, key, value)
            s.add(holder)
    except IntegrityError:
        raise HTTPException(400, "That account number is already registered.")
    return {"ok": True}


@router.post("/assign", dependencies=[Depends(from_page), Depends(admin_only)])
async def assign(body: Move, request: Request):
    """Hand a PENDING request to another account, e.g. when a holder is away."""
    deposit = body.kind == "deposit"
    model, link, key = ((DepositRequest, DepositHolder, "deposit_id") if deposit
                        else (Payment, WithdrawHolder, "payment_id"))
    async with Session.begin() as s:
        item, holder = await s.get(model, body.id), await s.get(Holder, body.holder_id)
        if not item or item.status.lower() != "pending" or not holder or not holder.active:
            raise HTTPException(400, "Only pending requests can move to an active account.")
        row = await s.get(link, body.id)
        if row:
            row.holder_id = holder.id
        else:
            s.add(link(**{key: body.id, "holder_id": holder.id}))
    send = notify.admins_deposit if deposit else notify.admins_withdrawal
    await send(request.app.state.bot, Session, body.id)
    return {"ok": True}


class ProviderIn(BaseModel):
    # Short, because the name travels in a Telegram button (64 bytes at most).
    name: str = Field(min_length=2, max_length=20, pattern=r"^[^#]+$")
    active: bool = True


@router.post("/providers", dependencies=[Depends(from_page), Depends(admin_only)])
async def provider_save(body: ProviderIn):
    if len(body.name.strip()) < 2:
        raise HTTPException(400, "Enter a provider name.")
    await holders.save_provider(Session, body.name, body.active)
    return {"ok": True}


class Adjust(BaseModel):
    delta: int = Field(strict=True, ge=-10_000_000, le=10_000_000)
    reason: str = Field(min_length=2, max_length=200)


class Rename(BaseModel):
    name: str
    new_name: str = Field(min_length=2, max_length=20, pattern=r"^[^#]+$")


class Named(BaseModel):
    name: str


class Reset(BaseModel):
    confirm: Literal["RESET"]


PROTECTED = [Depends(from_page), Depends(admin_only)]


@router.post("/users/{user_id}/balance", dependencies=PROTECTED)
async def balance(user_id: int, body: Adjust, who: dict = Depends(staff)):
    if not body.delta:
        raise HTTPException(400, "The amount cannot be zero.")
    try:
        await admin_tools.adjust_balance(Session, user_id, body.delta, body.reason, who["name"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    except InsufficientFunds:
        raise HTTPException(400, "The balance cannot go below zero.")
    return {"ok": True}


@router.post("/providers/rename", dependencies=PROTECTED)
async def provider_rename(body: Rename):
    try:
        await holders.rename_provider(Session, body.name, body.new_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@router.post("/providers/delete", dependencies=PROTECTED)
async def provider_delete(body: Named):
    try:
        await holders.delete_provider(Session, body.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@router.post("/reset", dependencies=PROTECTED)
async def reset(body: Reset, request: Request):
    rooms = list(getattr(request.app.state, "rooms", {}).values())
    for room in rooms:
        await room.lock.acquire()  # nobody can buy a card during the reset
    try:
        if any(r.status in ("waiting", "running") for r in rooms):
            raise HTTPException(400, "A round is being played. Try again when it ends.")
        saved = await admin_tools.reset_all(Session)
        for room in rooms:
            if room.task:
                room.task.cancel()
            room.reset()
        request.app.state.supers.rooms.clear()
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        for room in rooms:
            room.lock.release()
    return {"ok": True, "backup": saved}
