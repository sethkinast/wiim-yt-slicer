"""Unit tests for UPnP DIDL-Lite, PlayQueue SOAP builders, and playback checks."""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET

import httpx

from app.wiim import (
    AVTRANSPORT_URN,
    HLS_PROTOCOL_INFO,
    MP4_PROTOCOL_INFO,
    PLAYQUEUE_URN,
    QueueTrack,
    build_create_queue_body,
    build_didl_lite,
    build_set_av_transport_uri_body,
    enqueue_tracks,
    guess_direct_protocol_info,
    is_playback_stalled,
    normalize_wiim_host,
    parse_control_urls,
)


def _sample_track(index: int = 0, title: str = "Track & Roll") -> QueueTrack:
    return QueueTrack(
        index=index,
        uri=f"http://wiim-slicer.example.local/sessions/a1b2c3d4/chapters/{index}.m3u8?a=1&b=2",
        title=title,
        artist="Artist <Name>",
        album="Album Title",
        album_art_url="https://i.ytimg.com/vi/example/hq720.jpg",
        duration_seconds=185,
        protocol_info=HLS_PROTOCOL_INFO,
    )


def test_normalize_wiim_host_and_protocol_info() -> None:
    assert normalize_wiim_host("https://192.168.1.50/") == "192.168.1.50"
    assert normalize_wiim_host("http://wiim.local/path") == "wiim.local"
    assert guess_direct_protocol_info("https://cdn.example/a.m3u8?x=1") == HLS_PROTOCOL_INFO
    assert guess_direct_protocol_info("https://cdn.example/a.mp4?x=1") == MP4_PROTOCOL_INFO
    assert guess_direct_protocol_info("https://cdn.example/a.mp3") == "http-get:*:audio/mpeg:*"
    assert guess_direct_protocol_info("https://cdn.example/a.webm") == "http-get:*:audio/webm:*"


def test_didl_lite_xml_is_valid_and_escaped() -> None:
    track = _sample_track()
    didl_xml = build_didl_lite(track, item_id="1")
    root = ET.fromstring(didl_xml)

    ns = {
        "d": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
        "dc": "http://purl.org/dc/elements/1.1/",
        "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
    }
    item = root.find("d:item", ns)
    assert item is not None
    assert item.findtext("dc:title", namespaces=ns) == "Track & Roll"
    assert item.findtext("dc:creator", namespaces=ns) == "Artist <Name>"
    assert item.findtext("upnp:artist", namespaces=ns) == "Artist <Name>"
    assert item.findtext("upnp:album", namespaces=ns) == "Album Title"
    assert item.findtext("upnp:albumArtURI", namespaces=ns) == track.album_art_url
    res = item.find("d:res", ns)
    assert res is not None
    assert res.attrib["protocolInfo"] == HLS_PROTOCOL_INFO
    assert res.attrib["duration"] == "00:03:05.000"
    assert res.text == track.uri


def test_set_av_transport_uri_soap_parses_cleanly() -> None:
    track = _sample_track()
    soap = build_set_av_transport_uri_body(track)
    root = ET.fromstring(soap)
    ns = {"u": AVTRANSPORT_URN}
    assert root.findtext(".//u:SetAVTransportURI/CurrentURI", namespaces=ns) == track.uri
    embedded_didl = root.findtext(".//u:SetAVTransportURI/CurrentURIMetaData", namespaces=ns)
    assert embedded_didl is not None
    # Unescaped text should itself be valid DIDL-Lite XML.
    ET.fromstring(embedded_didl)


def test_create_queue_double_escapes_didl_and_disables_radio_flag() -> None:
    tracks = [_sample_track(0, "One"), _sample_track(1, "Two & Three")]
    soap = build_create_queue_body(tracks)
    root = ET.fromstring(soap)
    ns = {"u": PLAYQUEUE_URN}
    queue_xml_str = root.findtext(".//u:CreateQueue/QueueContext", namespaces=ns)
    assert queue_xml_str is not None

    playlist = ET.fromstring(queue_xml_str)
    assert playlist.findtext("ListName") == "CurrentQueue"
    assert playlist.findtext("ListInfo/Radio") == "0"
    assert playlist.findtext("ListInfo/TrackNumber") == "2"

    track2_meta = playlist.findtext("Tracks/Track2/Metadata")
    assert track2_meta is not None
    didl = ET.fromstring(track2_meta)
    title = didl.findtext(
        "{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}item/"
        "{http://purl.org/dc/elements/1.1/}title"
    )
    assert title == "Two & Three"


def test_parse_control_urls_from_description_xml() -> None:
    desc = f"""<?xml version="1.0"?>
    <root xmlns="urn:schemas-upnp-org:device-1-0">
      <device>
        <serviceList>
          <service>
            <serviceType>{AVTRANSPORT_URN}</serviceType>
            <controlURL>/upnp/control/rendertransport1</controlURL>
          </service>
          <service>
            <serviceType>{PLAYQUEUE_URN}</serviceType>
            <controlURL>/upnp/control/PlayQueue1</controlURL>
          </service>
        </serviceList>
      </device>
    </root>
    """
    urls = parse_control_urls(desc, "http://192.168.1.50:49152/description.xml")
    assert urls[AVTRANSPORT_URN] == "http://192.168.1.50:49152/upnp/control/rendertransport1"
    assert urls[PLAYQUEUE_URN] == "http://192.168.1.50:49152/upnp/control/PlayQueue1"


def test_enqueue_single_track_sends_avtransport_set_and_play_with_soapaction() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (request.method, str(request.url), request.headers.get("SOAPACTION"))
        )
        assert request.headers.get("Content-Type") == 'text/xml; charset="utf-8"'
        return httpx.Response(200, text="<s:Envelope/>")

    transport = httpx.MockTransport(handler)

    async def _run() -> str:
        async with httpx.AsyncClient(transport=transport) as client:
            return await enqueue_tracks(
                "192.168.1.50",
                [_sample_track(0)],
                client=client,
            )

    mode = asyncio.run(_run())
    assert mode == "avtransport:play"
    assert calls == [
        (
            "POST",
            "http://192.168.1.50:49152/upnp/control/rendertransport1",
            f'"{AVTRANSPORT_URN}#SetAVTransportURI"',
        ),
        (
            "POST",
            "http://192.168.1.50:49152/upnp/control/rendertransport1",
            f'"{AVTRANSPORT_URN}#Play"',
        ),
    ]


def test_enqueue_multi_track_uses_playqueue_with_loop_mode() -> None:
    calls: list[tuple[str, str, str | None]] = []

    desc_xml = f"""<?xml version="1.0"?>
    <root xmlns="urn:schemas-upnp-org:device-1-0">
      <device><serviceList><service>
        <serviceType>{PLAYQUEUE_URN}</serviceType>
        <controlURL>/upnp/control/PlayQueue1</controlURL>
      </service></serviceList></device>
    </root>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (request.method, str(request.url), request.headers.get("SOAPACTION"))
        )
        if request.url.path == "/description.xml":
            return httpx.Response(200, text=desc_xml)
        return httpx.Response(200, text="<s:Envelope/>")

    transport = httpx.MockTransport(handler)

    async def _run() -> str:
        async with httpx.AsyncClient(transport=transport) as client:
            return await enqueue_tracks(
                "192.168.1.50",
                [_sample_track(0, "One"), _sample_track(1, "Two")],
                client=client,
            )

    mode = asyncio.run(_run())
    assert mode == "playqueue:play"
    assert calls == [
        ("GET", "http://192.168.1.50:49152/description.xml", None),
        (
            "POST",
            "http://192.168.1.50:49152/upnp/control/PlayQueue1",
            f'"{PLAYQUEUE_URN}#CreateQueue"',
        ),
        (
            "POST",
            "http://192.168.1.50:49152/upnp/control/PlayQueue1",
            f'"{PLAYQUEUE_URN}#PlayQueueWithIndex"',
        ),
        (
            "POST",
            "http://192.168.1.50:49152/upnp/control/PlayQueue1",
            f'"{PLAYQUEUE_URN}#SetQueueLoopMode"',
        ),
    ]


def test_is_playback_stalled() -> None:
    assert is_playback_stalled({"status": "stop", "totlen": "0"}) is True
    assert is_playback_stalled({"status": "stop", "totlen": 0}) is True
    assert is_playback_stalled({"status": "play", "totlen": "0"}) is False
    assert is_playback_stalled({"status": "stop", "totlen": "185000"}) is False
    assert is_playback_stalled(None) is False
