from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app import config
from app.db.models import (DepositHolder, DepositRequest, Holder, Payment, Referral, User,
                           WithdrawHolder)
from app.services import holders as accounts
from app.services.gateway import gateway, normalize_provider, normalize_tx_ref
from app.services.ledger import InsufficientFunds, post_entry

PROOF_TYPES = ("image/jpeg", "image/png", "image/webp", "application/pdf")
MAX_PROOF_BYTES = 10 * 1024 * 1024


class DepositError(Exception):
    """The message is safe to show to the user or admin."""


def by_telegram(telegram_id):
    return select(User).where(User.telegram_id == telegram_id)


async def save_profile(Session, telegram_id, full_name, phone) -> bool:
    phone = "0" + phone[4:] if phone.startswith("+251") else phone
    try:
        async with Session.begin() as s:
            user = await s.scalar(by_telegram(telegram_id))
            user.full_name, user.phone = full_name, phone
        return True
    except IntegrityError:
        return False


def account_problem(user) -> str | None:
    if not user:
        return "Send /start to register first."
    if user.blocked:
        return "Account blocked."
    return None if user.phone else "Send /start and share your phone number first."


def check_amount(amount) -> None:
    if type(amount) is not int or not config.MIN_DEPOSIT <= amount <= config.MAX_DEPOSIT:
        raise DepositError(f"Amount must be a whole number from "
                           f"{config.MIN_DEPOSIT} to {config.MAX_DEPOSIT}.")


async def submit_deposit(Session, telegram_id: int, provider: str, claimed_amount: int,
                         tx_ref: str, proof_file_id: str | None = None,
                         proof_mime: str | None = None, holder_id: int | None = None) -> int:
    """Create a PENDING request and return its ticket ID. Never touches the wallet."""
    tx_ref = normalize_tx_ref(tx_ref)
    if not tx_ref:
        raise DepositError("That is not a valid transaction number.")
    check_amount(claimed_amount)
    if proof_file_id and proof_mime not in PROOF_TYPES:
        raise DepositError("Proof must be a JPG, PNG, WEBP or PDF file.")
    try:
        async with Session.begin() as s:
            user = await s.scalar(by_telegram(telegram_id))
            if problem := account_problem(user):
                raise DepositError(problem)
            provider = normalize_provider(provider, await accounts.providers(s))
            if not provider:
                raise DepositError("Unknown payment provider.")
            pending = await s.scalar(select(func.count()).select_from(DepositRequest).where(
                DepositRequest.user_id == user.id, DepositRequest.status == "PENDING"))
            if pending >= config.MAX_PENDING_DEPOSITS:
                raise DepositError("You have too many pending deposits. Please wait for review.")
            if holder_id:
                holder = await s.get(Holder, holder_id)
                if not holder or not holder.active or holder.provider != provider:
                    raise DepositError("That payment account is no longer available.")
            elif await accounts.active(s):
                raise DepositError("Choose the account you paid.")
            deposit = DepositRequest(user_id=user.id, provider=provider, tx_ref=tx_ref,
                                     claimed_amount=claimed_amount,
                                     proof_file_id=proof_file_id, proof_mime=proof_mime)
            s.add(deposit)
            await s.flush()
            if holder_id:
                s.add(DepositHolder(deposit_id=deposit.id, holder_id=holder_id))
            return deposit.id
    except IntegrityError:
        raise DepositError("That transaction number was already submitted.") from None


async def _claim(s, deposit_id: int, reviewer: str, scope, **values) -> DepositRequest:
    """Move PENDING to a final state. Only one caller can ever win this UPDATE."""
    result = await s.execute(
        update(DepositRequest)
        .where(DepositRequest.id == deposit_id, DepositRequest.status == "PENDING",
               accounts.deposit_scope(scope))
        .values(reviewed_by=reviewer,
                reviewed_at=datetime.now(timezone.utc).replace(tzinfo=None), **values))
    deposit = await s.get(DepositRequest, deposit_id)
    if not deposit:
        raise LookupError("No such deposit.")
    if result.rowcount != 1:
        if deposit.status == "PENDING":
            raise DepositError("This request belongs to another account.")
        raise DepositError(f"Already {deposit.status.lower()}.")
    return deposit


async def _result(s, deposit) -> dict:
    user = await s.get(User, deposit.user_id)
    return {"id": deposit.id, "telegram_id": user.telegram_id, "status": deposit.status,
            "claimed_amount": deposit.claimed_amount, "verified_amount": deposit.verified_amount,
            "reject_reason": deposit.reject_reason}


async def _pay_referral(s, user_id: int, amount: int) -> dict | None:
    """Reward the inviter for this user's first approved deposit, at most once."""
    commission = amount * config.REFERRAL_PERCENT // 100
    referral = await s.get(Referral, user_id)
    if not referral or not commission:
        return None
    inviter = await s.get(User, referral.referrer_id)
    if inviter.blocked:
        return None
    claimed = await s.execute(
        update(Referral).where(Referral.user_id == user_id, Referral.paid_at.is_(None))
        .values(commission=commission,
                paid_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    if claimed.rowcount != 1:
        return None
    await post_entry(s, inviter.id, commission, "ADJUSTMENT", f"referral:{user_id}")
    return {"telegram_id": inviter.telegram_id, "commission": commission}


async def approve_deposit(Session, deposit_id: int, reviewer: str, verified_amount: int,
                          scope=None) -> dict:
    check_amount(verified_amount)
    async with Session.begin() as s:
        deposit = await _claim(s, deposit_id, reviewer, scope, status="APPROVED",
                               verified_amount=verified_amount)
        await post_entry(s, deposit.user_id, verified_amount, "DEPOSIT_APPROVAL",
                         f"deposit:{deposit.id}")
        reward = await _pay_referral(s, deposit.user_id, verified_amount)
        return await _result(s, deposit) | {"referral": reward}


async def reject_deposit(Session, deposit_id: int, reviewer: str, reason: str,
                         scope=None) -> dict:
    reason = reason.strip()[:200]
    if not reason:
        raise DepositError("A reason is required.")
    async with Session.begin() as s:
        deposit = await _claim(s, deposit_id, reviewer, scope, status="REJECTED", reject_reason=reason)
        return await _result(s, deposit)


async def withdraw(Session, telegram_id: int, amount: int) -> str | None:
    """Hold the funds until an admin decides. Returns an error message or None."""
    try:
        async with Session.begin() as s:
            user = await s.scalar(by_telegram(telegram_id))
            if problem := account_problem(user):
                return problem
            payment = Payment(user_id=user.id, kind="withdraw", amount=amount,
                              status="pending", reference="")
            s.add(payment)
            await s.flush()
            await post_entry(s, user.id, -amount, "SPEND", f"withdraw:{payment.id}")
            if holder_id := await accounts.pick_payer(s):
                s.add(WithdrawHolder(payment_id=payment.id, holder_id=holder_id))
    except InsufficientFunds:
        return "Not enough balance."
    return None


async def decide(Session, payment_id: int, approve: bool, scope=None,
                 actor: str = "") -> bool:
    """Approve or reject a withdrawal exactly once."""
    async with Session.begin() as s:
        result = await s.execute(
            update(Payment)
            .where(Payment.id == payment_id, Payment.kind == "withdraw",
                   Payment.status == "pending", accounts.withdraw_scope(scope))
            .values(status="paid" if approve else "rejected"))
        if result.rowcount != 1:
            return False
        payment = await s.get(Payment, payment_id)
        if link := await s.get(WithdrawHolder, payment_id):
            link.decided_by = actor
            link.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
        if approve:
            user = await s.get(User, payment.user_id)
            payment.reference = gateway.payout(user.phone, payment.amount)
        else:
            await post_entry(s, payment.user_id, payment.amount, "ADJUSTMENT",
                             f"refund-withdraw:{payment.id}")
    return True


async def recent_payments(s, user_id: int, limit: int) -> list[dict]:
    """Withdrawals and deposit requests, newest first."""
    payments = await s.scalars(select(Payment).where(Payment.user_id == user_id)
                               .order_by(Payment.id.desc()).limit(limit))
    deposits = await s.scalars(select(DepositRequest).where(DepositRequest.user_id == user_id)
                               .order_by(DepositRequest.id.desc()).limit(limit))
    rows = [(p.created_at, p.kind, p.amount, p.status) for p in payments]
    rows += [(d.created_at, "deposit", d.verified_amount or d.claimed_amount, d.status.lower())
             for d in deposits]
    rows.sort(key=lambda r: r[0], reverse=True)
    return [{"kind": k, "amount": a, "status": st, "date": at.strftime("%d %b")}
            for at, k, a, st in rows[:limit]]


async def summary(Session, telegram_id):
    async with Session() as s:
        user = await s.scalar(by_telegram(telegram_id))
        return {"full_name": user.full_name, "phone": user.phone,
                "payments": await recent_payments(s, user.id, 10)}
