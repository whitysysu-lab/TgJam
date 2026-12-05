import re

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo

from app.config import settings
from app.services.rooms import room_manager
from app.services.soundcloud import soundcloud_service

router = Router()

SC_URL_RE = re.compile(r"https?://(?:m\.|on\.)?soundcloud\.com/\S+", re.IGNORECASE)


def _room_keyboard(room_id: str, bot_username: str | None = None) -> InlineKeyboardMarkup:
    webapp_url = f"{settings.normalized_webapp_url}/?room={room_id}"
    buttons = [
        [
            InlineKeyboardButton(
                text="Открыть Джем",
                web_app=WebAppInfo(url=webapp_url),
            )
        ]
    ]
    if bot_username:
        share_url = f"https://t.me/{bot_username}?start=room_{room_id}"
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Пригласить друзей",
                    url=f"https://t.me/share/url?url={share_url}&text=Заходи слушать музыку вместе в Джем!",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if not message.from_user:
        return
    args = (message.text or "").split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""

    me = await message.bot.get_me()
    if payload.startswith("room_"):
        room_id = payload.removeprefix("room_")[:16]
        room = room_manager.get_or_create_room(room_id=room_id, host_id=message.from_user.id)
        await message.answer(
            f"Комната <code>{room.room_id}</code> готова. Нажмите кнопку ниже, чтобы подключиться к синхронному прослушиванию.",
            reply_markup=_room_keyboard(room.room_id, me.username),
        )
        return

    room = room_manager.create_room(host_id=message.from_user.id)
    await message.answer(
        "<b>SoundCloud Джем</b>\n\n"
        f"Создана комната <code>{room.room_id}</code>. Откройте Mini App и поделитесь ссылкой с друзьями, "
        "чтобы слушать треки синхронно и собирать общую очередь.\n\n"
        "Команды:\n"
        "/new — создать новую комнату\n"
        "Также можно просто кидать сюда ссылки на SoundCloud — бот добавит их в вашу активную комнату.",
        reply_markup=_room_keyboard(room.room_id, me.username),
    )


@router.message(Command("new"))
async def cmd_new_room(message: Message) -> None:
    if not message.from_user:
        return
    me = await message.bot.get_me()
    room = room_manager.create_room(host_id=message.from_user.id)
    await message.answer(
        f"Новая комната <code>{room.room_id}</code> создана.",
        reply_markup=_room_keyboard(room.room_id, me.username),
    )


@router.message(F.text.regexp(SC_URL_RE))
async def handle_soundcloud_link(message: Message) -> None:
    if not message.from_user or not message.text:
        return
    match = SC_URL_RE.search(message.text)
    if not match:
        return
    sc_url = match.group(0)

    room = room_manager.find_user_room(message.from_user.id)
    if room is None:
        room = room_manager.create_room(host_id=message.from_user.id)

    status_msg = await message.answer("Загружаю метаданные трека из SoundCloud...")
    try:
        info = await soundcloud_service.resolve_track(sc_url)
        track = {
            "url": info["url"],
            "title": info["title"],
            "artist": info["artist"],
            "artwork": info.get("artwork"),
            "duration": info.get("duration", 0),
            "is_preview": info.get("is_preview", False),
            "added_by": message.from_user.first_name,
            "added_by_id": message.from_user.id,
        }
        await room.add_track(track)
        me = await message.bot.get_me()
        await status_msg.edit_text(
            f"Добавлено в комнату <code>{room.room_id}</code>:\n"
            f"<b>{track['title']}</b> — {track['artist']}",
            reply_markup=_room_keyboard(room.room_id, me.username),
        )
    except Exception:
        await status_msg.edit_text("Не удалось обработать ссылку SoundCloud. Проверьте, что трек доступен публично.")
