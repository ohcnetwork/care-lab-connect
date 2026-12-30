# Configure a machine once

Check the [machine and method index](machines.md) for the model, firmware, operations and assays available before binding an instrument.

Choose the CARE activities a machine will perform. For example, assign the facility's complete blood count activity to the haematology analyzer and its chemistry activity to the chemistry analyzer. Once the machines are commissioned and activated, clinicians order the activities in CARE and the laboratory uses its normal tube labels. Lab Connect fetches requests, routes eligible work and returns results to CARE for verification. A routine tube requires no action in the Lab Connect console.

[Watch the Django console walkthrough (35 seconds)](../evidence/django-console-walkthrough.mp4)

## Prepare the facility

1. In CARE, check that each orderable activity is active, has classification `laboratory` and kind `service_request`, and lists the observations the laboratory expects. Check its specimen requirements and each observation's clinical code, permitted unit, value type and method. These definitions are shared with the staff who order and review the test. Make catalog corrections in CARE.
2. Connect Lab Connect to that CARE facility. Give the integration account the grants listed in the installation guide, including access to the lab's order locations. Select the locations where CARE places the service requests. A deployment can also discover requests for specified encounters. Keep the web service, background worker and local gateway running. [Standalone deployment](standalone.md)
3. Give local staff the roles their tasks require. A facility manager (`manage`) enrols the gateway and binds the device. A technician (`review`) records the test receipt. A laboratory approver (`approve`) approves the activity selection, assay mappings and activation. A person can hold several roles. Clinical reviewers use their own CARE accounts to verify reports. [Operator console](frontend.md)

Set the laboratory location on the CARE Activity Definition so the CARE order form can preselect it. For location-based polling, the submitted Service Request itself must carry that location. Other ordering clients should include the location when placing the request. The guided installer checks that the integration account can read requests for each selected location.

## Connect and approve each machine

1. Open **Settings** and select **Add an analyzer**. Steps 1 and 2 choose the lab PC, the exact model, the workflow and the connection. For Ethernet, enter the port to listen on and the analyzer's address. For serial, enter the dedicated device port. Select barcode query, order delivery or results-only according to the instrument's supported host mode. [Gateway installation](edge-agent.md) · [Profile capabilities](profiles.md)
2. In step 3, **Check test names and units**, find and tick the CARE tests this analyzer performs, then select **Next: match tests**. Compare each CARE result to the proposed analyzer test. Check the specimen, code, method and unit, especially when two tests have similar names or share a unit. Proposals come from an earlier approved match or supported LOINC coding. A choice that is not the usual one for that CARE test is marked **Check this match**; it is saved only after you tick the box that says it is right, and steps 4 and 5 keep showing it. Tick **Ignore** for analyzer tests the lab does not report.
3. **Save tests** records the selection and matches together. A query or push analyzer needs approved order and result matches. A results-only analyzer needs result matches. If the page reports a conflict, an unsupported unit or an incompatible specimen, correct the choice or the CARE catalog and save again. If another approver changed this analyzer, reopen the step to review the latest saved selection.
4. In step 4, **Send a test sample**, run a labelled test tube. Choose the result it sent, scan the tube, confirm the connection and select **Check this sample**. Compare the codes, units and values with the analyzer's printout. This establishes which physical instrument sent the test.
5. In step 5, attach the signed sign-off sheet and select **Go live**. The two supplied reference profiles are qualified with synthetic devices. A physical deployment requires evidence for the exact model, firmware, host mode and directions in use. Check the first complete order and preliminary report against the source instrument. Repeat the setup for each analyzer. [Physical bench sign-off](bench-signoff.md)

A CARE activity can be assigned to one machine at a time in this installation. A machine can perform several activities. Two machines can process different activities that share observations, such as different CBC panels. Pausing a machine reserves its activities. To move an activity, check outstanding work, remove it from the former machine's saved selection, then approve it on the new machine. Work already presented to an analyzer may need reconciliation.

## What CARE supplies

| CARE record | How Lab Connect uses it |
| --- | --- |
| ActivityDefinition | The facility's orderable test or panel. Setup records the selected definition's identity and requirements for this device. An identically named activity does not inherit its approvals. |
| SpecimenDefinition | The activity's catalog entry for the material to collect. Lab Connect verifies the declared specimen code and coding system against the actual tube, including the definition ID when the tube supplies one. If CARE lists no specimen requirement, the machine profile supplies its qualified specimen type. A missing or retired referenced definition needs correction in CARE. |
| ObservationDefinition | Each required clinical reading, its coding, method, permitted value type and unit. Active facility number (quantity, decimal, integer) and text (string, text) observations map to the machine's assay code; `standalone/result_types.py` says which results post and which are held. |
| ServiceRequest | The order for an individual patient and encounter. The worker periodically fetches active requests with intent `order` and reads the current order and linked activity. The order must belong to a configured encounter or list one of the configured order locations. Barcode queries, push and result matching honor this scope. A cancelled, held or do-not-perform request is ineligible. |
| Specimen | The collected tube on that order, with its own ID and exact accession. Automatic work requires an available specimen with a recorded collection or receipt time, the correct type and an unambiguous match. |
| DiagnosticReport | The report attached to that patient's service request. Lab Connect writes eligible readings to a preliminary report and checks the values returned by CARE. An authorized clinician reviews and releases the report in CARE. |

## Run a routine tube

For a typical CBC, the clinician orders the selected activity in CARE. The lab collects the specimen and runs the labelled tube on its assigned analyzer. The worker checks for new or changed CARE orders and, in the standard deployment, waits three seconds between passes. A pass can take longer as the worklist grows. The console’s **Last complete CARE sync** shows when the machine last finished a sweep.

| Machine workflow | At the bench | What runs automatically |
| --- | --- | --- |
| Barcode query | Scan the labelled tube at the analyzer. | The analyzer asks for the exact accession in the bound facility. Lab Connect checks the current authorized CARE order and returns assays approved for this machine. An unknown or ineligible accession returns no work. |
| Order delivery (push) | Run the order received at the analyzer. | The worker discovers the order and queues the assays. The gateway confirms current eligibility before sending them and records the analyzer's reply. |
| Results only | Run the ordered tests using the instrument's normal workflow and send its results with the tube accession. | The gateway captures the result. Lab Connect matches the tube, order and approved observations. This mode sends no orders to the analyzer. |

For example, a reference CBC measuring `HGB` on its EDTA specimen can map to haemoglobin (LOINC `718-7`) in `g/dL`. A chemistry machine selected for serum glucose can map `GLU` to LOINC `2345-7` in `mg/dL`. The gateway's acknowledgement confirms local receipt. The linked CARE report shows when the clinical write has succeeded. [Reference profiles](profiles.md)

In CARE, open the service request and its **Preliminary** diagnostic report. Verify the patient, tube, ordered tests, values, units and interpretation against the laboratory's review procedure. Use CARE's normal approval controls to sign and release the report. A clinician can also reach the same record through **View CARE report** in the Lab Connect worklist. [Clinical review](frontend.md)

For sites consuming the CARE API, use `DiagnosticReport.status` to determine whether a clinician has released the report. This CARE version stores each posted observation with `status=final` even while the enclosing report is preliminary. [CARE write and review behavior](standalone.md#order-freshness-and-result-recovery)

## Intervene when work is held

**Bench overview** shows machine readiness, the last complete CARE sync and items needing attention. Use **Worklist** to inspect a tube's assigned assays and delivery history. Use **Result provenance** to compare the source values, timestamps, flags and mapping history with the CARE record.

| What you see | What to do |
| --- | --- |
| A collected tube has no work | Check the order's activity, status and location in CARE, the exact accession and collection state, then the selected machine and its mode. Use **Tube lookup and routing** when an alias, a shared tube or a choice between eligible benches needs explicit approval. |
| A definition changed or a selected activity was removed | In **Settings**, open the analyzer's step 3, review the current specimen, observations and matches, and save the intended selection. Removing all activities withholds new automatic work on this machine. |
| A gateway or CARE is unavailable | Check the gateway connection, worker and service account scope. The gateway can continue buffering received results and forwards them after reconnection. A barcode query requiring CARE returns unavailable while the connection is down. |
| A sent order has an uncertain outcome | Check the instrument's worklist, run log or printout. Document whether the tests ran. Authorize a separate rerun only if the evidence and laboratory procedure support it. |
| A result conflicts with an existing value or signed report | Open **Clinical review**, compare the held analyte, existing CARE value and original instrument evidence, and follow the lab's amendment procedure. Controls and calibrators stay out of patient reports. |

**Approved matches** in **Settings** shows order and result matches with their earlier versions. Use step 3 of the analyzer to change one. [Clinical integration](clinical-integration.md) · [Operational recovery](standalone-recovery.md)
