from html import escape
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, CopyTextButton, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                           Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, WebAppInfo)
from sqlalchemy import func, select

from app import config
from app.bot import notify
from app.bot.admin_handlers import router as admin_router
from app.config import WEBAPP_URL
from app.db.models import DepositRequest, Referral, User
from app.db.session import Session
from app.services.users import get_balance, register
from app.services import holders
from app.services.gateway import normalize_provider, normalize_tx_ref
from app.services.wallet import (MAX_PROOF_BYTES, PROOF_TYPES, DepositError, account_problem,
                                 by_telegram, check_amount, save_profile, submit_deposit, withdraw)

router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

# Plain text only, so /cancel and other commands still work in the middle of a deposit.
PLAIN_TEXT = F.text & ~F.text.startswith("/")


class Deposit(StatesGroup):
    provider = State()
    amount = State()
    tx_ref = State()
    proof = State()


class Withdraw(StatesGroup):
    amount = State()


BANNER = Path("webapp/banner.jpg")  # optional: put your own picture here


async def sync_user(tg_user) -> str | None:
    """Register if new, refresh the names and return the saved phone."""
    await register(Session, tg_user.id, tg_user.username)
    async with Session.begin() as s:
        user = await s.scalar(select(User).where(User.telegram_id == tg_user.id))
        user.username = tg_user.username
        user.full_name = tg_user.full_name
        return user.phone


def main_menu() -> InlineKeyboardMarkup:
    def b(text, data):
        return InlineKeyboardButton(text=text, callback_data=f"menu:{data}")
    play = InlineKeyboardButton(text="Play 🎮", web_app=WebAppInfo(url=WEBAPP_URL))
    return InlineKeyboardMarkup(inline_keyboard=[
        [play, b("Register 📝", "register")],
        [b("Check Balance 💰", "balance"), b("Deposit 💵", "deposit")],
        [b("Contact Support 🎧", "support"), b("Instructions 📖", "help")],
        [b("Withdraw 🤑", "withdraw"), b("Invite 🔗", "invite")]])


async def show_menu(message: Message) -> None:
    text = "👋 Welcome to Bingo! Choose an option below."
    if BANNER.exists():
        await message.answer_photo(FSInputFile(BANNER), caption=text, reply_markup=main_menu())
    else:
        await message.answer(text, reply_markup=main_menu())


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, command: CommandObject) -> None:
    await state.clear()
    arg = command.args or ""
    if arg.startswith("ref") and arg[3:].isascii() and arg[3:].isdigit() and len(arg) < 23:
        user = message.from_user
        await register(Session, user.id, user.username, int(arg[3:]))
    await sync_user(message.from_user)
    await show_menu(message)


async def ask_phone(message: Message, user_id: int) -> None:
    async with Session() as s:
        user = await s.scalar(by_telegram(user_id))
    if user and user.phone:
        await message.answer("✅ You are already registered.")
        return
    button = KeyboardButton(text="📱 Share my phone number", request_contact=True)
    await message.answer(
        "Tap the button below to finish registration.",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[button]], resize_keyboard=True,
                                         one_time_keyboard=True))


async def send_balance(message: Message, user_id: int) -> None:
    balance = await get_balance(Session, user_id)
    await message.answer("Send /start to register first." if balance is None
                         else f"💰 Your balance: {balance}")


async def open_withdraw(message: Message, state: FSMContext, user_id: int) -> None:
    await state.clear()
    async with Session() as s:
        user = await s.scalar(by_telegram(user_id))
    if problem := account_problem(user):
        await message.answer(problem)
        return
    await state.set_state(Withdraw.amount)
    await message.answer("How much do you want to withdraw? /cancel to stop.")


HELP = ("📖 How to play\n1. Register with your phone number.\n2. Press Play and choose a stake.\n"
        "3. Pick one or more card numbers.\n4. Complete one line to win.\n\n"
        f"The house keeps {config.HOUSE_PERCENT}% of card sales. Winners share the rest.")


async def send_invite(message: Message, user_id: int) -> None:
    me = await message.bot.me()
    async with Session() as s:
        invited, rewarded, earned = (await s.execute(
            select(func.count(), func.count(Referral.paid_at),
                   func.coalesce(func.sum(Referral.commission), 0))
            .join(User, User.id == Referral.referrer_id)
            .where(User.telegram_id == user_id))).one()
    reward = (f"You get {config.REFERRAL_PERCENT}% of each friend's first approved deposit.\n"
              if config.REFERRAL_PERCENT else "")
    await message.answer(f"🔗 Your invite link:\nhttps://t.me/{me.username}?start=ref{user_id}\n\n"
                         f"{reward}Invited: {invited} · Rewarded: {rewarded} · Earned: {earned} ETB")


@router.message(Command("invite"))
async def invite_command(message: Message) -> None:
    await sync_user(message.from_user)
    await send_invite(message, message.from_user.id)


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(HELP)


@router.message(Command("withdraw"))
async def withdraw_command(message: Message, state: FSMContext) -> None:
    await open_withdraw(message, state, message.from_user.id)


@router.message(StateFilter(Withdraw.amount), PLAIN_TEXT)
async def withdraw_amount(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    try:
        amount = int(text) if text.isascii() and text.isdigit() else None
        check_amount(amount)
    except DepositError as e:
        await message.answer(str(e))
        return
    await state.clear()
    error = await withdraw(Session, message.from_user.id, amount)
    if error:
        await message.answer(error)
    else:
        await notify.new_withdrawal(message.bot, Session, message.from_user.id)


@router.callback_query(F.data.startswith("menu:"))
async def menu(query: CallbackQuery, state: FSMContext) -> None:
    await query.answer()
    action, message, user = query.data.removeprefix("menu:"), query.message, query.from_user
    await state.clear()
    await sync_user(user)
    if action == "register":
        await ask_phone(message, user.id)
    elif action == "balance":
        await send_balance(message, user.id)
    elif action == "deposit":
        await open_deposit(message, state, user.id)
    elif action == "withdraw":
        await open_withdraw(message, state, user.id)
    elif action == "help":
        await message.answer(HELP)
    elif action == "support":
        await message.answer(f"Contact support: @{config.SUPPORT_USERNAME}"
                             if config.SUPPORT_USERNAME else "Support is not set up yet.")
    elif action == "invite":
        await send_invite(message, user.id)


@router.message(F.contact)
async def contact(message: Message) -> None:
    shared = message.contact
    if shared.user_id != message.from_user.id:
        await message.answer("Please share your own number using the button.")
        return
    await sync_user(message.from_user)
    phone = "+" + shared.phone_number.lstrip("+")
    if not await save_profile(Session, message.from_user.id,
                              message.from_user.full_name, phone):
        await message.answer("That number is already used by another account.")
        return
    await message.answer("✅ Registered!", reply_markup=ReplyKeyboardRemove())
    await show_menu(message)


@router.message(Command("balance"))
async def balance_command(message: Message) -> None:
    await send_balance(message, message.from_user.id)


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Cancelled.")


@router.message(Command("deposit"))
async def deposit_start(message: Message, state: FSMContext) -> None:
    await open_deposit(message, state, message.from_user.id)


async def open_deposit(message: Message, state: FSMContext, user_id: int) -> None:
    await state.clear()
    async with Session() as s:
        user = await s.scalar(by_telegram(user_id))
        paying_to = await holders.active(s)
        names = await holders.providers(s)
    if problem := account_problem(user):
        await message.answer(problem)
        return
    names = [n for n in names if any(h.provider == n for h in paying_to)]
    if not names:
        await message.answer("Deposits are not available right now. Please contact support.")
        return
    await state.set_state(Deposit.provider)
    buttons = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=n, callback_data=f"dep:{n}")] for n in names])
    text = "Step 1 of 4 · Select the provider\n/cancel to stop."
    if BANNER.exists():
        await message.answer_photo(FSInputFile(BANNER), caption=text, reply_markup=buttons)
    else:
        await message.answer(text, reply_markup=buttons)


async def show_account(message: Message, state: FSMContext, user_id: int, provider: str) -> None:
    async with Session() as s:
        user = await s.scalar(by_telegram(user_id))
        account = await holders.next_account(s, user.id, provider)
    if not account:
        await message.answer("No account is available for that service. Send /deposit again.")
        return
    await state.update_data(provider=provider, holder_id=account.id)
    await state.set_state(Deposit.amount)
    copy = InlineKeyboardButton(text="📋 Copy account number",
                                copy_text=CopyTextButton(text=account.account_number))
    await message.answer(
        f"Step 2 of 4 · Copy the number and pay with <b>{escape(provider)}</b>\n\n\n<code>{account.account_number}</code>\n"
        f"{escape(account.holder_name)}\n\nAfter paying, type the amount you sent in ETB.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[copy]]))


@router.callback_query(StateFilter(Deposit.provider), F.data.startswith("dep:"))
async def deposit_provider(query: CallbackQuery, state: FSMContext) -> None:
    choice = query.data.removeprefix("dep:")
    await query.answer()
    async with Session() as s:
        provider = normalize_provider(choice, await holders.providers(s))
    if provider:
        await show_account(query.message, state, query.from_user.id, provider)


@router.message(StateFilter(Deposit.amount), PLAIN_TEXT)
async def deposit_amount(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    try:
        amount = int(text) if text.isascii() and text.isdigit() else None
        check_amount(amount)
    except DepositError as e:
        await message.answer(str(e))
        return
    await state.update_data(amount=amount)
    await state.set_state(Deposit.tx_ref)
    await message.answer("Step 3 of 4 · Send the transaction number from the payment SMS.")


@router.message(StateFilter(Deposit.tx_ref), PLAIN_TEXT)
async def deposit_tx_ref(message: Message, state: FSMContext) -> None:
    tx_ref = normalize_tx_ref(message.text)
    if not tx_ref:
        await message.answer("That is not a valid transaction number. Send only the number.")
        return
    await state.update_data(tx_ref=tx_ref)
    await state.set_state(Deposit.proof)
    await message.answer("Step 4 of 4 · Attach a screenshot of the receipt, or /skip.")


async def finish_deposit(message: Message, state: FSMContext,
                         file_id: str | None = None, mime: str | None = None) -> None:
    data = await state.get_data()
    await state.clear()  # before submitting, so an album is not submitted twice
    if "tx_ref" not in data:
        return
    try:
        ticket = await submit_deposit(Session, message.from_user.id, data["provider"],
                                      data["amount"], data["tx_ref"], file_id, mime,
                                      data.get("holder_id"))
    except DepositError as e:
        await message.answer(f"{e} Send /deposit to try again.")
        return
    await message.answer(
        f"🧾 Ticket #{ticket}: {data['amount']} ETB via {data['provider']}, {data['tx_ref']}.\n"
        "Status: pending. Your balance changes only after an admin verifies the payment.")
    await notify.admins_deposit(message.bot, Session, ticket)


@router.message(StateFilter(Deposit.proof), Command("skip"))
async def deposit_skip(message: Message, state: FSMContext) -> None:
    await finish_deposit(message, state)


@router.message(StateFilter(Deposit.proof), F.photo)
async def deposit_photo(message: Message, state: FSMContext) -> None:
    await finish_deposit(message, state, message.photo[-1].file_id, "image/jpeg")


@router.message(StateFilter(Deposit.proof), F.document)
async def deposit_document(message: Message, state: FSMContext) -> None:
    doc = message.document
    if doc.mime_type not in PROOF_TYPES or (doc.file_size or 0) > MAX_PROOF_BYTES:
        await message.answer("Send a JPG, PNG, WEBP or PDF up to 10 MB, or /skip.")
        return
    await finish_deposit(message, state, doc.file_id, doc.mime_type)


@router.message(Command("deposits"))
async def my_deposits(message: Message) -> None:
    async with Session() as s:
        rows = await s.scalars(
            select(DepositRequest).join(User, User.id == DepositRequest.user_id)
            .where(User.telegram_id == message.from_user.id)
            .order_by(DepositRequest.id.desc()).limit(5))
        lines = [f"#{d.id} · {d.verified_amount or d.claimed_amount} ETB · {d.status.lower()}"
                 + (f" ({d.reject_reason})" if d.reject_reason else "") for d in rows]
    await message.answer("\n".join(lines) or "No deposits yet. Send /deposit to report one.")


router.include_router(admin_router)
