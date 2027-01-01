# HStream Mini API

A lightweight, asynchronous **FastAPI wrapper for HStream**. It exposes search, series and episode metadata, DASH playback, subtitles, storyboards, engagement data and gallery media through a consistent JSON/HTTP API.

> The API retrieves and parses data from `hstream.moe`. It is not an official HStream API and depends on the upstream site's HTML and player endpoints.

## Features

- Search with tag, blacklist and studio filters
- Discover valid search filters directly from HStream's search page
- Fetch series metadata and episode lists by slug or URL
- Resolve episode pages to player IDs and available stream qualities
- DASH manifest rewriting and media-segment proxying
- Optional MP4 remuxing through FFmpeg
- Subtitle, storyboard and engagement endpoints
- Gallery extraction with images proxied through the API
- In-memory caches, request limits and input validation

## Quick start

**Requirements:** Python 3.10+ and pip. FFmpeg is optional and only needed for the MP4 endpoint.

```bash
git clone <repository-url>
cd <repository-directory>

python -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt

cp .env.example .env
uvicorn main:app --host 127.0.0.1 --port 8001
```

Open the interactive API docs at:

- Swagger UI: `http://127.0.0.1:8001/docs`
- ReDoc: `http://127.0.0.1:8001/redoc`
- Health: `http://127.0.0.1:8001/health`

For LAN access, bind to `0.0.0.0` and configure your firewall/reverse proxy accordingly.

## Example requests

```bash
# Search
curl 'http://127.0.0.1:8001/api/search?q=elf&tags=cosplay&studios=magic-bus'

# Available search filters
curl 'http://127.0.0.1:8001/api/search/filters'

# Series details and episodes
curl 'http://127.0.0.1:8001/api/series/reika-wa-karei-na-boku-no-joou'

# Resolve an episode slug to stream metadata
curl 'http://127.0.0.1:8001/api/resolve/kyonyuu-elf-oyako-saimin-1'

# Episode gallery
curl 'http://127.0.0.1:8001/api/gallery/kyonyuu-elf-oyako-saimin-1'

# Subtitle tracks
curl 'http://127.0.0.1:8001/api/episode/174/subtitles'
```

See the [endpoint reference](docs/API.md) for all routes and parameters.

## Configuration

Runtime settings are kept in `.env`. Create it from the included template:

```bash
cp .env.example .env
```

Edit `.env` to adjust timeouts, cache lifetimes, proxy concurrency, logging and the host port used by Docker Compose. The complete variable list and defaults are documented in [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

The application loads `.env` automatically for local Python runs. Docker Compose passes the same file into the container. Keep your real `.env` private; it is excluded from the Docker build context and should not be committed.

## Docker

Docker and the Compose plugin are required. FFmpeg is installed in the image so the optional MP4 remux endpoint works without additional host setup.

```bash
cp .env.example .env
docker compose up --build -d
```

The API is then available at `http://localhost:8001` by default. Change `API_PORT` in `.env` to expose it on another host port.

Useful commands:

```bash
# Follow logs
docker compose logs -f

# Stop the service
docker compose down

# Rebuild after changing source or dependencies
docker compose up --build -d

# Check container status
docker compose ps
```

To build the image without starting a container:

```bash
docker build -t hstream-mini-api .
```

## GitHub Container Registry (GHCR)

The GitHub Actions workflow at `.github/workflows/docker.yml` builds the Docker image and publishes it to GitHub Container Registry (GHCR).

The image name is derived at workflow runtime from `GITHUB_REPOSITORY` and normalized to lowercase. No hardcoded owner or repository name is needed.

- Pushes to `main` or `master` publish a branch tag and `latest` (on the repository's default branch).
- Git tags such as `v3.5.0` publish a matching image tag.
- Pull requests build the image without publishing it.
- The workflow uses the built-in `GITHUB_TOKEN`; ensure the repository's Actions setting **Workflow permissions** allows read and write access where required.

After publishing, pull the image with:

```bash
docker pull ghcr.io/<owner>/<repository>:latest
```

For private packages, authenticate with GitHub before pulling. The package visibility can be adjusted in the repository's Packages settings.

## Playback notes

The recommended playback path is **DASH**:

1. Resolve an episode with `/api/resolve/{slug}` or `/api/episode/{episode_id}`.
2. Select a returned stream quality.
3. Give its `manifest_url` to a DASH-capable player (for example, dash.js or Shaka Player).
4. The API rewrites the MPD's `BaseURL`, so segment requests are routed through the API proxy.

The `mp4_url` is an optional live remux using FFmpeg. It consumes server resources and is generally less efficient than direct DASH playback.

## Project layout

```text
.
├── main.py
├── requirements.txt
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .github/
│   └── workflows/
│       └── docker.yml
├── README.md
└── docs/
    ├── API.md
    ├── CONFIGURATION.md
    └── ARCHITECTURE.md
```

## Documentation

- [API reference](docs/API.md) — routes, query parameters and response shapes
- [Configuration](docs/CONFIGURATION.md) — environment variables and deployment notes
- [Architecture](docs/ARCHITECTURE.md) — upstream flow, caching and proxy behavior

## Errors and troubleshooting

Errors use FastAPI's standard JSON format:

```json
{
  "detail": "Description of the problem"
}
```

Common status codes:

- `400` — invalid input or URL
- `404` — unsupported quality, unknown resource or unavailable upstream asset
- `422` — upstream HTML did not contain the expected page structure
- `502` — upstream request or response failed validation
- `503` — optional FFmpeg executable is unavailable

If an endpoint starts returning `422`, HStream may have changed its page markup. Check `/docs` for the current route schema and inspect the upstream page structure before changing parser logic.

## Disclaimer

This project is an independent integration. HStream's availability, content, URLs and internal player behavior are controlled by the upstream service and may change. Use the API in accordance with applicable laws and the upstream site's terms. Do not expose an unauthenticated public instance without considering abuse, bandwidth and resource limits.
