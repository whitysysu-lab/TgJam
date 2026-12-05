import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx
import yt_dlp
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger(__name__)

ALLOWED_SC_HOSTS = ("sndcdn.com", "soundcloud.com")


class SoundCloudService:
    def __init__(self) -> None:
        self._search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._track_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._search_ttl = 900.0   # 15 минут
        self._track_ttl = 1200.0   # 20 минут

    def _cleanup_cache(self, cache: dict[str, tuple[float, Any]], ttl: float, max_items: int = 200) -> None:
        now = time.time()
        expired = [k for k, (ts, _) in cache.items() if now - ts > ttl]
        for k in expired:
            cache.pop(k, None)
        if len(cache) > max_items:
            oldest = sorted(cache.items(), key=lambda item: item[1][0])[: len(cache) - max_items]
            for k, _ in oldest:
                cache.pop(k, None)

    @staticmethod
    def _best_artwork(entry: dict[str, Any]) -> str | None:
        thumb = entry.get("thumbnail")
        if thumb:
            return thumb.replace("-large.", "-t500x500.")
        thumbs = entry.get("thumbnails") or []
        if thumbs:
            url = thumbs[-1].get("url")
            if url:
                return url.replace("-large.", "-t500x500.")
        return None

    @staticmethod
    def _is_preview(entry: dict[str, Any], stream_url: str = "") -> bool:
        duration = int(entry.get("duration") or 0)
        if "/preview/" in stream_url:
            return True
        if 0 < duration <= 31:
            return True
        return False

    def _search_sync(self, query: str, limit: int) -> list[dict[str, Any]]:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "default_search": f"scsearch{limit}",
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            data = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
        entries = (data or {}).get("entries") or []
        results: list[dict[str, Any]] = []
        for entry in entries:
            if not entry:
                continue
            url = entry.get("url") or entry.get("webpage_url")
            if not url or not url.startswith("http"):
                continue
            duration = int(entry.get("duration") or 0)
            results.append(
                {
                    "url": url,
                    "title": entry.get("title") or "Без названия",
                    "artist": entry.get("uploader") or entry.get("channel") or "SoundCloud",
                    "artwork": self._best_artwork(entry),
                    "duration": duration,
                    "is_preview": self._is_preview(entry),
                }
            )
        return results

    async def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        key = f"{query.strip().lower()}::{limit}"
        now = time.time()
        cached = self._search_cache.get(key)
        if cached and now - cached[0] < self._search_ttl:
            return cached[1]

        results = await asyncio.to_thread(self._search_sync, query.strip(), limit)
        self._cleanup_cache(self._search_cache, self._search_ttl)
        self._search_cache[key] = (now, results)
        return results

    def _resolve_sync(self, track_url: str) -> dict[str, Any]:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "format": "http_mp3_1_0/bestaudio[protocol=https]/bestaudio/best",
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(track_url, download=False)

        if not info:
            raise ValueError("Трек не найден")

        # Если передали плейлист, берем первый трек
        if info.get("_type") == "playlist" and info.get("entries"):
            info = info["entries"][0]

        formats = info.get("formats") or []
        chosen = None

        # 1) Предпочитаем прямой прогрессивный MP3 (идеально для HTML5 Audio + Range)
        for fmt in reversed(formats):
            proto = fmt.get("protocol", "")
            ext = fmt.get("ext", "")
            f_url = fmt.get("url", "")
            if proto in ("http", "https") and ext == "mp3" and f_url:
                chosen = fmt
                break

        # 2) Иначе берем HLS (m3u8) или любой доступный аудиопоток
        if chosen is None:
            for fmt in reversed(formats):
                f_url = fmt.get("url", "")
                if f_url:
                    chosen = fmt
                    break

        stream_url = (chosen or {}).get("url") or info.get("url")
        if not stream_url:
            raise ValueError("Не удалось получить ссылку на аудиопоток")

        is_hls = (
            ".m3u8" in stream_url
            or "m3u8" in str((chosen or {}).get("protocol", ""))
            or "hls" in str((chosen or {}).get("format_id", "")).lower()
        )

        return {
            "url": info.get("webpage_url") or track_url,
            "stream_url": stream_url,
            "is_hls": is_hls,
            "title": info.get("title") or "Без названия",
            "artist": info.get("uploader") or "SoundCloud",
            "artwork": self._best_artwork(info),
            "duration": int(info.get("duration") or 0),
            "is_preview": self._is_preview(info, stream_url),
        }

    async def resolve_track(self, track_url: str, force_refresh: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force_refresh:
            cached = self._track_cache.get(track_url)
            if cached and now - cached[0] < self._track_ttl:
                return cached[1]

        info = await asyncio.to_thread(self._resolve_sync, track_url)
        self._cleanup_cache(self._track_cache, self._track_ttl)
        self._track_cache[track_url] = (now, info)
        return info

    @staticmethod
    def _validate_sc_host(target_url: str) -> None:
        host = (urlparse(target_url).hostname or "").lower()
        if not any(host == d or host.endswith("." + d) for d in ALLOWED_SC_HOSTS):
            raise HTTPException(status_code=403, detail="Запрещённый домен потока")

    async def proxy_stream(self, track_url: str, request: Request) -> Response:
        try:
            info = await self.resolve_track(track_url)
        except Exception as exc:
            logger.exception("Ошибка извлечения SoundCloud потока: %s", exc)
            raise HTTPException(status_code=502, detail="Не удалось получить поток SoundCloud") from exc

        stream_url = info["stream_url"]
        self._validate_sc_host(stream_url)

        if info["is_hls"]:
            return await self._proxy_hls_playlist(stream_url)

        return await self._proxy_progressive(stream_url, request, track_url)

    async def _proxy_hls_playlist(self, playlist_url: str) -> Response:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(playlist_url)
            if resp.status_code >= 400:
                raise HTTPException(status_code=502, detail="Ошибка загрузки HLS-плейлиста")
            lines = resp.text.splitlines()

        rewritten: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                rewritten.append(line)
            else:
                abs_url = urljoin(playlist_url, stripped)
                rewritten.append(f"/api/proxy-segment?u={quote(abs_url, safe='')}")

        return Response(
            content="\n".join(rewritten),
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    async def _proxy_progressive(self, stream_url: str, request: Request, track_url: str) -> StreamingResponse:
        headers: dict[str, str] = {"User-Agent": "Mozilla/5.0"}
        range_header = request.headers.get("range")
        if range_header:
            headers["Range"] = range_header

        client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
        req = client.build_request("GET", stream_url, headers=headers)
        upstream = await client.send(req, stream=True)

        # Если ссылка протухла (403/404), пробуем обновить её один раз
        if upstream.status_code in (401, 403, 404):
            await upstream.aclose()
            info = await self.resolve_track(track_url, force_refresh=True)
            req = client.build_request("GET", info["stream_url"], headers=headers)
            upstream = await client.send(req, stream=True)

        if upstream.status_code >= 400:
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail="Источник аудио временно недоступен")

        resp_headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        for h in ("content-length", "content-range", "content-type"):
            if h in upstream.headers:
                resp_headers[h.title()] = upstream.headers[h]

        async def body_iterator():
            try:
                async for chunk in upstream.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            body_iterator(),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "audio/mpeg"),
            headers=resp_headers,
        )

    async def proxy_segment(self, segment_url: str) -> StreamingResponse:
        self._validate_sc_host(segment_url)
        client = httpx.AsyncClient(timeout=25.0, follow_redirects=True)
        req = client.build_request("GET", segment_url, headers={"User-Agent": "Mozilla/5.0"})
        upstream = await client.send(req, stream=True)
        if upstream.status_code >= 400:
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail="Ошибка загрузки аудиосегмента")

        async def segment_iter():
            try:
                async for chunk in upstream.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            segment_iter(),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "audio/mpeg"),
            headers={"Cache-Control": "public, max-age=300"},
        )


soundcloud_service = SoundCloudService()
