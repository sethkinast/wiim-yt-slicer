"""FastAPI microservice exposing YouTube HLS chapter slicing for WiiM Amp."""

from __future__ import annotations

import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from app.slicer import SlicedSession, SlicerError, build_session_from_url
from app.wiim import WiimError, enqueue_m3u_playlist

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("wiim-yt-slicer")

CACHE_TTL_SECONDS = 21600  # 6 hours (matches typical YouTube signed URL lifetime)
YTDLP_FORMAT = "bestaudio[protocol^=m3u8]/bestaudio"


@dataclass(frozen=True)
class Settings:
    """Service configuration loaded from environment variables."""

    wiim_host: str
    public_base_url: str

    @classmethod
    def from_env(cls, *, strict: bool = True) -> "Settings":
        wiim_host = os.environ.get("WIIM_HOST", "").strip()
        public_base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")

        if strict:
            missing = []
            if not wiim_host:
                missing.append("WIIM_HOST")
            if not public_base_url:
                missing.append("PUBLIC_BASE_URL")
            if missing:
                raise RuntimeError(
                    f"Missing required environment variable(s): {', '.join(missing)}"
                )

        return cls(
            wiim_host=wiim_host,
            public_base_url=public_base_url,
        )


@dataclass
class _CacheEntry:
    session: SlicedSession
    expires_at: float


class SessionCache:
    """Simple in-memory TTL cache for sliced HLS sessions."""

    def __init__(self, ttl_seconds: int) -> None:
        self._ttl_seconds = ttl_seconds
        self._entries: dict[str, _CacheEntry] = {}

    def _evict_expired(self, now: float) -> None:
        expired_keys = [
            key for key, entry in self._entries.items() if entry.expires_at <= now
        ]
        for key in expired_keys:
            del self._entries[key]

    def generate_session_id(self) -> str:
        now = time.monotonic()
        self._evict_expired(now)
        for _ in range(16):
            candidate = uuid.uuid4().hex[:8]
            if candidate not in self._entries:
                return candidate
        return uuid.uuid4().hex

    def set(self, session_id: str, session: SlicedSession) -> None:
        now = time.monotonic()
        self._evict_expired(now)
        self._entries[session_id] = _CacheEntry(
            session=session,
            expires_at=now + self._ttl_seconds,
        )

    def get(self, session_id: str) -> SlicedSession | None:
        now = time.monotonic()
        entry = self._entries.get(session_id)
        if entry is None:
            return None
        if entry.expires_at <= now:
            del self._entries[session_id]
            return None
        return entry.session

    def __len__(self) -> int:
        self._evict_expired(time.monotonic())
        return len(self._entries)


class EnqueueRequest(BaseModel):
    url: str = Field(..., description="YouTube video URL to extract and play")
    wiim_host: str | None = Field(
        default=None,
        description="Optional override IP or hostname for the target WiiM Amp",
    )


class TrackResponse(BaseModel):
    index: int
    title: str
    start_time: float
    end_time: float


class EnqueueResponse(BaseModel):
    session_id: str
    video_title: str
    track_count: int
    playlist_url: str
    tracks: list[TrackResponse]


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="Invalid URL: must be an absolute http:// or https:// URL.",
        )
    return cleaned


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if app.state.settings is None:
            app.state.settings = Settings.from_env(strict=True)
            app.state.cache = SessionCache(CACHE_TTL_SECONDS)
        logger.info(
            "wiim-yt-slicer ready (wiim_host=%s, public_base_url=%s, ttl=%ds)",
            app.state.settings.wiim_host,
            app.state.settings.public_base_url,
            CACHE_TTL_SECONDS,
        )
        yield

    app = FastAPI(
        title="wiim-yt-slicer",
        description=(
            "Lightweight microservice that slices YouTube audio-only HLS manifests "
            "into virtual per-chapter .m3u8 playlists and enqueues them on a WiiM Amp."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.cache = SessionCache(CACHE_TTL_SECONDS) if settings is not None else None

    def _get_runtime() -> tuple[Settings, SessionCache]:
        if app.state.settings is None or app.state.cache is None:
            app.state.settings = Settings.from_env(strict=True)
            app.state.cache = SessionCache(CACHE_TTL_SECONDS)
        return app.state.settings, app.state.cache

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/enqueue", response_model=EnqueueResponse)
    async def enqueue(payload: EnqueueRequest) -> EnqueueResponse:
        runtime_settings, cache = _get_runtime()
        video_url = _validate_http_url(payload.url)
        target_wiim = (payload.wiim_host or runtime_settings.wiim_host).strip()
        if not target_wiim:
            raise HTTPException(
                status_code=400,
                detail="Target WiiM host is missing (set WIIM_HOST or pass wiim_host).",
            )

        session_id = cache.generate_session_id()
        public_base = runtime_settings.public_base_url.rstrip("/")

        try:
            session = await build_session_from_url(
                url=video_url,
                session_id=session_id,
                public_base_url=public_base,
                ytdlp_format=YTDLP_FORMAT,
            )
        except SlicerError as exc:
            logger.exception("Failed to slice YouTube URL %s", video_url)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        cache.set(session_id, session)
        playlist_url = f"{public_base}/sessions/{session_id}/playlist.m3u"

        try:
            wiim_reply = await enqueue_m3u_playlist(
                wiim_host=target_wiim,
                m3u_url=playlist_url,
            )
            logger.info(
                "Enqueued session %s (%d tracks) on %s -> %s",
                session_id,
                len(session.tracks),
                target_wiim,
                wiim_reply,
            )
        except (WiimError, ValueError) as exc:
            logger.exception("Failed to enqueue session %s on %s", session_id, target_wiim)
            raise HTTPException(
                status_code=502,
                detail=f"{exc} (playlist ready at {playlist_url})",
            ) from exc

        return EnqueueResponse(
            session_id=session_id,
            video_title=session.video_title,
            track_count=len(session.tracks),
            playlist_url=playlist_url,
            tracks=[
                TrackResponse(
                    index=t.index,
                    title=t.title,
                    start_time=t.start_time,
                    end_time=t.end_time,
                )
                for t in session.tracks
            ],
        )

    @app.get("/sessions/{session_id}/playlist.m3u")
    async def get_playlist(session_id: str) -> Response:
        _, cache = _get_runtime()
        session = cache.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found or expired.")
        return Response(
            content=session.playlist_m3u,
            media_type="audio/x-mpegurl; charset=utf-8",
        )

    @app.get("/sessions/{session_id}/chapters/{index}.m3u8")
    async def get_chapter(session_id: str, index: int) -> Response:
        _, cache = _get_runtime()
        session = cache.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found or expired.")
        if index < 0 or index >= len(session.tracks):
            raise HTTPException(status_code=404, detail="Chapter index not found.")
        track = session.tracks[index]
        if track.m3u8_content is None:
            raise HTTPException(
                status_code=404,
                detail="Chapter uses direct upstream URL playback (no virtual .m3u8).",
            )
        return Response(
            content=track.m3u8_content,
            media_type="application/vnd.apple.mpegurl; charset=utf-8",
        )

    return app


app = create_app()
