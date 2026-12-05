import asyncio
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from app.config import settings
from app.db.neon import db

logger = logging.getLogger(__name__)


@dataclass
class Participant:
    user_id: int
    first_name: str
    username: str | None
    photo_url: str | None
    ws: WebSocket


@dataclass
class Room:
    room_id: str
    host_id: int | None
    host_only: bool = False
    current_track: dict[str, Any] | None = None
    queue: list[dict[str, Any]] = field(default_factory=list)
    is_playing: bool = False
    position: float = 0.0
    updated_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    participants: dict[int, Participant] = field(default_factory=dict)

    def current_position(self) -> float:
        if not self.current_track:
            return 0.0
        pos = self.position
        if self.is_playing:
            pos += max(0.0, time.time() - self.updated_at)
        duration = float(self.current_track.get("duration") or 0)
        if duration > 0:
            pos = min(pos, duration)
        return round(pos, 3)

    def can_control(self, user_id: int) -> bool:
        if not self.host_only:
            return True
        return self.host_id is None or self.host_id == user_id

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "state",
            "room_id": self.room_id,
            "host_id": self.host_id,
            "host_only": self.host_only,
            "current_track": self.current_track,
            "queue": self.queue,
            "is_playing": self.is_playing,
            "position": self.position,
            "updated_at": self.updated_at,
            "server_now": time.time(),
            "participants": [
                {
                    "id": p.user_id,
                    "first_name": p.first_name,
                    "username": p.username,
                    "photo_url": p.photo_url,
                }
                for p in self.participants.values()
            ],
        }

    async def broadcast(self, payload: dict[str, Any] | None = None) -> None:
        data = payload or self.snapshot()
        dead_ids: list[int] = []
        for uid, participant in list(self.participants.items()):
            try:
                await participant.ws.send_json(data)
            except Exception:
                dead_ids.append(uid)
        for uid in dead_ids:
            self.participants.pop(uid, None)

    async def add_participant(self, participant: Participant) -> None:
        if self.host_id is None:
            self.host_id = participant.user_id
        self.participants[participant.user_id] = participant
        self.last_activity = time.time()
        await self.broadcast()

    async def remove_participant(self, user_id: int, ws: WebSocket) -> None:
        existing = self.participants.get(user_id)
        if existing and existing.ws is ws:
            self.participants.pop(user_id, None)
            if self.host_id == user_id and self.participants:
                self.host_id = next(iter(self.participants.keys()))
            self.last_activity = time.time()
            await self.broadcast()

    async def add_track(self, track: dict[str, Any], play_now: bool = False) -> None:
        item = {
            "uid": uuid.uuid4().hex[:10],
            "url": track["url"],
            "title": track.get("title") or "Без названия",
            "artist": track.get("artist") or "SoundCloud",
            "artwork": track.get("artwork"),
            "duration": int(track.get("duration") or 0),
            "is_preview": bool(track.get("is_preview", False)),
            "added_by": track.get("added_by") or "Участник",
            "added_by_id": track.get("added_by_id"),
        }
        self.last_activity = time.time()

        if play_now or self.current_track is None:
            self.current_track = item
            self.position = 0.0
            self.is_playing = True
            self.updated_at = time.time()
            asyncio.create_task(db.add_history(self.room_id, item.get("added_by_id"), item))
        else:
            self.queue.append(item)

        await self.broadcast()

    async def remove_track(self, track_uid: str) -> None:
        self.queue = [t for t in self.queue if t["uid"] != track_uid]
        self.last_activity = time.time()
        await self.broadcast()

    async def play_next(self) -> None:
        self.last_activity = time.time()
        if self.queue:
            next_track = self.queue.pop(0)
            self.current_track = next_track
            self.position = 0.0
            self.is_playing = True
            self.updated_at = time.time()
            asyncio.create_task(db.add_history(self.room_id, next_track.get("added_by_id"), next_track))
        else:
            self.current_track = None
            self.position = 0.0
            self.is_playing = False
            self.updated_at = time.time()
        await self.broadcast()

    async def play(self) -> None:
        if not self.current_track:
            if self.queue:
                await self.play_next()
            return
        if not self.is_playing:
            self.is_playing = True
            self.updated_at = time.time()
            self.last_activity = time.time()
            await self.broadcast()

    async def pause(self) -> None:
        if not self.current_track:
            return
        if self.is_playing:
            self.position = self.current_position()
            self.is_playing = False
            self.updated_at = time.time()
            self.last_activity = time.time()
            await self.broadcast()

    async def seek(self, position: float) -> None:
        if not self.current_track:
            return
        duration = float(self.current_track.get("duration") or 0)
        clamped = max(0.0, float(position))
        if duration > 0:
            clamped = min(clamped, duration)
        self.position = clamped
        self.updated_at = time.time()
        self.last_activity = time.time()
        await self.broadcast()

    async def toggle_host_only(self, user_id: int) -> None:
        if self.host_id != user_id:
            return
        self.host_only = not self.host_only
        self.last_activity = time.time()
        await self.broadcast()


class RoomManager:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}

    def _gen_id(self) -> str:
        return secrets.token_urlsafe(5).replace("-", "").replace("_", "")[:8].lower()

    def create_room(self, host_id: int | None = None) -> Room:
        room_id = self._gen_id()
        while room_id in self.rooms:
            room_id = self._gen_id()
        room = Room(room_id=room_id, host_id=host_id)
        self.rooms[room_id] = room
        asyncio.create_task(db.save_room(room_id, host_id))
        return room

    def get_or_create_room(self, room_id: str, host_id: int | None = None) -> Room:
        clean_id = "".join(ch for ch in room_id.lower() if ch.isalnum())[:16]
        if not clean_id:
            return self.create_room(host_id=host_id)
        room = self.rooms.get(clean_id)
        if room is None:
            room = Room(room_id=clean_id, host_id=host_id)
            self.rooms[clean_id] = room
            asyncio.create_task(db.save_room(clean_id, host_id))
        return room

    def find_user_room(self, user_id: int) -> Room | None:
        for room in self.rooms.values():
            if user_id in room.participants or room.host_id == user_id:
                return room
        return None

    async def cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(300)
            now = time.time()
            stale = [
                rid
                for rid, room in self.rooms.items()
                if not room.participants and (now - room.last_activity > settings.ROOM_IDLE_TTL_SECONDS)
            ]
            for rid in stale:
                self.rooms.pop(rid, None)
            if stale:
                logger.info("Очищено неактивных комнат: %d", len(stale))


room_manager = RoomManager()
