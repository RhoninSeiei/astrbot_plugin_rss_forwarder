import asyncio
import inspect
import sys
import tempfile
import types
import unittest
from email.utils import formatdate
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

import httpx


astrbot_module = types.ModuleType("astrbot")
astrbot_api_module = types.ModuleType("astrbot.api")
astrbot_api_module.logger = types.SimpleNamespace(
    info=lambda *a, **k: None,
    warning=lambda *a, **k: None,
    error=lambda *a, **k: None,
)
sys.modules.setdefault("astrbot", astrbot_module)
sys.modules["astrbot.api"] = astrbot_api_module

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "astrbot_twitter_source_testpkg"
package_module = types.ModuleType(PACKAGE_NAME)
package_module.__path__ = [str(ROOT)]
sys.modules[PACKAGE_NAME] = package_module


def _load_module(module_name: str):
    full_name = f"{PACKAGE_NAME}.{module_name}"
    spec = spec_from_file_location(full_name, ROOT / f"{module_name}.py")
    module = module_from_spec(spec)
    sys.modules[full_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


source_http_module = _load_module("source_http")
twitter_module = _load_module("twitter_source")
TwitterTimelineFetcher = twitter_module.TwitterTimelineFetcher
FeedStorage = _load_module("storage").FeedStorage


def _nitter_feed(username, **overrides):
    values = dict(
        id=f"tw-{username}", username=username, nitter_url="https://nitter.example.com",
        proxy_url="socks5://127.0.0.1:1080", timeout=10,
        send_images=False, send_videos=False, max_new_items=1,
    )
    return types.SimpleNamespace(**(values | overrides))


class _FakeCacheTarget:
    def __init__(self, name="cached.jpg"):
        self.name = name
        self.data = b""

    def with_name(self, name):
        return _FakeCacheTarget(name)

    def write_bytes(self, data):
        self.data = data

    def replace(self, target):
        target.data = self.data

    def __str__(self):
        return f"cache/{self.name}"


class _FakeCacheDir:
    def mkdir(self, **kwargs):
        pass

    def glob(self, pattern):
        return []

    def __truediv__(self, name):
        return _FakeCacheTarget(name)


class TwitterTimelineFetcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_is_shared_and_survives_reload_until_retry_after(self):
        calls = []
        start = 1_800_000_000
        now = start
        rate_limited = True

        def transport(**kwargs):
            url = kwargs["url"]
            calls.append(url)
            if rate_limited:
                request = httpx.Request("GET", url)
                response = httpx.Response(
                    429, request=request, headers={"Retry-After": formatdate(start + 3600, usegmt=True)},
                )
                response.raise_for_status()
            if url.endswith("/alice"):
                body = b'<div class="timeline"><a href="/alice/status/200"></a></div>'
            else:
                body = b'<div class="main-tweet"><div class="tweet-content">new</div></div>'
            return source_http_module.SourceHttpResponse(body, 200, {}, url)

        alice, bob = _nitter_feed("alice"), _nitter_feed("bob")
        state = {"since_id": "100"}
        with tempfile.TemporaryDirectory() as path, mock.patch.object(
            twitter_module, "request_source", side_effect=transport,
        ):
            fetcher = TwitterTimelineFetcher(storage=FeedStorage(storage_dir=path))
            with mock.patch(f"{PACKAGE_NAME}.nitter_requests.time", side_effect=lambda: now):
                results = await asyncio.gather(fetcher.fetch(alice, state), fetcher.fetch(bob, state))
                self.assertEqual(results, [None, None])
                self.assertEqual(calls, ["https://nitter.example.com/alice"])
                self.assertEqual(state, {"since_id": "100"})

                now += 1800
                fetcher = TwitterTimelineFetcher(storage=FeedStorage(storage_dir=path))
                self.assertIsNone(await fetcher.fetch(bob, state))
                self.assertEqual(len(calls), 1)

                now += 1800
                rate_limited = False
                fetched = await fetcher.fetch(alice, state)
                self.assertEqual([item["tweet_id"] for item in fetched.items], ["200"])
                self.assertEqual(fetched.since_id, "200")
                fetched = await fetcher.fetch(alice, {"since_id": fetched.since_id})
                self.assertEqual(fetched.items, [])
                self.assertEqual(len(calls), 3)

    async def test_detail_rate_limit_skips_same_instance_without_losing_partial_result(self):
        alice = _nitter_feed("alice", max_new_items=0)
        calls = []

        def transport(url, *_args):
            calls.append(url)
            if url.endswith("/alice"):
                return ('<div class="timeline">'
                        '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
                        '<div class="timeline-item"><a href="/alice/status/200"></a></div></div>')
            if url.endswith("/status/200"):
                return '<div class="main-tweet"><div class="tweet-content">first</div></div>'
            raise HTTPError(url, 429, "rate limited", {"retry-after": "7800"}, None)

        fetcher = TwitterTimelineFetcher()
        with mock.patch.object(fetcher, "_open_text", side_effect=transport):
            result = await fetcher.fetch(alice, {"since_id": "100"})
            self.assertEqual([item["tweet_id"] for item in result.items], ["200"])
            self.assertEqual(result.since_id, "200")
            self.assertIsNone(await fetcher.fetch(_nitter_feed("bob"), {"since_id": "100"}))
            self.assertEqual(len(calls), 3)

    async def test_missing_and_invalid_retry_after_back_off_without_affecting_configured_backup(self):
        now = 1_800_000_000
        calls = []
        backup = "https://backup.example.com"
        feed = _nitter_feed("alice", nitter_fallback_urls=[backup])

        def transport(url, *_args):
            calls.append(url)
            if url.startswith(backup):
                return '<div class="timeline"></div>'
            headers = {"Retry-After": "invalid"} if len(calls) > 2 else {}
            raise HTTPError(url, 429, "rate limited", headers, None)

        fetcher = TwitterTimelineFetcher()
        with mock.patch.object(fetcher, "_open_text", side_effect=transport), mock.patch(
            f"{PACKAGE_NAME}.nitter_requests.time", side_effect=lambda: now,
        ):
            result = await fetcher.fetch(feed, {"since_id": "100"})
            self.assertEqual(result.since_id, "100")
            now += 1799
            self.assertIsNone(await fetcher.fetch(_nitter_feed("bob"), {"since_id": "100"}))
            self.assertEqual(len(calls), 2)
            now += 1
            self.assertIsNone(await fetcher.fetch(_nitter_feed("bob"), {"since_id": "100"}))
            self.assertEqual(len(calls), 3)
            now += 3599
            self.assertIsNone(await fetcher.fetch(_nitter_feed("bob"), {"since_id": "100"}))
            self.assertEqual(len(calls), 3)
            now += 1
            self.assertIsNone(await fetcher.fetch(_nitter_feed("bob"), {"since_id": "100"}))
            self.assertEqual(len(calls), 4)

    async def test_reload_during_fetch_drains_and_persists_rate_limit(self):
        started = asyncio.Event()
        complete = asyncio.Event()
        calls = []

        async def worker(load):
            calls.append(load)
            started.set()
            await complete.wait()
            raise HTTPError("https://nitter.example.com/alice", 429, "limited", {}, None)

        with tempfile.TemporaryDirectory() as path, mock.patch(
            f"{PACKAGE_NAME}.nitter_requests.asyncio.to_thread", side_effect=worker,
        ):
            fetcher = TwitterTimelineFetcher(storage=FeedStorage(storage_dir=path))
            task = asyncio.create_task(fetcher.fetch(_nitter_feed("alice"), {"since_id": "100"}))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            complete.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            fresh = TwitterTimelineFetcher(storage=FeedStorage(storage_dir=path))
            self.assertIsNone(await fresh.fetch(_nitter_feed("alice"), {"since_id": "100"}))
            self.assertEqual(len(calls), 1)

    async def test_timeline_eof_uses_backup_and_preserves_cursor(self):
        class Feed:
            id = "tw-backup"
            username = "alice"
            nitter_url = "https://primary.example.com"
            nitter_fallback_urls = ["https://backup.example.com"]
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            send_images = False
            send_videos = False
            send_link = True
            max_new_items = 1

        opened = []

        def fake_open_text(url, *_args):
            opened.append(url)
            if url.startswith("https://primary.example.com"):
                raise OSError("TLS EOF")
            if url.endswith("/alice"):
                return '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
            return '<div class="main-tweet"><div class="tweet-content media-body">new post</div></div>'

        async def inline_thread(func, *args):
            return func(*args)

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fake_open_text)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                result = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})

        self.assertEqual(result.since_id, "300")
        self.assertEqual([item["tweet_id"] for item in result.items], ["300"])
        self.assertIn("https://backup.example.com/alice/status/300", opened)
        self.assertNotIn("https://primary.example.com/alice/status/300", opened)

    async def test_challenge_page_uses_backup_instead_of_empty_result(self):
        class Feed:
            id = "tw-challenge"
            username = "alice"
            nitter_url = "https://primary.example.com"
            nitter_fallback_urls = ["https://backup.example.com"]
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            max_new_items = 1
            send_images = False
            send_videos = False
            send_link = True

        def fake_open_text(url, *_args):
            if url.startswith("https://primary.example.com"):
                return "<title>正在确认你是不是机器人！</title>"
            if url.endswith("/alice"):
                return '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
            return '<div class="main-tweet"><div class="tweet-content media-body">new post</div></div>'

        async def inline_thread(func, *args):
            return func(*args)

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fake_open_text)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                result = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})

        self.assertEqual(result.since_id, "300")
        self.assertEqual(len(result.items), 1)

    async def test_detail_failure_uses_backup_without_advancing_on_total_failure(self):
        class Feed:
            id = "tw-detail-backup"
            username = "alice"
            nitter_url = "https://primary.example.com"
            nitter_fallback_urls = ["https://backup.example.com"]
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            max_new_items = 1
            send_images = False
            send_videos = False
            send_link = True

        attempts = []

        def fake_open_text(url, *_args):
            attempts.append(url)
            if url.endswith("/alice"):
                return '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
            if "primary.example.com" in url:
                raise OSError("TLS EOF")
            return '<div class="main-tweet"><div class="tweet-content media-body">new post</div></div>'

        async def inline_thread(func, *args):
            return func(*args)

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fake_open_text)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                result = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})

        self.assertEqual(result.since_id, "300")
        self.assertIn("https://backup.example.com/alice/status/300", attempts)

        def fail_detail(url, *_args):
            if url.endswith("/alice"):
                return '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
            raise OSError("TLS EOF")

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fail_detail)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                failed = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})

        self.assertEqual(failed.since_id, "200")
        self.assertEqual(failed.items, [])

    async def test_unknown_verification_page_uses_backup_and_valid_empty_timeline_does_not(self):
        class Feed:
            id = "tw-verify"
            username = "alice"
            nitter_url = "https://primary.example.com"
            nitter_fallback_urls = ["https://backup.example.com"]
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            max_new_items = 1
            send_images = False
            send_videos = False
            send_link = True

        opened = []

        def challenge_response(url, *_args):
            opened.append(url)
            if url.startswith("https://primary.example.com"):
                return "<title>Making sure you are not a bot!</title>"
            if url.endswith("/alice"):
                return '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
            return '<div class="main-tweet"><div class="tweet-content">new post</div></div>'

        async def inline_thread(func, *args):
            return func(*args)

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(challenge_response)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                result = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})
        self.assertEqual(result.since_id, "300")
        self.assertIn("https://backup.example.com/alice", opened)

        opened.clear()

        def empty_response(url, *_args):
            opened.append(url)
            return '<div class="timeline">No tweets found</div>'

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(empty_response)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                empty = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})
        self.assertEqual(empty.since_id, "200")
        self.assertEqual(empty.items, [])
        self.assertEqual(opened, ["https://primary.example.com/alice"])

    async def test_all_detail_404_responses_preserve_cursor(self):
        class Feed:
            id = "tw-404"
            username = "alice"
            nitter_url = "https://primary.example.com"
            nitter_fallback_urls = ["https://backup.example.com"]
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            max_new_items = 1

        def fake_open_text(url, *_args):
            if url.endswith("/alice"):
                return '<div class="timeline-item"><a href="/alice/status/300"></a></div>'
            exc = RuntimeError("post unavailable")
            exc.response = types.SimpleNamespace(status_code=404)
            raise exc

        async def inline_thread(func, *args):
            return func(*args)

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fake_open_text)):
            with mock.patch("asyncio.to_thread", new=inline_thread):
                result = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "200"})
        self.assertEqual(result.since_id, "200")
        self.assertEqual(result.items, [])

    def test_extract_timeline_ids_dedupes_status_links(self):
        html = """
        <div class="timeline-item"><a class="tweet-link" href="/alice/status/200"></a></div>
        <div class="timeline-item"><a class="tweet-link" href="/alice/status/199"></a></div>
        <div class="timeline-item"><a class="tweet-link" href="/alice/status/200"></a></div>
        """

        ids = TwitterTimelineFetcher()._extract_timeline_ids(html, "alice")

        self.assertEqual(ids, ["200", "199"])

    def test_parse_tweet_detail_respects_media_switches(self):
        class Feed:
            id = "tw-1"
            send_images = False
            send_videos = True
            send_link = False

        html = """
        <div class="main-tweet">
          <a class="fullname">Alice</a>
          <div class="tweet-content media-body">hello <b>world</b></div>
          <a class="still-image"><img src="/pic/a.jpg"/></a>
          <div class="attachment"><video><source src="/video/a.mp4"/></video></div>
        </div>
        """

        item = TwitterTimelineFetcher()._parse_tweet_detail(
            Feed(),
            "https://nitter.example.com",
            "alice",
            "200",
            html,
        )

        self.assertEqual(item["text"], "hello world")
        self.assertEqual(item["images"], [])
        self.assertEqual(item["all_images"], ["https://nitter.example.com/pic/a.jpg"])
        self.assertEqual(item["videos"], ["https://nitter.example.com/video/a.mp4"])
        self.assertEqual(item["link"], "https://x.com/alice/status/200")
        self.assertIs(item["send_link"], False)

    async def test_fetch_keeps_since_id_at_last_success_when_detail_fails(self):
        class Feed:
            id = "tw-1"
            username = "alice"
            nitter_url = "https://nitter.example.com"
            url = ""
            proxy_url = ""
            timeout = 10
            send_images = True
            send_videos = True
            send_link = True
            max_new_items = 0

        fetcher = TwitterTimelineFetcher()

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            if url.endswith("/alice"):
                return """
                <div class="timeline-item"><a class="tweet-link" href="/alice/status/300"></a></div>
                <div class="timeline-item"><a class="tweet-link" href="/alice/status/200"></a></div>
                """
            if url.endswith("/status/200"):
                return """
                <div class="main-tweet">
                  <a class="fullname">Alice</a>
                  <div class="tweet-content media-body">old item</div>
                </div>
                """
            raise RuntimeError("temporary failure")

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fake_open_text)):
            result = await fetcher.fetch(Feed(), {"since_id": "100"})

        self.assertIsNotNone(result)
        self.assertEqual(result.since_id, "200")
        self.assertEqual([item["tweet_id"] for item in result.items], ["200"])

    async def test_fetch_limits_detail_requests_to_latest_new_tweet(self):
        class Feed:
            id = "tw-1"
            username = "alice"
            nitter_url = "https://nitter.example.com"
            url = ""
            proxy_url = ""
            timeout = 10
            send_images = True
            send_videos = True
            send_link = True
            max_new_items = 1

        opened_urls = []
        fetcher = TwitterTimelineFetcher()

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            opened_urls.append(url)
            if url.endswith("/alice"):
                return """
                <div class="timeline-item"><a class="tweet-link" href="/alice/status/300"></a></div>
                <div class="timeline-item"><a class="tweet-link" href="/alice/status/200"></a></div>
                <div class="timeline-item"><a class="tweet-link" href="/alice/status/100"></a></div>
                """
            return """
            <div class="main-tweet">
              <a class="fullname">Alice</a>
              <div class="tweet-content media-body">limited item</div>
            </div>
            """

        with mock.patch.object(TwitterTimelineFetcher, "_open_text", staticmethod(fake_open_text)):
            result = await fetcher.fetch(Feed(), {"since_id": "50"})

        self.assertIsNotNone(result)
        self.assertEqual(result.since_id, "300")
        self.assertEqual([item["tweet_id"] for item in result.items], ["300"])
        self.assertEqual(
            [url for url in opened_urls if "/status/" in url],
            ["https://nitter.example.com/alice/status/300"],
        )

    async def test_fetch_passes_relaxed_tls_to_timeline_and_detail(self):
        class Feed:
            id = "tw-relaxed"
            username = "alice"
            nitter_url = "https://nitter.example.com"
            url = ""
            proxy_url = "socks5://127.0.0.1:1080"
            timeout = 14
            verify_ssl = False
            send_images = True
            send_videos = True
            send_link = True
            max_new_items = 1

        calls = []

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            calls.append((url, proxy_url, timeout, verify_ssl))
            if url.endswith("/alice"):
                return '<a href="/alice/status/200"></a>'
            return """
            <div class="main-tweet">
              <a class="fullname">Alice</a>
              <div class="tweet-content media-body">relaxed item</div>
            </div>
            """

        with mock.patch.object(
            TwitterTimelineFetcher,
            "_open_text",
            staticmethod(fake_open_text),
        ):
            result = await TwitterTimelineFetcher().fetch(
                Feed(),
                {"since_id": "100"},
            )

        self.assertIsNotNone(result)
        self.assertEqual(
            calls,
            [
                (
                    "https://nitter.example.com/alice",
                    "socks5://127.0.0.1:1080",
                    14,
                    False,
                ),
                (
                    "https://nitter.example.com/alice/status/200",
                    "socks5://127.0.0.1:1080",
                    14,
                    False,
                ),
            ],
        )

    def test_open_text_uses_shared_source_transport(self):
        parameter_count = len(inspect.signature(TwitterTimelineFetcher._open_text).parameters)
        if parameter_count != 5:
            self.fail("_open_text must accept shared headers as its fifth parameter")

        captured = {}

        def fake_request_source(**kwargs):
            captured.update(kwargs)
            return source_http_module.SourceHttpResponse(
                body="<html>共享请求</html>".encode(),
                status=200,
                headers={},
                final_url=kwargs["url"],
            )

        with mock.patch.object(
            twitter_module,
            "request_source",
            fake_request_source,
            create=True,
        ):
            result = TwitterTimelineFetcher._open_text(
                "https://nitter.example.com/alice",
                "http://127.0.0.1:7890",
                12,
                False,
                {"Accept": "text/html", "X-Shared": "yes"},
            )

        self.assertEqual(result, "<html>共享请求</html>")
        self.assertEqual(captured["proxy_url"], "http://127.0.0.1:7890")
        self.assertEqual(captured["timeout"], 12)
        self.assertIs(captured["verify_ssl"], False)
        self.assertIsNone(captured["max_bytes"])
        self.assertIsNone(captured["max_redirects"])
        self.assertEqual(captured["headers"]["X-Shared"], "yes")

    async def test_fetch_uses_shared_nitter_timeline_request_result(self):
        class Feed:
            id = "tw-shared"
            username = "alice"
            nitter_url = "https://ignored.example.com"
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            max_new_items = 1

        calls = []

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            calls.append((url, dict(headers)))
            return '<div class="timeline">No tweets found</div>'

        with (
            mock.patch.object(
                twitter_module,
                "build_nitter_timeline_request",
                lambda _feed, default_nitter_url: (
                    "https://shared.example.com/alice",
                    {"Accept": "text/html", "X-Shared": "yes"},
                ),
            ),
            mock.patch.object(
                TwitterTimelineFetcher,
                "_open_text",
                staticmethod(fake_open_text),
            ),
        ):
            result = await TwitterTimelineFetcher().fetch(Feed(), {"since_id": "100"})

        self.assertIsNotNone(result)
        self.assertEqual(
            calls,
            [
                (
                    "https://shared.example.com/alice",
                    {"Accept": "text/html", "X-Shared": "yes"},
                )
            ],
        )

    async def test_fetch_preserves_instance_default_nitter_url(self):
        class Feed:
            id = "tw-default"
            username = "alice"
            nitter_url = ""
            url = ""
            proxy_url = ""
            timeout = 10
            verify_ssl = True
            max_new_items = 1

        opened_urls = []

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            opened_urls.append(url)
            return '<div class="timeline">No tweets found</div>'

        with mock.patch.object(
            TwitterTimelineFetcher,
            "_open_text",
            staticmethod(fake_open_text),
        ):
            result = await TwitterTimelineFetcher(
                default_nitter_url="https://custom-nitter.example/base/"
            ).fetch(Feed(), {"since_id": "100"})

        self.assertIsNotNone(result)
        self.assertEqual(
            opened_urls,
            ["https://custom-nitter.example/base/alice"],
        )

    async def test_relaxed_source_tls_is_not_passed_to_media_cache_downloader(self):
        class Feed:
            id = "tw-relaxed"
            username = "alice"
            nitter_url = "https://nitter.example.com"
            url = ""
            proxy_url = "http://127.0.0.1:7890"
            timeout = 13
            verify_ssl = False
            send_images = True
            send_videos = True
            send_link = True
            max_new_items = 1

        media_calls = []

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            if url.endswith("/alice"):
                return '<a href="/alice/status/200"></a>'
            return """
            <div class="main-tweet">
              <a class="fullname">Alice</a>
              <div class="tweet-content media-body">media item</div>
              <a class="still-image"><img src="/pic/a.jpg"/></a>
            </div>
            """

        def fake_cache_media_url(url, cache_dir, proxy_url, timeout, media_kind):
            media_calls.append((url, cache_dir, proxy_url, timeout, media_kind))
            return None

        fetcher = TwitterTimelineFetcher()
        cache_dir = types.SimpleNamespace(mkdir=lambda **kwargs: None)
        with (
            mock.patch.object(
                TwitterTimelineFetcher,
                "_open_text",
                staticmethod(fake_open_text),
            ),
            mock.patch.object(fetcher, "_cache_media_url", fake_cache_media_url),
            mock.patch.object(fetcher, "_cleanup_media_cache", lambda path: None),
        ):
            result = await fetcher.fetch(
                Feed(),
                {"since_id": "100"},
                cache_dir=cache_dir,
            )

        self.assertIsNotNone(result)
        self.assertEqual(len(media_calls), 1)
        self.assertEqual(media_calls[0][0], "https://nitter.example.com/pic/a.jpg")
        self.assertEqual(
            media_calls[0][2:],
            ("http://127.0.0.1:7890", 13, "image"),
        )

    async def test_http_proxy_media_uses_shared_transport_with_strict_tls(self):
        class Feed:
            id = "tw-relaxed-urllib"
            username = "alice"
            nitter_url = "https://nitter.example.com"
            url = ""
            proxy_url = "http://127.0.0.1:7890"
            timeout = 13
            verify_ssl = False
            send_images = True
            send_videos = True
            send_link = True
            max_new_items = 1

        captured = {"source_verify_ssl": []}

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            captured["source_verify_ssl"].append(verify_ssl)
            if url.endswith("/alice"):
                return '<a href="/alice/status/200"></a>'
            return """
            <div class="main-tweet">
              <a class="fullname">Alice</a>
              <div class="tweet-content media-body">media item</div>
              <a class="still-image"><img src="/pic/a.jpg"/></a>
            </div>
            """

        def fake_request_source(**kwargs):
            captured["media_request"] = kwargs
            return source_http_module.SourceHttpResponse(
                body=b"img",
                status=200,
                headers={"content-type": "image/jpeg", "content-length": "3"},
                final_url="https://nitter.example.com/pic/a.jpg",
            )

        fetcher = TwitterTimelineFetcher()
        with (
            mock.patch.object(
                TwitterTimelineFetcher,
                "_open_text",
                staticmethod(fake_open_text),
            ),
            mock.patch.object(fetcher, "_cleanup_media_cache", lambda path: None),
            mock.patch.object(
                twitter_module,
                "request_source",
                fake_request_source,
            ),
        ):
            result = await fetcher.fetch(
                Feed(),
                {"since_id": "100"},
                cache_dir=_FakeCacheDir(),
            )

        self.assertIsNotNone(result)
        self.assertEqual(captured["source_verify_ssl"], [False, False])
        self.assertEqual(
            captured["media_request"]["proxy_url"],
            "http://127.0.0.1:7890",
        )
        self.assertIs(captured["media_request"]["verify_ssl"], True)
        self.assertEqual(
            captured["media_request"]["max_bytes"],
            fetcher.MEDIA_MAX_FILE_BYTES,
        )
        self.assertIsNone(captured["media_request"]["max_redirects"])

    async def test_socks4_media_uses_shared_transport_with_strict_tls(self):
        class Feed:
            id = "tw-relaxed-socks4"
            username = "alice"
            nitter_url = "https://nitter.example.com"
            url = ""
            proxy_url = "socks4://127.0.0.1:1080"
            timeout = 13
            verify_ssl = False
            send_images = True
            send_videos = True
            send_link = True
            max_new_items = 1

        captured = {"source_verify_ssl": []}

        def fake_open_text(url, proxy_url, timeout, verify_ssl, headers):
            captured["source_verify_ssl"].append(verify_ssl)
            if url.endswith("/alice"):
                return '<a href="/alice/status/200"></a>'
            return """
            <div class="main-tweet">
              <a class="fullname">Alice</a>
              <div class="tweet-content media-body">media item</div>
              <a class="still-image"><img src="/pic/a.jpg"/></a>
            </div>
            """

        def fake_request_source(**kwargs):
            captured["media_request"] = kwargs
            return source_http_module.SourceHttpResponse(
                body=b"img",
                status=200,
                headers={"content-type": "image/jpeg", "content-length": "3"},
                final_url="https://nitter.example.com/pic/a.jpg",
            )

        fetcher = TwitterTimelineFetcher()
        with (
            mock.patch.object(
                TwitterTimelineFetcher,
                "_open_text",
                staticmethod(fake_open_text),
            ),
            mock.patch.object(fetcher, "_cleanup_media_cache", lambda path: None),
            mock.patch.object(
                twitter_module,
                "request_source",
                fake_request_source,
            ),
        ):
            result = await fetcher.fetch(
                Feed(),
                {"since_id": "100"},
                cache_dir=_FakeCacheDir(),
            )

        self.assertIsNotNone(result)
        self.assertEqual(captured["source_verify_ssl"], [False, False])
        self.assertEqual(
            captured["media_request"]["proxy_url"],
            "socks4://127.0.0.1:1080",
        )
        self.assertIs(captured["media_request"]["verify_ssl"], True)
        self.assertEqual(
            captured["media_request"]["max_bytes"],
            fetcher.MEDIA_MAX_FILE_BYTES,
        )
        self.assertIsNone(captured["media_request"]["max_redirects"])


if __name__ == "__main__":
    unittest.main()
