# Instrument profiles

The machine catalogue lists the instruments and evidence available for each direction. A field report describes the model and host option another laboratory observed. The OHC CBC and chemistry profiles have simulator evidence. [Machine catalogue](machines.md) · [Verification results](verification.md)

## Register a model

Use this record for a proposed catalogue entry covering one exact model or variant, firmware build and host mode. Mark missing details **unknown** and update the entry when evidence arrives.

| Field | Fill in |
| --- | --- |
| Instrument | [manufacturer] · [exact model/variant] · [firmware/build] · [host option and mode] |
| Source | [author/laboratory] · [guide edition or field report] · [date and link] · [what was observed] |
| Connection | [interface and framing] · [who opens each connection] · [serial settings or TCP roles] |
| Direction evidence | Repeat for results, barcode query, push/acknowledgement and changes. [direction] · [source and observed behaviour] · [Lab Connect evidence and limits] |
| Assay | For each assay, enter [source code] · [specimen] · [reported unit] · [measured quantity] · [physical measurement method and source] · [CARE observation/method] |
| Lab Connect status | [candidate or profile ID and revision] · [driver and tests] · [local bench record per released direction] |

1. **Document the exchange.** Obtain the applicable host guide or an authorized, de-identified exchange. Identify the tube accession, order, message and run identifiers, event times, acknowledgements, retries, and patient versus QC/calibrator indicators for each claimed direction. An external installation report can identify a candidate while its firmware, wire fields or assay method remain unknown. The profile evidence values are `draft`, `simulated` and `bench-verified`. [Profile schema](../profiles/profile.schema.json)
2. **Register and exercise the driver.** Add the immutable `profiles/<model>-vN.json` with matching integer revision, assay inventory, framing, roles, deadlines and supported capabilities. Register the ID in the standalone profile selector. Reuse a driver when the observed layout, framing, timing and acknowledgement semantics match; a model then differs only in its profile and `driver_config`. A new protocol family is one Python module in `labconnect/protocol/drivers/` (a registered `Driver`) and one Go file in `agent/` that registers its profile IDs, without changes to the shared parser, listener or serial loop. Add sourced byte-level fixtures for the directions claimed, including a duplicate, a malformed or incomplete exchange, and loss of the reply where relevant. Verify the exchange across the peer, gateway, Lab Connect and CARE. Refresh the released profile tables with `python scripts/machine_index.py`. [Python loader and messages](../labconnect/protocol/) · [Gateway bindings](../agent/types.go) · [Standalone selector](../standalone/console_setup.py) · [Protocol fixtures and tests](../tests/protocol/) · [Gateway tests](../agent/edge_test.go)
3. **Map the local assay.** The profile inventory declares instrument code, specimen, unit and flags. Record the physical measurement technique from the instrument documentation or laboratory procedure. In **Machine setup**, review the facility CARE Activity Definition, its specimen, and each observation’s exact unit and method with the lab lead. Confirm a source assay explicitly when a method-specific observation has no approved match. The mapping uses `urn:ohc:lab-connect:<profile-id>` for the source coding system and an empty method value if CARE leaves the method unspecified. If the wire cannot distinguish two clinically different methods for the same source code, leave that ambiguity for review. [Catalogue suggestions](../profiles/reference-clinical-codings.json) · [Mapping implementation](../standalone/activity_config.py) · [Mapping tests](../tests/test_standalone_activity.py)
4. **Release the site binding.** Bind the local endpoint, approve its activities, and use a labelled commissioning receipt to compare the selected assays with the instrument printout. Record the physical evidence and enable the qualified directions for that machine. At another facility, reuse the released profile and repeat local connection, catalogue and commissioning steps. When firmware, host mode or assay technique changes, review the affected directions and mappings. Use a new immutable revision for changed firmware, wire behaviour or capability qualification. [Bench sign-off form](bench-signoff.md) · [Facility workflow](configure-once.md) · [Second-site example](../profiles/sites/demo-west-activities.json)

## Reference wire contracts

The CBC and chemistry simulators use the ASCII layouts below. The profile manifests define each capability and timeout, the vector files contain exact wire bytes, and the simulator package supplies the independent peers. [CBC profile](../profiles/cbc-hl7-v1.json) · [Chemistry profile](../profiles/chem-astm-v1.json) · [Reference vectors](../tests/protocol/vectors/) · [Reference peers](../simulators/)

## CBC

The analyzer is a TCP client for results and queries and a TCP server for push. One VT, ASCII records each ending CR, FS and CR form one message. Maximum complete wire size is 1 MiB. Wait at most five seconds per response. Use one control ID per message, stable across a retransmission. MSH-1 is the pipe delimiter and MSH-2 is the literal `^~\&`. MSH-7 holds local instrument time. MSH-9, MSH-10, MSH-11 and MSH-12 hold the message type, control ID, P and 2.5.1 respectively. Both MSH-15 and MSH-16 are present. MSH-13 and MSH-14 are empty. Synthetic peers exchange printable ASCII identifiers (1–96 characters, letters, digits, hyphen, dot, underscore, slash, colon). Escaped or repeated result values are outside this dialect. No patient name, DOB or demographic identifiers are required.

| Message | Records after MSH | Commit/application mode |
|---|---|---|
| ORU^R01 | SPM, OBR, one or more OBX | AL/NE |
| ACK^R01 | MSA containing CA, CE or CR and the original MSH-10 | Commit, after durable custody. No second application ACK |
| QBP^Q11 | QPD-1 = LC-WORK, QPD-2 = query ID, QPD-3 = exact accession or approved alias | NE/AL |
| RSP^K11 | MSA, QAK, optional ERR, then zero or more ZWO | NE/NE |
| OML^O21 | SPM and one or more ZWO for a single assignment, revision and tube | NE/AL |
| ORL^O22 | MSA-1 = AA / AE / AR and MSA-2 = original OML MSH-10 | NE/NE |

For inbound results, SPM-2 is the exact specimen accession, SPM-4 is EDTA and SPM-11 is P (patient), Q (control) or C (calibrator). OBR-3 is a stable run identity assigned by the analyzer. Optional OBR-2 echoes the work ID and integer revision joined with a caret. The server must hold ambiguous results when the analyzer omits that echo. Distinct runs can have identical values. An analyzer retransmits the exact message using its original MSH-10. Reuse with altered content requires review.

Each OBX has sequential OBX-1, OBX-2 value type, OBX-3 local assay code, OBX-5 value, OBX-6 literal unit, OBX-7 reference range, OBX-8 flags, OBX-11 P/F/C source status, OBX-14 observation time. Numeric NM carries a signed decimal with its original scale. SN represents a comparator and numeric literal such as `<^0.30`. ST carries text. CWE carries the original coded literal. An empty value is missing. Omitted times remain empty. Timestamps have seconds precision and an optional signed HHMM offset. For these reference models only, a missing offset uses UTC+05:30. Unknown result codes and units remain visible for mapping review. Order codes must belong to the profile.

Each order row is `ZWO|work_id|revision|assay_code|specimen_type`. Query replies can include rows from several assignments. MSA-2 echoes the query message ID and QAK-1 echoes QPD-2. Work is permitted only for AA/OK. Unknown and ineligible accessions return AA/NF without order rows or patient details. An unavailable server returns AE/AE with `ERR|||207^UNAVAILABLE` or, if the exchange cannot finish, closes the connection by the profile deadline. Retry the barcode query when service returns. Never use a previous query reply offline. A push includes `SPM|1|accession||EDTA` and control ID `work_id.revision`. AA records device acceptance. AR or AE records rejection. Missing or uncorrelated responses leave the send uncertain. No wire cancellation, status query or safe automatic push retransmission is qualified.

## Chemistry

Use eight data bits, one stop bit, no parity and no flow control. A sender initiates with ENQ (05 hex). The receiver acknowledges with ACK (06). The first frame is numbered 1. Increment modulo 8. A frame is STX (02), one ASCII sequence digit, 1–240 ASCII data bytes, ETB (17, continuation) or ETX (03, final), two uppercase hex checksum digits, CR, LF. The checksum is the low eight bits of the sum of all octets from the sequence digit through the terminator, inclusive. A frame can split a record. After ACK of the final frame, the sender writes EOT (04). The receiver processes a session only after EOT and a valid ETX. It durably accepts each valid frame before ACK, acknowledges an exact repeat of the preceding frame and NAKs a corrupt or out-of-order frame. Allow five seconds per response and at most three retransmissions of a block. Restart an abandoned session with ENQ. No clinical result can be inferred from an incomplete session. The envelope has a 1 MiB maximum.

The local layout below uses one-based field numbers counting the record type as field 1. Data records end in CR. Square brackets designate the optional work reference. Field separators are literal pipes.

```text
H|\^&|message_id
O|1|accession|run_id|SERUM|P[|work_id^revision]
R|1|^^^GLU|104.00|mg/dL|70-110|N|F|20260415115230|NM
L|1|N
```

There must be exactly one header, order and terminator, and at least one R. Order field 6 uses the same P/Q/C roles as CBC. Analyte sequence numbers start at 1. R fields 3–10 are the local code prefixed by three carets, source value, unit, reference range, flags, P/F/C status, instrument time and value type. Decimal, comparator, missing, qualitative and timezone rules match the CBC dialect. Duplicate codes in one run fragment require review. A late fragment uses the same run identity, a fresh message identity, and distinct source evidence.

## Onboard the same revision at another facility

1. Enroll a gateway in the second facility. Copy the activity manifest and replace its example facility and gateway UUIDs, device connection, activity UUIDs and slugs with values from that installation. Use the facility’s activity search in Lab Connect or the authenticated `GET activities/` API to obtain the exact identities. Each selected activity references its CARE specimen and observation definitions. [Activity manifest](../profiles/sites/demo-west-activities.json) · [Facility API](standalone-contract.md)
2. Set `LABCONNECT_URL` to the standalone service’s HTTPS origin and `LABCONNECT_OPERATOR` to the local operator username. The CLI prompts for the operator password or accepts a private file with `--password-file`. Run `python -m labconnect.site_config check west.json`, then `python -m labconnect.site_config bind west.json`. A repeated bind verifies the existing connection.
3. Run a designated commissioning tube and compare its result with the source printout. Use the scanned barcode and the receipt ID displayed in the console to record the test.

```sh
python -m labconnect.site_config commission west.json \
  --barcode "$COMMISSION_BARCODE" --receipt-id "$RECEIPT_ID" --connection-checked
```

4. Preview the full activity selection. Review each proposed instrument assay, target CARE observation, unit, method and specimen. When the profile has no unique suggestion, supply an explicit `overrides` entry with the CARE definition UUID and exact source assay code. Repeat the preview after changing the manifest. Resolve all blockers before the approver confirms.

```sh
python -m labconnect.site_config preview-activities west.json > reviewed-activities.json
python -m json.tool reviewed-activities.json
python -m labconnect.site_config approve-activities west.json --preview-file reviewed-activities.json
```

The confirmation applies the exact preview revision and token. Replaying the last successful confirmation returns the saved revision. Approval replaces the complete selection. An empty selection withdraws all activities. Within a facility a paused machine still owns its activities. To transfer one, approve its removal on the previous machine and review a new preview on the receiving machine. If ownership changes before confirmation, review a fresh preview. Reconcile prior possible deliveries before rerouting affected orders.

5. For the synthetic profiles, use `python -m labconnect.site_config activate-simulation west.json` in the demo installation. Use the bench sign-off workflow for a field-qualified instrument. Place an ordinary CARE service request using the selected activity and an authorized order location or encounter. Collect its tube and verify the ordered assays and preliminary report. The worker periodically searches the configured CARE locations and encounters. For activity-configured machines, direct scans, push confirmation and new clinical writes also require the service request to list a configured order location or belong to a configured encounter. [Scope and ownership](standalone-contract.md#configure-the-activity-definitions-for-an-instrument)

The two older mapping manifests remain available for existing installations and the embedded plug-in. The `approve-order` and `approve-result` actions apply those manifests’ separate version preconditions. Use `--care` only for the legacy embedded service. [East mapping manifest](../profiles/sites/demo-east.json) · [West mapping manifest](../profiles/sites/demo-west.json)

The second-site acceptance command starts a separate Lab Connect database, worker and gateway for another stock CARE facility on the same CARE server. It uses this CLI workflow, checks a real commissioning receipt, replays the reviewed configuration, rejects a stale revision and compares the resulting preliminary observations with the second facility’s definitions. [Second-site verification](../evidence/standalone-second-site.json)
