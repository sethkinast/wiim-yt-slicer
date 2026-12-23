# wiim-yt-slicer

Lightweight, containerized HTTP microservice that accepts a YouTube URL, extracts its audio-only HLS manifest and chapter metadata via `yt-dlp`, slices the manifest into virtual per-chapter `.m3u8` playlists in memory (zero local audio caching or transcoding), and enqueues the resulting track queue directly onto a WiiM Amp via the LinkPlay HTTP API.

## How It Works

1. `POST /enqueue` runs `yt-dlp --dump-json --no-playlist -f "bestaudio[protocol^=m3u8]/bestaudio" <url>`.
2. Fetches the upstream `.m3u8` media playlist (preserving `#EXT-X-MAP`, `#EXT-X-VERSION`, `#EXT-X-TARGETDURATION`, `#EXT-X-KEY`, `#EXT-X-BYTERANGE`, and signed query tokens).
3. Partitions segments into per-chapter virtual VOD HLS playlists (`#EXT-X-PLAYLIST-TYPE:VOD` + `#EXT-X-ENDLIST`) keyed by a generated `session_id` in an in-memory TTL cache (6 hours, matching typical YouTube signed URL expiration).
   - Videos without chapters fall back to a single track covering the full video.
   - Non-HLS fallback streams are enqueued directly via their upstream URL.
   - Empty chapter buckets (shorter than any segment boundary) are skipped.
4. Enqueues tracks on the WiiM Amp via UPnP (`http://<wiim_host>:49152`) with full `DIDL-Lite` metadata (`dc:title`, `dc:creator`, `upnp:artist`, `upnp:album`, `upnp:albumArtURI` thumbnail, and `res protocolInfo`):
   - **Single track:** `AVTransport:1` `SetAVTransportURI` + `Play`.
   - **Multiple chapter tracks:** `PlayQueue:1` `CreateQueue` + `PlayQueueWithIndex` + `SetQueueLoopMode(4)`.
5. Checks LinkPlay `getPlayerStatus` ~3s after playback starts; if the amp stays at `status="stop"` and `totlen=0`, refreshes the stream URL once and retries before returning an error.
6. The WiiM Amp fetches `/sessions/{session_id}/chapters/{index}.m3u8` and streams audio bytes directly from YouTube. (The combined `/sessions/{session_id}/playlist.m3u` is also served for debugging or M3U-compatible players.)

## Configuration

| Variable | Description |
|---|---|
| `WIIM_HOST` | IP or hostname of the target WiiM Amp (required) |
| `PUBLIC_BASE_URL` | Base HTTP URL the WiiM Amp uses to reach this service (required, e.g. `http://wiim-slicer.example.local`) |

The container always listens on internal port **`8080`**.

## Quick Start

```bash
cp docker-compose.example.yml docker-compose.yml
# Edit WIIM_HOST and PUBLIC_BASE_URL
docker compose up -d
```

### Behind Caddy

Since the service listens on port `8080` inside the container, you can omit `ports:` when sharing a Docker network with Caddy and proxy directly to it:

```caddyfile
wiim-slicer.example.local {
    reverse_proxy wiim-yt-slicer:8080
}
```

Ensure `PUBLIC_BASE_URL` matches a URL reachable by the WiiM Amp on your network.

Or run locally:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
WIIM_HOST=192.168.1.50 PUBLIC_BASE_URL=http://localhost:8080 uvicorn app.main:app --port 8080
```

## API Usage

### `POST /enqueue`

```bash
curl -sS -X POST http://wiim-slicer.example.local/enqueue \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "wiim_host": "192.168.1.50"
  }' | jq .
```

Example response (`200 OK`):

```json
{
  "session_id": "a1b2c3d4",
  "video_title": "Album Title",
  "track_count": 2,
  "playlist_url": "http://wiim-slicer.example.local/sessions/a1b2c3d4/playlist.m3u",
  "tracks": [
    { "index": 0, "title": "Track 1", "start_time": 0.0, "end_time": 185.0 },
    { "index": 1, "title": "Track 2", "start_time": 185.0, "end_time": 395.0 }
  ]
}
```

### Other Endpoints

- `GET /sessions/{session_id}/playlist.m3u` (`audio/x-mpegurl; charset=utf-8`)
- `GET /sessions/{session_id}/chapters/{index}.m3u8` (`application/vnd.apple.mpegurl; charset=utf-8`)
- `GET /health` (`{"status": "ok"}`)

## LLM Tool Schema

```json
{
  "type": "function",
  "function": {
    "name": "play_youtube_on_wiim",
    "description": "Extract a YouTube video's audio chapters as virtual HLS playlists and enqueue them directly onto the WiiM Amp.",
    "parameters": {
      "type": "object",
      "properties": {
        "url": {
          "type": "string",
          "format": "uri",
          "description": "Full YouTube watch or share URL (e.g. https://www.youtube.com/watch?v=...)."
        },
        "wiim_host": {
          "type": "string",
          "description": "Optional override IP or hostname for the target WiiM Amp."
        }
      },
      "required": ["url"]
    }
  }
}
```

## Running Tests

```bash
pytest -v
```
