"""Payment accounts and who may decide which request.

A scope is a set of holder ids; None inside it means "requests with no account".
A scope of None (no set at all) is unrestricted and only used internally.
"""
from sqlalchemy import false, func, or_, select, true, update

from app import config
from app.db.models import (DepositHolder, DepositRequest, Holder, Payment, Provider,
                           WithdrawHolder)


def scoped(model, key, target, scope):
    """SQL condition: is `target` (a request id) inside this scope?"""
    if scope is None:
        return true()
    clauses = [false()]
    if ids := [h for h in scope if h]:
        clauses.append(target.in_(select(key).where(model.holder_id.in_(ids))))
    if None in scope:
        clauses.append(target.not_in(select(key)))
    return or_(*clauses)


def deposit_scope(scope):
    return scoped(DepositHolder, DepositHolder.deposit_id, DepositRequest.id, scope)


def withdraw_scope(scope):
    return scoped(WithdrawHolder, WithdrawHolder.payment_id, Payment.id, scope)


async def providers(s, include_disabled: bool = False) -> list[str]:
    """PAYMENT_PROVIDERS is only the starting list, until one is saved in the database."""
    rows = list(await s.scalars(select(Provider).order_by(Provider.name)))
    if not rows:
        return config.PAYMENT_PROVIDERS
    return [r.name for r in rows if include_disabled or r.active]


async def save_provider(Session, name: str, enabled: bool):
    name = " ".join(name.split())
    async with Session.begin() as s:
        rows = list(await s.scalars(select(Provider)))
        if not rows:
            rows = [Provider(name=n) for n in config.PAYMENT_PROVIDERS]
            s.add_all(rows)
        # Match ignoring case, so "telebirr" cannot become a second provider.
        row = next((r for r in rows if r.name.casefold() == name.casefold()), None)
        if row:
            row.active = enabled
        else:
            s.add(Provider(name=name, active=enabled))


async def _all_providers(s) -> list[Provider]:
    rows = list(await s.scalars(select(Provider)))
    if not rows:  # first change: store the starting list
        rows = [Provider(name=n, active=True) for n in config.PAYMENT_PROVIDERS]
        s.add_all(rows)
        await s.flush()
    return rows


async def rename_provider(Session, name: str, new_name: str):
    new_name = " ".join(new_name.split())
    async with Session.begin() as s:
        rows = await _all_providers(s)
        row = next((r for r in rows if r.name == name), None)
        if not row:
            raise ValueError("No such provider.")
        if any(r is not row and r.name.casefold() == new_name.casefold() for r in rows):
            raise ValueError("Another provider already has that name.")
        # Accounts and past deposits follow, so duplicate references stay blocked.
        used = await s.scalar(select(DepositRequest.id).where(
            DepositRequest.provider == new_name).limit(1))
        if used and new_name != name:
            raise ValueError("Old transactions already use that name. Choose another.")
        for model in (Holder, DepositRequest):
            await s.execute(update(model).where(model.provider == name).values(provider=new_name))
        await s.execute(update(Provider).where(Provider.name == name).values(name=new_name))


async def delete_provider(Session, name: str):
    """Past transactions keep the name; its accounts are switched off."""
    async with Session.begin() as s:
        rows = await _all_providers(s)
        row = next((r for r in rows if r.name == name), None)
        if not row:
            raise ValueError("No such provider.")
        if len(rows) == 1:
            raise ValueError("Add another provider before deleting the last one.")
        await s.execute(update(Holder).where(Holder.provider == name).values(active=False))
        await s.delete(row)


async def active(s) -> list[Holder]:
    names = await providers(s)
    return list(await s.scalars(select(Holder).where(Holder.active, Holder.provider.in_(names))
                                .order_by(Holder.id)))


async def ids_for_chat(Session, chat_id: int) -> set[int]:
    async with Session() as s:
        return set(await s.scalars(select(Holder.id).where(
            Holder.active, Holder.telegram_chat_id == chat_id)))


async def totals(s, holder_id: int) -> dict:
    async def add(model, amount, link, key, *where):
        return await s.scalar(select(func.coalesce(func.sum(amount), 0)).select_from(model)
                              .join(link, key == model.id)
                              .where(link.holder_id == holder_id, *where))

    d, p = DepositRequest, Payment
    dl, pl = (DepositHolder, DepositHolder.deposit_id), (WithdrawHolder, WithdrawHolder.payment_id)
    out = {
        "deposited": await add(d, d.verified_amount, *dl, d.status == "APPROVED"),
        "withdrawn": await add(p, p.amount, *pl, p.status == "paid"),
        "pending_deposits": await add(d, d.claimed_amount, *dl, d.status == "PENDING"),
        "pending_withdrawals": await add(p, p.amount, *pl, p.status == "pending"),
        "rejected": await add(d, d.claimed_amount, *dl, d.status == "REJECTED"),
    }
    out["holding"] = out["deposited"] - out["withdrawn"]
    return out


async def pick_payer(s) -> int | None:
    """Give a withdrawal to the account holding the most unpromised money."""
    free = {}
    for h in await active(s):
        t = await totals(s, h.id)
        free[h.id] = t["holding"] - t["pending_withdrawals"]
    return max(free, key=free.get) if free else None


async def next_account(s, user_id: int, provider: str) -> Holder | None:
    """The account to show this user. It moves on after each submitted deposit."""
    accounts = [h for h in await active(s) if h.provider == provider]
    if not accounts:
        return None
    mine = (select(DepositHolder.holder_id)
            .join(DepositRequest, DepositRequest.id == DepositHolder.deposit_id))
    last = await s.scalar(mine.where(DepositRequest.user_id == user_id,
                                     DepositRequest.provider == provider)
                          .order_by(DepositRequest.id.desc()).limit(1))
    if last:  # the one after it, wrapping round
        return next((h for h in accounts if h.id > last), accounts[0])
    # First deposit: the account that has waited longest, to spread new users out.
    used = dict((await s.execute(
        select(DepositHolder.holder_id, func.max(DepositHolder.deposit_id))
        .group_by(DepositHolder.holder_id))).all())
    return min(accounts, key=lambda h: (used.get(h.id, 0), h.id))
