# API reference

Base URL examples use `http://localhost:8001`. All routes are `GET` endpoints. Interactive OpenAPI documentation is available at `/docs`.

## Overview

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/health` | API health and cache counters |
| GET | `/api/search` | Search HStream |
| GET | `/api/search/filters` | Read valid tag/studio filters |
| GET | `/api/series/{slug}` | Series metadata and episodes |
| GET | `/api/series?url=...` | Same, using a full HStream URL |
| GET | `/api/gallery/{slug}` | Episode gallery by slug |
| GET | `/api/gallery?url=...` | Episode gallery by full URL |
| GET | `/api/media/{asset_path}` | Proxy a gallery image |
| GET | `/api/resolve/{slug}` | Resolve episode slug to stream metadata |
| GET | `/api/resolve?url=...` | Resolve full episode URL |
| GET | `/api/episode/{episode_id}` | Stream metadata by player ID |
| GET | `/api/qualities` | Supported quality identifiers |
| GET | `/api/episode/{episode_id}/{quality}/manifest.mpd` | Rewritten DASH manifest |
| GET | `/api/episode/{episode_id}/{quality}/proxy/{domain_index}/{asset_path}` | DASH segment/init proxy |
| GET | `/api/episode/{episode_id}/{quality}/stream.mp4` | Optional FFmpeg MP4 remux |
| GET | `/api/episode/{episode_id}/subtitles` | List subtitle tracks |
| GET | `/api/episode/{episode_id}/subtitles/{language}` | Proxy subtitle file |
| GET | `/api/episode/{episode_id}/storyboard.vtt` | Storyboard cue file |
| GET | `/api/episode/{episode_id}/storyboard.jpg` | Storyboard sprite image |
| GET | `/api/episode/{episode_id}/engagement` | Engagement data |

## Search

### `GET /api/search`

Searches HStream using its Livewire search component.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `q` | string | empty | Search term; trimmed and limited to 200 characters |
| `tags` | string, repeatable | — | Include tag slugs |
| `blacklist` | string, repeatable | — | Exclude tag slugs |
| `studios` | string, repeatable | — | Studio slugs |
| `order` | string | `recently-uploaded` | Sort order |
| `page` | integer | `1` | Page number, starting at 1 |
| `per_page` | integer | `25` | Currently fixed to 25 |

Supported `order` values: `az`, `za`, `recently-uploaded`, `recently-released`, `oldest-uploads`, `oldest-releases`, `view-count`.

Repeat parameters to supply multiple values:

```text
/api/search?q=elf&tags=cosplay&tags=maid&blacklist=yuri&studios=magic-bus
```

Response shape:

```json
{
  "query": "elf",
  "filters": {
    "tags": ["cosplay"],
    "blacklist": ["yuri"],
    "studios": ["magic-bus"]
  },
  "order": "recently-uploaded",
  "page": 1,
  "per_page": 25,
  "count": 1,
  "results": [
    {
      "slug": "example-title",
      "title": "Example title",
      "url": "https://hstream.moe/hentai/example-title",
      "thumbnail_url": "http://localhost:8001/api/media/images/example.webp"
    }
  ],
  "source_url": "https://hstream.moe/search"
}
```

The result array can be empty. Tag/studio parameters must be HStream slugs, not display names. Values are validated and deduplicated.

### `GET /api/search/filters`

Parses the current search page HTML and returns available filter options.

```json
{
  "tags": [{"id": "ahegao", "name": "Ahegao"}],
  "blacklist": [{"id": "ahegao", "name": "Ahegao"}],
  "studios": [{"id": "magic-bus", "name": "Magic Bus"}],
  "counts": {"tags": 1, "blacklist": 1, "studios": 1},
  "source_url": "https://hstream.moe/search"
}
```

The example values above are illustrative. The actual options are fetched from HStream and cached.

## Series

### `GET /api/series/{slug}`

Returns series metadata and its parseable episode list. `slug` is the HStream series slug (without `/hentai/`).

Response fields:

- `slug`, `title`, `original_title`
- `description`, `studio`, `genres`
- `upload_date`, `release_date`
- `cover_url`
- `episode_count`, `episodes_returned`
- `episodes`: objects containing `number`, `title`, `url`, `thumbnail_url`
- `page_url`

Example:

```text
/api/series/reika-wa-karei-na-boku-no-joou
```

### `GET /api/series?url={encoded_url}`

URL-based equivalent. The URL must be an HTTPS HStream `/hentai/{slug}` page.

## Gallery and media

### `GET /api/gallery/{slug}`

Returns images from one **episode** page. The slug must identify an episode page, not the parent series.

### `GET /api/gallery?url={encoded_url}`

URL-based equivalent. The URL must be an HTTPS HStream episode page.

Response:

```json
{
  "page_url": "https://hstream.moe/hentai/example-1",
  "count": 1,
  "items": [
    {
      "index": 0,
      "image_url": "http://localhost:8001/api/media/images/example/full.webp",
      "thumbnail_url": "http://localhost:8001/api/media/images/example/thumb.webp",
      "alt": "Example"
    }
  ]
}
```

### `GET /api/media/{asset_path}`

Streams an image from HStream through the API. Only paths under `images/` and supported image extensions are accepted. HTTP Range headers are forwarded where supplied.

## Episode resolution and playback

### `GET /api/resolve/{slug}`

Fetches an episode page, extracts its hidden `e_id`, then returns player metadata and API playback URLs. The slug must identify an individual episode.

### `GET /api/resolve?url={encoded_url}`

Same operation using a full HTTPS HStream episode URL.

### `GET /api/episode/{episode_id}`

Returns player metadata for a known episode ID.

Response shape:

```json
{
  "episode_id": "174",
  "title": "Episode title",
  "poster": "/images/example/poster.webp",
  "stream_path": "2022/Example/E01",
  "streams": [
    {
      "quality": "1080",
      "label": "1080p",
      "interpolated": false,
      "manifest_url": "http://localhost:8001/api/episode/174/1080/manifest.mpd",
      "mp4_url": "http://localhost:8001/api/episode/174/1080/stream.mp4"
    }
  ],
  "domain_count": 1
}
```

The available stream array depends on upstream player metadata. The API may list standard qualities `720`, `1080`, and `2160`; interpolated variants `1080i` and `2160i` are included when indicated by HStream.

### `GET /api/qualities`

Returns the quality identifiers accepted by playback routes:

```json
{
  "qualities": [
    {"id": "720", "label": "720p"},
    {"id": "1080", "label": "1080p"},
    {"id": "1080i", "label": "1080p · interpolated (48 FPS)"},
    {"id": "2160", "label": "2160p"},
    {"id": "2160i", "label": "2160p · interpolated (48 FPS)"}
  ]
}
```

### `GET /api/episode/{episode_id}/{quality}/manifest.mpd`

Fetches the upstream DASH manifest and rewrites its `BaseURL` to the API's segment proxy. Use this URL as the DASH source in a compatible player.

### `GET /api/episode/{episode_id}/{quality}/proxy/{domain_index}/{asset_path}`

Internal endpoint referenced by rewritten MPD files. It proxies DASH initialization and media assets. Normally, clients should request the manifest and let the DASH player follow its segment references rather than constructing this route manually.

### `GET /api/episode/{episode_id}/{quality}/stream.mp4`

Optional live remux of the DASH stream into fragmented MP4 using FFmpeg. Requires FFmpeg to be installed and accessible through `PATH`, or configured with `FFMPEG`. DASH is the recommended playback path.

## Subtitles, storyboard and engagement

### `GET /api/episode/{episode_id}/subtitles`

Lists the default English subtitle track and any additional languages announced by player metadata.

```json
{
  "episode_id": "174",
  "count": 1,
  "subtitles": [
    {
      "language": "English",
      "code": "eng",
      "url": "http://localhost:8001/api/episode/174/subtitles/eng"
    }
  ]
}
```

### `GET /api/episode/{episode_id}/subtitles/{language}`

Proxies the subtitle asset for a two- or three-letter language code. The current implementation requests an `.ass` file upstream and serves it as UTF-8 text.

### Storyboard routes

- `GET /api/episode/{episode_id}/storyboard.vtt` — proxies `thumbs.vtt` as `text/vtt`.
- `GET /api/episode/{episode_id}/storyboard.jpg` — proxies `sprite.jpg` as JPEG.

### `GET /api/episode/{episode_id}/engagement`

Returns the upstream engagement payload as a JSON object with numeric keys and integer values. Example:

```json
{"0": 12, "10": 24, "20": 31}
```

## Health

### `GET /health`

Returns `status`, supported `qualities`, and current in-memory cache entry counts. It is a lightweight process health check, not a full upstream availability check.

## Validation and errors

FastAPI error responses use:

```json
{"detail": "Error description"}
```

Typical status codes:

| Status | Meaning |
|---|---|
| 400 | Invalid URL, slug, ID, quality path or filter value |
| 404 | Unsupported quality or upstream asset/resource unavailable |
| 422 | Upstream HTML does not match the expected page structure |
| 502 | Upstream request failed or returned invalid data |
| 503 | FFmpeg is missing for MP4 remuxing |

Some upstream HTTP statuses may be passed through by proxy routes. Upstream HTML changes can also cause parsing failures; these are not necessarily client input errors.
