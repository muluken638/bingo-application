"""Manual payment rules, plus the fake payout used for withdrawals.

No payment app is connected. Deposits are checked by a human; payouts are NOT sent.
"""
import re
import unicodedata
import uuid

from app import config


def normalize_provider(value: str, names: list[str] | None = None) -> str | None:
    """Map user input to the configured spelling, so "telebirr " cannot dodge UNIQUE."""
    wanted = " ".join(value.split()).casefold()
    return next((p for p in (config.PAYMENT_PROVIDERS if names is None else names) if p.casefold() == wanted), None)


def normalize_tx_ref(value: str) -> str | None:
    """Uppercase, without spaces or hyphens. None if it cannot be a transaction number."""
    ref = re.sub(r"[\s\-]", "", unicodedata.normalize("NFKC", value)).upper()
    return ref if re.fullmatch(r"[A-Z0-9]{6,40}", ref) else None


class FakeGateway:
    def payout(self, phone: str, amount: int) -> str:
        return f"FAKE-OUT-{uuid.uuid4().hex[:10]}"


gateway = FakeGateway()
