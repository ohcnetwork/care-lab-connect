"""Immutable release catalog. Bindings carry an explicit revision in the profile ID."""

import json
import re
from copy import deepcopy
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker


class ProtocolError(ValueError):
    """Payload or requested operation violates the selected reference profile."""


def _read(name):
    return json.loads(files("profiles").joinpath(name).read_text(encoding="utf-8"))


@lru_cache(maxsize=32)
def _load(profile):
    if not re.fullmatch(r"[a-z0-9-]+-v[1-9][0-9]*", profile):
        raise ProtocolError("unknown_profile")
    try:
        data = _read(profile + ".json")
    except FileNotFoundError as exc:
        raise ProtocolError("unknown_profile") from exc
    Draft202012Validator(_read("profile.schema.json")).validate(data)
    if data["id"] != profile or not profile.endswith(f"-v{data['revision']}"):
        raise ProtocolError("profile_revision_mismatch")
    from .drivers import get_driver  # drivers import this module

    get_driver(data["driver"]).check_profile(data)
    return data


def get_profile(profile):
    return deepcopy(_load(profile))


def validate_site(config):
    Draft202012Validator(
        _read("site.schema.json"), format_checker=FormatChecker()
    ).validate(config)
    profile = get_profile(config["profile"])
    caps = config["capabilities"]
    if (
        "results" not in caps
        or config["mode"] not in caps
        or any(not profile["capabilities"][c]["supported"] for c in caps)
    ):
        raise ProtocolError("unqualified_site_direction")
    con = config["connection"]
    transport = {"tcp-mllp": "mllp", "serial-astm": "astm-serial"}[profile["transport"]]
    if con["transport"] != transport or ("push" in caps) != ("push_address" in con):
        raise ProtocolError("profile_connection_mismatch")
    if "activities" in config:
        selected = config["activities"]
        if any(
            len({a[key] for a in selected}) != len(selected) for key in ("id", "slug")
        ):
            raise ProtocolError("ambiguous_site_activity")
        overrides = config.get("overrides", [])
        if len({r["definition_id"] for r in overrides}) != len(overrides):
            raise ProtocolError("ambiguous_site_override")
        codes = {a["code"] for a in profile["assays"]}
        if any(r["source_code"] not in codes for r in overrides):
            raise ProtocolError("unqualified_site_assay")
        return config
    if ("query" in caps or "push" in caps) != bool(config["order_mappings"]):
        raise ProtocolError("order_mapping_direction_mismatch")
    assays = {(a["code"], a["specimen"]): a["unit"] for a in profile["assays"]}
    for direction in ("order_mappings", "result_mappings"):
        seen = set()
        for row in config[direction]:
            key = (row["source_code"], row["specimen_type"])
            if key + (row["method"],) in seen:
                raise ProtocolError("ambiguous_site_mapping")
            seen.add(key + (row["method"],))
            if row["coding_system"] != "urn:ohc:lab-connect:" + profile["id"]:
                raise ProtocolError("incorrect_source_coding_system")
            if assays.get(key) != row["unit"]:
                raise ProtocolError("unqualified_site_assay")
    return config
