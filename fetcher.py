import asyncio
import re
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse, urlunparse
from urllib.request import getproxies

from astrbot.api import logger

from .config import RSSConfig
from .source_http import (
    _request_source,
    build_rss_request,
    get_response_header,
    request_source,
    source_http_client,
)
from .storage import FeedStorage
from .twitter_source import TwitterTimelineFetcher


@dataclass(slots=True)
class FetchedFeed:
    feed_id: str
    body: str | bytes
    etag: str
    last_modified: str
    status: int


class FeedFetcher:
    """抓取层：负责从远端源拉取订阅文档。"""

    def __init__(self, config: RSSConfig, storage: FeedStorage, *, proxy_context=None) -> None:
        self._config = config
        self._storage = storage
        self._proxy_context = proxy_context
        self._twitter_fetcher = TwitterTimelineFetcher(storage=storage)
        self._twitter_media_cache_dir = storage.plugin_cache_dir() / "twitter_media"
        self._relaxed_tls_warned_feed_ids: set[str] = set()

    async def fetch(self, job) -> list[dict[str, Any]]:
        feed_ids = list(getattr(job, "feed_ids", []) or [])
        job_id = str(getattr(job, "id", "") or "").strip()
        return await self.fetch_feed_ids(feed_ids, job_id=job_id)

    async def fetch_feed_ids(
        self,
        feed_ids: list[str],
        *,
        job_id: str = "",
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        feed_map = {feed.id: feed for feed in self._config.feeds if feed.enabled}
        for feed_id in feed_ids:
            feed = feed_map.get(feed_id)
            if feed is None:
                continue
            self._warn_if_relaxed_tls(feed)
            if getattr(feed, "source_type", "rss") == "twitter":
                fetched_twitter = await self._fetch_single_twitter_feed(feed)
                if fetched_twitter is None:
                    continue
                items.append(fetched_twitter)
                continue
            fetched = await self._fetch_single_feed(feed, job_id=job_id)
            if fetched is None:
                continue
            items.append(
                {
                    "feed_id": fetched.feed_id,
                    "body": fetched.body,
                    "etag": fetched.etag,
                    "last_modified": fetched.last_modified,
                    "status": fetched.status,
                    "feed_format": getattr(feed, "feed_format", "auto"),
                    "max_new_items": int(getattr(feed, "max_new_items", 0) or 0),
                    "send_images": bool(getattr(feed, "send_images", True)),
                    "send_videos": bool(getattr(feed, "send_videos", True)),
                    "proxy_url": str(getattr(feed, "proxy_url", "") or "").strip(),
                }
            )
        return items

    async def _fetch_single_feed(self, feed, *, job_id: str = "") -> FetchedFeed | None:
        from httpx import HTTPStatusError

        state = await self._storage.get_feed_state(feed.id)
        etag = str(state.get("etag", "")).strip()
        last_modified = str(state.get("last_modified", "")).strip()
        proxy_url = str(getattr(feed, "proxy_url", "") or "").strip()

        url, headers = build_rss_request(feed, etag, last_modified)

        def _not_modified():
            return FetchedFeed(
                feed_id=feed.id,
                body="",
                etag=etag,
                last_modified=last_modified,
                status=304,
            )

        def _request_once():
            requester = request_source
            if self._proxy_context is not None:
                requester = partial(_request_source, proxy_context=self._proxy_context)
            response = requester(
                url=url,
                headers=headers,
                proxy_url=proxy_url,
                timeout=feed.timeout,
                verify_ssl=bool(getattr(feed, "verify_ssl", True)),
                max_bytes=None,
                max_redirects=None,
            )
            status = int(response.status)
            if status == 304:
                return _not_modified()
            if not 200 <= status < 300:
                raise HTTPError(url, status, f"HTTP status {status}", response.headers, None)
            return FetchedFeed(
                feed_id=feed.id,
                body=response.body,
                etag=get_response_header(response.headers, "ETag").strip(),
                last_modified=str(
                    get_response_header(response.headers, "Last-Modified")
                ).strip(),
                status=status,
            )

        try:
            return await asyncio.to_thread(_request_once)
        except Exception as exc:
            if (
                isinstance(exc, HTTPError) and exc.code == 304
            ) or (
                isinstance(exc, HTTPStatusError) and exc.response.status_code == 304
            ):
                logger.info("feed=%s not modified (304)", feed.id)
                return _not_modified()
            logger.warning(
                "fetch job=%s feed=%s url=%s proxy=%s client=%s failed: %s",
                job_id or "-",
                feed.id,
                self._redact_url_for_log(url),
                self._proxy_state_for_log(proxy_url),
                source_http_client(proxy_url),
                self._exception_summary_for_log(exc),
            )
            return None

    async def _fetch_single_twitter_feed(self, feed) -> dict[str, Any] | None:
        state = await self._storage.get_feed_state(feed.id)
        fetched = await self._twitter_fetcher.fetch(
            feed,
            state,
            cache_dir=self._twitter_media_cache_dir,
        )
        if fetched is None:
            return None
        return {
            "feed_id": fetched.feed_id,
            "source_type": "twitter",
            "items": fetched.items,
            "since_id": fetched.since_id,
            "status": fetched.status,
        }

    @staticmethod
    def _proxy_state_for_log(proxy_url: str) -> str:
        if str(proxy_url or "").strip():
            return "feed"
        return "system" if getproxies() else "off"

    def _warn_if_relaxed_tls(self, feed) -> None:
        if bool(getattr(feed, "verify_ssl", True)):
            return
        feed_id = str(getattr(feed, "id", "") or "")
        if feed_id in self._relaxed_tls_warned_feed_ids:
            return
        self._relaxed_tls_warned_feed_ids.add(feed_id)
        logger.warning(
            "feed=%s source TLS certificate verification is disabled",
            feed_id,
        )

    @staticmethod
    def _redact_url_for_log(url: str) -> str:
        parsed = urlparse(str(url or ""))
        query = "<redacted>" if parsed.query else ""
        netloc = parsed.netloc.rsplit("@", 1)[-1]
        return urlunparse(
            parsed._replace(netloc=netloc, query=query, fragment="")
        )

    @classmethod
    def _exception_summary_for_log(cls, exc: Exception) -> str:
        category = type(exc).__name__
        message = re.sub(
            r"(?im)\b(?:authorization|cookie)\s*[:=]\s*[^\r\n]*",
            "<redacted>",
            str(exc),
        )
        message = re.sub(
            r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>'\"]+",
            lambda match: cls._redact_url_for_log(match.group(0)),
            message,
        )
        message = " ".join(message.split())

        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        response_headers = getattr(response, "headers", None) or {}
        if isinstance(exc, HTTPError):
            status_code = exc.code
            response_headers = exc.headers or {}
        status = f" HTTP {status_code};" if status_code is not None else ""
        summary = f"{category}:{status} {message}".strip()
        hint = ""
        if (
            status_code == 403
            and get_response_header(response_headers, "cf-mitigated").strip().lower()
            == "challenge"
        ):
            hint = (
                "; Cloudflare challenge; changing TLS verification will not resolve HTTP 403"
            )
        summary_limit = 240 - len(hint)
        if len(summary) > summary_limit:
            summary = f"{summary[:summary_limit - 3]}..."
        return summary + hint
