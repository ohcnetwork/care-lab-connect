"""Check the published API contract against the running app's routes, or refresh it.

Summaries, examples and response shapes are edited in the JSON file. Request schemas,
roles, security and the shared error replies are rewritten from the live code.
"""

import argparse
import importlib
import json
import os
import re
import secrets
import sys
from pathlib import Path

from jsonschema import Draft4Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts/standalone-openapi-v1.json"
PREFIX = "/api/labconnect/v1/"
FACILITY = PREFIX + "facilities/{facility_id}/"
UUID = "00000000-0000-4000-8000-000000000031"

CSRF: dict[str, list[str]] = {"CsrfCookie": [], "CsrfHeader": []}
READS_CARE = {
    "query",
    "lease",
    "confirm",
    "send",
    "rerun",
    "refresh",
    "mappings",
    "definitions",
}


def check_reply(schema, reply):
    """Validate a JSON reply against an OpenAPI 3.0 response schema."""

    def draft4(node):
        if isinstance(node, list):
            return [draft4(n) for n in node]
        if not isinstance(node, dict):
            return node
        converted = {k: draft4(v) for k, v in node.items() if k != "nullable"}
        if node.get("nullable") is True:
            converted["type"] = [node["type"], "null"]
        return converted

    Draft4Validator(draft4(schema), format_checker=FormatChecker()).validate(reply)


def setup():
    # URL resolution and serializer inspection are offline. Use an inert database URL
    # so generating a contract never needs credentials for a running installation.
    sys.path.insert(0, str(ROOT))
    os.environ.update(
        DJANGO_SETTINGS_MODULE="lc_server.settings",
        LABCONNECT_SECRET_KEY=secrets.token_urlsafe(48),
        LABCONNECT_DATABASE_URL="postgresql://schema.invalid/labconnect",
        LABCONNECT_TENANT="contract",
        LABCONNECT_FACILITY_ID=UUID,
        CARE_WEB_URL="https://care.example.org",
    )
    import django

    django.setup()


def registered(patterns, prefix="/"):
    from django.urls import URLResolver

    for pattern in patterns:
        route = str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from registered(pattern.url_patterns, prefix + route)
        elif (prefix + route).startswith((PREFIX, "/health/")):
            if route.startswith("^"):
                match = re.fullmatch(r"\^\(\?P<kind>([\w|-]+)\)/\$", route)
                if not match:
                    raise ValueError(f"Unsupported API regex {prefix}{route}")
                names = [prefix + value + "/" for value in match[1].split("|")]
            else:
                names = [prefix + route]
            for name in names:
                yield re.sub(r"<(?:uuid|slug):(\w+)>", r"{\1}", name), pattern


def methods(path, callback):
    if hasattr(callback, "cls"):
        return set(callback.cls.http_method_names) & {
            "get",
            "post",
            "patch",
            "put",
            "delete",
        }
    reads = path.startswith("/health/") or path.endswith("/auth/session/")
    return {"get"} if reads else {"post"}


def refresh_input(operation, schemas, clinical):
    from rest_framework.schemas.openapi import AutoSchema

    from labconnect import inputs
    from standalone import activity_config, edge_views

    body = operation.get("requestBody")
    if not body:
        return
    media = body["content"]["application/json"]
    name = media["schema"]["$ref"].split("/")[-1]
    if name == "Login":
        return
    cls = next(
        (
            getattr(module, name)
            for module in (inputs, activity_config, clinical)
            if hasattr(module, name)
        ),
        None,
    )
    if cls is None:
        raise ValueError(f"Missing input serializer for {name}")
    action = operation["operationId"]
    if action.startswith("lc-edge-"):
        edge_cls = {
            "enroll": inputs.Enrollment,
            "config": inputs.ConfigInput,
            **edge_views.EDGE_INPUTS,
        }[action.removeprefix("lc-edge-")]
        if edge_cls is not cls:
            raise ValueError(f"Wrong serializer for {action}")
    instance = cls(data=media["example"])
    if not instance.is_valid():
        raise ValueError(f"{name} example fails live serializer: {instance.errors}")
    schema = AutoSchema().map_serializer(cls())
    if issubclass(cls, inputs.Input):
        schema["additionalProperties"] = False
    for field, definition in cls().fields.items():
        child = getattr(definition, "child", None)
        if isinstance(child, inputs.Input):
            # DRF maps nested serializers but omits their strict keys and list
            # length limit. Both are enforced by these live input serializers.
            array = schema["properties"][field]
            array["items"]["additionalProperties"] = False
            if definition.max_length is not None:
                array["maxItems"] = definition.max_length
        if isinstance(definition, inputs.Wire):
            schema["properties"][field].update(
                format="byte", maxLength=definition.max_length
            )
    schemas[name] = schema


def scope(path, pattern, method, op):
    """Rewrite who may call an operation and the error replies every route shares."""
    action = (pattern.name or "").removeprefix("lc-edge-").removeprefix("lc-")
    clinical = "/clinical/" in path
    if "/edge/" in path:
        op["security"] = [] if action == "enroll" else [{"Gateway": []}]
        op["tags"] = ["Gateway"]
    elif path.startswith(FACILITY):
        # Clinical views choose their role inside the function, so the file states it.
        if not clinical:
            op["x-operator-role"] = pattern.callback.role
        elif op.get("x-operator-role") not in {"read", "review", "approve", "manage"}:
            raise ValueError(f"State x-operator-role for {path}")
        op["security"] = [{"OperatorSession": [], **(CSRF if method == "post" else {})}]
        op["tags"] = ["Clinical review" if clinical else "Facility operations"]
    else:
        return
    codes = ["400", "403", "404"]
    if clinical or action in READS_CARE:
        codes.append("503")
    for code in codes:
        op["responses"].setdefault(code, {"$ref": f"#/components/responses/{code}"})


def build():
    from django.conf import settings
    from django.urls import get_resolver, resolve

    spec = json.loads(CONTRACT.read_text())
    paths, schemas = spec["paths"], spec["components"]["schemas"]
    live = set()
    for path, pattern in registered(get_resolver().url_patterns):
        if path in live:
            raise ValueError(f"Duplicate API route {path}")
        live.add(path)
        if path not in paths:
            raise ValueError(f"Undocumented route {path}")
        concrete = re.sub(r"\{\w+\}", UUID, path.replace("{profile}", "cbc-hl7-v1"))
        if resolve(concrete).func != pattern.callback:
            raise ValueError(f"Cannot resolve {path} to its own registered view")
        allowed = methods(path, pattern.callback)
        if set(paths[path]) != allowed:
            raise ValueError(
                f"{path} documents {list(paths[path])}, view allows {allowed}"
            )
        clinical = (
            importlib.import_module(pattern.callback.__module__)
            if "/clinical/" in path
            else None
        )
        for method, op in paths[path].items():
            refresh_input(op, schemas, clinical)
            scope(path, pattern, method, op)
    if set(paths) != live:
        raise ValueError(f"Documented routes not served: {sorted(set(paths) - live)}")
    security = spec["components"]["securitySchemes"]
    security["OperatorSession"]["name"] = settings.SESSION_COOKIE_NAME
    security["CsrfCookie"]["name"] = settings.CSRF_COOKIE_NAME
    Draft4Validator(
        json.loads((ROOT / "tests/schema/openapi-3.0-2024-10-18.json").read_text())
    ).validate(spec)
    operations = [op for methods in paths.values() for op in methods.values()]
    if len({op["operationId"] for op in operations}) != len(operations):
        raise ValueError("Duplicate operation ID")
    for op in operations:
        for requirement in op["security"]:
            if not set(requirement) <= set(security):
                raise ValueError(f"Unknown security scheme in {op['operationId']}")
        for reply in op["responses"].values():
            for media in reply.get("content", {}).values():
                if "example" in media:
                    check_reply(
                        {"allOf": [media["schema"]], "components": spec["components"]},
                        media["example"],
                    )
    content = json.dumps(spec, indent=2, sort_keys=True) + "\n"
    for kind in ("schemas", "responses"):
        used = set(re.findall(rf'"#/components/{kind}/([^"]+)"', content))
        if used != set(spec["components"][kind]):
            raise ValueError(
                f"Missing or unused {kind}: {used ^ set(spec['components'][kind])}"
            )
    return content


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Fail if the checked-in version differs."
    )
    args = parser.parse_args()
    setup()
    content = build()
    if not args.check:
        CONTRACT.write_text(content)
    elif CONTRACT.read_text() != content:
        sys.exit(
            "Standalone schema differs. Run python scripts/standalone_openapi.py and review the changes."
        )
    print(f"Verified {len(json.loads(content)['paths'])} registered standalone paths.")
