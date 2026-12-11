import asyncio
import unittest
import socket
import sys
import types
from unittest.mock import Mock, patch
from subscription_discovery import discover_feed, validate_public_url, feed_metadata, fetch_public


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_discover_json_feed_from_html_alternate(self):
        async def fetch(url):
            if url.endswith("/feed.json"):
                return url, b'{"version":"https://jsonfeed.org/version/1","title":"News","items":[]}'
            return url, b'<link rel="alternate" type="application/feed+json; charset=utf-8" href="/feed.json">'
        result = await discover_feed("https://example.com/", fetch=fetch)
        self.assertEqual((result["detected_format"], result["title"]), ("json_feed", "News"))

    async def test_unsupported_response_and_manual_mismatch_are_explicit(self):
        async def unsupported(url):
            return url, b'{"version":"https://example.com/other-format","items":[]}'
        async def atom(url):
            return url, b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Example</title></feed>'
        with self.assertRaisesRegex(ValueError, "JSON Feed 1.0 或 1.1"):
            await discover_feed("https://example.com/", fetch=unsupported)
        with self.assertRaisesRegex(ValueError, "实际检测到 atom"):
            await discover_feed("https://example.com/", fetch=atom, feed_format="rss")

    async def test_html_discovers_relative_atom_feed(self):
        async def fetch(url):
            if url.endswith('/feed'):
                return url, b'<feed xmlns="http://www.w3.org/2005/Atom"><title>News</title><entry><title>Item</title></entry></feed>'
            return url, b'<html><link rel="alternate" type="application/atom+xml" href="/feed"></html>'
        result = await discover_feed('https://example.com/', fetch=fetch)
        self.assertEqual(result['url'], 'https://example.com/feed')
        self.assertEqual(result['sample_titles'], ['Item'])

    def test_non_feed_xml_is_rejected(self):
        self.assertIsNone(feed_metadata(b'<html><title>Verify</title></html>'))

    def test_credential_and_non_web_urls_rejected(self):
        for url in ['file:///etc/passwd', 'https://name:secret@example.com/', 'https://@example.com/', 'http://example.com:22/', None, 'https://example.com/\x7f']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_public_url(url)

    def test_xml_entities_are_rejected(self):
        self.assertIsNone(feed_metadata(b'<!DOCTYPE rss [<!ENTITY x "value">]><rss><title>&x;</title></rss>'))

    async def test_private_and_mixed_dns_are_rejected_before_connect(self):
        for ips in [('127.0.0.1',), ('169.254.169.254',), ('8.8.8.8', '10.0.0.1'), ('::1',)]:
            records = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', (ip, 443)) for ip in ips]
            with self.subTest(ips=ips), patch.dict(sys.modules, {'aiohttp': types.ModuleType('aiohttp')}), patch('subscription_discovery.socket.getaddrinfo', return_value=records):
                with self.assertRaisesRegex(ValueError, '公网'):
                    await fetch_public('https://example.com/feed')


class DiscoveryProxyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reporter = Mock()
        self.registration = types.SimpleNamespace(activated=True, star_cls=self.reporter)
        self.context = Mock()
        self.context.get_registered_star.return_value = self.registration
        dns = patch(
            "subscription_discovery.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 80))],
        )
        dns.start()
        self.addCleanup(dns.stop)

    async def test_real_aiohttp_proxy_connection_refusal_reports_one_attempt(self):
        import aiohttp

        with socket.socket() as closed_proxy:
            closed_proxy.bind(("127.0.0.1", 0))
            port = closed_proxy.getsockname()[1]
            with self.assertRaises(aiohttp.ClientProxyConnectionError) as error:
                await fetch_public("http://example.invalid/feed", f"http://127.0.0.1:{port}",
                                   proxy_context=self.context)

        self.context.get_registered_star.assert_called_with("astrbot_plugin_jetlink")
        self.reporter.begin_proxy_attempt.assert_called_once_with(component="plugin", target="generic")
        attempt = self.reporter.begin_proxy_attempt.return_value
        attempt.observe_aiohttp_error.assert_called_once_with(error.exception)
        self.reporter.report_proxy_failure.assert_called_once_with(attempt)

    async def test_old_or_inactive_reporter_preserves_the_transport_error(self):
        import aiohttp

        with socket.socket() as closed_proxy:
            closed_proxy.bind(("127.0.0.1", 0))
            proxy = f"http://127.0.0.1:{closed_proxy.getsockname()[1]}"
            self.registration.activated = False
            for context in (None, object(), self.context):
                with self.subTest(context=context), self.assertRaises(aiohttp.ClientProxyConnectionError):
                    await fetch_public("http://example.invalid/feed", proxy, proxy_context=context)
        self.reporter.begin_proxy_attempt.assert_not_called()

    async def test_success_authentication_rate_limit_and_cancellation_do_not_report(self):
        import aiohttp

        connected, release = asyncio.Event(), asyncio.Event()
        served = []
        body = b"<rss><channel><title>Fixture</title></channel></rss>"
        async def proxy(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                status = (200, 407, 429, None)[len(served)]
                served.append(status)
                if status is None:
                    connected.set()
                    await release.wait()
                    return
                payload = body if status == 200 else b""
                writer.write(f"HTTP/1.1 {status} Fixture\r\nContent-Length: {len(payload)}\r\n\r\n".encode() + payload)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            address = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            url = "http://example.invalid/feed"
            self.assertEqual((await discover_feed(url, proxy_url=address, proxy_context=self.context))["title"],
                             "Fixture")
            for code in (407, 429):
                with self.assertRaises(aiohttp.ClientResponseError) as error:
                    await fetch_public(url, address, proxy_context=self.context)
                self.assertEqual(error.exception.status, code)
            task = asyncio.create_task(fetch_public(url, address, proxy_context=self.context))
            try:
                await asyncio.wait_for(connected.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
        self.assertEqual(served, [200, 407, 429, None])
        self.reporter.report_proxy_failure.assert_not_called()
