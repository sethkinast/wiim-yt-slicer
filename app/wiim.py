"""UPnP (AVTransport / PlayQueue) and LinkPlay HTTP API client for WiiM Amp."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urljoin
from xml.sax.saxutils import escape

import httpx

logger = logging.getLogger("wiim-yt-slicer.wiim")

UPNP_PORT = 49152
AVTRANSPORT_URN = "urn:schemas-upnp-org:service:AVTransport:1"
PLAYQUEUE_URN = "urn:schemas-wiimu-com:service:PlayQueue:1"
DEFAULT_AVTRANSPORT_PATH = "/upnp/control/rendertransport1"
DEFAULT_PLAYQUEUE_PATH = "/upnp/control/PlayQueue1"
DEFAULT_QUEUE_NAME = "CurrentQueue"
LOOP_MODE_PLAY_THROUGH_ONCE = 4

HLS_PROTOCOL_INFO = "http-get:*:application/vnd.apple.mpegurl:*"
MP4_PROTOCOL_INFO = "http-get:*:audio/mp4:*"


class WiimError(RuntimeError):
    """Raised when sending a command to the WiiM Amp fails."""


@dataclass(frozen=True)
class QueueTrack:
    """Track metadata and playable URI for UPnP DIDL-Lite / PlayQueue."""

    index: int
    uri: str
    title: str
    artist: str
    album: str
    album_art_url: str | None
    duration_seconds: int
    protocol_info: str = HLS_PROTOCOL_INFO


def normalize_wiim_host(host: str) -> str:
    """Normalize a WiiM host string to bare host (or IP) without scheme or path."""
    cleaned = host.strip().rstrip("/")
    for prefix in ("https://", "http://"):
        if cleaned.lower().startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    cleaned = cleaned.split("/", 1)[0]
    if not cleaned:
        raise ValueError("WIIM_HOST must not be empty.")
    return cleaned


def _host_without_port(host: str) -> str:
    """Return host without port so UPnP port 49152 can be addressed cleanly."""
    normalized = normalize_wiim_host(host)
    if normalized.startswith("["):
        # IPv6 literal like [::1]:443
        end = normalized.find("]")
        return normalized[: end + 1] if end != -1 else normalized
    return normalized.split(":", 1)[0]


def guess_direct_protocol_info(url: str) -> str:
    """Guess a DLNA protocolInfo string for a direct audio stream URL."""
    path_lower = url.split("?", 1)[0].lower()
    if path_lower.endswith(".m3u8"):
        return HLS_PROTOCOL_INFO
    if path_lower.endswith(".mp3"):
        return "http-get:*:audio/mpeg:*"
    if path_lower.endswith(".webm"):
        return "http-get:*:audio/webm:*"
    if path_lower.endswith(".opus") or path_lower.endswith(".ogg"):
        return "http-get:*:audio/ogg:*"
    return MP4_PROTOCOL_INFO


def _format_dlna_duration(seconds: int) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.000"


def _xml_text(value: str) -> str:
    return escape(value, entities={'"': "&quot;", "'": "&apos;"})


def build_didl_lite(track: QueueTrack, *, item_id: str | None = None) -> str:
    """Build unescaped DIDL-Lite XML for a single audio track."""
    didl_item_id = item_id if item_id is not None else str(track.index + 1)
    title = _xml_text(track.title)
    artist = _xml_text(track.artist)
    album = _xml_text(track.album)
    uri = _xml_text(track.uri)
    protocol_info = _xml_text(track.protocol_info)
    duration_attr = (
        f' duration="{_format_dlna_duration(track.duration_seconds)}"'
        if track.duration_seconds > 0
        else ""
    )

    art_line = (
        f"  <upnp:albumArtURI>{_xml_text(track.album_art_url)}</upnp:albumArtURI>\n"
        if track.album_art_url
        else ""
    )

    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"\n'
        '  xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
        '  xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">\n'
        f' <item id="{_xml_text(didl_item_id)}" parentID="0" restricted="1">\n'
        f"  <dc:title>{title}</dc:title>\n"
        f"  <dc:creator>{artist}</dc:creator>\n"
        f"  <upnp:artist>{artist}</upnp:artist>\n"
        f"  <upnp:album>{album}</upnp:album>\n"
        f"{art_line}"
        "  <upnp:class>object.item.audioItem.musicTrack</upnp:class>\n"
        f'  <res protocolInfo="{protocol_info}"{duration_attr}>{uri}</res>\n'
        " </item>\n"
        "</DIDL-Lite>"
    )


def build_soap_envelope(service_urn: str, action: str, inner_xml: str) -> str:
    """Wrap a UPnP action body in a SOAP 1.1 envelope."""
    return (
        '<?xml version="1.0"?>\n'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"\n'
        '  s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
        " <s:Body>\n"
        f'  <u:{action} xmlns:u="{service_urn}">\n'
        f"{inner_xml}\n"
        f"  </u:{action}>\n"
        " </s:Body>\n"
        "</s:Envelope>"
    )


def build_set_av_transport_uri_body(track: QueueTrack) -> str:
    """Build SOAP envelope for AVTransport:1#SetAVTransportURI."""
    didl = build_didl_lite(track, item_id="1")
    inner = (
        "   <InstanceID>0</InstanceID>\n"
        f"   <CurrentURI>{_xml_text(track.uri)}</CurrentURI>\n"
        f"   <CurrentURIMetaData>{_xml_text(didl)}</CurrentURIMetaData>"
    )
    return build_soap_envelope(AVTRANSPORT_URN, "SetAVTransportURI", inner)


def build_play_body() -> str:
    """Build SOAP envelope for AVTransport:1#Play."""
    inner = "   <InstanceID>0</InstanceID>\n   <Speed>1</Speed>"
    return build_soap_envelope(AVTRANSPORT_URN, "Play", inner)


def build_queue_context_xml(
    tracks: list[QueueTrack],
    *,
    queue_name: str = DEFAULT_QUEUE_NAME,
    source_name: str = "wiim-yt-slicer",
) -> str:
    """Build the unescaped <PlayList> XML passed as QueueContext to PlayQueue:1."""
    count = len(tracks)
    track_entries: list[str] = []
    for pos, track in enumerate(tracks, start=1):
        didl = build_didl_lite(track, item_id=str(pos))
        track_entries.append(
            f"  <Track{pos}>\n"
            f"   <URL>{_xml_text(track.uri)}</URL>\n"
            f"   <Metadata>{_xml_text(didl)}</Metadata>\n"
            f"   <Id>{pos}</Id>\n"
            f"   <Source>{_xml_text(source_name)}</Source>\n"
            f"   <ChapterNumber>0</ChapterNumber>\n"
            "   <Chapters></Chapters>\n"
            f"  </Track{pos}>"
        )

    return (
        '<?xml version="1.0"?>\n'
        "<PlayList>\n"
        f" <ListName>{_xml_text(queue_name)}</ListName>\n"
        " <ListInfo>\n"
        f"  <SourceName>{_xml_text(source_name)}</SourceName>\n"
        "  <SearchUrl></SearchUrl>\n"
        "  <Radio>0</Radio>\n"
        f"  <MaxTrackNumber>{count}</MaxTrackNumber>\n"
        "  <MarkSearch>0</MarkSearch>\n"
        f"  <TrackNumber>{count}</TrackNumber>\n"
        "  <Quality>0</Quality>\n"
        "  <UpdateTime>0</UpdateTime>\n"
        "  <LastPlayIndex>1</LastPlayIndex>\n"
        "  <AlarmPlayIndex>0</AlarmPlayIndex>\n"
        "  <RealIndex>0</RealIndex>\n"
        "  <SwitchPageMode>0</SwitchPageMode>\n"
        "  <CurrentPage>0</CurrentPage>\n"
        "  <TotalPages>0</TotalPages>\n"
        "  <searching>0</searching>\n"
        "  <PressType>0</PressType>\n"
        "  <Volume>0</Volume>\n"
        "  <FadeEnable>0</FadeEnable>\n"
        "  <FadeInMS>0</FadeInMS>\n"
        "  <FadeOutMS>0</FadeOutMS>\n"
        " </ListInfo>\n"
        " <Tracks>\n"
        + "\n".join(track_entries)
        + "\n </Tracks>\n"
        "</PlayList>"
    )


def build_create_queue_body(
    tracks: list[QueueTrack],
    *,
    queue_name: str = DEFAULT_QUEUE_NAME,
) -> str:
    """Build SOAP envelope for PlayQueue:1#CreateQueue."""
    queue_xml = build_queue_context_xml(tracks, queue_name=queue_name)
    inner = f"   <QueueContext>{_xml_text(queue_xml)}</QueueContext>"
    return build_soap_envelope(PLAYQUEUE_URN, "CreateQueue", inner)


def build_play_queue_with_index_body(
    *,
    queue_name: str = DEFAULT_QUEUE_NAME,
    index: int = 1,
) -> str:
    """Build SOAP envelope for PlayQueue:1#PlayQueueWithIndex (1-based Index)."""
    inner = (
        f"   <QueueName>{_xml_text(queue_name)}</QueueName>\n"
        f"   <Index>{index}</Index>"
    )
    return build_soap_envelope(PLAYQUEUE_URN, "PlayQueueWithIndex", inner)


def build_set_queue_loop_mode_body(
    loop_mode: int = LOOP_MODE_PLAY_THROUGH_ONCE,
) -> str:
    """Build SOAP envelope for PlayQueue:1#SetQueueLoopMode."""
    inner = f"   <LoopMode>{loop_mode}</LoopMode>"
    return build_soap_envelope(PLAYQUEUE_URN, "SetQueueLoopMode", inner)


def parse_control_urls(description_xml: str, base_url: str) -> dict[str, str]:
    """Extract {serviceType: absolute_control_url} mappings from UPnP description.xml."""
    try:
        root = ET.fromstring(description_xml)
    except ET.ParseError:
        return {}

    mapping: dict[str, str] = {}
    for elem in root.iter():
        if not elem.tag.endswith("service"):
            continue
        service_type: str | None = None
        control_url: str | None = None
        for child in elem:
            local = child.tag.split("}", 1)[-1]
            if local == "serviceType" and child.text:
                service_type = child.text.strip()
            elif local == "controlURL" and child.text:
                control_url = child.text.strip()
        if service_type and control_url:
            mapping[service_type] = urljoin(base_url, control_url)
    return mapping


async def _send_soap_action(
    client: httpx.AsyncClient,
    control_url: str,
    service_urn: str,
    action: str,
    soap_body: str,
) -> str:
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"{service_urn}#{action}"',
    }
    try:
        resp = await client.post(
            control_url,
            content=soap_body.encode("utf-8"),
            headers=headers,
        )
        resp.raise_for_status()
        return resp.text
    except httpx.HTTPError as exc:
        body_snippet = ""
        if isinstance(exc, httpx.HTTPStatusError):
            body_snippet = f" body={exc.response.text[:300]!r}"
        raise WiimError(
            f"UPnP {action} failed at {control_url}: {exc}{body_snippet}"
        ) from exc


async def _discover_control_url(
    client: httpx.AsyncClient,
    upnp_host: str,
    service_urn: str,
    fallback_path: str,
) -> str:
    desc_url = f"http://{upnp_host}:{UPNP_PORT}/description.xml"
    fallback = f"http://{upnp_host}:{UPNP_PORT}{fallback_path}"
    try:
        resp = await client.get(desc_url)
        resp.raise_for_status()
        urls = parse_control_urls(resp.text, str(resp.url))
        return urls.get(service_urn, fallback)
    except httpx.HTTPError as exc:
        logger.debug("Could not fetch %s (%s); using %s", desc_url, exc, fallback)
        return fallback


async def enqueue_tracks(
    wiim_host: str,
    tracks: list[QueueTrack],
    *,
    timeout_seconds: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Send track(s) to the WiiM Amp via UPnP DIDL-Lite.

    - Single track: AVTransport:1 SetAVTransportURI + Play (verified on WiiM Amp).
    - Multiple tracks: PlayQueue:1 CreateQueue + PlayQueueWithIndex + SetQueueLoopMode(4).
    """
    if not tracks:
        raise ValueError("Cannot enqueue an empty track list.")

    upnp_host = _host_without_port(wiim_host)
    av_url = f"http://{upnp_host}:{UPNP_PORT}{DEFAULT_AVTRANSPORT_PATH}"

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=timeout_seconds)

    assert client is not None
    try:
        if len(tracks) == 1:
            await _send_soap_action(
                client,
                av_url,
                AVTRANSPORT_URN,
                "SetAVTransportURI",
                build_set_av_transport_uri_body(tracks[0]),
            )
            await _send_soap_action(
                client,
                av_url,
                AVTRANSPORT_URN,
                "Play",
                build_play_body(),
            )
            return "avtransport:play"

        pq_url = await _discover_control_url(
            client,
            upnp_host,
            PLAYQUEUE_URN,
            DEFAULT_PLAYQUEUE_PATH,
        )
        await _send_soap_action(
            client,
            pq_url,
            PLAYQUEUE_URN,
            "CreateQueue",
            build_create_queue_body(tracks, queue_name=DEFAULT_QUEUE_NAME),
        )
        await _send_soap_action(
            client,
            pq_url,
            PLAYQUEUE_URN,
            "PlayQueueWithIndex",
            build_play_queue_with_index_body(queue_name=DEFAULT_QUEUE_NAME, index=1),
        )
        # Ensure queued tracks auto-advance and stop at the end instead of going idle.
        await _send_soap_action(
            client,
            pq_url,
            PLAYQUEUE_URN,
            "SetQueueLoopMode",
            build_set_queue_loop_mode_body(LOOP_MODE_PLAY_THROUGH_ONCE),
        )
        return "playqueue:play"
    finally:
        if owns_client:
            await client.aclose()


async def get_player_status(
    wiim_host: str,
    *,
    timeout_seconds: float = 5.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, object] | None:
    """Query LinkPlay getPlayerStatus (returns None if unreachable or non-JSON)."""
    host = normalize_wiim_host(wiim_host)
    url = f"https://{host}/httpapi.asp?command=getPlayerStatus"

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(verify=False, timeout=timeout_seconds)

    assert client is not None
    try:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("getPlayerStatus failed on %s: %s", wiim_host, exc)
        return None
    finally:
        if owns_client:
            await client.aclose()


def is_playback_stalled(status_payload: dict[str, object] | None) -> bool:
    """Return True if getPlayerStatus indicates Play failed to load the stream URL.

    Per WiiM Amp behavior: a bad/aged URL still yields HTTP 200 on UPnP calls,
    but getPlayerStatus sits at status="stop" and totlen=0.
    """
    if not status_payload:
        return False
    state = str(status_payload.get("status", "")).strip().lower()
    raw_totlen = status_payload.get("totlen", "")
    try:
        totlen = int(float(str(raw_totlen)))
    except (ValueError, TypeError):
        totlen = -1
    return state == "stop" and totlen == 0
