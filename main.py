import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import Update
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.bot.auth import verify_init_data
from app.bot.handlers import router as bot_router
from app.config import settings
from app.db.neon import db
from app.services.rooms import Participant, room_manager
from app.services.soundcloud import soundcloud_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

bot: Bot | None = None
dp = Dispatcher()
dp.include_router(bot_router)
bot_username_cache: str = ""


@asynccontextmanager
async def lifespan(_: FastAPI):
    global bot, bot_username_cache
    await db.connect()

    if settings.BOT_TOKEN:
        bot = Bot(
            token=settings.BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        try:
            me = await bot.get_me()
            bot_username_cache = me.username or ""
            if settings.normalized_webapp_url:
                webhook_url = f"{settings.normalized_webapp_url}/webhook/{settings.WEBHOOK_SECRET}"
                await bot.set_webhook(webhook_url, drop_pending_updates=True)
                logger.info("Webhook установлен: %s", webhook_url)
        except Exception as exc:
            logger.error("Не удалось настроить Telegram Bot webhook: %s", exc)
    else:
        logger.warning("BOT_TOKEN не задан — Telegram-бот не запущен.")

    cleanup_task = asyncio.create_task(room_manager.cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        if bot:
            await bot.session.close()
        await db.close()


app = FastAPI(title="TG Jam SoundCloud", lifespan=lifespan)


def get_current_user(x_telegram_init_data: str = Header(default="")) -> dict[str, Any]:
    user = verify_init_data(x_telegram_init_data)
    if not user:
        raise HTTPException(status_code=401, detail="Недействительная подпись Telegram WebApp")
    return user


# ==============================================================================
# HEALTHCHECK (UPTIMEROBOT) & TELEGRAM WEBHOOK
# ==============================================================================


@app.get("/health")
async def healthcheck() -> dict[str, str]:
    """Легковесный эндпоинт для UptimeRobot — не будит Neon SQL."""
    return {"status": "ok"}


@app.post("/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request) -> dict[str, bool]:
    if secret != settings.WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot not initialized")
    data = await request.json()
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


# ==============================================================================
# REST API
# ==============================================================================


@app.get("/api/config")
async def api_config() -> dict[str, Any]:
    return {
        "bot_username": bot_username_cache,
        "db_enabled": db.enabled,
    }


@app.get("/api/search")
async def api_search(
    q: str = Query(..., min_length=1, max_length=120),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    tracks = await soundcloud_service.search(q, limit=12)
    return {"tracks": tracks}


@app.get("/api/stream")
async def api_stream(request: Request, url: str = Query(..., min_length=10)):
    return await soundcloud_service.proxy_stream(url, request)


@app.get("/api/proxy-segment")
async def api_proxy_segment(u: str = Query(..., min_length=10)):
    return await soundcloud_service.proxy_segment(u)


class FavoritePayload(BaseModel):
    url: str
    title: str
    artist: str = "SoundCloud"
    artwork: str | None = None
    duration: int = 0


@app.get("/api/favorites")
async def api_list_favorites(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    items = await db.list_favorites(user["id"])
    return {"favorites": items}


@app.post("/api/favorites")
async def api_add_favorite(
    payload: FavoritePayload,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    await db.upsert_user(user["id"], user["first_name"], user.get("username"), user.get("photo_url"))
    await db.add_favorite(user["id"], payload.model_dump())
    return {"ok": True}


@app.delete("/api/favorites")
async def api_remove_favorite(
    url: str = Query(...),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    await db.remove_favorite(user["id"], url)
    return {"ok": True}


@app.get("/api/rooms/{room_id}/history")
async def api_room_history(
    room_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    items = await db.get_history(room_id, limit=25)
    return {"history": items}


# ==============================================================================
# WEBSOCKET SYNC
# ==============================================================================


@app.websocket("/ws/{room_id}")
async def websocket_room(websocket: WebSocket, room_id: str, initData: str = Query(default="")) -> None:
    user = verify_init_data(initData)
    if not user:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    asyncio.create_task(
        db.upsert_user(user["id"], user["first_name"], user.get("username"), user.get("photo_url"))
    )

    room = room_manager.get_or_create_room(room_id=room_id, host_id=user["id"])
    participant = Participant(
        user_id=user["id"],
        first_name=user["first_name"],
        username=user.get("username"),
        photo_url=user.get("photo_url"),
        ws=websocket,
    )
    await room.add_participant(participant)

    try:
        while True:
            msg = await websocket.receive_json()
            action = msg.get("type")

            if action == "ping":
                await websocket.send_json(
                    {
                        "type": "pong",
                        "client_ts": msg.get("client_ts"),
                        "server_ts": time.time(),
                    }
                )
                continue

            if action == "sync_request":
                await websocket.send_json(room.snapshot())
                continue

            if action == "queue_add":
                track = msg.get("track")
                if isinstance(track, dict) and track.get("url"):
                    track["added_by"] = user["first_name"]
                    track["added_by_id"] = user["id"]
                    play_now = bool(msg.get("play_now", False)) and room.can_control(user["id"])
                    await room.add_track(track, play_now=play_now)
                continue

            if action == "toggle_host_only":
                await room.toggle_host_only(user["id"])
                continue

            # Действия управления воспроизведением
            if not room.can_control(user["id"]):
                await websocket.send_json(
                    {"type": "error", "message": "Управление ограничено хостом комнаты"}
                )
                continue

            if action == "play":
                await room.play()
            elif action == "pause":
                await room.pause()
            elif action == "seek":
                await room.seek(float(msg.get("position", 0.0)))
            elif action == "next":
                await room.play_next()
            elif action == "track_ended":
                # Переключаем только если совпал uid текущего трека (защита от двойного срабатывания)
                ended_uid = msg.get("uid")
                if room.current_track and room.current_track.get("uid") == ended_uid:
                    await room.play_next()
            elif action == "queue_remove":
                uid = msg.get("uid")
                if uid:
                    await room.remove_track(str(uid))

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("WebSocket closed with error: %s", exc)
    finally:
        await room.remove_participant(user["id"], websocket)


# ==============================================================================
# STATIC MINI APP FILES
# ==============================================================================

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
