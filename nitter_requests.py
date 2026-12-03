from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Callable, Hashable
from contextlib import suppress
from datetime import timezone
from email.utils import parsedate_to_datetime
from time import monotonic, time
from urllib.error import HTTPError
from urllib.parse import urlsplit

from astrbot.api import logger

from .source_http import get_response_header
from .storage import FeedStorage


class NitterRateLimited(Exception):
    """Do not retry this instance before its shared deadline."""


class NitterRequests:
    _CACHE_SECONDS = 20
    _CACHE_ITEMS = 32
    _CACHE_MAX_CHARS = 256 * 1024

    def __init__(self, storage: FeedStorage | None = None) -> None:
        self._storage = storage
        self._locks: dict[str, asyncio.Lock] = {}
        self._backoff: dict[str, tuple[float, int]] = {}
        self._cache: OrderedDict[Hashable, tuple[float, str]] = OrderedDict()

    async def fetch(self, url: str, options: Hashable, load: Callable[[], str]) -> str:
        host = (urlsplit(url).hostname or "").rstrip(".")
        cache_key = (url, options)
        async with self._locks.setdefault(host, asyncio.Lock()):
            deadline, failures = await self._read_backoff(host)
            if deadline > time():
                raise NitterRateLimited()

            cached = self._cache.pop(cache_key, None)
            if cached is not None and cached[0] > monotonic():
                self._cache[cache_key] = cached
                return cached[1]

            # Stop/reload must let an in-flight 429 reach the persistent backoff.
            operation = asyncio.create_task(self._fetch(host, failures, load))
            try:
                await asyncio.wait({operation})
            except asyncio.CancelledError:
                while not operation.done():
                    try:
                        await asyncio.wait({operation})
                    except asyncio.CancelledError:
                        continue
                with suppress(Exception, asyncio.CancelledError):
                    operation.result()
                raise
            body = operation.result()
            if len(body) <= self._CACHE_MAX_CHARS:
                self._cache[cache_key] = (monotonic() + self._CACHE_SECONDS, body)
                if len(self._cache) > self._CACHE_ITEMS:
                    self._cache.popitem(last=False)
            return body

    async def _fetch(self, host: str, failures: int, load: Callable[[], str]) -> str:
        try:
            body = await asyncio.to_thread(load)
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None) or getattr(
                exc, "code", None
            )
            if status != 429:
                raise
            headers = (
                getattr(response, "headers", None)
                or getattr(exc, "headers", None)
                or {}
            )
            if isinstance(exc, HTTPError):
                with suppress(OSError):
                    exc.close()
            now = time()
            retry_after = _retry_after_seconds(
                get_response_header(headers, "Retry-After"), now
            )
            delay = (
                max(60, retry_after)
                if retry_after is not None
                else 1800 * (2 ** min(failures, 3))
            )
            await self._write_backoff(host, now + delay, min(failures + 1, 3))
            logger.warning(
                "nitter instance=%s HTTP 429; backoff=%.0fs retry_after=%s",
                host,
                delay,
                retry_after is not None,
            )
            raise NitterRateLimited() from None
        if failures:
            await self._write_backoff(host, 0, 0)
        return body

    async def _read_backoff(self, host: str) -> tuple[float, int]:
        if host not in self._backoff:
            state = (0.0, 0)
            if self._storage is not None:
                try:
                    row = await self._storage.get(self._storage_key(host))
                    if isinstance(row, dict):
                        state = (
                            float(row["until"]),
                            max(0, min(3, int(row["failures"]))),
                        )
                except Exception:
                    logger.warning("nitter instance=%s could not load backoff", host)
            self._backoff[host] = state
        return self._backoff[host]

    async def _write_backoff(self, host: str, deadline: float, failures: int) -> None:
        self._backoff[host] = (deadline, failures)
        if self._storage is not None:
            try:
                key = self._storage_key(host)
                if failures:
                    await self._storage.put(
                        key, {"until": deadline, "failures": failures}
                    )
                else:
                    await self._storage.delete(key)
            except Exception:
                logger.warning("nitter instance=%s could not persist backoff", host)

    @staticmethod
    def _storage_key(host: str) -> str:
        return "nitter_backoff:v1:" + hashlib.sha256(host.encode("utf-8")).hexdigest()


def _retry_after_seconds(value: str, now: float) -> float | None:
    value = value.strip()
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - now)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
