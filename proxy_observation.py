"""Optional typed reporting; transport failures keep their original behavior."""

from contextlib import contextmanager, nullcontext, suppress


def _active_reporter(context):
    if context is not None:
        with suppress(Exception):
            star = context.get_registered_star("astrbot_plugin_jetlink")
            if star is not None and star.activated is True:
                return star.star_cls
    return None


def aiohttp_proxy_attempt(context, proxy_url, proxy_error_type):
    reporter = _active_reporter(context) if proxy_url else None
    if reporter is None:
        return nullcontext()
    with suppress(Exception):
        attempt = reporter.begin_proxy_attempt(component="plugin", target="generic")
        if attempt is not None:
            return _observe_failure(context, reporter, attempt, proxy_error_type)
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
