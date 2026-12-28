from datetime import datetime

from sqlalchemy import DDL, BigInteger, CheckConstraint, ForeignKey, Index, UniqueConstraint, event, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    full_name: Mapped[str | None]
    phone: Mapped[str | None] = mapped_column(unique=True)
    blocked: Mapped[bool] = mapped_column(default=False)


class Wallet(Base):
    """Cached balance. Only app.services.ledger.post_entry may change it."""
    __tablename__ = "wallets"
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_wallet_balance"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    balance: Mapped[int] = mapped_column(default=0)


class WalletLedger(Base):
    """Append-only audit trail. Database triggers reject UPDATE and DELETE."""
    __tablename__ = "wallet_ledger"
    __table_args__ = (
        CheckConstraint("entry_type IN ('DEPOSIT_APPROVAL', 'SPEND', 'ADJUSTMENT')",
                        name="ck_ledger_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    delta: Mapped[int]
    entry_type: Mapped[str]
    # e.g. "welcome:5", "join:12:5", "win:12:5", "deposit:7"
    reference_id: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class DepositRequest(Base):
    __tablename__ = "deposit_requests"
    __table_args__ = (
        UniqueConstraint("provider", "tx_ref", name="uq_deposit_provider_tx"),
        CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_deposit_status"),
        CheckConstraint("claimed_amount > 0", name="ck_deposit_claimed"),
        Index("ix_deposit_status", "status", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    provider: Mapped[str]
    tx_ref: Mapped[str]
    claimed_amount: Mapped[int]
    verified_amount: Mapped[int | None]
    proof_file_id: Mapped[str | None]
    proof_mime: Mapped[str | None]
    status: Mapped[str] = mapped_column(default="PENDING")
    reviewed_by: Mapped[str | None]
    reviewed_at: Mapped[datetime | None]
    reject_reason: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Round(Base):
    __tablename__ = "rounds"

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(default="waiting")
    seed: Mapped[str]


class BalanceAdjustment(Base):
    __tablename__ = "balance_adjustments"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    delta: Mapped[int]
    reason: Mapped[str]
    admin: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Provider(Base):
    """Payment services managed by the super admin. Never renamed, only disabled."""
    __tablename__ = "providers"

    name: Mapped[str] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(default=True)


class Holder(Base):
    """A payment account that receives deposits and pays withdrawals."""
    __tablename__ = "holders"
    __table_args__ = (UniqueConstraint("provider", "account_number", name="uq_holder_account"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    holder_name: Mapped[str]
    account_name: Mapped[str] = mapped_column(default="")  # no longer used
    provider: Mapped[str]
    account_number: Mapped[str]
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class DepositHolder(Base):
    __tablename__ = "deposit_holders"

    deposit_id: Mapped[int] = mapped_column(ForeignKey("deposit_requests.id"), primary_key=True)
    holder_id: Mapped[int] = mapped_column(ForeignKey("holders.id"), index=True)


class WithdrawHolder(Base):
    __tablename__ = "withdraw_holders"

    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"), primary_key=True)
    holder_id: Mapped[int] = mapped_column(ForeignKey("holders.id"), index=True)
    decided_by: Mapped[str | None]
    decided_at: Mapped[datetime | None]


class SuperGame(Base):
    __tablename__ = "super_games"

    round_id: Mapped[int] = mapped_column(ForeignKey("rounds.id"), primary_key=True)
    starts_at: Mapped[datetime]  # UTC
    price: Mapped[int]
    prize: Mapped[int | None]  # guaranteed prize; None = share of ticket sales
    lines: Mapped[int]
    min_tickets: Mapped[int]
    status: Mapped[str] = mapped_column(default="scheduled")  # finished / cancelled
    created_by: Mapped[str]


class SuperTicket(Base):
    __tablename__ = "super_tickets"

    game_id: Mapped[int] = mapped_column(ForeignKey("super_games.round_id"), primary_key=True)
    card_no: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))


class Referral(Base):
    """One inviter per new user. commission/paid_at are set when the reward is paid."""
    __tablename__ = "referrals"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)  # invited
    referrer_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    commission: Mapped[int | None]
    paid_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class RoundResult(Base):
    """Money summary of a finished round: pot = payout + fee."""
    __tablename__ = "round_results"

    round_id: Mapped[int] = mapped_column(ForeignKey("rounds.id"), primary_key=True)
    stake: Mapped[int]
    players: Mapped[int]
    winners: Mapped[int]
    pot: Mapped[int]
    payout: Mapped[int]  # total paid to winners
    fee: Mapped[int]     # system profit
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Payment(Base):
    """Withdrawals. Old "deposit" rows from the fake gateway are kept as history."""
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str]  # deposit (legacy) / withdraw
    amount: Mapped[int]
    status: Mapped[str]  # pending / paid / rejected
    reference: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


for _op in ("update", "delete"):
    event.listen(WalletLedger.__table__, "after_create", DDL(
        f"CREATE TRIGGER wallet_ledger_no_{_op} BEFORE {_op.upper()} ON wallet_ledger "
        "BEGIN SELECT RAISE(ABORT, 'wallet_ledger is append-only'); END"
    ).execute_if(dialect="sqlite"))

event.listen(WalletLedger.__table__, "after_create", DDL(
    "CREATE OR REPLACE FUNCTION wallet_ledger_immutable() RETURNS trigger AS $$ "
    "BEGIN RAISE EXCEPTION 'wallet_ledger is append-only'; END $$ LANGUAGE plpgsql"
).execute_if(dialect="postgresql"))
event.listen(WalletLedger.__table__, "after_create", DDL(
    "CREATE TRIGGER wallet_ledger_no_change BEFORE UPDATE OR DELETE ON wallet_ledger "
    "FOR EACH ROW EXECUTE FUNCTION wallet_ledger_immutable()"
).execute_if(dialect="postgresql"))
