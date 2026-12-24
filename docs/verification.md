# Standalone software verification

## 0.4.1 instrument catalogue and patch updates

The catalogue check compares the documented directions and assays with the shipped profile manifests. Commercial instrument entries link to published or supplied model-specific evidence. [Machine index](machines.md) · [Manual register](machine-manuals.md)

The update tests exercise stable patch selection, authenticated asset digests, concurrent and interrupted runs, Linux and Windows service replacement and rollback, and registration of the daily schedules. The Compose rehearsal builds its starting image from the same checkout relabelled 0.0.0, so it shares the build's migrations, then upgrades a seeded installation to the build's version, checks the saved receipt and database identity, and exercises a pending migration and a failed health check. The release workflow gates publication on the native service and standalone deployment suites. [Native checks](../.github/workflows/agent-native.yml) · [Server checks](../tests/test_update_server.py) · [Release workflow](../.github/workflows/release.yml)

## 0.4.0 standalone clinical qualification

The synthetic lab runs Lab Connect 0.4.0 with its Django HTML console, web API, worker and dedicated PostgreSQL database. Chromium exercises the operator pages with JavaScript disabled. A second PostgreSQL instance backs the pinned, unmodified CARE server. The CARE site uses its ordinary JWT authentication with a non-administrator service account. The independent Go gateway connects outward over TLS to Lab Connect. At the bench, two CBC simulator instances use Ethernet and a chemistry simulator uses a serial pseudoterminal.

| Component | Version or revision |
| --- | --- |
| Stock CARE backend | `cdc603dd0fef1d3e8977fcad92c8e888fe20c1f0` |
| Stock CARE frontend | `ce84840af1d125808d0f202285c530648d00da0b` |
| Care UI light-theme and CARE brand sources | `f06d245b42dd5c58839dfeb0f2def2e7e40715a0` |
| Application | Lab Connect 0.4.0, Python 3.13.5, Django 6.0, Django REST Framework 3.16.1 |
| Native gateway | Go 1.25.5 |
| Browser verification | Python Playwright 1.56.0 and system Chromium |
| Separate stock CARE website build | Node 24.22.3 and npm 11.19.1 |
| Infrastructure | Debian 13 x86-64, Docker 29.9.2, Compose 2.40.3, PostgreSQL 17.12, Redis 8.12.0 for the stock CARE fixture |

## Reproduce

On the Linux demo host run `make teardown` and `make verify` from the checkout root. The teardown operates on this checkout's synthetic resources. The clean qualification also created fresh Python environments for both applications. Dependency download caches and pinned source checkouts were reused. The root Makefile runs the standalone deployment. [Run record](../evidence/standalone-clean.json) · [Version pins](../deploy/versions.env) · [Python dependency hashes](../deploy/standalone/requirements.lock)

All 14 software checks passed. They covered Python formatting and types, migrations and scope, 42 HTTP operations on 41 registered paths, 51 Django tests, 11 protocol tests and 12 Go tests with the race detector. Django form tests exercised CSRF and facility grants, concurrent machine approvals, gateway revocation, held clinical results, short barcodes and uncertain deliveries. The upgrade test starts with a populated 0.2 ledger, migrates it and compares the original machine settings and receipt bytes. [Commands and results](../evidence/standalone-checks.json) · [Upgrade test](../tests/test_standalone_upgrade.py)

The wheel test installed the release, compared all 16 packaged templates and four static assets with their sources, rendered the sign-in form and checked the assets through Django. It resolves the gateway route and reference profile using the installed packages. The production Compose exercise builds the 0.4.0 Python image, runs migrations, submits the native login form, reads an authenticated facility page and checks the served CSS, CARE logo and notices. It verifies that the service runs as a non-root user with a read-only root filesystem, checks secure cookies and verifies that the local session survives a web and worker restart. The image has no Node runtime. To repeat the Compose test, run `python3 scripts/standalone_container.py`. [Wheel installation](../evidence/standalone-wheel.json) · [Container checks](../evidence/standalone-containers.json) · [Dockerfile](../deploy/standalone/Dockerfile)

Stock CARE serves its own frontend in the live clinical fixture. Earlier upstream verification at the same pinned revisions passed 71 CARE specimen, service-request and diagnostic-report API tests and 42 CARE frontend unit tests. The registry-component check in that historical run belongs to the retired React client. Version 0.4.0 ships HTML and local CSS in its Python wheel. [Upstream run](../evidence/standalone-upstream.json) · [Console sources and notices](frontend.md#styles-and-packaging)

The full teardown and verification completed in **447.51 seconds**. Both PostgreSQL clusters and Python environments were recreated. The clean run passed 14 software checks, 13 live instrument scenarios and 8 recorded browser checks, followed by second-site commissioning, a restore drill and a log audit. The operator’s browser recorded 15 HTML form submissions with CSRF protection, zero script requests and zero JSON API requests to Lab Connect. The separately authenticated stock CARE site rendered the clinical report. [Clean run](../evidence/standalone-clean.json) · [Browser events](../evidence/standalone-operator.json)

The restore drill compared 28 private tables, verified 32 original receipt hashes and resolved 26 observation links across 11 stock CARE reports. The log audit found zero matches for its synthetic identifiers and credential patterns across the console, worker, gateway and forwarding proxy. [Restore](../evidence/standalone-restore-check.json) · [Log audit](../evidence/standalone-log-check.json)

## Clinical API behavior

A stock CARE probe confirmed that a facility-scoped JWT can retrieve the exact tube, resolve its panel and write a preliminary report. Unfiltered order enumeration was refused. In an intentionally invalid two-observation request, CARE returned HTTP 404 but persisted the first observation. Sending the same definition again added another observation. Updating by observation UUID retained its identity. Lab Connect therefore records each outgoing write separately and reconciles its exact readback before retry decisions. [Recorded status codes and counts](../evidence/standalone-stock-api.json) · [Stock API routes](clinical-integration.md)

## End-to-end qualification

All clinical actions use synthetic data. The stock clinical readback compares the order, patient, definitions, units, quantities, service-account author and report state against the instrument workflow. [Live scenario results](../evidence/standalone-acceptance.json)

| Scenario | Status | Qualification boundary |
| --- | --- | --- |
| Deployment isolation | Pass | Stock CARE returns 404 for the bridge route. The app runtime lacks the CARE ORM. Its database role cannot connect to the stock database. The scoped service account can list its orders |
| Guided installer | Pass | A scoped stock CARE service account selected its facility and order location. The guide checked grants and catalog access, wrote private Compose settings and preserved them on a second invocation. [Installer](../evidence/configure-once-installer.json) |
| Commissioning and machine ownership | Pass | Three machines were bound and commissioned. The two CBC activities share an EDTA specimen and all three observation definitions. Each went to its selected machine. Concurrent attempts to claim the same activity produced one successful approval. [Configuration tests](../tests/test_standalone_activity.py) |
| Automatic daily processing | Pass | Two unsolicited native CBC deliveries, a successful CBC barcode query and a serial chemistry result yielded four preliminary reports. An unselected activity and an order outside the chosen location received no work. An authorized CARE reviewer verified one report. [Routine workflow](../evidence/configure-once-workflow.json) |
| CBC scan and late results | Pass | A real MLLP query returns exactly WBC, HGB and PLT. Partial and late analytes reach one preliminary stock report. Short, foreign or inappropriate labels withhold work |
| Explicit push | Pass | Operator dispatch, native application ACK and three correctly linked observations in CARE |
| Lost native ACK | Pass | An uncertain send remains held across gateway restart. Rerun before reconciliation returns HTTP 409. An operator decision permits a distinct run and delivery identity |
| Serial chemistry | Pass | A two-frame serial result creates two observations from the results-only profile |
| Lost clinical write response | Pass | Committed observations are recovered through API readback. When the outcome cannot be established the item requires review and replay creates no new observation |
| Clinical signature | Pass | A correction proposed after the reviewer signs the report preserves the three signed values |
| Authority and manual entry | Pass | Current CARE order state is rechecked at dispatch and reconciliation. The suite exercises an order change during delivery, a conflicting manual result and ambiguous report creation |
| Offline recovery | Pass | Offline scans withhold work. Eight native control receipts survive process termination, and a new serial result succeeds after restart on the same open PTY |

The browser journey signs into Lab Connect with JavaScript disabled. It follows facility links, reads and saves a reviewed machine setup, rejects conflicting assay selections and resolves a short barcode. A manager issues a single-use credential through an HTML form and a real gateway consumes it over TLS. The operator opens instrument provenance for a CBC and follows the link into the separate stock CARE website. A clinical account verifies the preliminary report and the haemoglobin reading of 14 g/dL there. The browser observer checks the CSRF tokens, script and API request counts, the host boundary on the clinical link and access to protected pages after logout. The second-site exercise provisions an independent database, worker, operator and gateway. Its own machine configuration produces a three-assay CARE report using the same reference profile. [Browser checks](../evidence/standalone-operator.json) · [35-second captioned walkthrough](../evidence/django-console-walkthrough.mp4) · [Second site](../evidence/standalone-second-site.json)

After the clean run, the interactive bench completed three new requests through `scan`, `push` and `chemistry` in 22.612 seconds. Each CBC produced three observations (WBC, HGB and PLT) and the serial chemistry result produced two. All three stock CARE reports were preliminary. The push reached its instrument with an application acknowledgment, and the gateway acknowledged both serial frames. The harness observed zero Lab Connect operator HTTP requests during these routine workflows. [Interactive results](../evidence/standalone-interactive.json)

## Measured workload

Five sequential native scans traversed MLLP, the Go gateway, TLS, Lab Connect and stock CARE on the loopback lab host. Median response time was **310.39 ms**. The slowest scan took **382.89 ms**, within the profile’s 5,000 ms deadline. Following an offline gateway restart, all 8 queued control receipts reached Lab Connect in **6.722 s** (1.19 receipts/s). The gateway then acknowledged 2 frames on the same serial pseudoterminal and the worker posted the two chemistry observations. [Measurements](../evidence/standalone-acceptance.json)

## Model qualification

| Exact reference model and firmware | Capability | Software qualification | Physical qualification |
| --- | --- | --- | --- |
| OHC Reference CBC sim-1.0 | HL7 2.5.1 subset, MLLP/TCP barcode query and exact worklist | Native gateway and TCP simulator | Pending |
| OHC Reference CBC sim-1.0 | Automatic or explicit order delivery and application ACK | Native gateway and TCP simulator | Pending |
| OHC Reference CBC sim-1.0 | Inbound results, partial results and retried messages | Native gateway and TCP simulator | Pending |
| OHC Reference Chemistry sim-1.0 | ASTM-style inbound results over 9600 8N1 serial | Native gateway with a retained Linux pseudoterminal | Pending |
| OHC Reference Chemistry sim-1.0 | Barcode lookup or native push | Unsupported by the profile | Outside profile scope |

Qualification covers synthetic reference dialects. A laboratory needs exact model, firmware, host mode, barcode limits, timeout/ACK and physical serial or Ethernet verification before clinical activation. [Sign-off form](bench-signoff.md) · [Profiles and vectors](profiles.md)

Native installer archives target Linux and Windows amd64. The Linux binary participated in the clinical tests. On the 0.4.0 implementation commit `56438a22`, GitHub verified native installation and service lifecycle on Ubuntu 24.04 and Windows Server 2025. The standalone jobs passed the PostgreSQL, Django form and contract checks, verified the installed wheel and restarted the production Compose deployment. [Native gateway jobs](https://github.com/ohcnetwork/care-lab-connect/actions/runs/47744455046) · [Application jobs](https://github.com/ohcnetwork/care-lab-connect/actions/runs/47744455108) · [Job record](../evidence/standalone-ci.json)

The separate operating guides cover the current-state poll, the window between the final API check and instrument or clinical write, backup and recovery. [HTTP limits](standalone.md) · [Recovery](standalone-recovery.md)
