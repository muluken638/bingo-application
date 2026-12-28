import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///bingo.db")
WELCOME_POINTS = int(os.getenv("WELCOME_POINTS", "100"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
ENTRY_POINTS = int(os.getenv("ENTRY_POINTS", "10"))
MIN_PLAYERS = int(os.getenv("MIN_PLAYERS", "2"))
WAIT_SECONDS = int(os.getenv("WAIT_SECONDS", "20"))
DRAW_SECONDS = float(os.getenv("DRAW_SECONDS", "3"))
DEV_MODE = os.getenv("DEV_MODE", "false").lower() == "true"
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

# Manual deposits (whole ETB, 1 ETB = 1 point)
PAYMENT_PROVIDERS = [p.strip() for p in os.getenv("PAYMENT_PROVIDERS", "Telebirr").split(",")
                     if p.strip()]
DEPOSIT_INSTRUCTIONS = os.getenv("DEPOSIT_INSTRUCTIONS", "")
MIN_DEPOSIT = int(os.getenv("MIN_DEPOSIT", "10"))
MAX_DEPOSIT = int(os.getenv("MAX_DEPOSIT", "10000"))
MAX_PENDING_DEPOSITS = int(os.getenv("MAX_PENDING_DEPOSITS", "3"))
# Extra staff who may review deposits only: "name:password,name2:password"
REVIEWERS = dict(pair.strip().split(":", 1)
                 for pair in os.getenv("REVIEWERS", "").split(",") if ":" in pair)

# House cut from each pot, and the highest stake per card. ENTRY_POINTS is the lowest.
HOUSE_PERCENT = min(50, max(0, int(os.getenv("HOUSE_PERCENT", "20"))))
MAX_STAKE = int(os.getenv("MAX_STAKE", "1000"))
STAKES = [int(x) for x in os.getenv("STAKES", "5,10,50").split(",")]
CARD_COUNT = int(os.getenv("CARD_COUNT", "799"))
MAX_CARDS = int(os.getenv("MAX_CARDS", "10"))  # per player per round
RESULT_SECONDS = int(os.getenv("RESULT_SECONDS", "8"))
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").lstrip("@")
# Paid once to the inviter, on the friend's first approved deposit. 0 turns it off.
REFERRAL_PERCENT = min(50, max(0, int(os.getenv("REFERRAL_PERCENT", "10"))))
# Stakes where a card needs two patterns (lines or four corners) to win
TWO_LINE_STAKES = [int(x) for x in os.getenv("TWO_LINE_STAKES", "5").split(",") if x.strip()]
# Telegram IDs that receive requests and may approve them (send /myid to the bot)
ADMIN_TELEGRAM_IDS = [int(x) for x in os.getenv("ADMIN_TELEGRAM_IDS", "").split(",") if x.strip()]
