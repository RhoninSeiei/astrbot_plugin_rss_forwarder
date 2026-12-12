import errno
import socket
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from unittest import TestCase
from unittest.mock import Mock, patch

from source_http import _request_source


@contextmanager
def responding_proxy(code):
    class Response(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_CONNECT = do_GET

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Response) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=2)


class UrllibProxyObservationTests(TestCase):
    def setUp(self):
        self.reporter = Mock()
        self.attempt = self.reporter.begin_proxy_attempt.return_value
        self.attempt.observe_sync_proxy_dial.return_value = True
        self.context = Mock()
        self.context.get_registered_star.return_value = SimpleNamespace(activated=True, star_cls=self.reporter)

    def fetch(self, url, proxy, **kwargs):
        return _request_source(url=url, headers={}, proxy_url=proxy, timeout=2, verify_ssl=True,
                               use_environment_proxy=False, proxy_context=self.context, **kwargs)

    def test_http_and_https_pass_the_actual_connection_request_and_original_dial_error(self):
        for scheme, connection_type in (("http", HTTPConnection), ("https", HTTPSConnection)):
            self.reporter.reset_mock()
            with self.subTest(scheme=scheme), socket.socket() as port, patch("urllib.request.proxy_bypass", return_value=False):
                port.bind(("127.0.0.1", 0))
                address = port.getsockname()[1]
                with self.assertRaises(URLError) as caught:
                    self.fetch(f"{scheme}://origin.invalid/feed", f"http://127.0.0.1:{address}", proxy_target="twitter")
                self.reporter.begin_proxy_attempt.assert_called_once_with(component="plugin", target="twitter")
                args, kwargs = self.attempt.observe_sync_proxy_dial.call_args
                connection, error = args
                self.assertIsInstance(connection, connection_type)
                self.assertEqual((connection.host, connection.port), ("127.0.0.1", address))
                self.assertIs(error, caught.exception.reason)
                self.assertEqual(error.errno, errno.ECONNREFUSED)
                request = kwargs["request"]
                self.assertEqual(request.host, f"127.0.0.1:{address}")
                self.assertTrue(request.has_proxy() if scheme == "http" else request._tunnel_host == "origin.invalid")
                self.reporter.report_proxy_failure.assert_called_once_with(self.attempt)

    def test_direct_connection_and_explicit_bypass_never_create_attempts(self):
        with socket.socket() as port, patch("urllib.request.proxy_bypass", return_value=True):
            port.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{port.getsockname()[1]}/"
            for proxy in ("", "http://127.0.0.1:7890"):
                with self.subTest(proxy=proxy), self.assertRaises(URLError):
                    self.fetch(url, proxy)
        self.reporter.begin_proxy_attempt.assert_not_called()

    def test_success_limit_auth_and_connect_response_errors_never_attest_socket_failure(self):
        for code in (200, 407, 429):
            with self.subTest(code=code), responding_proxy(code) as proxy, patch("urllib.request.proxy_bypass", return_value=False):
                if code == 200:
                    self.assertEqual(self.fetch("http://origin.invalid/feed", proxy).status, 200)
                else:
                    with self.assertRaises(HTTPError) as caught:
                        self.fetch("http://origin.invalid/feed", proxy)
                    try:
                        self.assertEqual(caught.exception.code, code)
                    finally:
                        caught.exception.close()
                if code == 407:
                    with self.assertRaises(URLError):
                        self.fetch("https://origin.invalid/feed", proxy)
        self.attempt.observe_sync_proxy_dial.assert_not_called()
        self.reporter.report_proxy_failure.assert_not_called()

    def test_old_observer_or_rejected_evidence_does_not_replace_the_url_error(self):
        for outcome in (False, AttributeError("old reporting implementation")):
            self.reporter.reset_mock()
            self.attempt.observe_sync_proxy_dial.side_effect = outcome if isinstance(outcome, Exception) else None
            self.attempt.observe_sync_proxy_dial.return_value = outcome
            with self.subTest(outcome=outcome), socket.socket() as port, patch("urllib.request.proxy_bypass", return_value=False):
                port.bind(("127.0.0.1", 0))
                with self.assertRaises(URLError) as caught:
                    self.fetch("http://origin.invalid/feed", f"http://127.0.0.1:{port.getsockname()[1]}")
                self.assertEqual(caught.exception.reason.errno, errno.ECONNREFUSED)
                self.reporter.report_proxy_failure.assert_not_called()
