"""Driver registry: one module per protocol family, looked up by a profile's "driver".

To add a family, add a module to this package with a ``Driver`` subclass decorated with
``@register``. Nothing else in the parser changes. Models within a family differ only in
their profile (codes, fields, ``driver_config``), never in code.
"""

import importlib
import pkgutil
from functools import cache

from jsonschema import Draft202012Validator

from ..catalog import ProtocolError


class Driver:
    """A protocol family. Each method gets the validated profile and raw wire bytes.

    The shared entry points in ``messages.py`` check the profile's capabilities first, so a
    driver only implements the directions its family supports.
    """

    name = ""
    # JSON Schema for the profile's "driver_config" block, or None when the family has none.
    config_schema = None

    def check_profile(self, cfg):
        """Driver-specific profile rules, run once when the profile is loaded."""
        if self.config_schema is None:
            if "driver_config" in cfg:
                raise ProtocolError("unexpected_driver_config")
            return
        Draft202012Validator(self.config_schema).validate(cfg.get("driver_config"))

    def parse_result(self, cfg, wire):
        raise ProtocolError("results_unsupported")

    def parse_query(self, cfg, wire):
        raise ProtocolError("query_unsupported")

    def render_query_response(self, cfg, query, work, status):
        raise ProtocolError("invalid_query_response")

    def render_order(self, cfg, work):
        raise ProtocolError("push_unsupported_or_empty")

    def parse_ack(self, cfg, wire):
        raise ProtocolError("push_unsupported")


_DRIVERS = {}


def register(cls):
    if not cls.name or cls.name in _DRIVERS:
        raise RuntimeError(f"Driver name missing or registered twice: {cls.name!r}")
    _DRIVERS[cls.name] = cls()
    return cls


@cache
def _discover():
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}")


def get_driver(name):
    _discover()
    try:
        return _DRIVERS[name]
    except KeyError:
        raise ProtocolError("unknown_driver") from None


def driver_names():
    _discover()
    return sorted(_DRIVERS)
