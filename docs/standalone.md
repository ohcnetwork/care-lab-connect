# Standalone deployment

Run one Lab Connect installation per CARE deployment and laboratory facility. Each installation has a separate secret, database, operator accounts, gateway identities and approved mappings. The data boundary is the existing CARE API. Install the web app and worker on the server and the native gateway on the laboratory network.

```mermaid
flowchart LR
  A[Analyzer] <-->|MLLP or serial| G[Lab gateway]
  G <-->|Gateway API over HTTPS| L[Lab Connect Django web app]
  T[Lab technician] -->|HTML pages and forms| L
  L <--> D[(Lab Connect PostgreSQL)]
  W[Lab Connect worker] <--> D
  L <-->|Scoped HTTPS reads| C[Stock CARE API]
  W <-->|Orders and preliminary results| C
  R[Clinical reviewer] --> U[CARE frontend]
  U --> C
```

## Set up from the browser

The env file holds only what the server needs to start: the database URL, `LABCONNECT_SECRET_KEY`, allowed hosts and trusted origins (and `CARE_CA_BUNDLE` for a private CA). Everything about CARE is set on the **Setup** page and saved in the Lab Connect database.

1. Start the stack, then create a field-team account: `docker compose ... exec web labconnect-server labconnect_operator fieldteam --installer`. Installer accounts open Setup and have every console role. They work before a facility is chosen.
2. Open Lab Connect in a browser and sign in. Until a facility is chosen, every page leads to Setup.
3. **CARE deployment.** Enter the CARE API and staff website addresses and sign in with a CARE administrator. The first time on a CARE deployment use a superuser: Lab Connect creates a CARE role named “Lab Connect integration” holding exactly the grants in the table below. This sign-in is used once and is never saved.
4. **Facility.** Pick the facility from the list. Lab Connect creates one CARE service account for the installation (shared by every lab and machine at the facility), adds it to the facility's root organization with that role, signs in as it and checks every grant. Its username and generated password are saved in the database.
5. **Order locations.** Tick the locations whose lab orders Lab Connect should pick up.

Later, the same page shows the connection check, gateway contact, machine links and open issues, and has **Change password**: it sets a new random password in CARE (`password_change/`) and in the database together. Choosing a different facility needs a tick to confirm: it revokes this installation's gateways and clears the order locations. Machines, results and the ledger stay on record; gateways enrol again for the new facility. The service account is reused unless the CARE deployment itself changes. [Setup page](../standalone/setup_page.py) · [CARE steps](../standalone/care_setup.py)

Installs from before the Setup page keep working from their env file (`CARE_*`, `LABCONNECT_FACILITY_ID`) until Setup is completed once; after that the saved values win.

## Provision CARE by hand

Only needed when not using the Setup page.


1. Have the CARE administrator create an active service account with a strong password and facility-organization membership covering the laboratory's orders. Check the actual facility organization for each order location and encounter. A user role grants access within those organizations.
2. Give the account the grants in the table below. Keep catalog maintenance and clinical sign-off with the staff responsible for those tasks. [Synthetic provisioning](../tests/standalone_acceptance/seed.py)
3. Select the laboratory's order locations for background discovery (`CARE_LOCATION_IDS`). Explicit encounter UUIDs (`CARE_ENCOUNTER_IDS`) are also supported. Stock CARE's service-request list requires an authorized location or encounter. For an activity-configured machine, an order must list a selected order location or belong to a selected encounter. This applies to direct barcode lookup, push and result matching as well as periodic discovery. An encounter's current patient location can differ from the service request's order locations. [CARE discovery client](../standalone/care_api.py)
4. Set a stable identifier for this CARE deployment in `LABCONNECT_TENANT` and the external facility UUID in `LABCONNECT_FACILITY_ID`. The optional `LABCONNECT_FACILITY_NAME` appears in the console header. Set `CARE_API_URL` to the CARE origin and `CARE_WEB_URL` to the staff web origin. The connector authenticates with the stock JWT login and refresh routes. The production settings of the pinned CARE release accept a bearer JWT. The opaque key available in some CARE configurations does not authenticate those production routes. [CARE authentication](https://github.com/ohcnetwork/care/blob/cdc603dd0fef1d3e8977fcad92c8e888fe20c1f0/config/settings/production.py)
5. Use distinct HTTPS hostnames for CARE and Lab Connect. The machine credential stays on the server. A link to an order or report opens CARE and uses the staff member’s CARE session. The connector requests preliminary reports only. CARE's stock write grant is broader than that application policy.

| CARE service account grants | Purpose |
| --- | --- |
| `can_read_activity_definition`, `can_read_specimen_definition`, `can_read_observation_definition` | Read the selected activities, their specimen requirements and the exact clinical definitions to which instrument assays will be mapped. |
| `can_read_service_request`, `can_read_specimen` | Discover eligible service requests for authorized locations or encounters and verify the labelled tube on its owning order. |
| `can_view_clinical_data`, `can_read_diagnostic_report`, `can_write_diagnostic_report` | Read and verify the patient report and write preliminary results through CARE's clinical APIs. |
| `can_list_facility_locations` | List locations by name during guided setup. When using explicit UUIDs in the private environment file, only the runtime grants above are required. |

**Setting up the service account on this CARE release.** A CARE administrator can create the integration identity through the stock `POST /api/v1/users/` endpoint with `is_service_account: true` and a strong `password`. In the facility’s organization settings, open **Service Accounts** → **Link Service Account**, search for its username and assign the facility role with the grants above. If the identity was created through **Add Service Account**, that form omits the password. The CARE administrator can set it using the standard `python manage.py changepassword <service-username>` command in the CARE deployment. Enter the resulting *service account* credentials in the Lab Connect installer. [Stock user API](https://github.com/ohcnetwork/care/blob/cdc603dd0fef1d3e8977fcad92c8e888fe20c1f0/care/emr/resources/user/spec.py) · [CARE account form](https://github.com/ohcnetwork/care_fe/blob/ce84840af1d125808d0f202285c530648d00da0b/src/components/Users/UserForm.tsx) · [Facility role assignment](https://github.com/ohcnetwork/care_fe/blob/ce84840af1d125808d0f202285c530648d00da0b/src/pages/Facility/settings/organizations/components/LinkFacilityUserSheet.tsx)

## Install the service

Use the included production Compose definition on a host with Docker, or run the same image in your container platform. The Python image includes the Django HTML templates, local stylesheet, supported profiles and server code. For an existing CARE site, deploy Lab Connect under its own hostname and keep the ordinary CARE website and API in place. The stack creates a PostgreSQL database for Lab Connect, runs its migrations, then starts a Gunicorn web process and a separate durable-queue worker. The lab gateway uses HTTPS at `/api/labconnect/v1/edge/`.

Run the guided configuration from the repository root. Have the CARE API and staff web origins, the public Lab Connect URL and the service account credentials ready. Supply a new filename in an existing private directory. Choose the accessible facility and the active locations that will supply orders. The helper tests access to those worklists and catalogs, generates deployment secrets and writes the private environment file. Preserve it for subsequent starts and upgrades.

```sh
cd /path/to/care-lab-connect
python3 deploy/standalone/configure.py /private/path/labconnect.env
```

For manual setup, copy `deploy/standalone/env.example` to the private file with `install -m 600`, set the facility UUID, tenant, origins, location or encounter UUIDs and service credentials, and generate independent Django and PostgreSQL secrets. Start the application with the resulting file.

```sh
export LABCONNECT_ENV_FILE=/private/path/labconnect.env
docker compose --env-file "$LABCONNECT_ENV_FILE" -f deploy/standalone/compose.yaml up --build -d
docker compose --env-file "$LABCONNECT_ENV_FILE" -f deploy/standalone/compose.yaml exec web \
  labconnect-server labconnect_operator supervisor --roles read review approve manage
```

The operator command prompts for a password. Grant the roles each person needs. Supply just one password on standard input with `--password-stdin` for noninteractive provisioning. Configure a TLS reverse proxy to the loopback web listener on port 8000. The proxy must replace any incoming forwarded-protocol header before setting its own. `LABCONNECT_ALLOWED_HOSTS` and `LABCONNECT_TRUSTED_ORIGINS` must match the public hostname and HTTPS origin. The service uses host-only secure session and CSRF cookies. Serve the login form, static assets and API from the same origin.

For a private CARE CA, mount its PEM certificate in the web and worker containers and set `CARE_CA_BUNDLE` to that path. Supply the CARE password through `CARE_SERVICE_PASSWORD_FILE` on a readable restricted mount, or use the credential in the private environment file. Rotate that credential in CARE and restart the web and worker after updating the deployment secret. Restrict access to the database and protect its volume and backups.

The guided installer uses the host Python trust store. If the CARE API uses a private CA, set `SSL_CERT_FILE` to the appropriate trusted PEM bundle before running the installer.

Enrol the gateway and configure the CARE activities for each machine in the console. Once activated, the worker discovers eligible orders and posts preliminary results without further operator action during a routine run. [Configure a machine once](configure-once.md) · [Install the gateway](edge-agent.md)

## Use the Python wheel

Use Python 3.13 and install the release wheel with its locked Python dependencies. The wheel contains the Django templates and local static assets for the operator console. Supply the same environment used by the containers, run `labconnect-server migrate` and provision the local operator. Supervise `gunicorn lc_server.wsgi:application` and `labconnect-server labconnect_worker`. Terminate HTTPS at the application’s dedicated hostname. Operators can open the console directly in a browser with JavaScript disabled. [Locked dependencies](../deploy/standalone/requirements.lock) · [Operator console](frontend.md)

## Order freshness and result recovery

Lab Connect owns transport identities, assignments, mappings, raw receipts, operator actions and links to CARE external UUIDs in its database. CARE owns orders, specimens and clinical reports. A scan or first push checks current eligible work. A missing CARE connection causes the gateway to withhold new work while it continues buffering results. An exact accession match is followed by a facility-bound service-request and specimen check. Ambiguity requires review.

Stock CARE supplies current state over HTTP. The connector compares the service request’s `modified_date` to detect an intervening order revision, including a hold followed by reactivation. The stock specimen snapshot has no equivalent revision identifier. A specimen that becomes ineligible and then returns to its previous state between reads can be indistinguishable from an unchanged specimen. An order can also change after its last eligibility check and before transmission. Lab Connect cannot lock CARE across this interval. After possible instrument presentation, use reconciliation before authorizing a rerun.

Each clinical write is recorded locally before submission. The worker sends one analyte per request, records an opaque correlation reference and reads the report back. CARE accepts preliminary reports and computes interpretations from its definitions. It does not supply an HTTP idempotency key for new observations. If a response is lost and readback cannot establish the outcome, the worker holds the item for review. Repeating create-by-definition could create another observation. A signed report or conflicting manual value goes to the laboratory amendment workflow. Stock CARE cannot provide a cross-system transaction with concurrent human release.

When checking the CARE API, use `DiagnosticReport.status` for clinical release. The pinned CARE API stores each new observation with `status=final`. The containing report stays `preliminary` until an authorized CARE user completes verification and signs it. The instrument's own result status is retained in the observation note and Lab Connect provenance. [Stock CARE observation schema](https://github.com/ohcnetwork/care/blob/cdc603dd0fef1d3e8977fcad92c8e888fe20c1f0/care/emr/resources/observation/spec.py) · [CARE review workflow](frontend.md)

## Operate and upgrade

Back up Lab Connect with PostgreSQL `pg_dump -Fc`, protect the credential store separately, and retain the gateway bbolt state as described in the [edge guide](edge-agent.md). Restore Lab Connect into a new empty database. Before reopening dispatch, reconcile its restored write intents and uncertain deliveries against the actual CARE reports and instrument logs. Restore the CARE database through its own operating procedure. [Backup and log verification](standalone-recovery.md)

To upgrade, pause dispatch, back up the local database, deploy the same release to the web app and worker, run `labconnect-server migrate` and confirm `/health/` and the facility dashboard. Version 0.4.0 serves the console from the Python package. Remove any reverse-proxy rule that sends Lab Connect page requests to an older static index so Django receives them. An embedded deployment requires a planned cutover. Pause the old gateway, reconcile outstanding receipts and uncertain sends there, keep its ledger for audit, commission new gateway identities and approve mappings in the independent installation. Scope each instrument to one active deployment during cutover.

Upgrading from standalone 0.2 preserves existing machine settings, raw receipts and mapping history. Existing machines appear as **Legacy configuration** until an approver saves a CARE activity selection for them. Newly bound machines start with an empty selection. Assign each activity to its intended machine before resuming automatic work. [Machine setup and ownership](configure-once.md#connect-and-approve-each-machine)

Hardware qualification remains per exact instrument model, firmware, host mode and direction. [Bench sign-off](bench-signoff.md)

To keep a production Compose installation on the latest patch for its current release line, configure its systemd timer once. [Enable server updates](updates.md#django-server-on-linux-amd64)
