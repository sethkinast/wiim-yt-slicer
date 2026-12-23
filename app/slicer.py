"""YouTube HLS manifest extraction and chapter slicing logic."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx


class SlicerError(RuntimeError):
    """Raised when yt-dlp extraction, manifest fetching, or HLS parsing fails."""


@dataclass(frozen=True)
class ChapterSpec:
    """Raw chapter metadata extracted from yt-dlp."""

    title: str
    start_time: float
    end_time: float


@dataclass(frozen=True)
class HlsSegment:
    """A single media segment parsed from an HLS media playlist."""

    duration: float
    duration_raw: str
    uri: str
    start_time: float
    title: str = ""
    map_tag: str | None = None
    key_tag: str | None = None
    byterange: str | None = None
    discontinuity: bool = False


@dataclass(frozen=True)
class ParsedManifest:
    """Parsed representation of an HLS media playlist."""

    version: str | None
    target_duration: int | None
    independent_segments: bool
    segments: list[HlsSegment]


@dataclass(frozen=True)
class ChapterTrack:
    """A sliced chapter ready to be served as a virtual .m3u8 playlist."""

    index: int
    title: str
    start_time: float
    end_time: float
    duration_seconds: int
    m3u8_content: str | None  # None only for direct-URL (non-HLS) fallback
    direct_url: str | None = None


@dataclass(frozen=True)
class MediaInfo:
    """Extracted metadata and stream info from yt-dlp."""

    title: str
    artist: str
    thumbnail: str | None
    duration: float
    stream_url: str
    protocol: str
    chapters: list[ChapterSpec] = field(default_factory=list)
    http_headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SlicedSession:
    """Complete in-memory result of slicing a YouTube URL into chapter tracks."""

    video_title: str
    artist: str
    thumbnail: str | None
    tracks: list[ChapterTrack]
    playlist_m3u: str


_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_EXTINF_RE = re.compile(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?)(?:,(.*))?$")


def _resolve_tag_uri(tag_line: str, base_url: str) -> str:
    """Resolve a relative URI="..." attribute inside an HLS tag against base_url."""

    def _replace(match: re.Match[str]) -> str:
        raw_uri = match.group(1)
        resolved = urljoin(base_url, raw_uri)
        return f'URI="{resolved}"'

    return _URI_ATTR_RE.sub(_replace, tag_line, count=1)


def _sanitize_m3u_text(text: str) -> str:
    """Remove newlines so #EXTINF lines remain valid single-line entries."""
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def is_master_playlist(manifest_text: str) -> bool:
    """Return True if the playlist text is an HLS master/multivariant playlist."""
    return "#EXT-X-STREAM-INF:" in manifest_text


def select_variant_url(master_text: str, base_url: str) -> str:
    """Select the highest-bandwidth stream variant URI from an HLS master playlist."""
    lines = [line.strip() for line in master_text.splitlines() if line.strip()]
    best_bandwidth = -1
    best_url: str | None = None

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXT-X-STREAM-INF:"):
            bw_match = _BANDWIDTH_RE.search(line)
            bw = int(bw_match.group(1)) if bw_match else 0
            # Next non-comment line is the variant URI.
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            if j < len(lines) and bw >= best_bandwidth:
                best_bandwidth = bw
                best_url = urljoin(base_url, lines[j])
                i = j
        i += 1

    if not best_url:
        raise SlicerError("HLS master playlist did not contain any stream variant URIs.")
    return best_url


def parse_hls_manifest(manifest_text: str, base_url: str) -> ParsedManifest:
    """Parse an HLS media playlist into structured header metadata and segments."""
    version: str | None = None
    target_duration: int | None = None
    independent_segments = False
    current_map: str | None = None
    current_key: str | None = None
    pending_extinf: tuple[float, str, str] | None = None
    pending_byterange: str | None = None
    pending_discontinuity = False

    segments: list[HlsSegment] = []
    cumulative_time = 0.0

    for raw_line in manifest_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXT-X-VERSION:"):
            version = line.split(":", 1)[1].strip()
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            raw_td = line.split(":", 1)[1].strip()
            try:
                target_duration = int(math.ceil(float(raw_td)))
            except ValueError as exc:
                raise SlicerError(f"Invalid #EXT-X-TARGETDURATION value: {raw_td!r}") from exc
        elif line == "#EXT-X-INDEPENDENT-SEGMENTS":
            independent_segments = True
        elif line.startswith("#EXT-X-MAP:"):
            current_map = _resolve_tag_uri(line, base_url)
        elif line.startswith("#EXT-X-KEY:"):
            current_key = _resolve_tag_uri(line, base_url)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending_byterange = line
        elif line == "#EXT-X-DISCONTINUITY":
            pending_discontinuity = True
        elif line.startswith("#EXTINF:"):
            match = _EXTINF_RE.match(line)
            if not match:
                raise SlicerError(f"Malformed #EXTINF tag: {line!r}")
            duration_raw = match.group(1)
            duration = float(duration_raw)
            title = (match.group(2) or "").strip()
            pending_extinf = (duration, duration_raw, title)
        elif line.startswith("#"):
            # Ignore other tags (e.g., #EXTM3U, #EXT-X-ENDLIST, #EXT-X-PLAYLIST-TYPE).
            continue
        else:
            if pending_extinf is None:
                continue
            duration, duration_raw, title = pending_extinf
            resolved_uri = urljoin(base_url, line)
            segments.append(
                HlsSegment(
                    duration=duration,
                    duration_raw=duration_raw,
                    uri=resolved_uri,
                    start_time=cumulative_time,
                    title=title,
                    map_tag=current_map,
                    key_tag=current_key,
                    byterange=pending_byterange,
                    discontinuity=pending_discontinuity,
                )
            )
            cumulative_time += duration
            pending_extinf = None
            pending_byterange = None
            pending_discontinuity = False

    if not segments:
        raise SlicerError("HLS manifest contained no playable media segments.")

    return ParsedManifest(
        version=version,
        target_duration=target_duration,
        independent_segments=independent_segments,
        segments=segments,
    )


def render_chapter_m3u8(manifest: ParsedManifest, segments: list[HlsSegment]) -> str:
    """Render a standalone VOD HLS media playlist for a list of segments."""
    if not segments:
        raise ValueError("Cannot render an empty chapter playlist.")

    max_seg_dur = max(math.ceil(seg.duration) for seg in segments)
    target_duration = max(manifest.target_duration or 0, max_seg_dur, 1)

    lines = ["#EXTM3U"]

    has_map = any(seg.map_tag is not None for seg in segments)
    if manifest.version is not None:
        lines.append(f"#EXT-X-VERSION:{manifest.version}")
    elif has_map:
        lines.append("#EXT-X-VERSION:7")

    if manifest.independent_segments:
        lines.append("#EXT-X-INDEPENDENT-SEGMENTS")

    lines.append(f"#EXT-X-TARGETDURATION:{target_duration}")
    lines.append("#EXT-X-MEDIA-SEQUENCE:0")
    lines.append("#EXT-X-PLAYLIST-TYPE:VOD")

    emitted_map: str | None = None
    emitted_key: str | None = None

    for idx, seg in enumerate(segments):
        if idx > 0 and seg.discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        if seg.key_tag is not None and seg.key_tag != emitted_key:
            lines.append(seg.key_tag)
            emitted_key = seg.key_tag
        if seg.map_tag is not None and seg.map_tag != emitted_map:
            lines.append(seg.map_tag)
            emitted_map = seg.map_tag
        lines.append(f"#EXTINF:{seg.duration_raw},{seg.title}")
        if seg.byterange is not None:
            lines.append(seg.byterange)
        lines.append(seg.uri)

    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def render_master_m3u(
    tracks: list[ChapterTrack],
    artist: str,
    public_base_url: str,
    session_id: str,
) -> str:
    """Render the combined M3U queue consumed by the WiiM Amp."""
    base = public_base_url.rstrip("/")
    clean_artist = _sanitize_m3u_text(artist)

    lines = ["#EXTM3U"]
    for track in tracks:
        clean_title = _sanitize_m3u_text(track.title)
        display_name = f"{clean_artist} - {clean_title}" if clean_artist else clean_title
        lines.append(f"#EXTINF:{track.duration_seconds},{display_name}")
        if track.direct_url is not None and track.m3u8_content is None:
            lines.append(track.direct_url)
        else:
            lines.append(f"{base}/sessions/{session_id}/chapters/{track.index}.m3u8")

    return "\n".join(lines) + "\n"


def slice_manifest_by_chapters(
    manifest: ParsedManifest,
    chapters: list[ChapterSpec],
    video_title: str,
    artist: str,
    thumbnail: str | None,
    public_base_url: str,
    session_id: str,
) -> SlicedSession:
    """Partition HLS segments into per-chapter virtual VOD playlists.

    - If chapters is empty, emits a single track spanning the entire manifest.
    - Matches each segment's cumulative start_time against [chapter.start_time, chapter.end_time).
    - Skips empty chapter buckets so no empty .m3u8 is emitted.
    """
    total_duration = sum(seg.duration for seg in manifest.segments)

    if not chapters:
        effective_chapters = [
            ChapterSpec(
                title=video_title,
                start_time=0.0,
                end_time=round(total_duration, 3),
            )
        ]
    else:
        effective_chapters = sorted(chapters, key=lambda c: c.start_time)

    buckets: list[list[HlsSegment]] = [[] for _ in effective_chapters]
    last_idx = len(effective_chapters) - 1

    # Pointer walks forward monotonically because both segments and chapters are ordered.
    chapter_idx = 0
    for seg in manifest.segments:
        while (
            chapter_idx < last_idx
            and seg.start_time >= effective_chapters[chapter_idx].end_time
        ):
            chapter_idx += 1
        buckets[chapter_idx].append(seg)

    tracks: list[ChapterTrack] = []
    for ch, segs in zip(effective_chapters, buckets):
        if not segs:
            # Very short chapter with zero segment boundaries: skip rather than emit empty .m3u8.
            continue
        duration_seconds = max(1, round(sum(s.duration for s in segs)))
        track_index = len(tracks)
        tracks.append(
            ChapterTrack(
                index=track_index,
                title=ch.title or f"Track {track_index + 1}",
                start_time=round(float(ch.start_time), 3),
                end_time=round(float(ch.end_time), 3),
                duration_seconds=duration_seconds,
                m3u8_content=render_chapter_m3u8(manifest, segs),
            )
        )

    if not tracks:
        raise SlicerError("Slicing produced zero playable chapter tracks.")

    playlist_m3u = render_master_m3u(
        tracks=tracks,
        artist=artist,
        public_base_url=public_base_url,
        session_id=session_id,
    )

    return SlicedSession(
        video_title=video_title,
        artist=artist,
        thumbnail=thumbnail,
        tracks=tracks,
        playlist_m3u=playlist_m3u,
    )


def build_direct_url_session(
    media: MediaInfo,
    public_base_url: str,
    session_id: str,
) -> SlicedSession:
    """Fallback session when yt-dlp returns a direct non-HLS audio stream."""
    duration_seconds = max(0, round(media.duration))
    track = ChapterTrack(
        index=0,
        title=media.title,
        start_time=0.0,
        end_time=round(media.duration, 3),
        duration_seconds=duration_seconds,
        m3u8_content=None,
        direct_url=media.stream_url,
    )
    playlist_m3u = render_master_m3u(
        tracks=[track],
        artist=media.artist,
        public_base_url=public_base_url,
        session_id=session_id,
    )
    return SlicedSession(
        video_title=media.title,
        artist=media.artist,
        thumbnail=media.thumbnail,
        tracks=[track],
        playlist_m3u=playlist_m3u,
    )


def parse_ytdlp_json(payload: dict[str, Any]) -> MediaInfo:
    """Extract normalized MediaInfo from parsed yt-dlp --dump-json output."""
    stream_url = payload.get("url") or payload.get("manifest_url")
    if not stream_url or not isinstance(stream_url, str):
        raise SlicerError("yt-dlp output did not contain a playable stream URL.")

    title = str(payload.get("title") or "Untitled")
    artist = str(
        payload.get("artist")
        or payload.get("uploader")
        or payload.get("channel")
        or payload.get("creator")
        or ""
    )
    thumbnail = payload.get("thumbnail")
    if thumbnail is not None:
        thumbnail = str(thumbnail)

    duration_raw = payload.get("duration")
    duration = float(duration_raw) if duration_raw is not None else 0.0
    protocol = str(payload.get("protocol") or "")

    raw_chapters = payload.get("chapters") or []
    chapters: list[ChapterSpec] = []
    for idx, ch in enumerate(raw_chapters):
        if not isinstance(ch, dict):
            continue
        start = ch.get("start_time")
        end = ch.get("end_time")
        if start is None:
            continue
        if end is None:
            end = duration if duration > float(start) else float(start)
        chapters.append(
            ChapterSpec(
                title=str(ch.get("title") or f"Track {idx + 1}"),
                start_time=float(start),
                end_time=float(end),
            )
        )

    raw_headers = payload.get("http_headers") or {}
    http_headers = {
        str(k): str(v) for k, v in raw_headers.items() if isinstance(k, str) and isinstance(v, str)
    }

    return MediaInfo(
        title=title,
        artist=artist,
        thumbnail=thumbnail,
        duration=duration,
        stream_url=stream_url,
        protocol=protocol,
        chapters=chapters,
        http_headers=http_headers,
    )


async def extract_media_info(
    url: str,
    ytdlp_format: str = "bestaudio[protocol^=m3u8]/bestaudio",
    timeout_seconds: float = 60.0,
) -> MediaInfo:
    """Invoke yt-dlp to extract metadata, chapters, and stream URL for a YouTube URL."""
    cmd = [
        "yt-dlp",
        "--dump-json",
        "--no-playlist",
        "-f",
        ytdlp_format,
        url,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise SlicerError("yt-dlp executable not found in PATH.") from exc

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise SlicerError(f"yt-dlp timed out after {timeout_seconds:.0f}s.") from exc

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        raise SlicerError(f"yt-dlp failed (exit {proc.returncode}): {err_text}")

    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SlicerError(f"Failed to parse yt-dlp JSON output: {exc}") from exc

    return parse_ytdlp_json(payload)


async def fetch_hls_manifest(
    manifest_url: str,
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 20.0,
) -> tuple[str, str]:
    """Fetch an HLS manifest (resolving one master playlist hop if needed).

    Returns (final_media_playlist_url, manifest_text).
    """
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(follow_redirects=True, timeout=timeout_seconds)

    assert client is not None
    try:
        resp = await client.get(manifest_url, headers=headers or {})
        resp.raise_for_status()
        text = resp.text
        final_url = str(resp.url)

        if is_master_playlist(text):
            variant_url = select_variant_url(text, final_url)
            variant_resp = await client.get(variant_url, headers=headers or {})
            variant_resp.raise_for_status()
            return str(variant_resp.url), variant_resp.text

        return final_url, text
    except httpx.HTTPError as exc:
        raise SlicerError(f"Failed to fetch upstream HLS manifest: {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()


def _looks_like_hls(media: MediaInfo) -> bool:
    """Return True if the extracted media stream is likely an HLS playlist."""
    proto = media.protocol.lower()
    if proto.startswith("m3u8"):
        return True
    path_lower = media.stream_url.split("?", 1)[0].lower()
    return path_lower.endswith(".m3u8")


async def build_session_from_url(
    url: str,
    session_id: str,
    public_base_url: str,
    ytdlp_format: str = "bestaudio[protocol^=m3u8]/bestaudio",
    http_client: httpx.AsyncClient | None = None,
) -> SlicedSession:
    """Full pipeline: yt-dlp -> fetch HLS manifest -> slice into chapters."""
    media = await extract_media_info(url=url, ytdlp_format=ytdlp_format)

    if not _looks_like_hls(media):
        return build_direct_url_session(
            media=media,
            public_base_url=public_base_url,
            session_id=session_id,
        )

    final_url, manifest_text = await fetch_hls_manifest(
        manifest_url=media.stream_url,
        headers=media.http_headers,
        client=http_client,
    )

    if not manifest_text.lstrip().startswith("#EXTM3U"):
        return build_direct_url_session(
            media=media,
            public_base_url=public_base_url,
            session_id=session_id,
        )

    parsed = parse_hls_manifest(manifest_text=manifest_text, base_url=final_url)
    return slice_manifest_by_chapters(
        manifest=parsed,
        chapters=media.chapters,
        video_title=media.title,
        artist=media.artist,
        thumbnail=media.thumbnail,
        public_base_url=public_base_url,
        session_id=session_id,
    )
