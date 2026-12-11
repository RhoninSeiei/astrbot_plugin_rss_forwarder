"""Optional typed reporting; transport failures keep their original behavior."""

from contextlib import contextmanager, nullcontext, suppress
from http.client import HTTPConnection, HTTPSConnection
from urllib.request import HTTPHandler, HTTPSHandler


def _active_reporter(context):
    if context is not None:
        with suppress(Exception):
            star = context.get_registered_star("astrbot_plugin_jetlink")
            if star is not None and star.activated is True:
                return star.star_cls
    return None


def _begin(context, target):
    reporter = _active_reporter(context)
    if reporter is not None:
        with suppress(Exception):
            attempt = reporter.begin_proxy_attempt(component="plugin", target=target)
            if attempt is not None:
                return reporter, attempt
    return None


def aiohttp_proxy_attempt(context, proxy_url, proxy_error_type):
    binding = _begin(context, "generic") if proxy_url else None
    if binding is not None:
        return _observe_failure(context, *binding, proxy_error_type)
    return nullcontext()


@contextmanager
def _observe_failure(context, reporter, attempt, proxy_error_type):
    try:
        yield
    except proxy_error_type as exc:
        if _active_reporter(context) is reporter:
            with suppress(Exception):
                attempt.observe_aiohttp_error(exc)
                reporter.report_proxy_failure(attempt)
        raise


def _connection_factory(http_class, request, context, target):
    def connect(*args, **kwargs):
        connection = http_class(*args, **kwargs)
        # ProxyHandler modifies this request only after the standard bypass check.
        if not (request.has_proxy() or request._tunnel_host):
            return connection
        dial = getattr(connection, "_create_connection", None)
        if not callable(dial):
            return connection

        def observed_dial(*dial_args, **dial_kwargs):
            connection._create_connection = dial
            binding = _begin(context, target)
            try:
                return dial(*dial_args, **dial_kwargs)
            except OSError as error:
                if binding is not None:
                    reporter, attempt = binding
                    if _active_reporter(context) is reporter:
                        with suppress(Exception):
                            if attempt.observe_sync_proxy_dial(connection, error, request=request) is True:
                                reporter.report_proxy_failure(attempt)
                raise

        # Only the socket dial is observed, never the CONNECT response or TLS.
        connection._create_connection = observed_dial
        return connection

    return connect


def urllib_proxy_handlers(context, *, target="generic", ssl_context=None):
    class ObservedHTTP(HTTPHandler):
        def http_open(self, request):
            return self.do_open(_connection_factory(HTTPConnection, request, context, target), request)

    class ObservedHTTPS(HTTPSHandler):
        def https_open(self, request):
            return self.do_open(
                _connection_factory(HTTPSConnection, request, context, target),
                request, context=self._context,
            )

    return ObservedHTTP(), ObservedHTTPS(context=ssl_context)
