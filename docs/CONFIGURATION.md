# Configuration and deployment

The application reads configuration from environment variables at startup. For local development, `python-dotenv` loads values from a `.env` file automatically. Docker Compose injects the same file into the container.

## Setup

```bash
cp .env.example .env
```

Edit `.env` as needed. Do not commit the real `.env` file; it is excluded by the included `.gitignore` and from the Docker build context by `.dockerignore`.

## Environment variables

| Variable | Default | Used for |
|---|---:|---|
| `HSTREAM_TIMEOUT` | `20` | Upstream HTTP timeout in seconds |
| `HSTREAM_METADATA_TTL` | `600` | Episode/player metadata cache |
| `HSTREAM_MANIFEST_TTL` | `600` | DASH manifest cache |
| `HSTREAM_ENGAGEMENT_TTL` | `300` | Engagement cache |
| `HSTREAM_SERIES_TTL` | `600` | Series page cache |
| `HSTREAM_FILTERS_TTL` | `3600` | Search filter cache |
| `HSTREAM_MAX_PROXY_CONNECTIONS` | `32` | Concurrent streaming proxy requests |
| `FFMPEG` | `ffmpeg` | FFmpeg binary or executable path |
| `LOG_LEVEL` | `INFO` | Python logging threshold |
| `API_PORT` | `8001` | Host port published by Docker Compose (Compose only) |

Cache TTL values and connection limits are integers; timeout is a floating-point number of seconds. `API_PORT` is used by Compose for the host-side port mapping and is not read by the application.

## Local development

```bash
cp .env.example .env
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --host 127.0.0.1 --port 8001
```

## Docker Compose

```bash
cp .env.example .env
docker compose up --build -d
```

The service listens on port `8001` inside the container. The host port defaults to `8001` and can be changed with `API_PORT` in `.env`.

```bash
docker compose logs -f
docker compose ps
docker compose down
```

To build only:

```bash
docker build -t hstream-mini-api .
```

The Docker image is based on `python:3.12-slim` and installs FFmpeg. FFmpeg is only required by `/api/episode/{episode_id}/{quality}/stream.mp4`; DASH playback and the remaining endpoints do not depend on it.

## Production process

For a direct non-Docker deployment:

```bash
uvicorn main:app --host 0.0.0.0 --port 8001
```

For a public deployment:

- Put the service behind a TLS-terminating reverse proxy.
- Restrict access or add authentication if the API is not intended to be public.
- Apply request-rate and bandwidth limits at the edge.
- Monitor memory, open connections and FFmpeg subprocess usage.
- Keep the service updated when HStream changes its HTML or player behavior.
- Do not assume the in-memory caches are shared between multiple worker processes.

## Reverse proxies

The API builds returned absolute URLs from the incoming request's `base_url`. Configure the reverse proxy and trusted forwarded-header handling appropriately so generated URLs use the public scheme and host. Avoid exposing arbitrary untrusted host headers.
