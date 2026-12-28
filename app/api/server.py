import asyncio
import time
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import config
from app.bot.handlers import router
from app.bot import notify
from app.db.session import Session, init_db
from app.game import logic
from app.game.room import Room
from app.game.superbingo import SuperManager
from app.services.users import register
from app.services import wallet
from app.api.admin import router as admin_router
from app.api.history import history

rooms = {stake: Room(Session, stake) for stake in config.STAKES}
supers = SuperManager(Session)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    await next(iter(rooms.values())).recover()
    await supers.load()
    task = None
    if config.BOT_TOKEN and "TEST" not in config.BOT_TOKEN:
        dispatcher = Dispatcher()
        dispatcher.include_router(router)
        app.state.bot = Bot(config.BOT_TOKEN)  # the admin API uses it for proofs and notices
        task = asyncio.create_task(
            dispatcher.start_polling(app.state.bot, handle_signals=False))
    else:
        print("Placeholder token: web preview only, bot not started.")
    yield
    if task:
        task.cancel()


app = FastAPI(lifespan=lifespan)
app.state.bot = None
app.state.supers = supers
app.state.rooms = rooms
app.include_router(admin_router)


async def current_user(request: Request, x_init_data: str = Header("")):
    if x_init_data:
        try:
            data = safe_parse_webapp_init_data(config.BOT_TOKEN, x_init_data)
        except ValueError:
            raise HTTPException(401, "Invalid Telegram login")
        if time.time() - data.auth_date.timestamp() > 86400:
            raise HTTPException(401, "Login expired. Reopen the game.")
        uid, name = data.user.id, data.user.first_name
    elif config.DEV_MODE and request.url.hostname in ("localhost", "127.0.0.1"):
        uid, name = 1, "Tester"
    else:
        raise HTTPException(401, "Open this game inside Telegram")
    await register(Session, uid, name)
    return uid, name


@app.get("/")
async def index():
    return FileResponse("webapp/index.html", headers={"Cache-Control": "no-store"})


def get_room(stake: int | None = None, game: int | None = None) -> Room:
    room = supers.rooms.get(game) if game else rooms.get(stake)
    if not room:
        raise HTTPException(404, "No such game")
    return room


@app.get("/api/super", dependencies=[Depends(current_user)])
async def super_games():
    return supers.listing()


@app.get("/api/rooms")
async def lobby(user=Depends(current_user)):
    states = [await r.state(user[0]) for r in rooms.values()]
    return [{k: s[k] for k in ("stake", "status", "sold", "prize", "balance")} for s in states]


@app.get("/api/state")
async def state(stake: int | None = None, game: int | None = None, user=Depends(current_user)):
    return {**await get_room(stake, game).state(user[0]), "super": bool(game)}


@app.get("/api/card/{number}", dependencies=[Depends(current_user)])
async def card(number: int):
    if not 1 <= number <= config.CARD_COUNT:
        raise HTTPException(404, "No such card")
    return logic.card_for(number)


class Join(BaseModel):
    stake: int | None = None
    game: int | None = None
    cards: list[int] = Field(min_length=1, max_length=100)


@app.post("/api/join")
async def join(body: Join, user=Depends(current_user)):
    room = get_room(body.stake, body.game)
    error = await room.join(*user, body.cards)
    if error:
        raise HTTPException(400, error)
    return {**await room.state(user[0]), "super": bool(body.game)}


class Money(BaseModel):
    amount: int = Field(ge=10, le=10000)


@app.get("/api/wallet")
async def get_wallet(user=Depends(current_user)):
    return await wallet.summary(Session, user[0])


@app.get("/api/history")
async def get_history(user=Depends(current_user)):
    return await history(Session, user[0])


# There is deliberately no deposit endpoint: deposits need admin approval (bot: /deposit).
@app.post("/api/withdraw")
async def withdraw(body: Money, user=Depends(current_user)):
    error = await wallet.withdraw(Session, user[0], body.amount)
    if error:
        raise HTTPException(400, error)
    await notify.new_withdrawal(app.state.bot, Session, user[0])
    return {"ok": True}
