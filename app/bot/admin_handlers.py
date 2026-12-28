"""Approve or reject requests from Telegram. Only ADMIN_TELEGRAM_IDS may use this."""
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app import config
from app.bot import notify
from app.db.models import DepositRequest, Payment
from app.db.session import Session
from app.services import holders, wallet

router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
TEXT = F.text & ~F.text.startswith("/")


class Review(StatesGroup):
    amount = State()
    reason = State()


async def scope_of(user_id: int) -> set:
    """Own accounts; super admins also get requests that have no account."""
    scope = await holders.ids_for_chat(Session, user_id)
    return scope | ({None} if user_id in config.ADMIN_TELEGRAM_IDS else set())


async def is_admin(event) -> bool:
    return bool(await scope_of(event.from_user.id))


@router.message(Command("myid"))
async def my_id(message: Message):
    await message.answer(f"Your Telegram ID: {message.from_user.id}")


@router.message(Command("pending"), is_admin)
async def pending(message: Message):
    scope = await scope_of(message.from_user.id)
    async with Session() as s:
        deposits = (await s.scalars(select(DepositRequest.id).where(
            DepositRequest.status == "PENDING", holders.deposit_scope(scope)).limit(10))).all()
        withdrawals = (await s.scalars(select(Payment.id).where(
            Payment.kind == "withdraw", Payment.status == "pending",
            holders.withdraw_scope(scope)).limit(10))).all()
    if not deposits and not withdrawals:
        await message.answer("Nothing is waiting.")
    for i in deposits:
        await notify.admins_deposit(message.bot, Session, i, only=message.from_user.id)
    for i in withdrawals:
        await notify.admins_withdrawal(message.bot, Session, i, only=message.from_user.id)


async def mark(bot, chat_id: int, message_id: int, text: str):
    """Show the outcome on the request message and remove its buttons."""
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id)
    except Exception:
        pass  # too old or already changed; the reply still tells the admin


@router.callback_query(F.data.startswith("adm:"), is_admin)
async def action(query: CallbackQuery, state: FSMContext):
    await query.answer()
    _, kind, verb, number = query.data.split(":")
    number, message = int(number), query.message
    original = (message.chat.id, message.message_id, getattr(message, "text", None) or f"Request #{number}")
    await state.clear()
    async with Session() as s:
        item = await s.get(DepositRequest if kind == "dep" else Payment, number)
    sent = message.date if isinstance(message.date, datetime) else None
    if not item or not sent or sent.timestamp() < item.created_at.replace(
            tzinfo=timezone.utc).timestamp() - 60:
        await message.answer("This message is out of date. Send /pending for current requests.")
        return
    if kind == "dep":
        if verb == "full":  # one tap: approve what the user claimed
            async with Session() as s:
                claimed = (await s.get(DepositRequest, number)).claimed_amount
            await finish(message, state, wallet.approve_deposit(
                Session, number, f"tg:{query.from_user.id}", claimed,
                await scope_of(query.from_user.id)), original)
            return
        await state.set_state(Review.amount if verb == "ok" else Review.reason)
        await state.update_data(deposit=number, original=original)
        await message.answer((f"Deposit #{number}: type the amount you actually received."
                              if verb == "ok" else
                              f"Deposit #{number}: type the reason for rejecting.")
                             + "\n/cancel to stop.")
    elif verb == "ok":
        await query.bot.edit_message_reply_markup(
            chat_id=original[0], message_id=original[1],
            reply_markup=notify.keyboard(("Yes, I sent the money", f"adm:wd:yes:{number}")))
    elif await wallet.decide(Session, number, verb == "yes", await scope_of(query.from_user.id),
                             f"tg:{query.from_user.id}"):
        word = "✅ PAID" if verb == "yes" else "❌ REJECTED"
        await mark(message.bot, original[0], original[1], f"{original[2]}\n\n{word}")
        await message.answer(f"Withdrawal #{number} {'marked paid' if verb == 'yes' else 'rejected'}.")
        await notify.withdrawal_result(message.bot, Session, number)
    else:
        await message.answer("Already decided, or not your account.")


async def finish(message: Message, state: FSMContext, call, original=None):
    try:
        result = await call
    except (wallet.DepositError, LookupError) as e:
        await message.answer(str(e))
        if str(e).startswith("Already"):
            await state.clear()
            if original:
                await mark(message.bot, original[0], original[1], f"{original[2]}\n\n{e}")
        return
    await state.clear()
    done = f"Deposit #{result['id']} {result['status'].lower()}."
    if result["status"] == "APPROVED":
        done = f"✅ Deposit #{result['id']} APPROVED: {result['verified_amount']} ETB added."
    if original:
        await mark(message.bot, original[0], original[1], f"{original[2]}\n\n{done}")
    await message.answer(done)
    await notify.deposit_result(message.bot, result)


@router.message(StateFilter(Review.amount), TEXT, is_admin)
async def amount(message: Message, state: FSMContext):
    text = message.text.strip()
    if not (text.isascii() and text.isdigit()):
        await message.answer("Type a whole number, or /cancel.")
        return
    data = await state.get_data()
    await finish(message, state, wallet.approve_deposit(
        Session, data["deposit"], f"tg:{message.from_user.id}", int(text),
        await scope_of(message.from_user.id)), data["original"])


@router.message(StateFilter(Review.reason), TEXT, is_admin)
async def reason(message: Message, state: FSMContext):
    data = await state.get_data()
    await finish(message, state, wallet.reject_deposit(
        Session, data["deposit"], f"tg:{message.from_user.id}", message.text,
        await scope_of(message.from_user.id)), data["original"])


@router.message(Command("mytotals"), is_admin)
async def my_totals(message: Message):
    ids = await holders.ids_for_chat(Session, message.from_user.id)
    async with Session() as s:
        lines = [f"Account #{i}: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in
                                               (await holders.totals(s, i)).items()) for i in ids]
    await message.answer("\n\n".join(lines) or "No payment account is linked to you.")
