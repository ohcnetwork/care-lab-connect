# Standalone Lab Connect HTTP API

The v1 contract covers JSON endpoints on the Lab Connect origin for gateways, site configuration and other API clients. The operator console uses Django-rendered pages and ordinary HTML forms on the same origin. A form carries the Django CSRF token. The JSON session and CSRF flow below is for API clients. Lab Connect opens a separate HTTPS connection to CARE when it needs a clinical record. Each installation serves one configured tenant and CARE facility UUID. [OpenAPI specification](../contracts/standalone-openapi-v1.json)

## Operators

1. Request `GET /api/labconnect/v1/auth/session/` with a same-origin cookie jar. The response sets `labconnect_csrf` and includes a masked `csrf_token`.
2. Send `POST /api/labconnect/v1/auth/login/` with JSON containing `username` and `password`. Include the cookie and put the masked token in `X-CSRFToken`. A successful login sets the HttpOnly `labconnect_session` cookie and returns a fresh CSRF token.
3. Use the returned `facility_id` on facility routes. Include the session on every request, and use the current CSRF cookie and header for every POST. A subsequent `GET auth/session/` returns the current grants.
4. Send `POST /api/labconnect/v1/auth/logout/` with CSRF protection to invalidate the session. The anonymous session envelope has null identity and facility fields and four false permissions.

The application serves the console and its JSON API from the same origin. Production uses secure cookies. The login reply includes the local operator UUID, displayable username, facility name, tenant and CARE web origin for clinical links. Invalid credentials return HTTP 401. A missing grant, wrong facility or invalid CSRF check returns HTTP 403.

An installation administrator can run the following inside its configured environment. The command prompts for a new user's password. The `--password-stdin` option reads a single line from a protected input source. Re-running with `--roles` replaces that operator's grants for this deployment.

```sh
labconnect-server labconnect_operator bench.operator --roles review
labconnect-server labconnect_operator lab.supervisor --roles manage approve review
labconnect-server labconnect_operator former.operator --disabled
```

| Local grant | Operations |
| --- | --- |
| `read` | View the dashboard, resolve a tube and inspect report provenance for this facility. |
| `review` | Check commissioning samples, refresh work, request a send or documented rerun, reconcile uncertain deliveries and decide clinical cases. |
| `approve` | Read the CARE catalog for mapping and tube routing, approve mappings, activate commissioned devices, authorize aliquot or bench associations, and retrieve audited raw evidence. |
| `manage` | Enroll, rotate or revoke gateways, bind instruments and pause a device or profile. |

Every operational grant includes read access. Write grants are independent. The OpenAPI operation field `x-operator-role` identifies the required local grant. A CARE link opens the stock CARE web application, which uses the operator's own CARE login and enforces CARE's permissions.

## Configure the activity definitions for an instrument

Use an authenticated operator with the `approve` grant. The paths below are relative to `/api/labconnect/v1/facilities/{facility_id}/`. All UUIDs in these examples are synthetic. Operators select activity definitions once during setup. Routine CARE orders, tube scans, native push and clinical posting then use that approval. [Portable configuration example](../profiles/sites/demo-west-activities.json)

| Request | Effect |
| --- | --- |
| `GET activities/?title=Blood` | Search the installation’s current CARE laboratory activity catalog. Keep both the returned UUID and slug when selecting an activity. |
| `POST devices/{pk}/activities/preview/` | Resolve the proposed selection against current stock CARE activity, specimen and observation definitions, the device profile and its existing approvals. Read the proposed source codes, units, methods, blockers, preview token and current device revision. |
| `POST devices/{pk}/activities/` | Submit the reviewed selection, overrides, token and expected revision. Apply the complete activity set and associated mappings in one local transaction. |

A CBC preview request can select one ActivityDefinition with its exact UUID and slug. A configuration can also include several activities. The `overrides` array accepts a CARE observation-definition UUID and the chosen profile source code for an unresolved match.

```json
{
  "activities": [
    {"id": "00000000-0000-4000-8000-000000000031", "slug": "synthetic-cbc"}
  ],
  "overrides": []
}
```

After reviewing the returned specimen and observation rows, have the same authenticated approver repeat the request at the approval URL with `preview_token` and `expected_revision` copied from that preview. Success returns the saved `activity_revision` and selected activities. Replay the original confirmation after a lost response. If the preview or version is stale, the service returns HTTP 409. Read the updated catalog and review a new preview. Validation failures return HTTP 400, missing local grants or CSRF credentials return HTTP 403, and a CARE availability failure returns HTTP 503. The full schema includes a request and response example for each operation. [Generated contract](../contracts/standalone-openapi-v1.json)

Each observation row reports an existing approval (`approved`), a proposed assay (`matched`), a required operator choice (`select`) or an incompatible requirement (`conflict`). The reference profiles support active facility quantity definitions with UCUM units. The preview lists compatible `choices` by unit and required specimen type. It can reuse a prior matching approval for the same method. For a definition without a method, it can also propose a unique match on coding system and code. An operator must explicitly select the assay for an unfamiliar method. Titles are for display.

One machine can own several activities. Within the same tenant and facility, a given activity can have one owner on a non-revoked gateway. Pausing the machine or its profile reserves its activities. Different machines can own distinct activities that share observations. A second machine's preview returns HTTP 200 with a blocker identifying the current owner. Confirming that blocked preview returns HTTP 400. If ownership changes between preview and confirmation, the service returns HTTP 409 and requires a fresh preview.

To transfer an activity, approve its removal on the old machine, then preview and approve it on the new machine. Revoking a gateway releases its activity claims. Operators can clear selections on the revoked gateway. If another machine has since claimed one of its activities, rotating the revoked gateway's credential returns HTTP 409 until the conflict is cleared. Keep any possibly transmitted work in reconciliation before rerouting an order. [Activity ownership and approval](../standalone/activity_config.py) · [Prior delivery checks](../standalone/clinical.py)

Each approval replaces the machine's complete selection. An approved empty set withdraws all its activity routes and preserves the earlier evidence. The dashboard exposes the selected activities, automation state and revision. A null revision identifies a migrated mapping-only device, which can continue handling unclaimed activities. Zero identifies a new device awaiting its first selection. A positive revision with an empty list records an explicit withdrawal.

## Gateways and custody

The gateway sends JSON POST requests to `/api/labconnect/v1/edge/` with `X-LabConnect-Version: 1`. An explicit unsupported version returns HTTP 400. The v1 URL also accepts the implicit version when the header is absent. The enrollment credential expires after ten minutes and is consumed by a successful `enroll/` call. Supply the resulting opaque token as `Authorization: Bearer <token>` on later gateway calls. Rotation invalidates the previous token and issues a fresh enrollment credential. Revocation invalidates both. Requests use only devices bound to the authenticated gateway.

| Operation | Client action and evidence |
| --- | --- |
| `config/` | Upload queue and connection telemetry and obtain the gateway's instrument bindings, capabilities, profile revisions and pause state. |
| `query/` | Submit the complete framed instrument lookup as `wire_b64`. Write the returned correlated native reply. A definitive empty worklist produces `NF` for the reference HL7 profile. A freshness failure produces a native unavailable reply at the edge. Previous unresolved deliveries stay visible for review. |
| `receipt/` | After durable local capture, send the gateway's stable `edge_id`, device, profile, offset-bearing capture instant, lowercase SHA-256 digest, native bytes in standard base64 and original metadata. Replaying the same evidence returns the same receipt ID. Changing evidence on an existing identity returns HTTP 409. |
| `receipt-status/` | Read the processing state by device and receipt ID. Successful upload confirms Lab Connect custody. A worker handles interpretation, review and posting to CARE separately. |
| `lease/` | Poll for one push delivery. A null assignment means there is no eligible delivery. A claim includes the immutable wire payload, delivery ID, attempt ID and revision. |
| `confirm/` | Immediately before the first write, recheck the claim against the current work and CARE authority. Transmit only on a positive authorization with its returned bytes. A claim expires after 30 seconds. |
| `outcome/` | Persist the attempt outcome. A push acknowledgment or rejection carries the correlated native ACK. Partial writes, timeouts and lost ACKs enter an uncertain state for human reconciliation. A confirmed transmission that times out is held. The service supports exact outcome replay and records optional byte counts and ACK classification. |

The reference HL7 lookup has a four-second gateway HTTP budget. A CARE outage or invalid response within that budget yields an empty native `AE` reply. During an outage the gateway can continue capturing inbound result bytes in its local queue. The server stores raw bytes in its own database. Authorized operators can retrieve them through the audited `receipts/{pk}/raw/` endpoint. `GET /health/` reports web-process liveness and exposes no facility or patient records. [Gateway implementation](../agent/hl7.go) · [Delivery rules](../labconnect/ledger.py)

Lab Connect records how far each worklist delivery got:

| Stored state | Evidence |
| --- | --- |
| `available` | Eligible current CARE order and collected specimen |
| `claimed` | Push envelope staged under a 30-second first-send lease |
| `transmitting` | Server authorized one transmission and recorded its exact bytes |
| `sent` | Gateway completed the worklist response write |
| `acknowledged` | Positive application ACK with the native order and version identifier |
| `unknown` | An authorized send has no definitive outcome |
| `rejected` | Correlated negative instrument response |
| `canceled` | Authority withdrawn before possible presentation |
| `reconciliation` | Authority changed after possible presentation |
| `reconciled` | Authorized reviewer recorded the physical outcome and reason |
| `completed` | Clinical reconciliation linked the ordered results |

A push claim that times out before `confirm/` can be leased again. A confirmed send cannot be reclaimed, and the gateway never repeats it automatically. A reviewer may authorize a repeat after reconciling or completing the previous run. The repeat gets a new work identity linked to the prior one.

## Connection to stock CARE

Configure the namespace and facility, the CARE API and web origins, and a dedicated non-superuser CARE service identity. Use a trusted TLS certificate or supply a CA bundle. The connector uses `CARE_SERVICE_USERNAME` and a mounted `CARE_SERVICE_PASSWORD_FILE` or deployment-provided `CARE_SERVICE_PASSWORD`. It exchanges these with stock `POST /api/v1/auth/login/` and refreshes the resulting JWT with `POST /api/v1/auth/token/refresh/`. The service keeps its access and refresh tokens private. An operator's Lab Connect session and a gateway enrollment authorize access only to Lab Connect. [Connector code](../standalone/care_api.py) · [Deployment environment](../deploy/standalone/env.example)

| CARE path relative to `/api/v1/` | Purpose |
| --- | --- |
| `facility/{facility}/service_request/` and `service_request/{id}/` below the same facility | Discover work by configured location or encounter and re-read the identified order. Discovery follows paginated results. |
| `facility/{facility}/specimen/retrieve_by_accession_identifier/` and `specimen/{id}/` below the same facility | Resolve the scanned tube, check collection and verify the linked order and facility. |
| `facility/{facility}/activity_definition/{slug}/` and `observation_definition/?facility={facility}` | Read ordered panels, definitions, coding and permitted units for routing and mappings. |
| `facility/{facility}/activity_definition/` and `facility/{facility}/specimen_definition/{slug}/` | Preview eligible activities and resolve the specimen definitions they reference. Catalog versions are the JSON numbers supplied by stock CARE. |
| `patient/{patient}/diagnostic_report/`, its report detail and `{report}/upsert_observations/` | Read clinical state, create a preliminary report when required, and add verified observations. Release and amendment follow the laboratory's CARE workflow. |

In the pinned CARE deployment, grant the service account scoped read access to service requests, specimens, specimen definitions, activity definitions, observation definitions and diagnostic reports, plus diagnostic-report write access. The `can_read_specimen_definition` grant authorizes the stock specimen-definition detail lookup used during setup. The stock role and organization memberships determine which encounter or order locations it may access. The demo fixture records the exact grants exercised by the reference deployment. Configure the periodic order search with the laboratory’s authorized `CARE_LOCATION_IDS` or `CARE_ENCOUNTER_IDS`. [Pinned backend](https://github.com/ohcnetwork/care/tree/cdc603dd0fef1d3e8977fcad92c8e888fe20c1f0) · [Reference grants](../tests/standalone_acceptance/seed.py)

For machines configured by activity, the current service request must list at least one configured `locations[].id` or have a configured `encounter.id`. The server checks this on direct barcode lookup, push confirmation and before new clinical writes. The same requirement applies if the service account can read several other locations. Migrated mapping-only machines keep their previous direct lookup behavior for unclaimed activities. [Order scope check](../standalone/care_api.py) · [Clinical pre-write check](../standalone/clinical_results.py)

Reads that cannot establish current clinical authority fail closed. A missing, ambiguous or inaccessible specimen yields no attached assay. A connector timeout or inability to read the required remote state can return HTTP 503. A worker may retain a durable receipt for retry or review. If a clinical write's response is lost, the connector checks the remote report for a uniquely attributable observation before recording success. An ambiguous result stays in review for comparison. [Clinical write and readback](../standalone/clinical_results.py)

The stock REST interface exposes the state visible at each read. A change that occurs and is reversed between polls can escape observation. A change can also commit after the last read and before an instrument receives the message. Each lookup and first-send confirmation refreshes authority. The private ledger records what Lab Connect actually observed and transmitted. [CARE order projection](../standalone/clinical.py)

## Verify the contract

Run these commands at the repository root with the standalone Python dependencies installed. The script loads the standalone Django router, verifies the registered JSON routes and their HTTP methods, checks shared example payloads with the input serializers, and validates the result against the bundled OpenAPI 3.0 schema. It runs offline and requires no database credentials.

```sh
python scripts/standalone_openapi.py --check
python scripts/standalone_openapi.py   # Regenerate after an intentional API change.
```

The legacy plugin's v1 contract supplies compatible wire examples for the shared Go client. The standalone artifact documents its own inbound security schemes and session endpoints. [Generator](../scripts/standalone_openapi.py) · [Versioned standalone API](../contracts/standalone-openapi-v1.json)
