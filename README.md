# Bingo Mini App (demo money only, no cash value)

1. `python -m venv .venv && source .venv/bin/activate`
2. `pip install -r requirements.txt`
3. In a second terminal: `cloudflared tunnel --url http://localhost:8000` (leave it open)
4. In `.env` set BOT_TOKEN, WEBAPP_URL (the tunnel address) and a strong ADMIN_PASSWORD
5. `python -m app.main`, then send `/start` to your bot

Admin: `<WEBAPP_URL>/admin`. Tests: `python -m pytest`

Manual deposits: see `DEPOSITS.md`.
