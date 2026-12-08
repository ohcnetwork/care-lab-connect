"""Entry points for parsing and rendering analyzer messages.

Each call loads the profile, applies the capability rules every driver shares, then hands
off to the profile's driver (labconnect/protocol/drivers/). Protocol code lives there.
"""

from .catalog import ProtocolError, get_profile
from .drivers import get_driver


def _load(profile):
    cfg = get_profile(profile)
    return cfg, get_driver(cfg["driver"])


def parse_result(profile, wire):
    cfg, driver = _load(profile)
    return driver.parse_result(cfg, wire)


def parse_query(profile, wire):
    cfg, driver = _load(profile)
    if not cfg["capabilities"]["query"]["supported"]:
        raise ProtocolError("query_unsupported")
    return driver.parse_query(cfg, wire)


def render_query_response(profile, query, work, status):
    cfg, driver = _load(profile)
    if not cfg["capabilities"]["query"]["supported"] or status not in {
        "ok",
        "empty",
        "unknown",
        "unavailable",
    }:
        raise ProtocolError("invalid_query_response")
    if (status == "ok") != bool(work):
        raise ProtocolError("inconsistent_query_status")
    return driver.render_query_response(cfg, query, work, status)


def render_order(profile, work):
    cfg, driver = _load(profile)
    if not cfg["capabilities"]["push"]["supported"] or not work:
        raise ProtocolError("push_unsupported_or_empty")
    return driver.render_order(cfg, work)


def parse_ack(profile, wire):
    cfg, driver = _load(profile)
    if not cfg["capabilities"]["push"]["supported"]:
        raise ProtocolError("push_unsupported")
    return driver.parse_ack(cfg, wire)
