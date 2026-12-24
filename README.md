# CARE Lab Connect

Lab Connect is a standalone laboratory instrument service. Django serves the staff console as HTML alongside the web API. A background worker and PostgreSQL database track instrument work and preliminary results. A dedicated, facility-scoped CARE service account reads orders and sends preliminary results through stock CARE HTTP APIs. The laboratory keeps its ordinary CARE installation, barcode labels and clinical review workflow.

[Machine and method index](docs/machines.md) lists the supported directions, assays, specimens and units for each released profile and the commercial analyzers identified for integration.

## Connect an existing CARE site

Connect the service to one CARE facility and choose the locations that supply the laboratory's worklist. Commission each machine once, select its CARE activities and approve how its assays correspond to CARE's specimen and observation definitions. The worker periodically fetches service requests. Depending on its mode, an analyzer receives work automatically, requests it when a tube is scanned, or sends results for an existing order. Readings go into a preliminary CARE report for clinical verification. Staff use Lab Connect for setup and exceptions. [Configure a machine once](docs/configure-once.md) · [Standalone installation and permissions](docs/standalone.md) · [Operator console](docs/frontend.md)

## Try the synthetic lab

The complete synthetic demo runs on Linux x86-64 with Docker Compose, Python 3.13, uv, Make, Git, Chromium, FFmpeg and OpenSSL. Building the separate stock CARE website for the demo also uses Node 24. A Lab Connect installation for an existing CARE site uses the Python application and its packaged stylesheet.

```sh
make verify
```

The synthetic lab starts two independent applications. Lab Connect opens at `http://127.0.0.1:3000`. Stock CARE opens at `http://localhost:3001`. Lab Connect’s synthetic operator credentials are in `.standalone-demo/operator.json`. The separate synthetic CARE reviewer credentials are in `.standalone-demo/care-actor.json`. The private state directory is excluded from Git and container builds.

| Command | What it does |
| --- | --- |
| `make setup` | Install the standalone Python runtime and migrate its dedicated local database |
| `make demo` | Provision the synthetic stock CARE site, start both apps, and exercise the analyzer and browser workflows |
| `make interactive` | Open a live bench. Enter `scan`, `push` or `chemistry` to run a fresh tube |
| `make test` | Set up the standalone app, build the native agent and run the software tests |
| `make acceptance` | Run the wire and browser journeys against the prepared synthetic lab |
| `make stop` / `make teardown` | Stop this synthetic deployment or remove its dedicated demo volumes and credentials |

## Implementation

| Component | Source |
| --- | --- |
| Application, permissions, migrations and delivery ledger | [Standalone app](standalone) · [Server settings](lc_server) |
| Stock CARE HTTP connector and clinical reconciliation | [CARE client](standalone/care_api.py) · [Worker](standalone/clinical_results.py) |
| Operator console | [Django console](docs/frontend.md) |
| Local transport and custody | [Go edge agent](agent) · [Native installers](deploy/agent) |
| Interface definitions and model-specific evidence | [Standalone OpenAPI](contracts/standalone-openapi-v1.json) · [Profiles](profiles) · [Independent simulators](simulators) |
| Production containers and synthetic acceptance | [Deployment](deploy/standalone) · [Live tests](tests/standalone_acceptance) |

[Watch the Django console walkthrough (35 seconds)](evidence/django-console-walkthrough.mp4) · [Verification](docs/verification.md) · [API contract](docs/standalone-contract.md) · [Profile author guide](docs/profiles.md) · [Physical qualification form](docs/bench-signoff.md) · [Field setup guide](docs/field-setup-guide.md) ([PDF](docs/field-setup-guide.pdf))

Production server and gateway operators can enable daily stable patch updates. [Automatic patch updates](docs/updates.md)
