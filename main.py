from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlparse, urljoin

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

load_dotenv()

SITE_ORIGIN = "https://hstream.moe"
PLAYER_API = f"{SITE_ORIGIN}/player/api"

REQUEST_TIMEOUT = float(os.getenv("HSTREAM_TIMEOUT", "20"))
METADATA_TTL = int(os.getenv("HSTREAM_METADATA_TTL", "600"))
MANIFEST_TTL = int(os.getenv("HSTREAM_MANIFEST_TTL", "600"))
ENGAGEMENT_TTL = int(os.getenv("HSTREAM_ENGAGEMENT_TTL", "300"))
SERIES_TTL = int(os.getenv("HSTREAM_SERIES_TTL", "600"))
FILTERS_TTL = int(os.getenv("HSTREAM_FILTERS_TTL", "3600"))
MAX_MANIFEST_BYTES = 5 * 1024 * 1024
MAX_PROXY_CONNECTIONS = int(os.getenv("HSTREAM_MAX_PROXY_CONNECTIONS", "32"))
FFMPEG = os.getenv("FFMPEG", "ffmpeg")

QUALITIES = ("720", "1080", "1080i", "2160", "2160i")
QUALITY_RE = re.compile(r"^(720|1080|1080i|2160|2160i)$")
EPISODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SERIES_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("hstream-mini-api")

app = FastAPI(title="HStream Mini API", version="3.5.0")

# Keep the DASH proxy lightweight: only small metadata/manifests are cached in RAM.
_metadata_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_manifest_cache: dict[tuple[str, str], tuple[float, bytes, str, int]] = {}
_engagement_cache: dict[str, tuple[float, dict[str, int]]] = {}
_series_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_search_filters_cache: tuple[float, dict[str, Any]] | None = None
_locks: dict[str, asyncio.Lock] = {}
_proxy_semaphore = asyncio.Semaphore(MAX_PROXY_CONNECTIONS)


def _prune_caches() -> None:
    """Drop expired entries and cap cache growth for long-running instances."""
    now = time.monotonic()
    for key, (expires, _) in list(_metadata_cache.items()):
        if expires <= now:
            _metadata_cache.pop(key, None)
    for key, (expires, *_rest) in list(_manifest_cache.items()):
        if expires <= now:
            _manifest_cache.pop(key, None)
    for key, (expires, _) in list(_engagement_cache.items()):
        if expires <= now:
            _engagement_cache.pop(key, None)
    for key, (expires, _) in list(_series_cache.items()):
        if expires <= now:
            _series_cache.pop(key, None)
    while len(_metadata_cache) > 256:
        _metadata_cache.pop(next(iter(_metadata_cache)))
    while len(_manifest_cache) > 512:
        _manifest_cache.pop(next(iter(_manifest_cache)))
    while len(_engagement_cache) > 256:
        _engagement_cache.pop(next(iter(_engagement_cache)))
    while len(_series_cache) > 128:
        _series_cache.pop(next(iter(_series_cache)))


def _lock_for(key: str) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


def _safe_domain(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value.strip())
        if parsed.scheme != "https" or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 443):
            return None
        return f"https://{parsed.hostname}"
    except (ValueError, TypeError):
        return None


def _safe_stream_path(value: Any) -> str:
    path = str(value or "").strip().strip("/")
    if not path or ".." in path or not PATH_RE.fullmatch(path):
        raise HTTPException(502, "The upstream API returned an invalid stream path")
    return path


def _domains_from_data(data: dict[str, Any]) -> list[str]:
    result: list[str] = []
    for field in ("stream_domains", "asia_stream_domains"):
        values = data.get(field) or []
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            for value in values:
                domain = _safe_domain(value)
                if domain and domain not in result:
                    result.append(domain)
    return result


class _EpisodeIdParser(HTMLParser):
    """Extract the hidden input whose id is e_id, regardless of attribute order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.episode_id: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "input":
            return
        attributes = {key.lower(): value for key, value in attrs}
        if attributes.get("id") == "e_id":
            value = attributes.get("value")
            if value and EPISODE_ID_RE.fullmatch(value.strip()):
                self.episode_id = value.strip()


def _episode_id_from_html(page_html: str) -> str:
    parser = _EpisodeIdParser()
    parser.feed(page_html)
    if not parser.episode_id:
        raise HTTPException(422, "Could not find a valid #e_id in the HStream page")
    return parser.episode_id


class _GalleryParser(HTMLParser):
    """Collect original and thumbnail URLs from HStream's episode gallery."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str | None]] = []
        self._active: dict[str, str | None] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.lower(): value for key, value in attrs}
        if tag.lower() == "a":
            if attributes.get("data-gallery") == "episode-gallery":
                self._active = {
                    "image": attributes.get("href"),
                    "thumbnail": None,
                    "alt": None,
                }
        elif tag.lower() == "img" and self._active is not None:
            self._active["thumbnail"] = attributes.get("src")
            self._active["alt"] = attributes.get("alt")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._active is not None:
            if self._active.get("image"):
                self.items.append(self._active)
            self._active = None



class _HtmlNode:
    __slots__ = ("tag", "attrs", "children", "parts")

    def __init__(self, tag: str, attrs: dict[str, str | None] | None = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[_HtmlNode] = []
        self.parts: list[str] = []

    def text(self) -> str:
        return " ".join(filter(None, [*self.parts, *(child.text() for child in self.children)])).strip()


class _SeriesPageParser(HTMLParser):
    """Parse only the dedicated 'Episoden' card, not recommendation lists."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("root")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _HtmlNode(tag.lower(), {k.lower(): v for k, v in attrs})
        self.stack[-1].children.append(node)
        if tag.lower() not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1].parts.append(data)


def _walk_nodes(node: _HtmlNode):
    yield node
    for child in node.children:
        yield from _walk_nodes(child)


def _series_data_from_html(slug: str, page_html: str, base_url: str) -> dict[str, Any]:
    parser = _SeriesPageParser()
    parser.feed(page_html)
    nodes = list(_walk_nodes(parser.root))
    title_node = next((node for node in nodes if node.tag == "h1"), None)
    if title_node is None:
        raise HTTPException(422, "HStream page is not a series page (missing title)")

    title = title_node.text()
    original_title = None
    # The original title is the first paragraph adjacent to the H1.
    parent = next((node for node in nodes if title_node in node.children), None)
    if parent:
        original_title = next((child.text() for child in parent.children if child.tag == "p" and child.text()), None)

    episode_heading = next(
        (node for node in nodes if node.tag == "a" and re.fullmatch(r"(?:episodes|episoden)\s*\(\d+\)", " ".join(node.text().split()), re.IGNORECASE)),
        None,
    )
    if episode_heading is None:
        raise HTTPException(422, "HStream page has no episode list")

    # The grid is a sibling of the heading inside the same card container.
    card = next((node for node in nodes if episode_heading in node.children), None)
    if card is None:
        raise HTTPException(422, "Could not locate the HStream episode list")
    grid = next(
        (child for child in card.children if child.tag == "div" and "grid" in (child.attrs.get("class") or "").split()),
        None,
    )
    if grid is None:
        raise HTTPException(422, "Could not locate the HStream episode grid")

    episodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in _walk_nodes(grid):
        if node.tag != "a":
            continue
        href = node.attrs.get("href") or ""
        parsed = urlparse(urljoin(SITE_ORIGIN + "/", href))
        match = re.fullmatch(rf"/hentai/{re.escape(slug)}-(\d+)", parsed.path)
        if parsed.scheme != "https" or parsed.hostname not in {"hstream.moe", "www.hstream.moe"} or not match:
            continue
        episode_url = f"https://hstream.moe{parsed.path}"
        if episode_url in seen:
            continue
        seen.add(episode_url)
        image = next((child for child in _walk_nodes(node) if child.tag == "img"), None)
        episode_title = next((child.text() for child in _walk_nodes(node) if child.tag == "h3" and child.text()), None)
        thumbnail_path = (image.attrs.get("src") if image else None) or (image.attrs.get("data-src") if image else None)
        thumbnail_url = None
        if thumbnail_path:
            try:
                thumbnail_url = f"{base_url}/api/media/{_safe_gallery_path(thumbnail_path)}"
            except HTTPException:
                thumbnail_url = None
        episodes.append({
            "number": int(match.group(1)),
            "title": episode_title or (image.attrs.get("alt") if image else None) or f"{title} - {match.group(1)}",
            "url": episode_url,
            "thumbnail_url": thumbnail_url,
        })

    episodes.sort(key=lambda item: item["number"])
    if not episodes:
        raise HTTPException(422, "HStream series page contains no parseable episodes")

    description = None
    description_heading = next((node for node in nodes if node.tag == "h2" and node.text().lower() == "beschreibung"), None)
    if description_heading:
        section = next((node for node in nodes if description_heading in node.children), None)
        if section:
            description = next((child.text() for child in section.children if child.tag == "p" and child.text()), None)
    if not description:
        description = next((node.attrs.get("content") for node in nodes if node.tag == "meta" and node.attrs.get("name", "").lower() == "description"), None)

    studio_node = next((node for node in nodes if node.tag == "a" and "studios[0]" in unquote(node.attrs.get("href") or "")), None)
    studio = studio_node.text() if studio_node else None
    genres_heading = next((node for node in nodes if node.tag == "h2" and node.text().lower() == "genres"), None)
    genres: list[str] = []
    if genres_heading:
        section = next((node for node in nodes if genres_heading in node.children), None)
        if section:
            genre_container = next((child for child in section.children if child.tag == "div"), None)
            if genre_container:
                genres = [child.text() for child in _walk_nodes(genre_container) if child.tag == "a" and child.text()]

    dates = [node.text() for node in nodes if node.tag == "div" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", node.text())]
    cover = next((node.attrs.get("content") for node in nodes if node.tag == "meta" and node.attrs.get("property") == "og:image"), None)
    if cover:
        try:
            cover = f"{base_url}/api/media/{_safe_gallery_path(cover)}"
        except HTTPException:
            cover = None

    count_match = re.search(r"\((\d+)\)", episode_heading.text())
    return {
        "slug": slug,
        "title": title,
        "original_title": original_title,
        "description": description,
        "studio": studio,
        "genres": genres,
        "upload_date": dates[0] if dates else None,
        "release_date": dates[1] if len(dates) > 1 else None,
        "cover_url": cover,
        "episode_count": int(count_match.group(1)) if count_match else len(episodes),
        "episodes_returned": len(episodes),
        "episodes": episodes,
        "page_url": f"https://hstream.moe/hentai/{slug}",
    }


async def get_series_data(slug: str, request: Request) -> dict[str, Any]:
    if not SERIES_SLUG_RE.fullmatch(slug):
        raise HTTPException(400, "Invalid series slug")
    _prune_caches()
    cached = _series_cache.get(slug)
    if cached and cached[0] > time.monotonic():
        data = dict(cached[1])
    else:
        url = f"{SITE_ORIGIN}/hentai/{slug}"
        try:
            response = await request.app.state.http.get(
                url, headers={"Referer": SITE_ORIGIN + "/", "User-Agent": "Mozilla/5.0"}
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(exc.response.status_code, "HStream series page unavailable") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Could not retrieve HStream series: {type(exc).__name__}") from exc
        data = _series_data_from_html(slug, response.text, str(request.base_url).rstrip("/"))
        _series_cache[slug] = (time.monotonic() + SERIES_TTL, data)
    # Host-dependent proxy URLs are regenerated for the current API host.
    base_url = str(request.base_url).rstrip("/")
    for item in data["episodes"]:
        path = urlparse(item.get("thumbnail_url") or "").path
        if path.startswith("/api/media/"):
            item["thumbnail_url"] = base_url + path
    cover_path = urlparse(data.get("cover_url") or "").path
    if cover_path.startswith("/api/media/"):
        data["cover_url"] = base_url + cover_path
    return data

def _safe_gallery_path(value: str | None) -> str:
    if not value:
        raise HTTPException(502, "Gallery contains an empty image URL")
    absolute = urljoin(SITE_ORIGIN + "/", value)
    parsed = urlparse(absolute)
    path = unquote(parsed.path).lstrip("/")
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"hstream.moe", "www.hstream.moe"}
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or not path.startswith("images/")
        or ".." in path.split("/")
        or not PATH_RE.fullmatch(path)
    ):
        raise HTTPException(502, "HStream returned an invalid gallery image URL")
    return path


async def fetch_episode_page(page_url: str, client: httpx.AsyncClient) -> tuple[str, str]:
    """Fetch a validated HStream episode page and return its HTML and canonical URL."""
    try:
        parsed = urlparse(page_url)
    except ValueError as exc:
        raise HTTPException(400, "Invalid episode URL") from exc

    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"hstream.moe", "www.hstream.moe"}
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or not parsed.path.startswith("/hentai/")
    ):
        raise HTTPException(400, "URL must be an HTTPS HStream episode page")

    safe_url = f"https://{parsed.hostname}{parsed.path}"
    try:
        response = await client.get(
            safe_url,
            headers={"Referer": SITE_ORIGIN + "/", "User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("Episode page lookup failed: %s", type(exc).__name__)
        raise HTTPException(502, f"Could not retrieve HStream page: {type(exc).__name__}") from exc
    return response.text, safe_url


async def resolve_episode_id(page_url: str, client: httpx.AsyncClient) -> str:
    """Resolve an HStream episode page URL to its hidden e_id value."""
    page_html, _ = await fetch_episode_page(page_url, client)
    return _episode_id_from_html(page_html)


def _available_qualities(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the same DASH quality variants as the site's player metadata allows."""
    qualities = [
        {"quality": "720", "label": "720p", "interpolated": False},
        {"quality": "1080", "label": "1080p", "interpolated": False},
        {"quality": "2160", "label": "2160p", "interpolated": False},
    ]
    if str(data.get("interpolated", 0)) == "1":
        qualities.append(
            {"quality": "1080i", "label": "1080p · interpolated", "interpolated": True}
        )
    if str(data.get("interpolated_uhd", 0)) == "1":
        qualities.append(
            {"quality": "2160i", "label": "2160p · interpolated", "interpolated": True}
        )
    return qualities


def _episode_response(episode_id: str, data: dict[str, Any], request: Request) -> dict[str, Any]:
    stream_path = _safe_stream_path(data.get("stream_url"))
    domains = _domains_from_data(data)
    base_url = str(request.base_url).rstrip("/")
    poster_path = _safe_gallery_path(data.get("poster")) if data.get("poster") else None
    subtitles = [{"language": "English", "code": "eng"}]
    extra_subtitles = data.get("extra_subtitles") or {}
    if isinstance(extra_subtitles, dict):
        for code, language in extra_subtitles.items():
            code = str(code).lower()
            if re.fullmatch(r"[a-z]{2,3}", code) and code != "eng":
                subtitles.append({"language": str(language), "code": code})
    for subtitle in subtitles:
        subtitle["url"] = f"{base_url}/api/episode/{episode_id}/subtitles/{subtitle['code']}"
    streams = []
    for item in _available_qualities(data):
        quality = item["quality"]
        streams.append(
            {
                **item,
                "manifest_url": f"{base_url}/api/episode/{episode_id}/{quality}/manifest.mpd",
                "mp4_url": f"{base_url}/api/episode/{episode_id}/{quality}/stream.mp4",
            }
        )
    return {
        "episode_id": episode_id,
        "title": data.get("title"),
        "poster": f"{base_url}/api/media/{poster_path}" if poster_path else None,
        "stream_path": stream_path,
        "streams": streams,
        "subtitles": subtitles,
        "storyboard": {
            "vtt_url": f"{base_url}/api/episode/{episode_id}/storyboard.vtt",
            "sprite_url": f"{base_url}/api/episode/{episode_id}/storyboard.jpg",
        },
        "engagement_url": f"{base_url}/api/episode/{episode_id}/engagement",
        "domain_count": len(domains),
    }


async def get_episode_data(episode_id: str) -> dict[str, Any]:
    now = time.monotonic()
    cached = _metadata_cache.get(episode_id)
    if cached and cached[0] > now:
        return cached[1]

    async with _lock_for(f"metadata:{episode_id}"):
        now = time.monotonic()
        cached = _metadata_cache.get(episode_id)
        if cached and cached[0] > now:
            return cached[1]

        headers = {
            "Origin": SITE_ORIGIN,
            "Referer": f"{SITE_ORIGIN}/",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
        }

        try:
            # Use one short-lived session so the landing-page cookies and POST belong together.
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT,
                follow_redirects=True,
                headers=headers,
            ) as session:
                landing = await session.get(SITE_ORIGIN)
                landing.raise_for_status()

                token = session.cookies.get("XSRF-TOKEN")
                if token:
                    headers["X-XSRF-TOKEN"] = unquote(token)

                match = re.search(
                    r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)',
                    landing.text,
                    re.IGNORECASE,
                )
                if match:
                    headers["X-CSRF-TOKEN"] = html.unescape(match.group(1))

                response = await session.post(
                    PLAYER_API,
                    json={"episode_id": str(episode_id)},
                    headers=headers,
                )

                if response.status_code != 200:
                    log.warning(
                        "Upstream player API returned HTTP %s (body omitted)",
                        response.status_code,
                    )
                    raise HTTPException(
                        502,
                        f"Upstream player API returned HTTP {response.status_code}",
                    )
                data = response.json()

        except HTTPException:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Episode lookup failed: %s", type(exc).__name__)
            raise HTTPException(502, f"Could not retrieve episode data: {type(exc).__name__}")

        if not isinstance(data, dict):
            raise HTTPException(502, "Unexpected response from upstream player API")

        _prune_caches()
        _metadata_cache[episode_id] = (time.monotonic() + METADATA_TTL, data)
        return data


async def _fetch_manifest_from_domain(
    client: httpx.AsyncClient,
    domain: str,
    stream_path: str,
    quality: str,
) -> tuple[bytes, str] | None:
    url = f"{domain}/{stream_path}/{quality}/manifest.mpd"
    try:
        response = await client.get(url)
        if response.status_code != 200:
            return None
        content = response.content
        if len(content) > MAX_MANIFEST_BYTES:
            log.warning("Ignoring oversized manifest from %s", domain)
            return None

        # Some deployments return a base64-encoded MPD.
        stripped = content.strip()
        if stripped and not stripped.startswith(b"<") and len(stripped) % 4 == 0:
            try:
                decoded = __import__("base64").b64decode(stripped, validate=True)
                if decoded.lstrip().startswith(b"<"):
                    content = decoded
            except Exception:
                pass

        if b"<MPD" not in content and b":MPD" not in content:
            return None
        return content, response.headers.get("content-type", "application/dash+xml")
    except (httpx.HTTPError, ValueError):
        return None


async def get_manifest(
    episode_id: str,
    quality: str,
) -> tuple[bytes, str, int, dict[str, Any], str]:
    if not QUALITY_RE.fullmatch(quality):
        raise HTTPException(404, "Unsupported quality")

    key = (episode_id, quality)
    now = time.monotonic()
    cached = _manifest_cache.get(key)
    if cached and cached[0] > now:
        data = await get_episode_data(episode_id)
        stream_path = _safe_stream_path(data.get("stream_url"))
        return cached[1], cached[2], cached[3], data, stream_path

    async with _lock_for(f"manifest:{episode_id}:{quality}"):
        now = time.monotonic()
        cached = _manifest_cache.get(key)
        if cached and cached[0] > now:
            data = await get_episode_data(episode_id)
            return cached[1], cached[2], cached[3], data, _safe_stream_path(data.get("stream_url"))

        data = await get_episode_data(episode_id)
        stream_path = _safe_stream_path(data.get("stream_url"))
        domains = _domains_from_data(data)
        if not domains:
            raise HTTPException(502, "The upstream API returned no valid HTTPS stream domains")

        timeout = httpx.Timeout(REQUEST_TIMEOUT, connect=min(8.0, REQUEST_TIMEOUT))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async def fetch_indexed(index: int, domain: str):
                result = await _fetch_manifest_from_domain(client, domain, stream_path, quality)
                return index, result

            tasks = [
                asyncio.create_task(fetch_indexed(index, domain))
                for index, domain in enumerate(domains)
            ]
            winner: tuple[bytes, str, int] | None = None
            try:
                for completed in asyncio.as_completed(tasks):
                    index, result = await completed
                    if result is not None:
                        winner = (result[0], result[1], index)
                        break
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        if winner is None:
            raise HTTPException(502, f"No stream domain served the {quality} manifest")

        _prune_caches()
        _manifest_cache[key] = (time.monotonic() + MANIFEST_TTL, winner[0], winner[1], winner[2])
        return winner[0], winner[1], winner[2], data, stream_path


def _rewrite_mpd(
    content: bytes,
    episode_id: str,
    quality: str,
    domain_index: int,
) -> bytes:
    try:
        root = ET.fromstring(content)
        namespace = ""
        if root.tag.startswith("{"):
            namespace = root.tag.split("}", 1)[0] + "}"
            # Preserve the MPD's default namespace when serializing.
            ET.register_namespace("", namespace[1:-1])

        proxy_base = f"/api/episode/{episode_id}/{quality}/proxy/{domain_index}/"
        base = root.find(f"{namespace}BaseURL")
        if base is None:
            base = ET.Element(f"{namespace}BaseURL")
            root.insert(0, base)
        base.text = proxy_base

        # Nested BaseURL elements can override the root URL; make them relative to our proxy too.
        for child in root.iter(f"{namespace}BaseURL"):
            if child is not base:
                child.text = proxy_base

        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    except ET.ParseError as exc:
        raise HTTPException(502, f"Could not parse upstream MPD: {exc}") from exc




# Search results are rendered by HStream's Livewire "live-search" component.
def _livewire_snapshot(page_html: str) -> str:
    match = re.search(r'wire:snapshot="([^"]+)"', page_html, re.IGNORECASE)
    if not match:
        raise HTTPException(502, "Could not locate HStream search state")
    return html.unescape(match.group(1))


def _search_results_from_html(page_html: str, base_url: str) -> list[dict[str, Any]]:
    parser = _SeriesPageParser()
    parser.feed(page_html)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in _walk_nodes(parser.root):
        if node.tag != "a":
            continue
        href = node.attrs.get("href") or ""
        parsed = urlparse(urljoin(SITE_ORIGIN + "/", href))
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"hstream.moe", "www.hstream.moe"}
            or not parsed.path.startswith("/hentai/")
            or parsed.path.rstrip("/") == "/hentai"
        ):
            continue
        slug = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        if not SERIES_SLUG_RE.fullmatch(slug) or parsed.path in seen:
            continue
        # Search cards have an image and a visible heading; skip filter/modal links.
        descendants = list(_walk_nodes(node))
        image = next((child for child in descendants if child.tag == "img"), None)
        heading = next((child for child in descendants if child.tag in {"h2", "h3", "h4"} and child.text()), None)
        if image is None or heading is None:
            continue
        seen.add(parsed.path)
        raw_image = image.attrs.get("src") or image.attrs.get("data-src") or image.attrs.get("data-lazy-src")
        thumbnail = None
        if raw_image:
            try:
                thumbnail = f"{base_url}/api/media/{_safe_gallery_path(raw_image)}"
            except HTTPException:
                thumbnail = None
        results.append({
            "slug": slug,
            "title": heading.text(),
            "url": f"https://hstream.moe{parsed.path}",
            "thumbnail_url": thumbnail,
        })
    return results


def _search_filters_from_html(page_html: str) -> dict[str, Any]:
    """Extract selectable tag and studio values and labels from the search page."""
    parser = _SeriesPageParser()
    parser.feed(page_html)
    nodes = list(_walk_nodes(parser.root))

    labels = {
        node.attrs.get("for"): node.text()
        for node in nodes
        if node.tag == "label" and node.attrs.get("for") and node.text()
    }
    options: dict[str, list[dict[str, str]]] = {
        "tags": [],
        "blacklist": [],
        "studios": [],
    }
    seen: dict[str, set[str]] = {key: set() for key in options}

    for node in nodes:
        if node.tag != "input" or (node.attrs.get("type") or "").lower() != "checkbox":
            continue
        group = (node.attrs.get("wire:model") or "").strip()
        if group not in options:
            continue
        value = (node.attrs.get("value") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", value) or value in seen[group]:
            continue
        label = labels.get(node.attrs.get("id")) or value.replace("-", " ").title()
        options[group].append({"id": value, "name": label})
        seen[group].add(value)

    if not options["tags"] or not options["studios"]:
        raise HTTPException(502, "Could not parse HStream search filters")
    return {
        "tags": options["tags"],
        "blacklist": options["blacklist"],
        "studios": options["studios"],
        "counts": {key: len(value) for key, value in options.items()},
        "source_url": f"{SITE_ORIGIN}/search",
    }


async def get_search_filters(client: httpx.AsyncClient) -> dict[str, Any]:
    global _search_filters_cache
    now = time.monotonic()
    if _search_filters_cache and _search_filters_cache[0] > now:
        return _search_filters_cache[1]

    try:
        response = await client.get(
            f"{SITE_ORIGIN}/search",
            headers={"Referer": SITE_ORIGIN + "/", "User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("HStream filter lookup failed: %s", type(exc).__name__)
        raise HTTPException(502, f"Could not retrieve HStream search filters: {type(exc).__name__}") from exc

    data = _search_filters_from_html(response.text)
    _search_filters_cache = (time.monotonic() + FILTERS_TTL, data)
    return data


async def _perform_hstream_search(
    client: httpx.AsyncClient,
    search: str,
    tags: list[str],
    blacklist: list[str],
    studios: list[str],
    order: str,
    page: int,
) -> str:
    params = {"search": search, "order": order}
    try:
        landing = await client.get(
            f"{SITE_ORIGIN}/search",
            params=params,
            headers={"Referer": SITE_ORIGIN + "/", "User-Agent": "Mozilla/5.0"},
        )
        landing.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not retrieve HStream search page: {type(exc).__name__}") from exc

    page_html = landing.text
    if not (tags or blacklist or studios or page > 1):
        return page_html

    snapshot = _livewire_snapshot(page_html)
    csrf_match = re.search(
        r"<meta[^>]+name=['\\\"]csrf-token['\\\"][^>]+content=['\\\"]([^'\\\"]+)",
        page_html,
        re.IGNORECASE,
    )
    form_token_match = re.search(
        r"<input[^>]+name=['\\\"]_token['\\\"][^>]+value=['\\\"]([^'\\\"]+)",
        page_html,
        re.IGNORECASE,
    )
    csrf_token = html.unescape(csrf_match.group(1)) if csrf_match else None
    form_token = html.unescape(form_token_match.group(1)) if form_token_match else None
    xsrf_cookie = landing.cookies.get("XSRF-TOKEN")
    updates: dict[str, Any] = {}
    updates.update({f"tags.{index}": value for index, value in enumerate(tags)})
    updates.update({f"blacklist.{index}": value for index, value in enumerate(blacklist)})
    updates.update({f"studios.{index}": value for index, value in enumerate(studios)})
    if page > 1:
        updates["paginators.page"] = page

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Referer": f"{SITE_ORIGIN}/search?{httpx.QueryParams(params)}",
        "X-Livewire": "true",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": "Mozilla/5.0",
    }
    if csrf_token:
        headers["X-CSRF-TOKEN"] = csrf_token
    if xsrf_cookie:
        headers["X-XSRF-TOKEN"] = unquote(xsrf_cookie)
    payload = {
        "_token": form_token,
        "components": [{
            "snapshot": snapshot,
            "updates": updates,
            "calls": [{"path": "", "method": "applyFilters", "params": []}],
        }],
    }
    try:
        response = await client.post(f"{SITE_ORIGIN}/livewire/update", json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        component = data["components"][0]
        updated_html = component.get("effects", {}).get("html")
        if not isinstance(updated_html, str):
            raise ValueError("Livewire response did not contain rendered HTML")
        return updated_html
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        log.warning("HStream Livewire search failed: %s", type(exc).__name__)
        raise HTTPException(502, "HStream search filter request failed") from exc


@app.get("/api/search/filters")
async def search_filters(request: Request) -> dict[str, Any]:
    """Return valid search tags, blacklist values and studios from HStream HTML."""
    return await get_search_filters(request.app.state.http)


@app.get("/api/search")
async def search_hstream(
    request: Request,
    q: str = "",
    tags: list[str] = Query(default=[]),
    blacklist: list[str] = Query(default=[]),
    studios: list[str] = Query(default=[]),
    order: str = "recently-uploaded",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    """Search HStream with genre tags, excluded tags, studio filters and sorting."""
    allowed_orders = {
        "az", "za", "recently-uploaded", "recently-released",
        "oldest-uploads", "oldest-releases", "view-count",
    }
    if order not in allowed_orders:
        raise HTTPException(400, f"Unsupported order. Allowed: {', '.join(sorted(allowed_orders))}")
    if not 1 <= page <= 10000:
        raise HTTPException(400, "page must be between 1 and 10000")
    if not 1 <= per_page <= 100:
        raise HTTPException(400, "per_page must be between 1 and 100")
    for values, label in ((tags, "tags"), (blacklist, "blacklist"), (studios, "studios")):
        if len(values) > 100 or any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", value) for value in values):
            raise HTTPException(400, f"Invalid {label} value")
    tags = list(dict.fromkeys(value.lower() for value in tags))
    blacklist = list(dict.fromkeys(value.lower() for value in blacklist))
    studios = list(dict.fromkeys(value.lower() for value in studios))
    q = q.strip()[:200]
    # The upstream component currently uses 25 results per page. Keep this explicit.
    if per_page != 25:
        raise HTTPException(400, "HStream currently supports 25 results per page")
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=min(8.0, REQUEST_TIMEOUT)),
        follow_redirects=True,
        headers={"Origin": SITE_ORIGIN},
    ) as client:
        rendered = await _perform_hstream_search(client, q, tags, blacklist, studios, order, page)
    base_url = str(request.base_url).rstrip("/")
    results = _search_results_from_html(rendered, base_url)
    return {
        "query": q,
        "filters": {"tags": tags, "blacklist": blacklist, "studios": studios},
        "order": order,
        "page": page,
        "per_page": 25,
        "count": len(results),
        "results": results,
        "source_url": f"{SITE_ORIGIN}/search",
    }


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "qualities": list(QUALITIES),
        "metadata_cache_entries": len(_metadata_cache),
        "manifest_cache_entries": len(_manifest_cache),
        "engagement_cache_entries": len(_engagement_cache),
        "series_cache_entries": len(_series_cache),
    }


async def _gallery_data(page_url: str, request: Request) -> dict[str, Any]:
    """Fetch and parse an episode gallery, proxying every image through this API."""
    page_html, canonical_url = await fetch_episode_page(page_url, request.app.state.http)
    parser = _GalleryParser()
    parser.feed(page_html)

    base_url = str(request.base_url).rstrip("/")
    items = []
    seen: set[str] = set()
    for item in parser.items:
        image_path = _safe_gallery_path(item.get("image"))
        thumbnail_path = _safe_gallery_path(item.get("thumbnail") or item.get("image"))
        if image_path in seen:
            continue
        seen.add(image_path)
        items.append({
            "index": len(items),
            "image_url": f"{base_url}/api/media/{image_path}",
            "thumbnail_url": f"{base_url}/api/media/{thumbnail_path}",
            "alt": item.get("alt") or None,
        })

    return {"page_url": canonical_url, "count": len(items), "items": items}


@app.get("/api/gallery")
async def episode_gallery(url: str, request: Request) -> dict[str, Any]:
    """Return an episode gallery using its full HStream page URL."""
    return await _gallery_data(url, request)


@app.get("/api/gallery/{slug}")
async def episode_gallery_by_slug(slug: str, request: Request) -> dict[str, Any]:
    """Return an episode gallery using its HStream episode slug."""
    if not SERIES_SLUG_RE.fullmatch(slug):
        raise HTTPException(400, "Invalid HStream episode slug")
    return await _gallery_data(f"{SITE_ORIGIN}/hentai/{slug}", request)


@app.get("/api/series")
async def series_from_url(url: str, request: Request) -> dict[str, Any]:
    """Resolve a HStream series page URL and return its episode list."""
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise HTTPException(400, "Invalid series URL") from exc
    match = re.fullmatch(r"/hentai/([a-z0-9]+(?:-[a-z0-9]+)*)/?", parsed.path)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"hstream.moe", "www.hstream.moe"}
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or not match
    ):
        raise HTTPException(400, "URL must be an HTTPS HStream series page")
    return await get_series_data(match.group(1), request)


@app.get("/api/series/{slug}")
async def series_by_slug(slug: str, request: Request) -> dict[str, Any]:
    """Return series metadata and episodes by the HStream series slug."""
    return await get_series_data(slug, request)


@app.get("/api/media/{asset_path:path}")
async def media_proxy(asset_path: str, request: Request) -> StreamingResponse:
    """Stream HStream gallery images through the API, preserving HTTP range requests."""
    asset_path = unquote(asset_path).lstrip("/")
    if (
        not asset_path.startswith("images/")
        or ".." in asset_path.split("/")
        or not PATH_RE.fullmatch(asset_path)
        or not re.search(r"\.(?:avif|gif|jpe?g|png|webp)$", asset_path, re.IGNORECASE)
    ):
        raise HTTPException(400, "Invalid media path")

    upstream_url = f"{SITE_ORIGIN}/{asset_path}"
    headers = {"User-Agent": "Mozilla/5.0", "Referer": SITE_ORIGIN + "/"}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    client: httpx.AsyncClient = request.app.state.http
    try:
        async with _proxy_semaphore:
            upstream = await client.send(
                client.build_request("GET", upstream_url, headers=headers),
                stream=True,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Upstream media request failed: {type(exc).__name__}") from exc

    if upstream.status_code >= 400:
        status = upstream.status_code
        await upstream.aclose()
        raise HTTPException(status, "Upstream media unavailable")

    response_headers = {"Cache-Control": "public, max-age=86400"}
    for name in ("content-length", "content-range", "accept-ranges", "etag", "last-modified"):
        if name in upstream.headers:
            response_headers[name] = upstream.headers[name]

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
        headers=response_headers,
    )


async def get_engagement_data(episode_id: str, client: httpx.AsyncClient) -> dict[str, int]:
    """Fetch and briefly cache the player engagement curve for an episode."""
    now = time.monotonic()
    cached = _engagement_cache.get(episode_id)
    if cached and cached[0] > now:
        return cached[1]

    async with _lock_for(f"engagement:{episode_id}"):
        now = time.monotonic()
        cached = _engagement_cache.get(episode_id)
        if cached and cached[0] > now:
            return cached[1]
        try:
            response = await client.get(
                f"{SITE_ORIGIN}/player/engagement/{episode_id}",
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": SITE_ORIGIN + "/",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Engagement lookup failed: %s", type(exc).__name__)
            raise HTTPException(502, "Could not retrieve engagement data") from exc

        if not isinstance(payload, dict):
            raise HTTPException(502, "Unexpected engagement response")
        result: dict[str, int] = {}
        for key, value in payload.items():
            if str(key).isdigit() and isinstance(value, (int, float)) and not isinstance(value, bool):
                result[str(key)] = int(value)
        _prune_caches()
        _engagement_cache[episode_id] = (time.monotonic() + ENGAGEMENT_TTL, result)
        return result


async def _proxy_episode_asset(
    episode_id: str,
    asset_name: str,
    request: Request,
    media_type: str,
) -> StreamingResponse:
    """Proxy one known episode-root asset from a validated stream domain."""
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    if not re.fullmatch(r"(?:thumbs\.vtt|sprite\.jpe?g|[a-z]{2,3}\.(?:ass|srt|vtt))", asset_name, re.IGNORECASE):
        raise HTTPException(400, "Invalid episode asset")

    data = await get_episode_data(episode_id)
    stream_path = _safe_stream_path(data.get("stream_url"))
    domains = _domains_from_data(data)
    if not domains:
        raise HTTPException(502, "No valid stream domains")

    client: httpx.AsyncClient = request.app.state.http
    last_status = 404
    for domain in domains:
        upstream_url = f"{domain}/{stream_path}/{asset_name}"
        headers = {"User-Agent": "Mozilla/5.0", "Referer": SITE_ORIGIN + "/"}
        if request.headers.get("range"):
            headers["Range"] = request.headers["range"]
        try:
            async with _proxy_semaphore:
                upstream = await client.send(
                    client.build_request("GET", upstream_url, headers=headers),
                    stream=True,
                )
        except httpx.HTTPError:
            continue

        if upstream.status_code >= 400:
            last_status = upstream.status_code
            await upstream.aclose()
            continue

        response_headers = {"Cache-Control": "public, max-age=3600"}
        for name in ("content-length", "content-range", "accept-ranges", "etag", "last-modified"):
            if name in upstream.headers:
                response_headers[name] = upstream.headers[name]

        async def body():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            body(),
            status_code=upstream.status_code,
            media_type=media_type,
            headers=response_headers,
        )

    raise HTTPException(last_status, f"Episode asset unavailable: {asset_name}")


@app.get("/api/episode/{episode_id}/subtitles")
async def episode_subtitles(episode_id: str, request: Request) -> dict[str, Any]:
    """List available subtitle tracks, including the default English track."""
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    data = await get_episode_data(episode_id)
    base_url = str(request.base_url).rstrip("/")
    tracks = [{"language": "English", "code": "eng"}]
    extra = data.get("extra_subtitles") or {}
    if isinstance(extra, dict):
        for code, language in extra.items():
            code = str(code).lower()
            if re.fullmatch(r"[a-z]{2,3}", code) and code != "eng":
                tracks.append({"language": str(language), "code": code})
    for track in tracks:
        track["url"] = f"{base_url}/api/episode/{episode_id}/subtitles/{track['code']}"
    return {"episode_id": episode_id, "count": len(tracks), "subtitles": tracks}


@app.get("/api/episode/{episode_id}/subtitles/{language}")
async def episode_subtitle(episode_id: str, language: str, request: Request) -> StreamingResponse:
    if not re.fullmatch(r"[a-z]{2,3}", language.lower()):
        raise HTTPException(400, "Invalid subtitle language")
    return await _proxy_episode_asset(episode_id, f"{language.lower()}.ass", request, "text/plain; charset=utf-8")


@app.get("/api/episode/{episode_id}/storyboard.vtt")
async def episode_storyboard_vtt(episode_id: str, request: Request) -> StreamingResponse:
    return await _proxy_episode_asset(episode_id, "thumbs.vtt", request, "text/vtt; charset=utf-8")


@app.get("/api/episode/{episode_id}/storyboard.jpg")
async def episode_storyboard_sprite(episode_id: str, request: Request) -> StreamingResponse:
    return await _proxy_episode_asset(episode_id, "sprite.jpg", request, "image/jpeg")


@app.get("/api/episode/{episode_id}/engagement")
async def episode_engagement(episode_id: str, request: Request) -> dict[str, int]:
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    return await get_engagement_data(episode_id, request.app.state.http)


@app.get("/api/qualities")
async def qualities() -> dict[str, Any]:
    return {
        "qualities": [
            {"id": q, "label": q + ("p · interpolated (48 FPS)" if q.endswith("i") else "p")}
            for q in QUALITIES
        ]
    }


async def _resolve_episode_page(page_url: str, request: Request) -> dict[str, Any]:
    episode_id = await resolve_episode_id(page_url, request.app.state.http)
    data = await get_episode_data(episode_id)
    return _episode_response(episode_id, data, request)


@app.get("/api/resolve")
async def resolve_episode(url: str, request: Request) -> dict[str, Any]:
    """Resolve an HStream page URL and return its ID plus available stream URLs."""
    return await _resolve_episode_page(url, request)


@app.get("/api/resolve/{slug}")
async def resolve_episode_by_slug(slug: str, request: Request) -> dict[str, Any]:
    """Resolve an HStream episode using its page slug instead of a full URL."""
    if not SERIES_SLUG_RE.fullmatch(slug):
        raise HTTPException(400, "Invalid HStream episode slug")
    return await _resolve_episode_page(f"{SITE_ORIGIN}/hentai/{slug}", request)


@app.get("/api/episode/{episode_id}")
async def episode_info(episode_id: str, request: Request) -> dict[str, Any]:
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    data = await get_episode_data(episode_id)
    return _episode_response(episode_id, data, request)

@app.get("/api/episode/{episode_id}/{quality}/manifest.mpd")
async def manifest(episode_id: str, quality: str) -> Response:
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    content, content_type, domain_index, _, _ = await get_manifest(episode_id, quality)
    rewritten = _rewrite_mpd(content, episode_id, quality, domain_index)
    return Response(
        content=rewritten,
        media_type="application/dash+xml",
        headers={"Cache-Control": f"public, max-age={MANIFEST_TTL}"},
    )


@app.get("/api/episode/{episode_id}/{quality}/proxy/{domain_index}/{asset_path:path}")
async def proxy_asset(
    episode_id: str,
    quality: str,
    domain_index: int,
    asset_path: str,
    request: Request,
) -> StreamingResponse:
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    if not QUALITY_RE.fullmatch(quality):
        raise HTTPException(404, "Unsupported quality")
    asset_path = unquote(asset_path).lstrip("/")
    if not asset_path or ".." in asset_path or not PATH_RE.fullmatch(asset_path):
        raise HTTPException(400, "Invalid segment path")

    data = await get_episode_data(episode_id)
    domains = _domains_from_data(data)
    if domain_index < 0 or domain_index >= len(domains):
        raise HTTPException(404, "Unknown stream domain")
    stream_path = _safe_stream_path(data.get("stream_url"))
    upstream_url = f"{domains[domain_index]}/{stream_path}/{quality}/{asset_path}"

    query = str(request.url.query)
    if query:
        upstream_url += "?" + query

    client: httpx.AsyncClient = request.app.state.http
    try:
        async with _proxy_semaphore:
            upstream = await client.send(
                client.build_request(
                    "GET",
                    upstream_url,
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Referer": SITE_ORIGIN + "/",
                    },
                ),
                stream=True,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Upstream segment request failed: {type(exc).__name__}") from exc

    if upstream.status_code >= 400:
        status = upstream.status_code
        await upstream.aclose()
        raise HTTPException(status, "Upstream segment unavailable")

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    headers = {}
    for name in ("content-length", "content-range", "accept-ranges", "etag", "last-modified"):
        if name in upstream.headers:
            headers[name] = upstream.headers[name]
    headers["Cache-Control"] = "public, max-age=3600"
    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
        headers=headers,
    )


@app.get("/api/episode/{episode_id}/{quality}/stream.mp4")
async def stream_mp4(episode_id: str, quality: str) -> StreamingResponse:
    """Optional live remux. DASH proxy is the recommended, lighter playback path."""
    if not EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(400, "Invalid episode ID")
    if not QUALITY_RE.fullmatch(quality):
        raise HTTPException(404, "Unsupported quality")

    data = await get_episode_data(episode_id)
    stream_path = _safe_stream_path(data.get("stream_url"))
    domains = _domains_from_data(data)
    if not domains:
        raise HTTPException(502, "No valid stream domains")

    # Pick a working manifest first, then let FFmpeg read the upstream MPD directly.
    content, _, domain_index, _, _ = await get_manifest(episode_id, quality)
    del content
    manifest_url = f"{domains[domain_index]}/{stream_path}/{quality}/manifest.mpd"

    try:
        process = await asyncio.create_subprocess_exec(
            FFMPEG,
            "-hide_banner",
            "-loglevel", "error",
            "-user_agent", "Mozilla/5.0",
            "-headers", f"Referer: {SITE_ORIGIN}/\r\n",
            "-i", manifest_url,
            "-map", "0:v:0?",
            "-map", "0:a:0?",
            "-c", "copy",
            "-movflags", "frag_keyframe+empty_moov",
            "-f", "mp4",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise HTTPException(503, "FFmpeg is not installed or FFMPEG points to the wrong executable") from exc

    async def output():
        assert process.stdout is not None
        try:
            while True:
                chunk = await process.stdout.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
            code = await process.wait()
            if code != 0:
                log.warning("FFmpeg exited with status %s", code)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    return StreamingResponse(
        output(),
        media_type="video/mp4",
        headers={"Cache-Control": "no-store", "Content-Disposition": 'inline; filename="episode.mp4"'},
    )


@app.on_event("startup")
async def startup() -> None:
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=min(8.0, REQUEST_TIMEOUT)),
        follow_redirects=True,
        limits=httpx.Limits(max_connections=MAX_PROXY_CONNECTIONS, max_keepalive_connections=16),
    )


@app.on_event("shutdown")
async def shutdown() -> None:
    client = getattr(app.state, "http", None)
    if client:
        await client.aclose()
