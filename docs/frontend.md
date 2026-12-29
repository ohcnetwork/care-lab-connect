# Lab Connect operator console

Open the Lab Connect address supplied by your laboratory and sign in with your local operator account. In the synthetic lab the address is `http://127.0.0.1:3000`. Lab Connect handles setup, instrument delivery and exceptions. Clinicians place orders and verify preliminary reports on the separate CARE website. Each site has its own sign-in. [Watch the console walkthrough (35 seconds)](../evidence/django-console-walkthrough.mp4)

## At the bench

| Task | Where to go |
| --- | --- |
| Check whether the lab is ready to receive work | **Bench overview** shows device readiness, gateway connections, exceptions and recent receipts. |
| Connect an analyzer and check a test sample | In **Settings**, select **Add an analyzer** and follow its five steps. Opening an analyzer later returns to the same steps. |
| Choose the CARE tests an analyzer performs | In **Settings**, open the analyzer and go to step 3. Compare required specimens and observations with the analyzer's test codes, methods and units before saving. |
| Check what an instrument received or reported | Open **Worklist** and find the accession. Inspect delivery history and result provenance. Use the CARE order or report link to open the native clinical record. |
| Resolve an ambiguous tube or bench | Open **Tube lookup and routing** in **Worklist** to approve a short alias, associate another order from the encounter or record the eligible bench and specimen for an assay. |
| Decide a held result | Open **Clinical review** to compare the original instrument evidence, the proposed reading and the existing CARE record. Record the disposition and reason. Signed reports follow the laboratory’s amendment procedure. |
| Inspect a test's match history | **Settings**, under **Approved matches**, shows order and result matches with earlier versions. |
| Pause an analyzer, or reconnect a lab PC | Open the analyzer in **Settings** and select **Pause analyzer**. **Settings** also lists lab PC connections and holds for a whole model. |

If a delivery may have reached an instrument, check its worklist or run log before recording the outcome. A rerun requires a separate decision and reason. A facility manager can pause a device or a profile during downtime. [Configure a machine once](configure-once.md) · [Clinical decisions](clinical-integration.md) · [Physical qualification](bench-signoff.md)

## Django pages and permissions

Django renders the sign-in, navigation, tables and forms. All four sections work with JavaScript disabled. The bench overview refreshes every 30 seconds. Setup and review pages update when you navigate or reload, so you can finish a form at your own pace. Displayed times use the lab's time zone (`LABCONNECT_TIME_ZONE`) and show its abbreviation, for example 14:05 IST. You can bookmark a section directly, for example `/facilities/<CARE facility UUID>?tab=worklist`.

The browser sends a host-only session cookie with requests to Lab Connect. HTML forms carry a CSRF token. The server checks the operator’s facility and role before displaying protected information or applying a decision. The same role and approval rules govern the JSON API. Clinical links open the configured `CARE_WEB_URL` where CARE checks the staff member’s own session. The Lab Connect server holds the separate credentials used by its integration worker. [Operator grants and API](standalone-contract.md)

## Styles and packaging

The Python package includes the page templates, styles and visual assets. The local styles use the pinned OHC Care UI colors and theme, with native HTML links, buttons, selects and form fields. Layout and spacing are defined in the console stylesheet. The Figtree font and the Lucide menu icons match CARE and are served locally with the other assets. Installing the standalone console requires no Node, npm, JavaScript application bundle or frontend build. [Pinned Care UI theme](https://github.com/ohcnetwork/careui/blob/f06d245b42dd5c58839dfeb0f2def2e7e40715a0/src/index.css) · [Theme tokens](../standalone/static/standalone/care-tokens.css) · [Console styles](../standalone/static/standalone/console.css) · [Asset notices](../standalone/static/standalone/THIRD_PARTY_NOTICES.txt)

The synthetic acceptance lab also runs the separate, unmodified stock CARE website. Building that website from its pinned source uses its own Node toolchain. The stock CARE site owns label printing, report status, the clinical review and release controls. [Pinned CARE website](https://github.com/ohcnetwork/care_fe/tree/ce84840af1d125808d0f202285c530648d00da0b) · [Run the synthetic lab](demo.md)
