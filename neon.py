import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import asyncpg

from app.config import settings

logger = logging.getLogger(__name__)


def _sanitize_dsn(dsn: str) -> str:
    """Убирает параметры вроде channel_binding, которые могут не поддерживаться asyncpg."""
    parsed = urlparse(dsn)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "channel_binding"]
    return urlunparse(parsed._replace(query=urlencode(params)))


class NeonDB:
    def __init__(self) -> None:
        self.pool: asyncpg.Pool | None = None

    @property
    def enabled(self) -> bool:
        return self.pool is not None

    async def connect(self) -> None:
        if not settings.DATABASE_URL:
            logger.warning("DATABASE_URL не задан — избранное и история будут отключены.")
            return
        dsn = _sanitize_dsn(settings.DATABASE_URL)
        self.pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=1,
            max_size=5,
            command_timeout=30,
        )
        await self._apply_schema()
        logger.info("Подключение к Neon PostgreSQL установлено.")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
            self.pool = None

    async def _apply_schema(self) -> None:
        if not self.pool:
            return
        schema_path = Path(__file__).parent / "schema.sql"
        sql = schema_path.read_text(encoding="utf-8")
        async with self.pool.acquire() as conn:
            await conn.execute(sql)

    async def upsert_user(
        self,
        telegram_id: int,
        first_name: str,
        username: str | None = None,
        photo_url: str | None = None,
    ) -> None:
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO users (telegram_id, username, first_name, photo_url, last_seen_at)
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    first_name = EXCLUDED.first_name,
                    photo_url = COALESCE(EXCLUDED.photo_url, users.photo_url),
                    last_seen_at = NOW()
                """,
                telegram_id,
                username,
                first_name,
                photo_url,
            )

    async def save_room(self, room_id: str, host_id: int | None, title: str = "Jam Room") -> None:
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO rooms (room_id, host_id, title, last_active_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (room_id) DO UPDATE SET
                    last_active_at = NOW()
                """,
                room_id,
                host_id,
                title,
            )

    async def add_history(self, room_id: str, added_by: int | None, track: dict[str, Any]) -> None:
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO play_history (room_id, added_by, track_url, title, artist, artwork_url, duration)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                room_id,
                added_by,
                track["url"],
                track.get("title", "Без названия"),
                track.get("artist", "SoundCloud"),
                track.get("artwork"),
                int(track.get("duration") or 0),
            )

    async def get_history(self, room_id: str, limit: int = 20) -> list[dict[str, Any]]:
        if not self.pool:
            return []
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT track_url AS url, title, artist, artwork_url AS artwork, duration, played_at
                FROM play_history
                WHERE room_id = $1
                ORDER BY played_at DESC
                LIMIT $2
                """,
                room_id,
                limit,
            )
            return [dict(r) for r in rows]

    async def list_favorites(self, telegram_id: int) -> list[dict[str, Any]]:
        if not self.pool:
            return []
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT track_url AS url, title, artist, artwork_url AS artwork, duration
                FROM favorites
                WHERE telegram_id = $1
                ORDER BY created_at DESC
                LIMIT 100
                """,
                telegram_id,
            )
            return [dict(r) for r in rows]

    async def add_favorite(self, telegram_id: int, track: dict[str, Any]) -> None:
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO favorites (telegram_id, track_url, title, artist, artwork_url, duration)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (telegram_id, track_url) DO NOTHING
                """,
                telegram_id,
                track["url"],
                track.get("title", "Без названия"),
                track.get("artist", "SoundCloud"),
                track.get("artwork"),
                int(track.get("duration") or 0),
            )

    async def remove_favorite(self, telegram_id: int, track_url: str) -> None:
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM favorites WHERE telegram_id = $1 AND track_url = $2",
                telegram_id,
                track_url,
            )


db = NeonDB()
