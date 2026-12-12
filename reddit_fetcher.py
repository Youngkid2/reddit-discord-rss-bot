"""
Reddit RSS fetcher with rate-limit handling and caching.

NOTE: Reddit announced the end of RSS support for 13 November 2026. No amount
of retrying fixes a feed Reddit has switched off (expect 403/404/429).

The functions here block (time.sleep). In an async Discord bot, call
fetch_latest_posts_async() / search_subreddits_async() instead.
"""

import asyncio
import html
import random
import re
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Dict, List
from urllib.parse import urlparse

import feedparser
import requests
from bs4 import BeautifulSoup


# ---------------------------------------------------------------- settings

# Replace both placeholders with your real details.
USER_AGENT = (
    "python:reddit-discord-bot:v1.1.0 "
    "(by /u/YOUR_REDDIT_USERNAME; contact: your-email@example.com)"
)

CACHE_TTL_SECONDS = 300        # how long a feed is reused
NOT_FOUND_TTL_SECONDS = 900    # don't keep asking for 403/404 feeds
MIN_REQUEST_INTERVAL = 61.0    # unauthenticated limit is roughly 1/minute
MAX_ATTEMPTS = 4
BACKOFF_BASE_SECONDS = 10.0
BACKOFF_CAP_SECONDS = 300.0


IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov")

IMAGE_HOSTS = (
    "i.redd.it",
    "preview.redd.it",
    "external-preview.redd.it",
    "i.imgur.com",
    "imgur.com",
    "redditmedia.com",
)

VIDEO_HOSTS = (
    "v.redd.it",
    "redgifs.com",
    "gfycat.com",
)


# ------------------------------------------------------------ HTTP layer

_session = requests.Session()
_request_lock = threading.Lock()   # one Reddit request at a time
_next_allowed_at = 0.0             # shared cooldown (time.monotonic)


def _parse_retry_after(value: str | None) -> float | None:
    """Retry-After is either a number of seconds or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter: between 50% and 100% of the step."""
    step = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
    return random.uniform(step / 2, step)


def _set_cooldown(seconds: float) -> None:
    global _next_allowed_at
    _next_allowed_at = max(_next_allowed_at, time.monotonic() + seconds)


def _request_with_retry(
    url: str,
    label: str,
    params: dict | None = None,
    accept: str = "application/atom+xml, application/rss+xml",
    max_attempts: int = MAX_ATTEMPTS,
) -> requests.Response | None:
    """
    GET with global throttling, Retry-After support and backoff.

    Returns the final response (200, 403, 404, ...) or None if all
    attempts failed.
    """
    global _next_allowed_at
    headers = {"User-Agent": USER_AGENT, "Accept": accept}

    for attempt in range(1, max_attempts + 1):
        with _request_lock:
            wait = _next_allowed_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)

            try:
                response = _session.get(
                    url, params=params, headers=headers, timeout=10
                )
            except requests.RequestException as error:
                print(f"{label}: network error: {error}")
                response = None

            _set_cooldown(MIN_REQUEST_INTERVAL)

            if response is not None:
                status = response.status_code
                print(f"{label}: HTTP {status} (attempt {attempt}/{max_attempts})")

                if status != 429 and status < 500:
                    return response

            retry_after = None
            if response is not None:
                retry_after = _parse_retry_after(
                    response.headers.get("Retry-After")
                )

            # Obey Retry-After exactly; otherwise back off with jitter.
            delay = retry_after if retry_after is not None else _backoff_delay(attempt)

            # The cooldown applies to every caller, not only this feed.
            if retry_after is not None:
                _next_allowed_at = time.monotonic() + delay
            else:
                _set_cooldown(delay)

        if attempt < max_attempts:
            print(f"{label}: retrying in {max(0, _next_allowed_at - time.monotonic()):.1f}s")

    print(f"{label}: giving up after {max_attempts} attempts")
    return None


# ------------------------------------------------------------- TTL cache

# url -> (expires_at, body or None)
_FEED_CACHE: dict[str, tuple[float, str | None]] = {}
_feed_locks: dict[str, threading.Lock] = {}
_feed_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _feed_locks_guard:
        return _feed_locks.setdefault(key, threading.Lock())


def fetch_rss_with_retry(
    feed_url: str,
    subreddit_name: str,
    feed_mode: str,
    max_retries: int = MAX_ATTEMPTS,
) -> str | None:
    label = f"r/{subreddit_name} [{feed_mode}]"
    key = feed_url.lower()

    # Per-feed lock: simultaneous channels share a single request.
    with _lock_for(key):
        cached = _FEED_CACHE.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        response = _request_with_retry(feed_url, label, max_attempts=max_retries)

        if response is not None and response.status_code == 200:
            _FEED_CACHE[key] = (time.monotonic() + CACHE_TTL_SECONDS, response.text)
            return response.text

        if response is not None and response.status_code in (403, 404):
            print(
                f"{label}: unavailable ({response.status_code}). The subreddit may "
                "not exist, or Reddit has disabled this feed."
            )
            _FEED_CACHE[key] = (time.monotonic() + NOT_FOUND_TTL_SECONDS, None)
            return None

        # Temporary failure: fall back to old data if we have any.
        return cached[1] if cached else None


# --------------------------------------------------------- URL helpers

def clean_url(url: str) -> str:
    return html.unescape(url).replace("&amp;", "&")


def url_without_query(url: str) -> str:
    return url.split("?")[0].lower()


def get_hostname(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def is_direct_image_url(url: str) -> bool:
    cleaned = clean_url(url)
    lower_url = cleaned.lower()
    host = get_hostname(cleaned)

    if url_without_query(cleaned).endswith(IMAGE_EXTENSIONS):
        return True

    if any(image_host in host for image_host in IMAGE_HOSTS):
        return True

    return any(f"format={ext}" in lower_url for ext in ("jpg", "png", "webp"))


def is_video_url(url: str) -> bool:
    cleaned = clean_url(url)
    host = get_hostname(cleaned)

    if url_without_query(cleaned).endswith(VIDEO_EXTENSIONS):
        return True

    return any(video_host in host for video_host in VIDEO_HOSTS)


def dedupe_urls(urls: List[str]) -> List[str]:
    return list(dict.fromkeys(clean_url(url) for url in urls if url))


# ------------------------------------------------------ media extraction

def get_html_blocks(entry) -> List[str]:
    blocks = [entry.get("summary", ""), entry.get("description", "")]
    blocks += [item.get("value", "") for item in entry.get("content", [])]
    return [block for block in blocks if block]


def extract_media_urls(entry) -> Dict[str, List[str]]:
    image_urls = []
    video_urls = []

    def classify(url: str) -> None:
        if is_direct_image_url(url):
            image_urls.append(url)
        elif is_video_url(url):
            video_urls.append(url)

    # 1. RSS media thumbnails
    for thumbnail in getattr(entry, "media_thumbnail", []):
        if thumbnail.get("url"):
            image_urls.append(thumbnail["url"])

    # 2. RSS media content
    for media_item in getattr(entry, "media_content", []):
        url = media_item.get("url")
        if not url:
            continue
        if is_video_url(url):
            video_urls.append(url)
        elif is_direct_image_url(url):
            image_urls.append(url)

    # 3. Parse summary/content HTML for images and media links
    for html_block in get_html_blocks(entry):
        soup = BeautifulSoup(html_block, "html.parser")

        for img in soup.find_all("img"):
            src = img.get("src")
            if src and is_direct_image_url(src):
                image_urls.append(src)

        for tag in soup.find_all(["source", "video"]):
            src = tag.get("src")
            if src and is_video_url(src):
                video_urls.append(src)

        for link in soup.find_all("a"):
            if link.get("href"):
                classify(link["href"])

    # 4. Feed links/enclosures
    for link in entry.get("links", []):
        classify(link.get("href", ""))

    return {
        "image_urls": dedupe_urls(image_urls),
        "video_urls": dedupe_urls(video_urls),
    }


def detect_media_candidate(entry) -> tuple[bool, str]:
    """
    RSS may not expose full carousel/gallery data.
    This detects posts that likely contain media even when we cannot
    extract direct image/video URLs.
    """
    combined = " ".join(
        entry.get(field, "").lower()
        for field in ("link", "title", "summary", "description")
    )

    checks = (
        ("gallery", "possible_gallery"),
        ("carousel", "possible_gallery"),
        ("preview.redd.it", "reddit_preview"),
        ("i.redd.it", "reddit_image"),
        ("v.redd.it", "reddit_video"),
        ("<img", "rss_image_present"),
    )
    for needle, hint in checks:
        if needle in combined:
            return True, hint

    return False, "no_media_detected"


# ----------------------------------------------------------------- feeds

FEED_MODE_ALIASES = {
    "old": "old",
    "new": "new",
    "hot": "hot",
    "rising": "rising",
    "top": "top",
    "top-day": "top-day",
    "top_day": "top-day",
    "topday": "top-day",
    "top-week": "top-week",
    "top_week": "top-week",
    "topweek": "top-week",
    "top-month": "top-month",
    "top_month": "top-month",
    "top-year": "top-year",
    "top_year": "top-year",
    "top-all": "top",
}

TIMERANGE_CHOICES = ("new", "hot", "top-day", "top-week")


def normalize_feed_mode(feed_mode: str | None) -> str | None:
    if not feed_mode:
        return None
    key = str(feed_mode).strip().lower().replace(" ", "-")
    return FEED_MODE_ALIASES.get(key)


def build_feed_url(subreddit_name: str, feed_mode: str) -> str:
    normalized = normalize_feed_mode(feed_mode)
    if not normalized:
        raise ValueError(f"Unsupported feed mode: {feed_mode}")

    base = f"https://www.reddit.com/r/{subreddit_name}"

    if normalized == "old":
        return f"{base}/new/.rss"

    if normalized.startswith("top-"):
        period = normalized.split("-", 1)[1]
        return f"{base}/top/.rss?t={period}"

    return f"{base}/{normalized}/.rss"


def fetch_latest_posts(
    subreddit_name: str,
    feed_mode: str = "new",
    limit: int = 25,
) -> List[Dict]:
    feed_mode = normalize_feed_mode(feed_mode) or feed_mode.lower().strip()
    feed_url = build_feed_url(subreddit_name, feed_mode)

    rss_text = fetch_rss_with_retry(feed_url, subreddit_name, feed_mode)
    if rss_text is None:
        return []

    entries = list(feedparser.parse(rss_text).entries[:limit])

    if feed_mode == "old":
        entries.reverse()

    posts = []
    for entry in entries:
        media = extract_media_urls(entry)
        has_media_candidate, media_hint = detect_media_candidate(entry)

        posts.append(
            {
                "id": entry.id,
                "title": entry.title,
                "url": entry.link,
                "image_urls": media["image_urls"],
                "video_urls": media["video_urls"],
                "has_media_candidate": has_media_candidate,
                "media_hint": media_hint,
                "subreddit": subreddit_name,
                "feed_mode": feed_mode,
            }
        )

    return posts


async def fetch_latest_posts_async(*args, **kwargs) -> List[Dict]:
    return await asyncio.to_thread(fetch_latest_posts, *args, **kwargs)


# ----------------------------------------------------------- media dedupe

def format_media_key(url: str) -> str | None:
    """Stable id for a media URL, ignoring host/query differences when possible."""
    if not url:
        return None
    cleaned = clean_url(url)
    parsed = urlparse(cleaned)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [part for part in (parsed.path or "").split("/") if part]

    if host == "redgifs.com" and len(parts) >= 2:
        return f"redgifs:{parts[1].lower()}"
    if host.endswith("redgifs.com") and parts:
        return f"redgifs:{parts[-1].split('.')[0].lower()}"

    if host in {"v.redd.it", "i.redd.it", "preview.redd.it", "external-preview.redd.it"}:
        if not parts:
            return None
        file_id = parts[0].split("?")[0].rsplit(".", 1)[0].lower()
        kind = "video" if host == "v.redd.it" else "image"
        return f"{kind}:{file_id}"

    filename = parts[-1] if parts else ""
    file_id = filename.split("?")[0].rsplit(".", 1)[0].lower()
    if file_id:
        return f"{host}:{file_id}"
    if cleaned:
        return url_without_query(cleaned)
    return None


def preferred_image_urls(image_urls: List[str]) -> List[str]:
    """
    Collapse preview+full copies of the same Reddit image into one URL,
    preferring the full i.redd.it file.
    """
    ranked: dict[str, tuple[int, str]] = {}
    leftovers: list[str] = []

    def rank(url: str) -> int:
        host = get_hostname(url)
        if "external-preview" in url:
            return 4
        if "i.redd.it" in host:
            return 0
        if "preview.redd.it" in host:
            return 1
        if "imgur.com" in host or "redditmedia.com" in host:
            return 2
        return 3

    for url in dedupe_urls(image_urls or []):
        key = format_media_key(url)
        if not key:
            leftovers.append(url)
            continue
        this_rank = rank(url)
        if key not in ranked or this_rank < ranked[key][0]:
            ranked[key] = (this_rank, url)

    # Dicts keep first-seen order, so original ordering is preserved.
    return [url for _, url in ranked.values()] + leftovers


def preferred_video_urls(video_urls: List[str]) -> List[str]:
    ordered: dict[str, str] = {}
    for url in dedupe_urls(video_urls or []):
        key = format_media_key(url) or url_without_query(url)
        ordered.setdefault(key, url)
    return list(ordered.values())


def media_keys_for_post(post: dict) -> List[str]:
    """Return the dedupe keys (post id, parent id, media URLs) for a post."""
    keys = [
        _reddit_thing_id(post.get(field))
        for field in ("id", "url", "crosspost_parent", "crosspost_parent_list")
    ]
    urls = list(post.get("image_urls") or []) + list(post.get("video_urls") or [])
    keys += [format_media_key(url) for url in urls]
    return list(dict.fromkeys(key.strip() for key in keys if key and key.strip()))


def _reddit_thing_id(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, list):
        for item in value:
            found = _reddit_thing_id(item)
            if found:
                return found
        return None
    if isinstance(value, dict):
        return _reddit_thing_id(
            value.get("id")
            or value.get("name")
            or value.get("permalink")
            or value.get("url")
        )

    text = str(value).strip()
    if not text:
        return None

    for pattern in (r"/comments/([a-z0-9]+)/", r"\bt3_([a-z0-9]+)\b"):
        match = re.search(pattern, text, re.I)
        if match:
            return f"post:{match.group(1).lower()}"

    if re.fullmatch(r"[a-z0-9]{5,10}", text, re.I):
        return f"post:{text.lower()}"

    return None


# ------------------------------------------------------- subreddit search

_SEARCH_CACHE: dict[str, tuple[float, list[dict]]] = {}
_SEARCH_CACHE_SECONDS = 300


def _parse_subreddit_search_payload(payload) -> list[dict]:
    results: list[dict] = []
    children = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), dict):
            children = payload["data"].get("children") or []
        elif isinstance(payload.get("subreddits"), list):
            children = payload["subreddits"]
        elif isinstance(payload.get("names"), list):
            children = [{"display_name": name} for name in payload["names"]]

    for child in children:
        if not isinstance(child, dict):
            continue
        data = child.get("data") if isinstance(child.get("data"), dict) else child
        kind = child.get("kind")
        if kind and kind not in {"t5", "subreddit"}:
            # Skip user profiles and other result types.
            if not data.get("display_name") and not data.get("name"):
                continue
            if kind != "t5" and "subscribers" not in data and "numSubscribers" not in data:
                continue
        name = (
            data.get("display_name")
            or data.get("name")
            or str(data.get("display_name_prefixed") or "").removeprefix("r/")
        )
        if not name or not isinstance(name, str):
            continue
        name = name.strip()
        if name.lower().startswith("u/") or name.startswith("u_"):
            continue
        subscribers = (
            data.get("subscribers")
            if data.get("subscribers") is not None
            else data.get("numSubscribers", data.get("subscriber_count"))
        )
        results.append({"name": name, "subscribers": subscribers})
    return results


def search_subreddits(query: str, limit: int = 10) -> list[dict]:
    """
    Search public Reddit subreddit JSON endpoints.

    Reddit now blocks most unauthenticated .json requests, so expect [].
    Only one attempt per endpoint, so a command doesn't hang on retries.
    """
    cleaned = re.sub(r"^/?r/", "", (query or "").strip(), flags=re.I).strip()
    if not cleaned:
        return []

    limit = max(1, min(int(limit), 25))
    cache_key = f"{cleaned.lower()}::{limit}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return list(cached[1])

    endpoints = [
        (
            "https://www.reddit.com/api/subreddit_autocomplete_v2.json",
            {
                "query": cleaned,
                "include_over_18": "true",
                "include_profiles": "false",
                "limit": str(limit),
            },
        ),
        (
            "https://www.reddit.com/subreddits/search.json",
            {
                "q": cleaned,
                "limit": str(limit),
                "include_over_18": "on",
                "raw_json": "1",
            },
        ),
    ]

    results: list[dict] = []
    for url, params in endpoints:
        response = _request_with_retry(
            url,
            f"search '{cleaned}'",
            params=params,
            accept="application/json",
            max_attempts=1,
        )
        if response is None or response.status_code != 200:
            continue
        try:
            results = _parse_subreddit_search_payload(response.json())
        except ValueError as error:
            print(f"Subreddit search returned invalid JSON: {error}")
            continue
        if results:
            break

    _SEARCH_CACHE[cache_key] = (time.monotonic() + _SEARCH_CACHE_SECONDS, results)
    return list(results)


async def search_subreddits_async(query: str, limit: int = 10) -> list[dict]:
    return await asyncio.to_thread(search_subreddits, query, limit)
