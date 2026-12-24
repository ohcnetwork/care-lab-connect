"""Build or verify the standalone Lab Connect API contract against the running app's route definitions."""

import argparse
import importlib
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft4Validator

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "contracts/standalone-openapi-v1.json"
PREFIX = "/api/labconnect/v1/"
FACILITY = PREFIX + "facilities/{facility_id}/"
UUID = "00000000-0000-4000-8000-000000000031"

STRING = {"type": "string"}
UUID_FIELD = {**STRING, "format": "uuid"}
BOOL = {"type": "boolean"}
CSRF: dict[str, list[str]] = {"CsrfCookie": [], "CsrfHeader": []}
SESSION: dict[str, list[str]] = {"OperatorSession": []}
CLINICAL_ROLES = {
    "aliases": "approve",
    "tube-links": "approve",
    "routes": "approve",
    "cases": "review",
    "samples": "review",
    "samples/{device_id}": "review",
    "samples/{device_id}/retry": "review",
    "decision": "review",
    "provenance": "read",
    "tube": "read",
    "orders": "approve",
    "orders/{order_id}": "approve",
    "panels/{slug}": "approve",
}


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


def obj(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required or properties),
    }


def ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def json_response(description, schema, example=None):
    media = {"schema": schema}
    if example is not None:
        media["example"] = example
    return {"description": description, "content": {"application/json": media}}


def error_response(detail):
    return json_response(detail, ref("Error"), {"detail": detail})


def registered(patterns, prefix="/"):
    from django.urls import URLResolver

    for pattern in patterns:
        route = str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from registered(pattern.url_patterns, prefix + route)
        elif (prefix + route).startswith(PREFIX) or (prefix + route).startswith(
            "/health/"
        ):
            if route.startswith("^"):
                match = re.fullmatch(r"\^\(\?P<kind>([\w|-]+)\)/\$", route)
                if not match:
                    raise ValueError(f"Unsupported API regex {prefix}{route}")
                names = [prefix + value + "/" for value in match[1].split("|")]
            else:
                names = [prefix + route]
            for name in names:
                yield re.sub(r"<(?:uuid|slug):(\w+)>", r"{\1}", name), pattern


def auth_paths():
    schemas = {
        "Permissions": obj(
            {role: BOOL for role in ("read", "review", "approve", "manage")}
        ),
        "Session": obj(
            {
                "authenticated": BOOL,
                "csrf_token": STRING,
                **{
                    key: {**STRING, "nullable": True}
                    for key in ("username", "facility_name", "tenant")
                },
                **{
                    key: {**UUID_FIELD, "nullable": True}
                    for key in ("operator_id", "facility_id")
                },
                "care_web_url": {**STRING, "format": "uri", "nullable": True},
                "permissions": ref("Permissions"),
            }
        ),
        "Login": obj(
            {
                "username": {**STRING, "minLength": 1},
                "password": {
                    **STRING,
                    "minLength": 1,
                    "format": "password",
                    "writeOnly": True,
                },
            }
        ),
        "Error": {"oneOf": [{"type": "object"}, {"type": "array", "items": STRING}]},
    }
    paths = {}
    for name, method, summary, security in [
        (
            "session",
            "get",
            "Bootstrap CSRF and read the signed-in local operator's current facility grants.",
            [],
        ),
        (
            "login",
            "post",
            "Sign in with a local operator account and rotate the session and CSRF credentials.",
            [CSRF],
        ),
        (
            "logout",
            "post",
            "End this browser session and return the anonymous session envelope.",
            [CSRF],
        ),
    ]:
        op: dict[str, Any] = {
            "operationId": f"standalone-{name}",
            "tags": ["Operator session"],
            "summary": summary,
            "security": security,
            "responses": {
                "200": json_response(
                    "Current session with a masked CSRF token.", ref("Session")
                )
            },
        }
        if name == "session":
            op["description"] = (
                "An anonymous response returns null identity and facility fields. Retain the same-origin cookies and send csrf_token as X-CSRFToken for a write."
            )
        else:
            op["responses"]["403"] = error_response(
                "CSRF cookie, token or origin check failed."
            )
        if name == "login":
            op["requestBody"] = {
                "required": True,
                "content": {"application/json": {"schema": ref("Login")}},
            }
            for code, detail in {
                "400": "Missing credentials or invalid JSON.",
                "401": "Local credentials or facility access denied.",
                "415": "Submit application/json.",
            }.items():
                op["responses"][code] = error_response(detail)
        paths[PREFIX + "auth/" + name + "/"] = {method: op}
    return schemas, paths


def catalogs():
    """Stock CARE definitions are passed through; describe the fields consumed by the console."""
    coding = obj(
        {"system": STRING, "code": STRING, "display": STRING}, ("system", "code")
    )
    row = obj(
        {
            "id": UUID_FIELD,
            "title": STRING,
            "slug": STRING,
            "status": STRING,
            "code": coding,
            "method": {**coding, "nullable": True},
            "permitted_unit": {**coding, "nullable": True},
        },
        ("id", "title", "slug", "status", "code"),
    )
    order = obj(
        {
            "id": UUID_FIELD,
            "title": STRING,
            "activity_definition": {**obj({"slug": STRING}), "nullable": True},
        }
    )
    requirement = obj({"id": UUID_FIELD, "title": STRING})
    time = {**STRING, "format": "date-time"}
    held = obj(
        {
            "id": UUID_FIELD,
            "receipt_id": UUID_FIELD,
            "code": STRING,
            "reason": STRING,
            "device_id": UUID_FIELD,
            "accession": STRING,
            "received_at": time,
            "value": STRING,
            "unit": STRING,
            "original_value": {"type": "object", "nullable": True},
        }
    )
    sample = obj(
        {
            "accession": STRING,
            "device_id": UUID_FIELD,
            "held": {"type": "integer", "minimum": 1},
            "received_at": time,
        }
    )
    count = {"type": "integer", "minimum": 0}

    def page(item):
        return obj({"results": {"type": "array", "items": item}})

    routes = [
        (
            "definitions/",
            "lc-definitions",
            "Search this facility's stock CARE observation definitions.",
            page(row),
        ),
        (
            "clinical/orders/",
            "standalone-clinical-orders",
            "List active stock CARE orders for this encounter.",
            page(order),
        ),
        (
            "clinical/samples/",
            "standalone-clinical-samples",
            "List samples with held results, newest first, 25 per page. q matches part of the sample ID.",
            obj(
                {
                    "count": count,
                    "page": {"type": "integer", "minimum": 1},
                    "pages": {"type": "integer", "minimum": 1},
                    "results": {"type": "array", "items": sample},
                }
            ),
        ),
        (
            "clinical/samples/{device_id}/",
            "standalone-clinical-sample",
            "List one sample's held results from this analyzer, grouped by reason.",
            {"type": "array", "items": held},
        ),
        (
            "clinical/orders/{order_id}/",
            "standalone-clinical-order",
            "Read a stock CARE order for tube routing.",
            order,
        ),
        (
            "clinical/panels/{slug}/",
            "standalone-clinical-panel",
            "Read the ordered observation requirements for this facility's panel.",
            obj(
                {
                    "observation_result_requirements": {
                        "type": "array",
                        "items": requirement,
                    }
                }
            ),
        ),
    ]
    paths = {}
    for route, name, summary, response in routes:
        path = FACILITY + route
        parameters = [
            {
                "in": "path",
                "name": key,
                "required": True,
                "schema": STRING if key == "slug" else UUID_FIELD,
            }
            for key in re.findall(r"\{(\w+)\}", path)
        ]
        if route == "definitions/":
            parameters.append(
                {"in": "query", "name": "title", "schema": {**STRING, "maxLength": 160}}
            )
        if route == "clinical/samples/":
            parameters += [
                {"in": "query", "name": "page", "schema": {"type": "integer"}},
                {"in": "query", "name": "q", "schema": {**STRING, "maxLength": 255}},
            ]
        if route == "clinical/samples/{device_id}/":
            parameters.append(
                {
                    "in": "query",
                    "name": "accession",
                    "required": True,
                    "schema": {**STRING, "maxLength": 255},
                }
            )
        if route == "clinical/orders/":
            parameters.append(
                {
                    "in": "query",
                    "name": "encounter",
                    "required": True,
                    "schema": UUID_FIELD,
                }
            )
        paths[path] = {
            "get": {
                "operationId": name,
                "summary": summary,
                "parameters": parameters,
                "responses": {
                    "200": json_response("Facility catalog results.", response)
                },
            }
        }
    return paths


def activity_paths():
    """Startup-time schema checks use the exact input serializers loaded by the standalone app."""
    activity = {"id": UUID, "slug": "synthetic-cbc", "title": "Complete blood count"}
    version = {"type": "number", "nullable": True}
    summary = obj({"id": UUID_FIELD, "slug": STRING, "title": STRING})
    catalogue_row = obj({**summary["properties"], "version": version})
    specimen = {
        "id": "00000000-0000-4000-8000-000000000032",
        "slug": "synthetic-edta",
        "title": "EDTA whole blood",
        "type": "EDTA",
        "system": "urn:ohc:synthetic:specimen",
        "version": 0.1,
    }
    observation = {
        "id": "00000000-0000-4000-8000-000000000033",
        "title": "Leukocyte count",
        "code": "6690-2",
        "system": "http://loinc.org",
        "unit": "10*3/uL",
        "method": "",
        "source_code": "WBC",
        "status": "matched",
        "choices": ["WBC", "PLT"],
    }
    assay = {"code": "WBC", "unit": "10*3/uL", "specimen": "EDTA"}
    selection = {
        "activities": [{"id": activity["id"], "slug": activity["slug"]}],
        "overrides": [],
    }
    token = "a" * 64

    def array(item):
        return {"type": "array", "items": item}

    observation_schema = obj(
        {
            **{key: STRING for key in observation},
            "id": UUID_FIELD,
            "source_code": STRING,
            "choices": array(STRING),
            "reason": STRING,
            "status": {
                "type": "string",
                "enum": ["matched", "approved", "select", "conflict", "manual"],
            },
        },
        tuple(observation),
    )
    reviewed = obj(
        {
            **catalogue_row["properties"],
            "specimens": array(
                obj(
                    {
                        **catalogue_row["properties"],
                        "type": STRING,
                        "system": STRING,
                        "machine": array(STRING),
                        "choosable": BOOL,
                    }
                )
            ),
            "observations": array(observation_schema),
        }
    )
    preview_schema = obj(
        {
            "activities": array(reviewed),
            "assays": array(obj({k: STRING for k in assay})),
            "specimen_options": array(STRING),
            "blockers": array(STRING),
            "expected_revision": {"type": "integer", "minimum": 0},
            "preview_token": STRING,
        }
    )
    reviewed_example = {
        **activity,
        "version": 1,
        "specimens": [{**specimen, "machine": ["EDTA"], "choosable": False}],
        "observations": [observation],
    }
    operations = [
        (
            "activities/",
            "get",
            "lc-activities",
            "List eligible stock CARE laboratory activity definitions for this installation.",
            None,
            None,
            obj({"results": array(catalogue_row)}),
            {"results": [{**activity, "version": 1}]},
        ),
        (
            "devices/{pk}/activities/preview/",
            "post",
            "lc-activity-preview",
            "Preview this device's complete proposed activity selection and its specimen and assay mappings.",
            "SelectionInput",
            selection,
            preview_schema,
            {
                "activities": [reviewed_example],
                "assays": [assay],
                "specimen_options": ["EDTA"],
                "blockers": [],
                "preview_token": token,
                "expected_revision": 0,
            },
        ),
        (
            "devices/{pk}/activities/",
            "post",
            "lc-activity-approve",
            "Approve the reviewed selection against its preview token and device revision.",
            "ApprovalInput",
            {**selection, "preview_token": token, "expected_revision": 0},
            obj(
                {"activity_revision": {"type": "integer"}, "activities": array(summary)}
            ),
            {"activity_revision": 1, "activities": [activity]},
        ),
        (
            "locations/",
            "get",
            "lc-locations",
            "List this facility's CARE locations and the order locations this installation "
            "watches. With machine, warn about its activities whose orders go elsewhere.",
            None,
            None,
            obj(
                {
                    "locations": array(
                        obj({"id": UUID_FIELD, "name": STRING, "selected": BOOL})
                    ),
                    "encounters": array(UUID_FIELD),
                    "warnings": array(STRING),
                }
            ),
            {
                "locations": [
                    {"id": UUID, "name": "Haematology Lab", "selected": True}
                ],
                "encounters": [],
                "warnings": [],
            },
        ),
        (
            "order-locations/",
            "post",
            "lc-order-locations",
            "Save the CARE order locations and encounters this installation watches. "
            "Replaces the env file values.",
            "OrderLocations",
            {"locations": [UUID], "encounters": []},
            obj({"locations": array(UUID_FIELD), "encounters": array(UUID_FIELD)}),
            {"locations": [UUID], "encounters": []},
        ),
        (
            "devices/{pk}/ignore/",
            "post",
            "lc-ignore",
            "Set the analyzer tests kept as analyzer records instead of being held for review.",
            "IgnoreInput",
            {"codes": ["GRAN", "MCV"]},
            obj({"ignored_codes": array(STRING)}),
            {"ignored_codes": ["GRAN", "MCV"]},
        ),
        (
            "devices/{pk}/connection/",
            "post",
            "lc-connection",
            "Change a bound device's listener, analyzer address or serial port. The gateway applies it on its next poll.",
            "ConnectionEdit",
            {"connection": {"peer_ip": "192.0.2.10"}},
            obj(
                {
                    "id": UUID_FIELD,
                    "name": STRING,
                    "profile": STRING,
                    "mode": STRING,
                    "capabilities": array(STRING),
                    "connection": {"type": "object"},
                    "paused": BOOL,
                    "status": STRING,
                }
            ),
            {
                "id": "00000000-0000-4000-8000-000000000050",
                "name": "ADX-340",
                "profile": "adx-heme-340-v1",
                "mode": "results",
                "capabilities": ["results"],
                "connection": {
                    "transport": "mllp",
                    "listen": "0.0.0.0:2575",
                    "peer_ip": "192.0.2.10",
                },
                "paused": False,
                "status": "draft",
            },
        ),
        (
            "receipts/{pk}/test-copy/",
            "post",
            "lc-test-copy",
            "Send a de-identified copy of a stored result to a CARE test sample.",
            "TestCopyInput",
            {"sample_id": "LCTEST0001"},
            obj({"receipt_id": UUID_FIELD, "status": STRING}),
            {"receipt_id": "00000000-0000-4000-8000-000000000051", "status": "pending"},
        ),
    ]
    paths = {}
    for (
        suffix,
        method,
        op_id,
        title,
        input_name,
        request,
        response_schema,
        example,
    ) in operations:
        path = FACILITY + suffix
        params = [
            {"in": "path", "name": key, "schema": UUID_FIELD, "required": True}
            for key in re.findall(r"\{(\w+)\}", path)
        ]
        responses = {
            "200": json_response(
                "Current configuration or review.", response_schema, example
            ),
            "503": error_response("CARE could not confirm the current clinical state."),
        }
        op = {
            "operationId": op_id,
            "parameters": params,
            "summary": title,
            "responses": responses,
        }
        if input_name:
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {"schema": ref(input_name), "example": request}
                },
            }
        else:
            query = "machine" if op_id == "lc-locations" else "title"
            params.append(
                {
                    "in": "query",
                    "name": query,
                    "required": False,
                    "schema": UUID_FIELD if query == "machine" else STRING,
                }
            )
        if input_name == "SelectionInput":
            responses["200"]["description"] = (
                "Review the selection and its blockers. An activity owned by another "
                "machine in this facility, including a paused machine, is a blocker."
            )
            responses["409"] = error_response(
                "A required CARE observation changed or is unavailable. Refresh the activity."
            )
        if input_name == "ApprovalInput":
            responses["400"] = json_response(
                "Invalid request or unresolved blockers. A reviewed selection with "
                "an activity already owned by another machine cannot be approved.",
                ref("Error"),
                {"activities": ["Remove the activity from its current machine first."]},
            )
            responses["409"] = error_response(
                "The device revision, catalogue, activity ownership or machine approvals "
                "changed. Review a fresh preview."
            )
        Draft4Validator(response_schema).validate(example)
        paths[path] = {method: op}
    return paths


def refresh_input(operation, schemas, edge_views, clinical):
    from rest_framework.schemas.openapi import AutoSchema

    from labconnect import inputs

    body = operation.get("requestBody")
    if not body:
        return
    media = body["content"]["application/json"]
    name = media["schema"]["$ref"].split("/")[-1]
    if name == "Login":
        return
    cls = getattr(inputs, name, None)
    if cls is None:
        cls = getattr(clinical, name, None)
    if name in {"SelectionInput", "ApprovalInput"}:
        from standalone import activity_config

        cls = getattr(activity_config, name)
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


def install_scopes(path, pattern, method, op):
    action = (pattern.name or "").removeprefix("lc-edge-").removeprefix("lc-")
    if "/edge/" in path:
        op["security"] = [] if action == "enroll" else [{"Gateway": []}]
        op["tags"] = ["Gateway"]
    elif path.startswith(FACILITY):
        clinical = "/clinical/" in path
        if clinical:
            segment = path.removeprefix(FACILITY + "clinical/").rstrip("/")
            role = CLINICAL_ROLES[
                "decision" if segment.startswith("cases/") else segment
            ]
        else:
            role = pattern.callback.role
        op["x-operator-role"] = role
        op["security"] = [{**SESSION, **(CSRF if method == "post" else {})}]
        op["tags"] = ["Clinical review" if clinical else "Facility operations"]
        for status, detail in {
            "400": "Invalid request.",
            "403": "Local session, facility grant or CSRF check failed.",
            "404": "No matching scoped resource.",
        }.items():
            op["responses"].setdefault(status, error_response(detail))
        if action == "rotate":
            op["responses"]["409"] = error_response(
                "Another machine now owns an activity selected on this revoked gateway. "
                "Clear the conflicting selection before re-enrollment."
            )
    if (
        action
        in {
            "query",
            "lease",
            "confirm",
            "send",
            "rerun",
            "refresh",
            "mappings",
            "definitions",
        }
        or "/clinical/" in path
    ):
        op["responses"]["503"] = error_response(
            "CARE could not confirm the current clinical state."
        )


def build():
    from django.conf import settings
    from django.urls import get_resolver, resolve

    from standalone import edge_views

    # The two deployments intentionally share the edge v1 contract and existing
    # facility-operation shapes. Reuse the checked-in public examples and validate
    # each request example against the serializer loaded by the standalone service.
    shared = json.loads((ROOT / "contracts/openapi-v1.json").read_text())["paths"]
    schemas, new_paths = auth_paths()
    new_paths.update(catalogs())
    new_paths.update(activity_paths())
    new_paths[FACILITY + "clinical/samples/{device_id}/retry/"] = {
        "post": {
            "operationId": "standalone-clinical-sample-retry",
            "summary": "Look up every held result of one sample in CARE again and post those that now match.",
            "parameters": [
                {"in": "path", "name": key, "required": True, "schema": UUID_FIELD}
                for key in ("facility_id", "device_id")
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": ref("TubeScan"),
                        "example": {"accession": "SAMPLE0001"},
                    }
                },
            },
            "responses": {
                "200": json_response(
                    "Counts of the sample's held results now posted and still held.",
                    obj({"posted": {"type": "integer"}, "held": {"type": "integer"}}),
                    {"posted": 4, "held": 18},
                ),
                "409": error_response(
                    "Nothing is held, the analyzer is not posting, or a retry is running."
                ),
            },
        }
    }
    new_paths["/health/"] = {
        "get": {
            "operationId": "standalone-health",
            "tags": ["Service"],
            "summary": "Read the process liveness marker.",
            "security": [],
            "responses": {
                "200": json_response(
                    "The web process is responding.",
                    obj({"service": STRING, "mode": STRING}),
                    {"service": "care-lab-connect", "mode": "standalone"},
                )
            },
        }
    }
    new_paths["/health/status/"] = {
        "get": {
            "operationId": "standalone-health-status",
            "tags": ["Service"],
            "summary": "Read whether the worker runs, CARE answers and samples are held.",
            "security": [],
            "responses": {
                "200": json_response(
                    "Counts and booleans only, for the lab PC status icon.",
                    obj(
                        {
                            "worker_running": BOOL,
                            "care_reachable": BOOL,
                            "held_samples": {"type": "integer"},
                        }
                    ),
                    {"worker_running": True, "care_reachable": True, "held_samples": 0},
                )
            },
        }
    }
    paths = {}
    for path, pattern in registered(get_resolver().url_patterns):
        if path in paths:
            raise ValueError(f"Duplicate API route {path}")
        src = new_paths.get(path) or shared.get(path)
        if src is None:
            raise ValueError(f"Undocumented route {path}")
        concrete = re.sub(r"\{\w+\}", UUID, path.replace("{profile}", "cbc-hl7-v1"))
        if resolve(concrete).func != pattern.callback:
            raise ValueError(f"Cannot resolve {path} to its own registered view")
        clinical = None
        if "/clinical/" in path:
            clinical = importlib.import_module(pattern.callback.__module__)
        if hasattr(pattern.callback, "cls"):
            allowed = set(pattern.callback.cls.http_method_names) & {
                "get",
                "post",
                "patch",
                "put",
                "delete",
            }
        else:
            allowed = (
                {"get"}
                if path.startswith("/health/") or path.endswith("/auth/session/")
                else {"post"}
            )
        if set(src) != allowed:
            raise ValueError(f"{path} documents {list(src)}, view allows {allowed}")
        for method, op in src.items():
            if op["operationId"] == "lc-dashboard":
                media = op["responses"]["200"]["content"]["application/json"]
                media["example"]["activity_setup"] = True
                properties = media["schema"]["properties"]
                properties["activity_setup"] = BOOL
                properties["devices"]["items"].update(
                    type="object",
                    properties={
                        "activity_revision": {
                            "type": "integer",
                            "minimum": 0,
                            "nullable": True,
                        },
                        "automation": obj(
                            {
                                "state": {
                                    "type": "string",
                                    "enum": [
                                        "active",
                                        "commissioning",
                                        "legacy",
                                        "needs_activity",
                                        "paused",
                                        "revoked",
                                    ],
                                },
                                "mode": {
                                    "type": "string",
                                    "enum": ["push", "query", "results"],
                                },
                                "last_full_sync_at": {
                                    "type": "string",
                                    "format": "date-time",
                                    "nullable": True,
                                },
                            }
                        ),
                        "activities": {
                            "type": "array",
                            "items": obj(
                                {"id": UUID_FIELD, "slug": STRING, "title": STRING}
                            ),
                        },
                    },
                )
            refresh_input(op, schemas, edge_views, clinical)
            install_scopes(path, pattern, method, op)
        paths[path] = src
    if set(paths) != set(shared) | set(new_paths):
        missing = sorted((set(shared) | set(new_paths)) - set(paths))
        raise ValueError(f"Public API paths missing from standalone router: {missing}")
    out: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {
            "version": "1.1.0",
            "title": "Lab Connect standalone HTTP API",
            "description": "A facility-isolated service with local operator sessions and gateway credentials. A receipt acknowledges durable custody in Lab Connect's private database. Clinical posting uses a separate outbound stock CARE JWT session.",
        },
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                "OperatorSession": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": settings.SESSION_COOKIE_NAME,
                },
                "CsrfCookie": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": settings.CSRF_COOKIE_NAME,
                },
                "CsrfHeader": {"type": "apiKey", "in": "header", "name": "X-CSRFToken"},
                "Gateway": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Gateway-scoped opaque credential issued by single-use enrollment.",
                },
            },
        },
        "paths": paths,
    }
    Draft4Validator(
        json.loads((ROOT / "tests/schema/openapi-3.0-2024-10-18.json").read_text())
    ).validate(out)
    ids = set()
    for path, operations in paths.items():
        for operation in operations.values():
            if operation["operationId"] in ids:
                raise ValueError(f"Duplicate operation ID at {path}")
            ids.add(operation["operationId"])
            for requirement in operation["security"]:
                if not set(requirement) <= set(out["components"]["securitySchemes"]):
                    raise ValueError(f"Unknown security scheme at {path}")
    for reference in re.findall(
        r'"\$ref": "#/components/schemas/([^"]+)"', json.dumps(out)
    ):
        if reference not in schemas:
            raise ValueError(f"Missing schema component {reference}")
    return json.dumps(out, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Fail if the checked-in version differs."
    )
    args = parser.parse_args()
    setup()
    content = build()
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text() != content:
            sys.exit(
                "Standalone schema differs. Run python scripts/standalone_openapi.py and review the changes."
            )
    else:
        OUTPUT.write_text(content)
    print(f"Verified {len(json.loads(content)['paths'])} registered standalone paths.")
