"""Telegram messages about deposits and withdrawals. Sending is always best effort."""
import logging

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from app import config
from app.db.models import (DepositHolder, DepositRequest, Holder, Payment, User,
                           WithdrawHolder)

log = logging.getLogger(__name__)


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in buttons]])


async def send(bot, chat_id: int, text: str, **kwargs) -> bool:
    if not bot:
        return False
    try:
        await bot.send_message(chat_id, text, **kwargs)
        return True
    except Exception:
        log.exception("Could not message %s", chat_id)
        return False


async def recipients(s, link) -> tuple[list[int], str]:
    """The account holder's chat, or the super admins when there is no active account."""
    holder = await s.get(Holder, link.holder_id) if link else None
    if not holder or not holder.active:
        return config.ADMIN_TELEGRAM_IDS, ""
    return [holder.telegram_chat_id], (f"Account: {holder.provider} {holder.account_number}\n")


async def admins_deposit(bot, Session, deposit_id: int, only: int | None = None):
    async with Session() as s:
        d = await s.get(DepositRequest, deposit_id)
        user = await s.get(User, d.user_id)
        chats, account = await recipients(s, await s.get(DepositHolder, d.id))
    text = (f"📥 Deposit #{d.id}\n{user.full_name} · {user.phone}\n"
            f"Claims {d.claimed_amount} ETB via {d.provider}\nReference: {d.tx_ref}\n{account}"
            "Check it in your payment history before approving.")
    buttons = InlineKeyboardMarkup(inline_keyboard=[
        *keyboard((f"✅ Approve {d.claimed_amount} ETB", f"adm:dep:full:{d.id}")).inline_keyboard,
        *keyboard(("✏️ Other amount", f"adm:dep:ok:{d.id}"),
                  ("❌ Reject", f"adm:dep:no:{d.id}")).inline_keyboard])
    for admin in [only] if only else chats:
        if d.proof_file_id and bot:
            try:
                try:
                    await bot.send_photo(admin, d.proof_file_id, caption=f"Proof for #{d.id}")
                except Exception:  # it was uploaded as a file, not a photo
                    await bot.send_document(admin, d.proof_file_id, caption=f"Proof for #{d.id}")
            except Exception:
                log.exception("Could not send proof %s", d.id)
        await send(bot, admin, text, reply_markup=buttons)


async def admins_withdrawal(bot, Session, payment_id: int, only: int | None = None):
    async with Session() as s:
        p = await s.get(Payment, payment_id)
        user = await s.get(User, p.user_id)
        chats, account = await recipients(s, await s.get(WithdrawHolder, p.id))
    text = (f"📤 Withdrawal #{p.id}\n{user.full_name}\n{account}Send {p.amount} ETB to {user.phone}, "
            "then tap Paid. The bot does not send money.")
    buttons = keyboard(("✅ Paid", f"adm:wd:ok:{p.id}"), ("❌ Reject", f"adm:wd:no:{p.id}"))
    for admin in [only] if only else chats:
        await send(bot, admin, text, reply_markup=buttons)


async def new_withdrawal(bot, Session, telegram_id: int):
    """Tell the user and the admins about the request this user just made."""
    async with Session() as s:
        p = await s.scalar(
            select(Payment).join(User, User.id == Payment.user_id)
            .where(User.telegram_id == telegram_id, Payment.kind == "withdraw",
                   Payment.status == "pending").order_by(Payment.id.desc()).limit(1))
    if p:
        await send(bot, telegram_id, f"⏳ Withdrawal #{p.id} of {p.amount} ETB requested.")
        await admins_withdrawal(bot, Session, p.id)


async def deposit_result(bot, d: dict) -> bool:
    if d["status"] == "APPROVED":
        text = f"✅ Deposit #{d['id']} approved: {d['verified_amount']} ETB added to your balance."
        if d["verified_amount"] != d["claimed_amount"]:
            text += f" (You entered {d['claimed_amount']} ETB.)"
        if reward := d.get("referral"):
            await send(bot, reward["telegram_id"],
                       f"🎁 Referral reward: {reward['commission']} ETB added to your balance.")
    else:
        text = f"❌ Deposit #{d['id']} rejected: {d['reject_reason']}"
    return await send(bot, d["telegram_id"], text)


async def withdrawal_result(bot, Session, payment_id: int):
    async with Session() as s:
        p = await s.get(Payment, payment_id)
        user = await s.get(User, p.user_id)
    text = (f"✅ Withdrawal #{p.id}: {p.amount} ETB was sent to {user.phone}." if p.status == "paid"
            else f"❌ Withdrawal #{p.id} rejected. {p.amount} ETB is back in your balance.")
    await send(bot, user.telegram_id, text)
