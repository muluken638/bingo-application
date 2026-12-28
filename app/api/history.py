from sqlalchemy import func, select

from app.db.models import Round, User, WalletLedger
from app.services.wallet import recent_payments


async def history(Session, telegram_id: int) -> dict:
    async with Session() as s:
        user = await s.scalar(select(User).where(User.telegram_id == telegram_id))
        entries = {}  # round id -> {"join": -10, "win": 20}
        mine = await s.scalars(select(WalletLedger).where(WalletLedger.user_id == user.id))
        for e in mine:
            kind, _, ref = e.reference_id.partition(":")
            if kind in ("join", "win"):
                game = entries.setdefault(int(ref.split(":")[0]), {})
                game[kind] = game.get(kind, 0) + e.delta
        games = []
        for round_id in sorted(entries, reverse=True)[:30]:
            e = entries[round_id]
            status = (await s.get(Round, round_id)).status
            if status == "finished":
                result = "won" if "win" in e else "lost"
                net = e.get("join", 0) + e.get("win", 0)
            else:
                result = "refunded" if status == "cancelled" else "playing"
                net = 0 if status == "cancelled" else e.get("join", 0)
            games.append({"round": round_id, "result": result, "net": net})
        payments = await recent_payments(s, user.id, 30)
        total = func.sum(WalletLedger.delta)
        top = await s.execute(
            select(User.full_name, total, func.count())
            .join(WalletLedger, WalletLedger.user_id == User.id)
            .where(WalletLedger.reference_id.like("win:%"))
            .group_by(User.id).order_by(total.desc()).limit(5))
        return {
            "games": games,
            "payments": payments,
            "top": [{"name": (n or "Player").split()[0], "total": t, "wins": w}
                    for n, t, w in top],
        }
