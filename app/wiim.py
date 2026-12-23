"""LinkPlay HTTP API client for controlling a WiiM Amp."""

from __future__ import annotations

from urllib.parse import quote

import httpx


class WiimError(RuntimeError):
    """Raised when sending a command to the WiiM Amp fails."""


def normalize_wiim_host(host: str) -> str:
    """Normalize a WiiM host string to bare host[:port] without scheme or path slashes."""
    cleaned = host.strip().rstrip("/")
    for prefix in ("https://", "http://"):
        if cleaned.lower().startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    if not cleaned:
        raise ValueError("WIIM_HOST must not be empty.")
    return cleaned


def build_enqueue_command_url(wiim_host: str, m3u_url: str) -> str:
    """Build the LinkPlay httpapi.asp URL to enqueue an M3U playlist."""
    host = normalize_wiim_host(wiim_host)
    encoded_m3u = quote(m3u_url, safe="")
    return f"https://{host}/httpapi.asp?command=setPlayerCmd:m3u:play:{encoded_m3u}"


async def enqueue_m3u_playlist(
    wiim_host: str,
    m3u_url: str,
    timeout_seconds: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Send setPlayerCmd:m3u:play:<encoded_m3u_url> to the WiiM Amp.

    Ignores self-signed TLS certificate errors as required by WiiM devices.
    """
    command_url = build_enqueue_command_url(wiim_host=wiim_host, m3u_url=m3u_url)

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(verify=False, timeout=timeout_seconds)

    assert client is not None
    try:
        response = await client.get(command_url)
        response.raise_for_status()
        return response.text.strip()
    except httpx.HTTPError as exc:
        raise WiimError(f"Failed to enqueue playlist on WiiM Amp ({wiim_host}): {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()
