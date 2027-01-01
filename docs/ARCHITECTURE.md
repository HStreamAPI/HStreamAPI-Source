# Architecture

## High-level flow

```text
Client
  |
  v
FastAPI (main.py)
  |-------------------- Search / Series / Gallery HTML parsing
  |
  |-------------------- Episode page -> hidden e_id
  |                                  |
  |                                  v
  |                           HStream player API
  |                                  |
  |                                  v
  |                           stream metadata
  |
  |-------------------- DASH manifest lookup across stream domains
  |                                  |
  |                                  v
  |                           MPD BaseURL rewrite
  |                                  |
  |                                  v
  |                           API segment proxy
  |
  |-------------------- Subtitle / storyboard / engagement proxy
  |
  v
JSON responses and streamed media
```

## Upstream integration

The application uses `https://hstream.moe` as its upstream origin.

- Search uses HStream's Livewire component and parses the rendered result HTML.
- Search filter options are read from the search page's HTML.
- Series and gallery information are extracted from HStream episode/series page markup.
- Episode resolution reads the hidden `e_id` field from an episode page.
- Player metadata is requested from HStream's `/player/api` endpoint.
- DASH manifests are requested from the stream domains returned by player metadata.

These upstream details are implementation dependencies, not stable public contracts.

## Caching

The app keeps small metadata in process memory:

- Episode/player metadata
- DASH manifests
- Search filter options
- Series page data
- Engagement data

Caches are time-based and pruned as requests are processed. Per-key asynchronous locks reduce duplicate concurrent fetches for the same resource. Cache contents are not persistent and are not shared across worker processes.

Large media bodies and DASH segments are streamed rather than loaded into the metadata cache.

## DASH proxy

1. Player metadata provides a stream path and one or more validated HTTPS stream domains.
2. The API tries candidate domains concurrently to find a working manifest.
3. The selected MPD is parsed as XML.
4. Its root and nested `BaseURL` elements are rewritten to the API proxy route.
5. The DASH player requests segments through the API.
6. The proxy forwards the request upstream and streams the response to the client.

This keeps upstream stream-domain details out of the client-facing manifest and allows playback through the API origin.

## Media proxy and safety checks

The implementation validates upstream URLs and paths before fetching:

- Episode page URLs must use HTTPS and an allowed HStream hostname.
- Stream domains must use HTTPS and standard port 443.
- Stream paths and asset paths are restricted by character/path validation.
- Gallery assets must be under `images/` and use an allowed image extension.
- Episode IDs and quality identifiers are validated before use.
- Proxy concurrency is bounded by an asyncio semaphore.

These checks reduce the risk of unsafe upstream URL/path handling. They do not replace deployment-level access controls, rate limiting or resource monitoring.

## Lifecycle

A shared `httpx.AsyncClient` is created at application startup with connection limits and closed at shutdown. Some short-lived upstream workflows use their own client session where cookies and request state need to remain together.
