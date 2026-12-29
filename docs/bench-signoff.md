# Laboratory instrument bench sign-off

Use one controlled record for the installed instrument, firmware, host mode and facility. Reuse the laboratory’s existing qualification record if it contains the applicable observations. Keep patient-linked traces and printouts in the laboratory’s controlled store. Use de-identified examples for the public catalogue. [Register a model](profiles.md#register-a-model) · [Machine catalogue](machines.md)

## Site and assay record

| Field | Local record |
| --- | --- |
| Site and binding | Facility, bench, gateway/device ID, profile revision and gateway/server build |
| Instrument | Manufacturer, exact model/variant, serial number, firmware/build, enabled host option and mode |
| Interface | Guide edition or source, serial port and settings or TCP roles and endpoints, connection and reconnection observed |
| Commissioning case | Labelled tube/accession, receipt ID, CARE activity and mapping revision, source printout and preliminary report references |
| Assay comparison, repeat per assay | Local assay code, specimen, reported unit, measured quantity and measurement technique with source, CARE observation and method, values on printout and in CARE, limits or discrepancy |

Compare the instrument’s precision, flags, reference interval, status and observation time where supplied. Record how the interface identifies patient, QC and calibrator samples. Mark the measurement technique **unknown** if the instrument and its documentation do not establish it. Resolve clinically significant ambiguity with the laboratory before approving that assay. [Mapping and commissioning](configure-once.md)

## Bench observations

Record the observations applicable to this installation.

| Bench acceptance check | Test ID / trace / printout, actual value and outcome |
|---|---|
| Label format, length, character set, leading zeros, scanner and approved alias limits | |
| Unknown, foreign, rejected and complete tube reveal no identifying work | |
| Multiplex tube and aliquot route only approved assay, specimen and method | |
| Query includes exact assay codes, identity and revision. Record typical, p95, maximum response time and timeout | |
| Push acceptance is correlated, negative response remains visible, post-write disconnect stays uncertain | |
| Amendment/cancellation before send suppresses obsolete work. Verify device behaviour after send and lab reconciliation | |
| Authorized rerun creates distinct run identity. Duplicate scan/replay does not create repeat assays | |
| Source printout against preliminary CARE result for each analyte including precision, comparator, units, intervals, flags and clock | |
| Missing values and qualifier handling observed. Critical result workflow reviewed by authorized staff | |
| Patient, QC and calibrator separated using observed source fields | |
| Out-of-range and corrected source records create the expected review case. Signed report remains intact | |
| Record sustained frame/commit/application ACK timing, retry timeout, port reconnect, fragmentation and corruption | |
| WAN loss, stale work suppression, result buffering, storage full, power loss and restart | |
| Gateway credential rotation/revocation and facility isolation | |
| Device disconnect/pause, manual downtime entry, return to service and reconciliation | |

## Direction evidence

Fill in the rows used at this site. Each row records what the physical instrument did.

| Direction | Observation | Outcome, limits and controlled evidence |
| --- | --- | --- |
| Results | Follow the labelled tube to its preliminary report. Check a repeat transmission, connection loss and restart against the original source results. | Bench-verified / excluded / retest · instrument role · maximum response ms · trace SHA-256 |
| Barcode query | Scan an eligible and an ineligible tube. Check the returned assays, order revision, no-work response and behaviour during loss of connectivity. | Verdict · role · maximum response ms · trace SHA-256 |
| Order push | Observe the order at the machine, its correlated acceptance or rejection and the disposition after a lost reply. | Verdict · role · maximum response ms · trace SHA-256 |
| Corrections and post-send changes, when used | Record the source correction and clinical review. Record how an already-sent order is cancelled, updated or reconciled. | Supported actions, limits, case and trace references |

For a possible prior delivery, inspect the instrument worklist, run log or printout and record whether the test ran. In **Worklist**, an authorized reviewer can then request a separate rerun for eligible work and document the reason. The rerun receives a new assignment linked to the original. A repeat scan checks existing eligible work. A retransmitted result carries its original message identity. [Worklist behaviour and regression test](../tests/test_standalone_console_clinical.py)

## Site release

In **Settings**, open the analyzer. In step 4, check the test sample and compare its tests, units and specimen with the approved matches. Go-live is step 5. Physical activation uses the matching model and firmware, host mode, authenticated approver, sign-off date, controlled record HTTPS URL or URN and its SHA-256 digest. Enter the role, maximum measured response time and trace digest for each enabled results, query or push direction.

The **Activate bench-verified instrument** action is available when the released profile marks every enabled direction `bench-verified`. The service checks the signed-record fields, role and timing limit for each direction and records the activation. The demo offers a separate simulated activation. Retain the local approver, effective date, outstanding restrictions and downtime/reconciliation contact with the signed record. [Activation rules](../standalone/setup_views.py) · [Evidence fields](../labconnect/inputs.py) · [Facility controls](../standalone/templates/standalone/console/setup_commissioning.html)
