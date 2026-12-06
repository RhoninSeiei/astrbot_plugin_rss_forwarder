import asyncio
import sys
import types
import unittest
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
PACKAGE_NAME = "astrbot_rss_fetcher_testpkg"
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


_load_module("config")
source_http_module = _load_module("source_http")
fetcher_module = _load_module("fetcher")
FeedFetcher = fetcher_module.FeedFetcher


class _FakeStorage:
    def __init__(self, states=None):
        self._states = states or {}

    async def get_feed_state(self, feed_id):
        return dict(self._states.get(feed_id, {}))

    def plugin_cache_dir(self):
        return Path("/tmp/astrbot-rss-fetcher-test")


class FeedFetcherTests(unittest.TestCase):
    def test_rss_fetch_metadata_includes_media_flags_and_max_items(self):
        async def fake_fetch_single(feed, **_kwargs):
            return fetcher_module.FetchedFeed(
                feed_id=feed.id,
                body="<rss><channel></channel></rss>",
                etag="etag-a",
                last_modified="Tue, 12 May 2026 00:00:00 GMT",
                status=200,
            )

        feed = types.SimpleNamespace(
            id="rss-1",
            source_type="rss",
            enabled=True,
            max_new_items=2,
            send_images=False,
            send_videos=False,
            proxy_url="http://127.0.0.1:7890",
        )
        fetcher = FeedFetcher(types.SimpleNamespace(feeds=[feed]), _FakeStorage())
        fetcher._fetch_single_feed = fake_fetch_single

        result = asyncio.run(fetcher.fetch_feed_ids(["rss-1"]))

        self.assertEqual(result[0]["max_new_items"], 2)
        self.assertIs(result[0]["send_images"], False)
        self.assertIs(result[0]["send_videos"], False)
        self.assertEqual(result[0]["proxy_url"], "http://127.0.0.1:7890")

    def test_rss_fetch_uses_shared_transport_with_tls_proxy_conditionals_and_metadata(self):
        captured = {}

        def fake_request_source(**kwargs):
            captured["request_source"] = kwargs
            return source_http_module.SourceHttpResponse(
                body=b"<rss><channel><title>shared</title></channel></rss>",
                status=206,
                headers={
                    "etag": "etag-shared",
                    "last-modified": "Wed, 13 May 2026 00:00:00 GMT",
                },
                final_url=kwargs["url"],
            )

        with mock.patch.object(
            fetcher_module,
            "request_source",
            fake_request_source,
            create=True,
        ):
            feed = types.SimpleNamespace(
                id="rss-1",
                url="https://example.com/feed.xml",
                auth_mode="none",
                key="",
                timeout=17,
                proxy_url="http://172.20.0.1:7890",
                verify_ssl=False,
            )
            fetcher = FeedFetcher(
                types.SimpleNamespace(feeds=[]),
                _FakeStorage(
                    {
                        "rss-1": {
                            "etag": "etag-before",
                            "last_modified": "Tue, 12 May 2026 00:00:00 GMT",
                        }
                    }
                ),
            )

            result = asyncio.run(fetcher._fetch_single_feed(feed))

        self.assertIsNotNone(result)
        self.assertIn("request_source", captured)
        request_args = captured["request_source"]
        self.assertEqual(request_args["proxy_url"], "http://172.20.0.1:7890")
        self.assertEqual(request_args["timeout"], 17)
        self.assertIs(request_args["verify_ssl"], False)
        self.assertIsNone(request_args["max_bytes"])
        self.assertIsNone(request_args["max_redirects"])
        self.assertIn("Mozilla/5.0", request_args["headers"]["User-Agent"])
        self.assertIn("application/rss+xml", request_args["headers"]["Accept"])
        self.assertIn("en-US", request_args["headers"]["Accept-Language"])
        self.assertEqual(request_args["headers"]["If-None-Match"], "etag-before")
        self.assertEqual(
            request_args["headers"]["If-Modified-Since"],
            "Tue, 12 May 2026 00:00:00 GMT",
        )
        self.assertEqual(result.body, b"<rss><channel><title>shared</title></channel></rss>")
        self.assertEqual(result.etag, "etag-shared")
        self.assertEqual(result.last_modified, "Wed, 13 May 2026 00:00:00 GMT")
        self.assertEqual(result.status, 206)

    def test_rss_fetch_defaults_legacy_feed_to_strict_tls(self):
        captured = {}

        def fake_request_source(**kwargs):
            captured.update(kwargs)
            return source_http_module.SourceHttpResponse(
                body=b"<rss/>",
                status=200,
                headers={},
                final_url=kwargs["url"],
            )

        with mock.patch.object(
            fetcher_module,
            "request_source",
            fake_request_source,
            create=True,
        ):
            feed = types.SimpleNamespace(
                id="legacy-rss",
                url="https://example.com/feed.xml",
                auth_mode="none",
                key="",
                timeout=10,
                proxy_url="",
            )
            result = asyncio.run(
                FeedFetcher(
                    types.SimpleNamespace(feeds=[]),
                    _FakeStorage(),
                )._fetch_single_feed(feed)
            )

        self.assertIsNotNone(result)
        self.assertIn("verify_ssl", captured)
        self.assertIs(captured["verify_ssl"], True)

    def test_relaxed_tls_warning_is_once_per_rss_feed_and_contains_only_feed_id(self):
        warnings = []

        class FakeLogger:
            def info(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                warnings.append(args[0] % args[1:])

        feed = types.SimpleNamespace(
            id="rss-relaxed",
            source_type="rss",
            enabled=True,
            verify_ssl=False,
            url="https://user:secret@example.com/feed.xml?key=query-secret",
            username="source-user",
            proxy_url="http://proxy-user:proxy-secret@127.0.0.1:7890",
        )
        fetcher = FeedFetcher(types.SimpleNamespace(feeds=[feed]), _FakeStorage())

        async def fake_fetch_single(_feed, **_kwargs):
            return None

        fetcher._fetch_single_feed = fake_fetch_single
        with mock.patch.object(fetcher_module, "logger", FakeLogger()):
            asyncio.run(fetcher.fetch_feed_ids([feed.id]))
            asyncio.run(fetcher.fetch_feed_ids([feed.id]))

        self.assertEqual(
            warnings,
            ["feed=rss-relaxed source TLS certificate verification is disabled"],
        )
        rendered = "\n".join(warnings)
        for secret in (
            "query-secret",
            "source-user",
            "proxy-user",
            "proxy-secret",
            "example.com",
        ):
            self.assertNotIn(secret, rendered)

    def test_relaxed_tls_warning_is_once_per_twitter_feed(self):
        warnings = []

        class FakeLogger:
            def info(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                warnings.append(args[0] % args[1:])

        feed = types.SimpleNamespace(
            id="twitter-relaxed",
            source_type="twitter",
            enabled=True,
            verify_ssl=False,
            username="private-user",
            nitter_url="https://nitter.example.com/private-user",
            proxy_url="http://proxy-user:proxy-secret@127.0.0.1:7890",
        )
        fetcher = FeedFetcher(types.SimpleNamespace(feeds=[feed]), _FakeStorage())

        async def fake_fetch_twitter(_feed):
            return None

        fetcher._fetch_single_twitter_feed = fake_fetch_twitter
        with mock.patch.object(fetcher_module, "logger", FakeLogger()):
            asyncio.run(fetcher.fetch_feed_ids([feed.id]))
            asyncio.run(fetcher.fetch_feed_ids([feed.id]))

        self.assertEqual(
            warnings,
            ["feed=twitter-relaxed source TLS certificate verification is disabled"],
        )

    def test_rss_fetch_failure_log_includes_job_feed_url_and_proxy_state(self):
        captured = {}

        class FakeLogger:
            def info(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                captured["warning"] = (args, kwargs)

        def fake_request_source(**kwargs):
            raise OSError("certificate verify failed")

        with (
            mock.patch.object(
                fetcher_module,
                "request_source",
                fake_request_source,
            ),
            mock.patch.object(
                fetcher_module,
                "source_http_client",
                lambda proxy_url: "shared-httpx",
                create=True,
            ),
            mock.patch.object(fetcher_module, "logger", FakeLogger()),
        ):
            feed = types.SimpleNamespace(
                id="rss-1",
                source_type="rss",
                enabled=True,
                url="https://example.com/feed.xml?key=secret-token",
                auth_mode="none",
                key="",
                timeout=17,
                proxy_url="",
            )
            fetcher = FeedFetcher(types.SimpleNamespace(feeds=[feed]), _FakeStorage())

            result = asyncio.run(
                fetcher.fetch(types.SimpleNamespace(id="job-1", feed_ids=["rss-1"]))
            )

        self.assertEqual(result, [])
        args, _kwargs = captured["warning"]
        self.assertIn("job=%s", args[0])
        self.assertIn("feed=%s", args[0])
        self.assertIn("url=%s", args[0])
        self.assertIn("proxy=%s", args[0])
        self.assertEqual(args[1], "job-1")
        self.assertEqual(args[2], "rss-1")
        self.assertEqual(args[3], "https://example.com/feed.xml?<redacted>")
        self.assertEqual(args[5], "shared-httpx")

    def test_rss_fetch_failure_log_redacts_http_status_exception_details(self):
        captured = {}
        request = httpx.Request(
            "GET",
            "https://user:password@example.com/feed.xml?key=secret-token&x=1",
            headers={
                "Authorization": "Bearer header-secret",
                "Cookie": "session=cookie-secret",
            },
        )
        response = httpx.Response(401, request=request)
        error = httpx.HTTPStatusError(
            "401 Unauthorized for request URL "
            "https://user:password@example.com/feed.xml?key=secret-token&x=1\n"
            "Authorization: Bearer header-secret\nCookie: session=cookie-secret",
            request=request,
            response=response,
        )

        class FakeLogger:
            def info(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                captured["warning"] = (args, kwargs)

        def fake_request_source(**kwargs):
            raise error

        with (
            mock.patch.object(
                fetcher_module,
                "request_source",
                fake_request_source,
            ),
            mock.patch.object(fetcher_module, "logger", FakeLogger()),
        ):
            feed = types.SimpleNamespace(
                id="rss-1",
                source_type="rss",
                enabled=True,
                url="https://example.com/feed.xml",
                auth_mode="none",
                key="",
                timeout=17,
                proxy_url="",
            )
            fetcher = FeedFetcher(types.SimpleNamespace(feeds=[feed]), _FakeStorage())

            result = asyncio.run(fetcher.fetch_feed_ids(["rss-1"], job_id="job-1"))

        self.assertEqual(result, [])
        args, _kwargs = captured["warning"]
        rendered = args[0] % args[1:]
        self.assertIn("HTTPStatusError", rendered)
        self.assertIn("401", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertNotIn("key=", rendered)
        self.assertNotIn("x=1", rendered)
        self.assertNotIn("Authorization", rendered)
        self.assertNotIn("Cookie", rendered)
        self.assertNotIn("user:password", rendered)
        self.assertNotIn("header-secret", rendered)
        self.assertNotIn("cookie-secret", rendered)
        self.assertNotIn("\n", rendered)
        self.assertLessEqual(len(args[-1]), 240)


class FeedFetcherDiagnosticTests(unittest.TestCase):
    CHALLENGE_HINT = (
        "Cloudflare challenge; changing TLS verification will not resolve HTTP 403"
    )

    def test_cloudflare_challenge_403_has_fixed_hint_without_response_secrets(self):
        for message in ["Forbidden", "Forbidden " + "x" * 400]:
            with self.subTest(message_length=len(message)):
                error = HTTPError(
                    "https://videocardz.com/feed", 403, message,
                    {"server": "cloudflare", "cf-mitigated": "challenge",
                     "Set-Cookie": "secret-response-cookie"}, None,
                )
                summary = FeedFetcher._exception_summary_for_log(error)
                self.assertIn(self.CHALLENGE_HINT, summary)
                self.assertIn("HTTPError", summary)
                self.assertNotIn("secret-response-cookie", summary)
                self.assertNotIn("Set-Cookie", summary)
                self.assertLessEqual(len(summary), 240)

    def test_ordinary_403_and_non_403_challenge_do_not_get_hint(self):
        for status, headers in [
            (403, {}),
            (403, {"server": "cloudflare"}),
            (403, {"server": "cloudflare", "cf-mitigated": "other"}),
            (503, {"server": "cloudflare", "cf-mitigated": "challenge"}),
        ]:
            with self.subTest(status=status, headers=headers):
                error = HTTPError(
                    "https://example.com/feed", status, "Forbidden", headers, None,
                )
                summary = FeedFetcher._exception_summary_for_log(error)
                self.assertNotIn(self.CHALLENGE_HINT, summary)
                self.assertIn(str(status), summary)

    def test_httpx_challenge_response_has_fixed_hint_without_body_or_headers(self):
        request = httpx.Request("GET", "https://videocardz.com/feed")
        error = httpx.HTTPStatusError(
            "Forbidden", request=request,
            response=httpx.Response(
                403, request=request, content=b"secret-response-body",
                headers={"Server": "cloudflare", "CF-Mitigated": "challenge",
                         "Set-Cookie": "secret-response-cookie"},
            ),
        )
        summary = FeedFetcher._exception_summary_for_log(error)
        self.assertIn(self.CHALLENGE_HINT, summary)
        self.assertNotIn("secret-response-body", summary)
        self.assertNotIn("secret-response-cookie", summary)


class FeedFetcherStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.feed = types.SimpleNamespace(
            id="rss-1", enabled=True, url="https://example.com/feed.xml",
            auth_mode="none", key="", timeout=10, proxy_url="",
        )
        self.validators = {
            "etag": "etag-before",
            "last_modified": "Tue, 12 May 2026 00:00:00 GMT",
        }
        self.fetcher = FeedFetcher(
            types.SimpleNamespace(feeds=[self.feed]),
            _FakeStorage({self.feed.id: self.validators}),
        )

    async def _fetch(self, *, response=None, error=None):
        async def inline_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            mock.patch.object(fetcher_module.asyncio, "to_thread", inline_to_thread),
            mock.patch.object(
                fetcher_module, "request_source", return_value=response, side_effect=error,
            ),
        ):
            return await self.fetcher.fetch_feed_ids([self.feed.id])

    async def test_http_304_exceptions_return_success_with_cached_validators(self):
        request = httpx.Request("GET", self.feed.url)
        errors = [
            HTTPError(self.feed.url, 304, "Not Modified", {}, None),
            httpx.HTTPStatusError(
                "Not Modified", request=request,
                response=httpx.Response(304, request=request),
            ),
        ]
        for error in errors:
            with self.subTest(transport=type(error).__name__):
                result = await self._fetch(error=error)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["status"], 304)
                self.assertEqual(result[0]["body"], "")
                for field, value in self.validators.items():
                    self.assertEqual(result[0][field], value)

    async def test_direct_304_response_preserves_validators_and_has_empty_body(self):
        result = await self._fetch(response=source_http_module.SourceHttpResponse(
            body=b"ignored", status=304, headers={}, final_url=self.feed.url,
        ))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], 304)
        self.assertEqual(result[0]["body"], "")
        for field, value in self.validators.items():
            self.assertEqual(result[0][field], value)

    async def test_error_text_or_untyped_status_304_is_not_success(self):
        request = httpx.Request("GET", self.feed.url)
        untyped_error = RuntimeError("unexpected response")
        untyped_error.response = types.SimpleNamespace(status_code=304)
        errors = [
            OSError("connection failed after 304 milliseconds"),
            HTTPError(self.feed.url, 503, "upstream error 304", {}, None),
            httpx.HTTPStatusError(
                "upstream error 304", request=request,
                response=httpx.Response(503, request=request),
            ),
            untyped_error,
        ]
        for error in errors:
            with self.subTest(error=repr(error)), mock.patch.object(
                fetcher_module, "logger",
            ) as logger:
                self.assertEqual(await self._fetch(error=error), [])
                logger.warning.assert_called_once()
                logger.info.assert_not_called()

    async def test_empty_2xx_responses_without_validators_are_successful(self):
        for status, body in [(200, b""), (200, b"<rss><channel/></rss>"), (204, b"")]:
            with self.subTest(status=status, body=body):
                result = await self._fetch(response=source_http_module.SourceHttpResponse(
                    body=body, status=status, headers={}, final_url=self.feed.url,
                ))
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["status"], status)
                self.assertEqual(result[0]["etag"], "")
                self.assertEqual(result[0]["last_modified"], "")

    async def test_non_success_response_status_is_not_returned_as_success(self):
        for status in [0, 302, 401, 503]:
            with self.subTest(status=status):
                result = await self._fetch(response=source_http_module.SourceHttpResponse(
                    body=b"error 304", status=status, headers={}, final_url=self.feed.url,
                ))
                self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
