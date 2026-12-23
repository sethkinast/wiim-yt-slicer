"""Unit tests for FastAPI endpoints and TTL session caching."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.main import SessionCache, Settings, create_app
from app.slicer import parse_hls_manifest, slice_manifest_by_chapters
from app.wiim import HLS_PROTOCOL_INFO

SAMPLE_MANIFEST = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:6
#EXT-X-MAP:URI="https://rr1.googlevideo.com/init.mp4?sig=init"
#EXTINF:6.000,
https://rr1.googlevideo.com/seg0.m4s?sig=0
#EXTINF:6.000,
https://rr1.googlevideo.com/seg1.m4s?sig=1
#EXT-X-ENDLIST
"""


def _make_settings() -> Settings:
    return Settings(
        wiim_host="192.168.1.50",
        public_base_url="http://wiim-slicer.example.local",
    )


def test_health_endpoint() -> None:
    app = create_app(_make_settings())
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_enqueue_serves_m3u_and_chapter_m3u8(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_build_session(url, session_id, public_base_url, ytdlp_format):
        captured["url"] = url
        captured["ytdlp_format"] = ytdlp_format
        manifest = parse_hls_manifest(
            SAMPLE_MANIFEST,
            base_url="https://rr1.googlevideo.com/playlist.m3u8",
        )
        return slice_manifest_by_chapters(
            manifest=manifest,
            chapters=[],
            video_title="Test Album",
            artist="Test Artist",
            thumbnail="https://i.ytimg.com/vi/test/hq720.jpg",
            public_base_url=public_base_url,
            session_id=session_id,
        )

    async def fake_enqueue_tracks(wiim_host, tracks):
        captured["wiim_host"] = wiim_host
        captured["tracks"] = tracks
        return "avtransport:play"

    async def fake_status(wiim_host):
        return {"status": "play", "totlen": "12000"}

    monkeypatch.setattr("app.main.PLAYBACK_VERIFY_DELAY_SECONDS", 0)
    monkeypatch.setattr("app.main.build_session_from_url", fake_build_session)
    monkeypatch.setattr("app.main.enqueue_tracks", fake_enqueue_tracks)
    monkeypatch.setattr("app.main.get_player_status", fake_status)

    app = create_app(_make_settings())
    client = TestClient(app)

    resp = client.post(
        "/enqueue",
        json={
            "url": "https://www.youtube.com/watch?v=abc123",
            "wiim_host": "192.168.1.99",
        },
    )
    assert resp.status_code == 200
    data = resp.json()

    sid = data["session_id"]
    assert data["video_title"] == "Test Album"
    assert data["track_count"] == 1
    assert data["playlist_url"] == f"http://wiim-slicer.example.local/sessions/{sid}/playlist.m3u"
    assert data["tracks"] == [
        {"index": 0, "title": "Test Album", "start_time": 0.0, "end_time": 12.0}
    ]
    assert captured["wiim_host"] == "192.168.1.99"
    tracks = captured["tracks"]
    assert isinstance(tracks, list) and len(tracks) == 1
    assert tracks[0].title == "Test Album"
    assert tracks[0].artist == "Test Artist"
    assert tracks[0].album == "Test Album"
    assert tracks[0].album_art_url == "https://i.ytimg.com/vi/test/hq720.jpg"
    assert tracks[0].protocol_info == HLS_PROTOCOL_INFO
    assert tracks[0].uri == f"http://wiim-slicer.example.local/sessions/{sid}/chapters/0.m3u8"

    m3u_resp = client.get(f"/sessions/{sid}/playlist.m3u")
    assert m3u_resp.status_code == 200
    assert m3u_resp.headers["content-type"] == "audio/x-mpegurl; charset=utf-8"
    assert "#EXTM3U" in m3u_resp.text
    assert "#EXTINF:12,Test Artist - Test Album" in m3u_resp.text

    ch_resp = client.get(f"/sessions/{sid}/chapters/0.m3u8")
    assert ch_resp.status_code == 200
    assert ch_resp.headers["content-type"] == "application/vnd.apple.mpegurl; charset=utf-8"
    assert '#EXT-X-MAP:URI="https://rr1.googlevideo.com/init.mp4?sig=init"' in ch_resp.text
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in ch_resp.text
    assert "#EXT-X-ENDLIST" in ch_resp.text

    assert client.get(f"/sessions/{sid}/chapters/1.m3u8").status_code == 404
    assert client.get("/sessions/nonexistent/playlist.m3u").status_code == 404


def test_enqueue_retries_once_when_playback_stalls(monkeypatch) -> None:
    attempts = {"build": 0, "enqueue": 0}
    statuses = [
        {"status": "stop", "totlen": "0"},
        {"status": "play", "totlen": "12000"},
    ]

    async def fake_build_session(url, session_id, public_base_url, ytdlp_format):
        attempts["build"] += 1
        manifest = parse_hls_manifest(
            SAMPLE_MANIFEST,
            base_url="https://rr1.googlevideo.com/playlist.m3u8",
        )
        return slice_manifest_by_chapters(
            manifest=manifest,
            chapters=[],
            video_title="Retry Album",
            artist="Artist",
            thumbnail=None,
            public_base_url=public_base_url,
            session_id=session_id,
        )

    async def fake_enqueue_tracks(wiim_host, tracks):
        attempts["enqueue"] += 1
        return "avtransport:play"

    async def fake_status(wiim_host):
        return statuses.pop(0)

    monkeypatch.setattr("app.main.PLAYBACK_VERIFY_DELAY_SECONDS", 0)
    monkeypatch.setattr("app.main.build_session_from_url", fake_build_session)
    monkeypatch.setattr("app.main.enqueue_tracks", fake_enqueue_tracks)
    monkeypatch.setattr("app.main.get_player_status", fake_status)

    client = TestClient(create_app(_make_settings()))
    resp = client.post("/enqueue", json={"url": "https://www.youtube.com/watch?v=retry"})
    assert resp.status_code == 200
    assert attempts == {"build": 2, "enqueue": 2}


def test_enqueue_returns_502_if_playback_remains_stalled(monkeypatch) -> None:
    async def fake_build_session(url, session_id, public_base_url, ytdlp_format):
        manifest = parse_hls_manifest(
            SAMPLE_MANIFEST,
            base_url="https://rr1.googlevideo.com/playlist.m3u8",
        )
        return slice_manifest_by_chapters(
            manifest=manifest,
            chapters=[],
            video_title="Bad Stream",
            artist="Artist",
            thumbnail=None,
            public_base_url=public_base_url,
            session_id=session_id,
        )

    async def fake_enqueue_tracks(wiim_host, tracks):
        return "avtransport:play"

    async def fake_status(wiim_host):
        return {"status": "stop", "totlen": "0"}

    monkeypatch.setattr("app.main.PLAYBACK_VERIFY_DELAY_SECONDS", 0)
    monkeypatch.setattr("app.main.build_session_from_url", fake_build_session)
    monkeypatch.setattr("app.main.enqueue_tracks", fake_enqueue_tracks)
    monkeypatch.setattr("app.main.get_player_status", fake_status)

    client = TestClient(create_app(_make_settings()))
    resp = client.post("/enqueue", json={"url": "https://www.youtube.com/watch?v=dead"})
    assert resp.status_code == 502
    assert "totlen=0" in resp.json()["detail"]


def test_enqueue_rejects_invalid_url() -> None:
    app = create_app(_make_settings())
    client = TestClient(app)
    resp = client.post("/enqueue", json={"url": "file:///etc/passwd"})
    assert resp.status_code == 400


def test_session_cache_evicts_expired_entries() -> None:
    cache = SessionCache(ttl_seconds=1)
    manifest = parse_hls_manifest(
        SAMPLE_MANIFEST,
        base_url="https://rr1.googlevideo.com/playlist.m3u8",
    )
    session = slice_manifest_by_chapters(
        manifest=manifest,
        chapters=[],
        video_title="Expiring",
        artist="Artist",
        thumbnail=None,
        public_base_url="http://slicer.local:8080",
        session_id="exp12345",
    )
    cache.set("exp12345", session)
    assert cache.get("exp12345") is not None

    # Push entry expiry into the past deterministically without sleeping.
    cache._entries["exp12345"].expires_at = time.monotonic() - 0.1
    assert cache.get("exp12345") is None
    assert len(cache) == 0
