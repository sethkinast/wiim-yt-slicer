"""Unit tests for HLS manifest parsing, slicing, and WiiM client helpers."""

from __future__ import annotations

import pytest

from app.slicer import (
    ChapterSpec,
    SlicerError,
    build_direct_url_session,
    is_master_playlist,
    parse_hls_manifest,
    parse_ytdlp_json,
    select_variant_url,
    slice_manifest_by_chapters,
)
from app.wiim import build_enqueue_command_url, normalize_wiim_host

SAMPLE_TS_MANIFEST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-PLAYLIST-TYPE:VOD
#EXTINF:5.000,
https://rr1.googlevideo.com/seg0.ts?expire=9999&sig=abc
#EXTINF:5.000,
https://rr1.googlevideo.com/seg1.ts?expire=9999&sig=def
#EXTINF:5.000,
https://rr1.googlevideo.com/seg2.ts?expire=9999&sig=ghi
#EXTINF:5.000,
https://rr1.googlevideo.com/seg3.ts?expire=9999&sig=jkl
#EXTINF:5.000,
https://rr1.googlevideo.com/seg4.ts?expire=9999&sig=mno
#EXT-X-ENDLIST
"""

SAMPLE_FMP4_MANIFEST = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-MAP:URI="init.mp4?expire=9999&sig=init"
#EXTINF:6.000,
seg0.m4s?expire=9999&sig=0
#EXTINF:6.000,
seg1.m4s?expire=9999&sig=1
#EXTINF:6.000,
seg2.m4s?expire=9999&sig=2
#EXTINF:6.000,
seg3.m4s?expire=9999&sig=3
#EXT-X-ENDLIST
"""

SAMPLE_MASTER_PLAYLIST = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.5"
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"
high/index.m3u8?token=xyz
"""


def test_parse_and_slice_multi_chapter_preserves_tokens_and_vod_headers() -> None:
    manifest = parse_hls_manifest(
        SAMPLE_TS_MANIFEST,
        base_url="https://rr1.googlevideo.com/playlist.m3u8",
    )
    chapters = [
        ChapterSpec(title="Intro", start_time=0.0, end_time=10.0),
        ChapterSpec(title="Main Theme", start_time=10.0, end_time=25.0),
    ]

    sliced = slice_manifest_by_chapters(
        manifest=manifest,
        chapters=chapters,
        video_title="Live Set",
        artist="Cool Band",
        thumbnail="https://img.example/thumb.jpg",
        public_base_url="http://wiim-slicer.example.local/",
        session_id="a1b2c3d4",
    )

    assert len(sliced.tracks) == 2

    ch0 = sliced.tracks[0]
    ch1 = sliced.tracks[1]
    assert ch0.index == 0
    assert ch0.title == "Intro"
    assert ch0.duration_seconds == 10
    assert ch0.m3u8_content is not None
    assert "#EXT-X-VERSION:3" in ch0.m3u8_content
    assert "#EXT-X-TARGETDURATION:6" in ch0.m3u8_content
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in ch0.m3u8_content
    assert ch0.m3u8_content.strip().endswith("#EXT-X-ENDLIST")
    assert "seg0.ts?expire=9999&sig=abc" in ch0.m3u8_content
    assert "seg1.ts?expire=9999&sig=def" in ch0.m3u8_content
    assert "seg2.ts" not in ch0.m3u8_content

    assert ch1.index == 1
    assert ch1.title == "Main Theme"
    assert ch1.duration_seconds == 15
    assert ch1.m3u8_content is not None
    assert "seg2.ts?expire=9999&sig=ghi" in ch1.m3u8_content
    assert "seg3.ts?expire=9999&sig=jkl" in ch1.m3u8_content
    assert "seg4.ts?expire=9999&sig=mno" in ch1.m3u8_content
    assert "seg1.ts" not in ch1.m3u8_content

    assert sliced.playlist_m3u == (
        "#EXTM3U\n"
        "#EXTINF:10,Cool Band - Intro\n"
        "http://wiim-slicer.example.local/sessions/a1b2c3d4/chapters/0.m3u8\n"
        "#EXTINF:15,Cool Band - Main Theme\n"
        "http://wiim-slicer.example.local/sessions/a1b2c3d4/chapters/1.m3u8\n"
    )


def test_fmp4_ext_x_map_preserved_in_every_chapter_and_resolved() -> None:
    manifest = parse_hls_manifest(
        SAMPLE_FMP4_MANIFEST,
        base_url="https://rr2.googlevideo.com/media/playlist.m3u8",
    )
    chapters = [
        ChapterSpec(title="Part 1", start_time=0.0, end_time=12.0),
        ChapterSpec(title="Part 2", start_time=12.0, end_time=24.0),
    ]

    sliced = slice_manifest_by_chapters(
        manifest=manifest,
        chapters=chapters,
        video_title="FMP4 Mix",
        artist="DJ Test",
        thumbnail=None,
        public_base_url="http://slicer.local:8080",
        session_id="deadbeef",
    )

    expected_map = (
        '#EXT-X-MAP:URI="https://rr2.googlevideo.com/media/init.mp4?expire=9999&sig=init"'
    )
    assert len(sliced.tracks) == 2
    for track in sliced.tracks:
        assert track.m3u8_content is not None
        assert expected_map in track.m3u8_content
        assert "#EXT-X-VERSION:7" in track.m3u8_content
        assert "#EXT-X-INDEPENDENT-SEGMENTS" in track.m3u8_content
        assert "#EXT-X-PLAYLIST-TYPE:VOD" in track.m3u8_content
        assert track.m3u8_content.strip().endswith("#EXT-X-ENDLIST")

    assert "https://rr2.googlevideo.com/media/seg0.m4s?expire=9999&sig=0" in (
        sliced.tracks[0].m3u8_content or ""
    )
    assert "https://rr2.googlevideo.com/media/seg2.m4s?expire=9999&sig=2" in (
        sliced.tracks[1].m3u8_content or ""
    )


def test_mid_playlist_ext_x_map_and_byterange_preserved() -> None:
    manifest_text = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:5
#EXT-X-MAP:URI="https://cdn.example/init-a.mp4"
#EXTINF:5.0,
#EXT-X-BYTERANGE:1000@0
https://cdn.example/a.m4s
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="https://cdn.example/init-b.mp4"
#EXTINF:5.0,
#EXT-X-BYTERANGE:1200@0
https://cdn.example/b.m4s
#EXT-X-ENDLIST
"""
    manifest = parse_hls_manifest(manifest_text, base_url="https://cdn.example/p.m3u8")
    sliced = slice_manifest_by_chapters(
        manifest=manifest,
        chapters=[
            ChapterSpec(title="A", start_time=0.0, end_time=5.0),
            ChapterSpec(title="B", start_time=5.0, end_time=10.0),
        ],
        video_title="Two Maps",
        artist="",
        thumbnail=None,
        public_base_url="http://slicer.local:8080",
        session_id="12345678",
    )

    assert '#EXT-X-MAP:URI="https://cdn.example/init-a.mp4"' in (
        sliced.tracks[0].m3u8_content or ""
    )
    assert "#EXT-X-BYTERANGE:1000@0" in (sliced.tracks[0].m3u8_content or "")
    assert '#EXT-X-MAP:URI="https://cdn.example/init-b.mp4"' in (
        sliced.tracks[1].m3u8_content or ""
    )
    assert "#EXT-X-BYTERANGE:1200@0" in (sliced.tracks[1].m3u8_content or "")
    assert "#EXTINF:5,A" in sliced.playlist_m3u


def test_no_chapters_fallback_creates_single_full_track() -> None:
    manifest = parse_hls_manifest(
        SAMPLE_TS_MANIFEST,
        base_url="https://rr1.googlevideo.com/playlist.m3u8",
    )

    sliced = slice_manifest_by_chapters(
        manifest=manifest,
        chapters=[],
        video_title="Single Track Video",
        artist="Solo Artist",
        thumbnail=None,
        public_base_url="http://slicer.local:8080",
        session_id="cafe0123",
    )

    assert len(sliced.tracks) == 1
    track = sliced.tracks[0]
    assert track.index == 0
    assert track.title == "Single Track Video"
    assert track.start_time == 0.0
    assert track.end_time == 25.0
    assert track.duration_seconds == 25
    assert track.m3u8_content is not None
    for i in range(5):
        assert f"seg{i}.ts" in track.m3u8_content
    assert "#EXTINF:25,Solo Artist - Single Track Video" in sliced.playlist_m3u


def test_empty_chapter_bucket_is_skipped_and_indices_are_contiguous() -> None:
    manifest = parse_hls_manifest(
        SAMPLE_TS_MANIFEST,
        base_url="https://rr1.googlevideo.com/playlist.m3u8",
    )
    # Segments start at 0, 5, 10, 15, 20.
    # The tiny chapter [6.0, 8.0) contains zero segment starts.
    chapters = [
        ChapterSpec(title="Opening", start_time=0.0, end_time=6.0),
        ChapterSpec(title="Tiny Interlude", start_time=6.0, end_time=8.0),
        ChapterSpec(title="Finale", start_time=8.0, end_time=25.0),
    ]

    sliced = slice_manifest_by_chapters(
        manifest=manifest,
        chapters=chapters,
        video_title="Mix",
        artist="Artist",
        thumbnail=None,
        public_base_url="http://slicer.local:8080",
        session_id="b0b0b0b0",
    )

    assert [t.index for t in sliced.tracks] == [0, 1]
    assert [t.title for t in sliced.tracks] == ["Opening", "Finale"]
    assert "chapters/0.m3u8" in sliced.playlist_m3u
    assert "chapters/1.m3u8" in sliced.playlist_m3u
    assert "chapters/2.m3u8" not in sliced.playlist_m3u


def test_master_playlist_variant_selection() -> None:
    assert is_master_playlist(SAMPLE_MASTER_PLAYLIST) is True
    assert is_master_playlist(SAMPLE_TS_MANIFEST) is False
    selected = select_variant_url(
        SAMPLE_MASTER_PLAYLIST,
        base_url="https://cdn.example/hls/master.m3u8",
    )
    assert selected == "https://cdn.example/hls/high/index.m3u8?token=xyz"


def test_parse_ytdlp_json_and_direct_url_fallback() -> None:
    payload = {
        "title": "Direct Audio Track",
        "uploader": "Channel Name",
        "duration": 182.4,
        "url": "https://rr3.googlevideo.com/audio.webm?sig=1",
        "protocol": "https",
        "chapters": None,
    }
    media = parse_ytdlp_json(payload)
    assert media.title == "Direct Audio Track"
    assert media.artist == "Channel Name"
    assert media.chapters == []

    session = build_direct_url_session(
        media=media,
        public_base_url="http://slicer.local:8080",
        session_id="feed1234",
    )
    assert len(session.tracks) == 1
    assert session.tracks[0].m3u8_content is None
    assert session.tracks[0].direct_url == media.stream_url
    assert media.stream_url in session.playlist_m3u


def test_parse_hls_manifest_rejects_empty_playlist() -> None:
    with pytest.raises(SlicerError, match="no playable media segments"):
        parse_hls_manifest("#EXTM3U\n#EXT-X-VERSION:3\n", "https://example.com/p.m3u8")


def test_wiim_url_helpers() -> None:
    assert normalize_wiim_host("https://192.168.1.50/") == "192.168.1.50"
    assert normalize_wiim_host("http://wiim.local") == "wiim.local"

    cmd_url = build_enqueue_command_url(
        "192.168.1.50",
        "http://wiim-slicer.example.local/sessions/a1b2c3d4/playlist.m3u",
    )
    assert cmd_url == (
        "https://192.168.1.50/httpapi.asp?command=setPlayerCmd:m3u:play:"
        "http%3A%2F%2Fwiim-slicer.example.local%2Fsessions%2Fa1b2c3d4%2Fplaylist.m3u"
    )
