# Lab Connect field setup guide

Last updated 2026-12-30. The latest PDF is always at [this link](https://github.com/ohcnetwork/care-lab-connect/blob/main/docs/field-setup-guide.pdf).

## Overview

Lab Connect takes results from a lab analyzer and posts them to CARE as a preliminary diagnostic report. A clinician then reviews and releases the report in CARE. One Windows lab PC runs everything: the Lab Connect server (in Docker), the console at `https://localhost`, and the gateway service that the analyzer connects to.

The analyzer opens the network connection itself. It dials out to the **LIS** (laboratory information system) IP and port set on its own screen; here, Lab Connect is the LIS. The lab PC only listens. Every setup problem so far has been on that one connection: the wrong IP, a VPN, or Wi-Fi.

![Connection layouts: analyzer to CARE](field-setup-result-path.svg)

Some labs run their own middleware between the analyzer and Lab Connect, for example Meril HL7 Middleware, either on the lab PC or on another PC. Without it, the analyzer connects straight to the gateway service.

The steps are the same for every analyzer. What changes by model is in [Supported analyzer models](#supported-analyzer-models), the next chapter.

**Where each console step is covered**

In the console, **Settings** > **Add an analyzer** walks through five steps. This guide covers them in these chapters:

| Console step | Chapter |
| --- | --- |
| 1. Connect the lab PC | [Connect the analyzer](#connect-the-analyzer) |
| 2. Choose the analyzer | [Connect the analyzer](#connect-the-analyzer) |
| 3. Check test names and units | [Link the analyzer to CARE tests](#link-the-analyzer-to-care-tests) |
| 4. Send a test sample | [Check it end to end and go live](#check-it-end-to-end-and-go-live) |
| 5. Go live | [Check it end to end and go live](#check-it-end-to-end-and-go-live) |

### CARE in plain words

You do not need to know CARE well to set up Lab Connect, but these terms come up throughout this guide.

| CARE term | What it means here |
| --- | --- |
| Facility | The hospital or health centre in CARE. One Lab Connect serves one facility. |
| Organisation (Department) | A department or team inside the facility, for example Laboratory. CARE’s facility settings list them under **Departments**. Users and service accounts get their permissions through the departments they belong to. |
| Location | A physical place in the facility, for example Haematology Lab. Each location belongs to a department. |
| Healthcare service | A service the facility offers, for example Laboratory services. It lists the locations where that service is delivered. |
| Specimen definition | A kind of sample, for example whole blood in an EDTA tube. |
| Observation definition | One result a test produces, for example haemoglobin in g/dL. |
| Activity definition | A test that can be ordered, for example CBC: the specimen it needs and the observations it produces. The Lab Connect console calls these CARE tests. |
| Service request | An order for a test, for one patient. |
| Encounter | A patient’s visit or admission. Orders belong to an encounter. |
| Specimen and sample ID | The tube collected for an order, and the ID or barcode on it. Lab Connect matches each analyzer result to its order by this ID. |
| Diagnostic report | The results of an order. Lab Connect posts it as **Preliminary**, and a clinician reviews and releases it in CARE. |
| Service account | A CARE login for software rather than a person. Lab Connect uses one to read orders and post results. |
| Role | A named set of permissions, given to a user or service account within a department. |

### Lab Connect in plain words

| Term | What it means here |
| --- | --- |
| Console | Lab Connect’s web page on the lab PC, at `https://localhost`. All setup after installing is done here. |
| Gateway service | The Windows service `CareLabConnect`. It listens for the analyzer and passes results to the server. The console shows it as **Lab PC**. |
| Worker | The part of the server that looks orders up in CARE and posts results. |
| Profile | What Lab Connect knows about one analyzer model: its messages, tests and units. The console lists profiles as **Analyzer model**. |
| Order locations | The CARE locations whose orders this Lab Connect picks up. |
| Clinical review | The console page where results wait when Lab Connect cannot place them in CARE, with the reason. |
| Console user | A login for the console, separate from CARE. Each has some of four permissions: read, review, approve, manage. |

## Supported analyzer models

Lab Connect only works with analyzer models it has a profile for. Check the site’s analyzer against this table before planning a visit.

| Model, as named in the console | Type | Connects by | Port | Status |
| --- | --- | --- | --- | --- |
| **Athenese-Dx ADX-HEME-340** (firmware V1.3.1.45 T2) | Haematology (CBC), 22 analyzer tests | Network | `2575` | Results checked on a real analyzer. Ready for sites. |
| **Athenese-Dx ALTA ADX-AUTOCHEM-200** (firmware not recorded) | Biochemistry, 27 analyzer tests | Network, through its vendor software | `9540`, set in the vendor software | Draft. Ask engineering to review the first results before going live. |
| **Transasia Erba Mannheim H560** (firmware not recorded) | Haematology (CBC), 24 analyzer tests | Network | `2575`, set on the analyzer | Draft, from the manual only. Ask engineering to review the first results before going live. |
| Any other model |  |  |  | Not supported. Escalate before the visit. |

**Units Lab Connect expects**

Set the analyzer to send these units, and use the same units in CARE’s observation definitions.

| Model | Units |
| --- | --- |
| ADX-HEME-340 | WBC and PLT in `10^9/L`, RBC in `10^12/L`, HGB in `g/dL` |
| ADX-AUTOCHEM-200 | As set in the vendor software, for example glucose, creatinine and urea in `mg/dL` |
| Erba H560 | WBC and PLT in `10^9/L`, RBC in `10^12/L`, HGB in `g/dL` |

**What this means on site**

- **Results only.** For every model, the analyzer sends results and Lab Connect posts them to CARE. Barcode lookup (the analyzer asking for a tube’s orders) and automatic orders are not offered.
- **Firmware.** Write down the analyzer’s firmware version. If it differs from the table, tell engineering before going live.
- **ADX-HEME-340.** The IP on its screen can differ from the IP it connects from. See [Fix the analyzer’s IP](#fix-the-analyzers-ip).
- **ADX-AUTOCHEM-200.** Its vendor software counts as middleware. Use the middleware rows of the [layout table](#point-the-analyzer-at-lab-connect).
- **Two analyzers running the same CARE test.** A CARE test can be linked to only one analyzer. If a site has two analyzers for the same test, for example two CBC analyzers, escalate before the visit.
- **Simulators.** Never choose **OHC Reference CBC** or **OHC Reference Chemistry** in the console. They are for testing, not real analyzers.

## Prerequisites

Sort all of this out before the site visit, in this order. Tick each item off.

### Analyzer and lab

- [ ] The analyzer’s exact model and firmware version, checked against [Supported analyzer models](#supported-analyzer-models). If it is not there, escalate before the visit.
- [ ] Whether the lab runs middleware or vendor software between the analyzer and the LIS, and on which PC.
- [ ] Lab staff who can open the analyzer’s LIS settings.
- [ ] Someone at the lab with authority to approve go-live and sign the sign-off form. They will need a console user with approve permission.
- [ ] A collected sample of a **test patient** in CARE, from the CARE team, for **Send a test copy**. Never a real patient’s sample.

### CARE setup

Lab Connect reads orders from CARE and writes results back, so CARE must be ready before the visit. Everything here is under the facility’s **Settings** in CARE, except creating a role, which is under **Admin**. Work through the checklists in order.

**How an order reaches Lab Connect**

CARE files every order under a location, and Lab Connect only sees orders at locations its service account may read. Four links make that work:

1. **Test to healthcare service.** Each test the analyzer runs (an activity definition, for example CBC) is linked to the lab’s healthcare service, for example Laboratory services.
2. **Healthcare service to lab location.** That healthcare service lists the lab’s location, for example Haematology Lab. When a doctor orders the test, CARE files the order under this location.
3. **Lab location to department.** The lab’s location belongs to the lab’s department, for example Laboratory.
4. **Department to service account.** Lab Connect’s service account is linked to that department, with a role that has the permissions listed below.

If a link is missing, orders never reach Lab Connect, or their results are held with the message that the service account can’t read the sample.

**Lab structure**

- [ ] **Departments**: the lab has a department, for example Laboratory.
- [ ] **Locations**: the lab’s location exists, for example Haematology Lab, and lists the lab’s department under **Departments**.
- [ ] **Healthcare Services**: the lab’s service exists, for example Laboratory services, and lists the lab’s location.

**Tests**

- [ ] **Specimen Definitions**: each test’s specimen exists, for example whole blood.
- [ ] **Observation Definitions**: each result exists at the facility and is active, with **Permitted Data Type** set to **Quantity** and a UCUM unit, for example haemoglobin in g/dL. Use the units in [Units Lab Connect expects](#supported-analyzer-models). A result given in words, not numbers, is **Text** with no unit. Lab Connect cannot match any other type.
- [ ] **Activity Definitions**: each test the analyzer runs, for example CBC, is active, with classification `laboratory`, kind `service_request`, its specimen requirement and its observations. Its **Healthcare Service** is the lab’s service.

**Service account and role**

Do these in order: the account, then its role, then the link between them.

- [ ] **Create the service account.** Make it with **Add Service Account**. That form sets no password, so the CARE admin sets one on the CARE server (`python manage.py changepassword <username>`).
- [ ] **Create its role**, if the instance has none with these permissions: **Admin** > **Roles** > **Add Role**, tick each permission, then select **Create Role**.
    - `can_read_activity_definition`
    - `can_read_specimen_definition`
    - `can_read_observation_definition`
    - `can_read_service_request`
    - `can_read_specimen`
    - `can_view_clinical_data`
    - `can_read_diagnostic_report`
    - `can_write_diagnostic_report`
    - `can_list_facility_locations`
- [ ] **Link the account to the lab’s department with that role.** Under **Departments**, open the lab’s department, open **Service accounts**, select **Link Service Account**, choose the account and the role.
- [ ] **Get the username and password**, handed over in person or through a password manager, never by chat or email. 2-setup checks the account’s permissions and names any that are missing.

### Lab PC

- [ ] A Windows 10 or 11 64-bit PC with an admin account and at least 4 GB of RAM (Docker Desktop’s minimum).
- [ ] Virtualization enabled in the BIOS/UEFI. To check: Task Manager > Performance > CPU shows **Virtualization: Enabled**. 1-prepare also checks this.
- [ ] Internet access, to reach CARE and download the installers.
- [ ] It can stay switched on and signed in to Windows at all times, with no VPN.
- [ ] The site may use Docker Desktop for free: organisations with fewer than 250 staff and under USD 10 million revenue, and education, may. Otherwise the site needs a paid Docker subscription before install.

### Network

- [ ] A wired network cable from the lab PC to the same router or switch as the analyzer. Do not use Wi-Fi.
- [ ] Access to the site router’s admin page, or the site’s IT contact, to reserve the analyzer’s IP and the lab PC’s IP.

### Where to get the release

Engineering builds the setup kit, `LabConnectSetup-lab-pc.zip`, from the `main` branch of [Lab Connect on GitHub](https://github.com/ohcnetwork/care-lab-connect). Ask engineering for it. Do not download from the GitHub releases page: those releases predate the setup kit.

This guide describes version 0.6.0 (24 Dec 2026). Sites installed earlier may run an older version: ask engineering which one a site runs before you go. On the lab PC, this shows the installed version:

```powershell
Get-Content C:\LabConnect\src\deploy\updates\VERSION
```

Before you leave the office, check the kit’s hash matches the one engineering gives you:

```powershell
Get-FileHash .\LabConnectSetup-lab-pc.zip -Algorithm SHA256
```

The kit also contains `LAB-PC-SETUP.md`, written around one analyzer model. Where it disagrees with this guide, follow this guide.

### Collect before the visit

2-setup asks for these, in this order. Have them written down. Nothing shows while you type a password.

| 2-setup asks | What to enter |
| --- | --- |
| CARE API address | The address of CARE, `https://` and the host only, with nothing after it, not even `/api`. For example `https://care.example.org` |
| CARE website address | The address staff open CARE at. Usually the same as the CARE API address |
| CARE service account username and password | From the service account above |
| Select facility by number, then Select order locations by number | The facility, then the lab’s location(s), separated by commas. A list with only one entry is chosen for you. |
| Console username to create | Press Enter for `supervisor`, or a name the lab chooses. Then its password: at least 8 characters, not only numbers, and not like the username. |
| Gateway name | Press Enter for `Lab PC`. It then asks for the console user’s password again. |
| Port the analyzer connects to | Press Enter for `2575`, or enter the model’s port from [Supported analyzer models](#supported-analyzer-models), or the port the middleware sends to |

2-setup also saves the PC’s Windows time zone so the console shows local times. Set the Windows time zone before you run it.

### What to bring

- [ ] The lab PC setup kit, `LabConnectSetup-lab-pc.zip`, on a USB stick, and its SHA256 hash from engineering (see [Where to get the release](#where-to-get-the-release)).
- [ ] A spare network cable and a USB-to-LAN adapter.
- [ ] A blank sign-off form for the analyzer model, from engineering with the kit, and a phone to photograph it once signed.

## Install Lab Connect on the lab PC

Two scripts in the kit do the work: **1-prepare** installs the tools and **2-setup** installs Lab Connect. Both can be run again: finished steps are skipped.

1. **Give the PC a fixed IP.** Reserve its IP for its MAC address in the router. While you are in the router, reserve the analyzer’s IP too (see [Fix the analyzer’s IP](#fix-the-analyzers-ip)). Or set it by hand: Settings > Network & internet > Ethernet > IP assignment > Edit > Manual, copying the gateway and DNS from `ipconfig /all` so the internet keeps working. Write the IP down: the analyzer will point at it.
2. **Turn off every VPN** on this PC (Cloudflare WARP, office VPNs), including any started from other Windows accounts, and keep them off. A VPN silently drops the analyzer’s connection.
3. **Keep the PC awake.** Settings > System > Power: set sleep to Never and turn off hibernate. In Windows Update, set active hours to cover lab hours so it does not restart during a run.
4. Copy the setup ZIP from the USB stick to the Desktop. Right-click it and choose **Extract All**. Open the `LabConnectSetup` folder inside the extracted folder: the one with **1-prepare** and **2-setup**.

    ![The extracted LabConnectSetup folder](field-setup-kit-folder.png)

5. Double-click **1-prepare** and accept the admin prompt. It checks that virtualization is on, then installs WSL, Docker Desktop, Caddy and Python. The Docker download is several hundred MB with no progress bar; Docker’s installer window opens when it finishes. Keep **Use WSL 2** ticked.
6. **When Docker’s installer shows Close and restart, do not select it.** Close that window with the **X** instead. 1-prepare still has Caddy and Python to install.

    ![Docker’s installer: close it with the X, not Close and restart](field-setup-docker-close.png)

7. 1-prepare ends with **Done** and asks **Restart now? (y/n)**. Type `y` and press Enter.

    ![1-prepare finished, run again on a PC that already had the tools](field-setup-prepare-done.png)

8. After the restart, sign in and open **Docker Desktop** once. Select **Skip** on its sign-in screen, and accept its terms if shown. Wait until it stops saying “Starting the Docker Engine”.

    ![Docker Desktop’s first screen: select Skip](field-setup-docker-skip.png)

9. Double-click **2-setup** and answer the prompts from [Collect before the visit](#collect-before-the-visit). It checks the service account’s permissions, sets up the console user, installs the gateway service, the status icon, the daily backup and the `lc` support command, and opens the analyzer’s port in the Windows firewall.
10. 2-setup ends with **SETUP COMPLETE** and opens the console at `https://localhost`. Sign in to check it works. A status icon also appears by the clock (see [Status icon](#status-icon)). If it ends with **FAILED** instead, fix what it names and run it again.
11. In a new admin PowerShell, run `lc status`. It should show the gateway service Running and the containers up (see [Support commands](#support-commands)).

### If double-clicking does nothing

If the window closes at once or nothing happens, open PowerShell as admin in the `LabConnectSetup` folder and run 1-prepare:

```powershell
Get-ChildItem -Recurse | Unblock-File
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\prepare.ps1
```

Restart when it asks, do step 8 of the install steps, then run 2-setup the same way:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

### Opening another port

2-setup opens the firewall only for the port you gave it. For a second analyzer, or middleware listening on its own port, open that port too (admin PowerShell, replacing `6575` with the port):

```powershell
New-NetFirewallRule -DisplayName 'Lab Connect analyzer 6575' -Direction Inbound -Protocol TCP -LocalPort 6575 -Action Allow
```

### What ends up where

| What | Where |
| --- | --- |
| Settings and secrets | `C:\LabConnect\private\labconnect.env` |
| Daily backups | `C:\LabConnect\backups`, at 13:00, kept 14 days |
| Server code | `C:\LabConnect\src` |
| Gateway service | `CareLabConnect` in Windows Services |
| HTTPS service | `caddy` in Windows Services |
| Status icon | `C:\LabConnect\labconnect-tray.exe`, started for every user who signs in |
| Support command | `lc`, from `C:\LabConnect\lc.ps1` (see [Support commands](#support-commands)) |

Docker Desktop starts only when a user signs in to Windows, so the server runs only while the PC is signed in. Tell the lab not to sign out or shut the PC down at night.

### Console users

2-setup creates one console user, by default `supervisor`, with all four permissions. Each step of setup needs one of them:

| Permission | Lets the user |
| --- | --- |
| read | See the console |
| review | Check test samples, send test copies, see Clinical review |
| approve | Save test links, decide held results, go live |
| manage | Add and change analyzers and order locations |

The lab’s approver needs their own user to sign off go-live. To add one (admin PowerShell, replacing `approver` with their name; it asks for their password):

```powershell
$env:LABCONNECT_ENV_FILE='C:\LabConnect\private\labconnect.env'
$dc = @('compose','-p','labconnect','--env-file',$env:LABCONNECT_ENV_FILE,'-f','C:\LabConnect\src\deploy\standalone\compose.yaml')
docker @dc exec web labconnect-server labconnect_operator approver --roles read review approve
```

### Status icon

The CARE logo by the clock (it may be under the **^** arrow) shows whether Lab Connect is running, by the coloured dot on it. It starts when anyone signs in. Hover over it for the reason and how many samples are held in Clinical review. Right-click it for **Open console** or **Quit**. It only reports: it never starts or stops anything.

- **Green**: the gateway service, the console and the worker are running and CARE can be reached. Held samples alone do not change the colour.
- **Amber**: something needs attention: the worker is not running, CARE could not be reached, or an analyzer has sent no results for 30 minutes during lab hours (08:00–18:00 by default).
- **Red**: the gateway service is stopped, or the console is not answering.

To change the lab hours, set `LABCONNECT_LAB_HOURS` in `C:\LabConnect\private\labconnect.env`, for example `LABCONNECT_LAB_HOURS=7,20`, or `0,24` for a lab open all day, or `off` to turn the silence warning off for results-only analyzers. `LABCONNECT_SILENCE_MINUTES` changes the 30 minutes. After changing either, run `docker @dc up -d --force-recreate web worker` (set up `$dc` as in [Support commands](#support-commands)): `lc restart` does not read a changed settings file.

## Connect the analyzer

Fix the analyzer’s IP first, then point it at the lab PC, then add it in the console. Take the port and any notes for the model from [Supported analyzer models](#supported-analyzer-models). Ask lab staff before you touch the analyzer or its network cable: it may be running samples.

### Fix the analyzer’s IP

The IP on an analyzer’s screen is not always the IP it connects from. One analyzer showed `.103` on screen but connected from `.108`, an address the router handed out.

1. In the router’s list of connected devices (often called DHCP clients), find the analyzer by its MAC address. The MAC is usually in the analyzer’s network settings or on a label.
2. Reserve that IP for the analyzer’s MAC address.
3. Unplug the analyzer’s network cable and plug it back in, so it picks up the reserved address.

### Point the analyzer at Lab Connect

On the analyzer’s LIS or host settings, set the LIS IP and port from this table. Then fill in the console with the same layout.

| Layout | Analyzer (or middleware) sends to | Port for 2-setup and the firewall | **Listen on**, in the console | **Analyzer IP address**, in the console |
| --- | --- | --- | --- | --- |
| Direct | lab PC IP : the model’s port | The model’s port | `0.0.0.0:<port>` | The analyzer’s reserved IP |
| Middleware on the lab PC | Analyzer → lab PC IP : the middleware’s port. Middleware → `127.0.0.1:<port>` | The middleware’s port | `127.0.0.1:<port>` | `127.0.0.1` |
| Middleware on another PC | Analyzer → middleware PC. Middleware → lab PC IP : the model’s port | The model’s port | `0.0.0.0:<port>` | The middleware PC’s reserved IP |

`<port>` is the port Lab Connect listens on: the model’s port from [Supported analyzer models](#supported-analyzer-models). For example, Meril HL7 Middleware on the lab PC receives from the analyzer on `6575` and sends to `127.0.0.1:2575`.

Middleware test buttons may send nothing, or send messages Lab Connect rejects. Neither is a fault: only a real result proves the connection. For example, Meril’s test result uses an HL7 version Lab Connect rejects.

If the analyzer’s manual says the LIS must connect to the analyzer instead, escalate before going further.

### Add the analyzer in the console

This is the console’s first two steps, **Connect the lab PC** and **Choose the analyzer**. You need a console user with manage permission.

1. Open **Settings** and select **Add an analyzer**.
2. **Connect the lab PC.** 2-setup already connected it, so this step shows a tick and the console opens on step 2. Select **1. Connect the lab PC** to check it: **Lab PC** should show **Connected**. If it shows **Not responding**, start the gateway service (admin PowerShell: `Start-Service CareLabConnect`) and reload the page.
3. On the same step, under **Order locations**, tick the lab’s CARE locations (for example Haematology Lab) and select **Save and continue**. Lab Connect only picks up orders sent to these locations. They start as the ones given to 2-setup.

    ![The Connect the lab PC step: the lab PC is connected and the order locations are ticked](field-setup-connect-lab-pc.png)

4. **Choose the analyzer.** Pick the **Analyzer model** from [Supported analyzer models](#supported-analyzer-models) and select **Next**. Check it against the name on the analyzer: the model and workflow cannot be changed later. Then fill in:
    - **Analyzer name**: what the lab calls it, for example Haematology 1.
    - **Lab PC**: leave it as it is.
    - **Workflow**: **Results only**, the only workflow supported.
    - **Listen on** and **Analyzer IP address**: from the [layout table](#point-the-analyzer-at-lab-connect). **Listen on** is filled in with the model’s port; another free port is offered if an analyzer on this lab PC already uses it.
    - **Push destination**, shown for some models: leave it empty. It is only for orders sent automatically, which are not supported.
5. Select **Add analyzer**. The console moves on to **Check test names and units**.

![The Choose the analyzer step, filled in for a direct connection](field-setup-choose-analyzer.png)

## Link the analyzer to CARE tests

This is the console’s **Check test names and units** step. It tells Lab Connect which CARE result each analyzer reading belongs to, for example the analyzer’s `HGB` to haemoglobin in `g/dL` in the CARE test CBC. You need a console user with approve permission.

**A CARE test can be linked to only one analyzer.** One analyzer can run several CARE tests.

1. Under **Find CARE tests**, search by name (for example, CBC), tick the tests this analyzer runs, then select **Next: match tests**.
2. In **Match each test**, set **Choose analyzer specimen** if asked; if the analyzer reports only one specimen, it is chosen for you. It is saved for every analyzer of this model at the facility.
3. For each CARE result, check the **Analyzer test** and unit. Take extra care where two tests have similar names or share a unit.
4. For a result this analyzer does not produce (calculated values, or ones from another analyzer), choose **Not from this machine**. Staff then enter that result in CARE by hand.
5. Under **Analyzer tests not matched to CARE**, tick **Ignore** next to each test CARE never orders. **Ignore all N below** ticks every test the analyzer sent in the last 14 days; tests it has not sent yet are under **Not sent so far**. They are then kept in Lab Connect instead of waiting in Clinical review for every sample.
6. Select **Save tests**. If **Fix these before saving** appears, fix each item listed, or ask the CARE team to fix the test in CARE, then save again.

![Matching tests. Haemoglobin is matched; white cell and platelet counts need attention because CARE expects a different unit](field-setup-match-tests.png)

If a warning says *Orders for &lt;test> go to &lt;location>; this Lab Connect watches &lt;other location>*, go back to the **Connect the lab PC** step, tick that location under **Order locations** and select **Save and continue**. Otherwise results for those orders are not picked up.

**Common catches**

- **No matching analyzer test.** The CARE test’s unit or code matches nothing the analyzer sends. Compare the CARE unit with the analyzer’s unit setting before changing anything.
- **Units.** Some analyzers change units with their own settings. For example, the ADX-HEME-340 can send RBC as `10^12/L` or `10^4/uL`. Set it to the unit in [Units Lab Connect expects](#supported-analyzer-models) before matching.
- **Results with several parts,** such as a differential count, may not match on older versions. Escalate if one will not match.

## Check it end to end and go live

The setup is done when one real result appears in CARE as a **Preliminary** report and matches the analyzer’s printout, value for value. These are the console’s last two steps.

### Send a test sample

You need a console user with review permission.

1. **Get one result through.** Use the lab’s next labelled tube for a test ordered in CARE. The analyzer must send the tube’s barcode as the sample ID, so scan or type it on the analyzer when the tube is run. The console refuses a barcode that does not match the sample ID on the result. The lab cannot run samples on demand, so do not ask for an extra one. Write down that tube’s barcode and keep the analyzer’s printout for it. If a result has already arrived, use it.
2. The **Connection** panel shows **Ready on port &lt;port>** once the lab PC is listening. **Analyzer connected** shows only while the analyzer holds the connection; many analyzers connect just to send a result, so **Waiting for the analyzer** between results is normal. **Last message** shows when it last sent something.
3. The result appears on the page when the analyzer sends it; the page checks every 30 seconds. Under **Result received**, choose it.
4. Scan or type the tube’s barcode in **Sample barcode**, tick **I ran this sample on &lt;analyzer>**, then select **Check this sample**.
5. Compare each value and unit under **Results from the test sample** with the printout. Every test should say it is matched to CARE. Then select **Continue**.
6. In CARE, open the patient’s order for that tube and its **Preliminary** report. Every matched result should be there. If some are missing, reload the page with **Ctrl+F5** before you investigate.

If the panel shows **Refused a connection from** another address, the analyzer is sending from a different IP than the one entered. If you just sent a result from this analyzer, select **Use &lt;that IP>**, then reserve that IP in the router so it does not change. To change the port or IP later, use **Change port or analyzer address** on the same panel.

![The analyzer sent from a different IP than the one entered](field-setup-refused-connection.png)

![Checking the test sample: the result is chosen, the tube’s barcode entered and the box ticked](field-setup-check-sample.png)

**Send a test copy** checks the path into CARE again without a new sample. Choose a result Lab Connect has already received, and enter the sample ID of the **test patient** sample from the CARE team. Lab Connect posts the same values, without patient details, to that sample’s orders, and they show in CARE within a minute. This is a real post to CARE, before or after go-live, so **never enter a real patient’s sample ID**.

### Go live

You need the approver’s own console user, with approve permission.

1. Fill in the paper sign-off form: analyzer and site, the test sample, each result on the printout against CARE. The lab’s approver signs it.
2. The approver signs in to the console. **Signed off by** is the signed-in user and today’s date.
3. Under **Signed sign-off sheet (photo or PDF)**, upload a photo or PDF of the signed form.
4. Lab Connect fills in the bench record from the test sample. If **slowest reply time (milliseconds)** is asked for, the lab PC measures it from the analyzer’s next result: wait for the lab’s next ordered tube on this analyzer, then reload the page. Do not ask the lab to run an extra sample. If the hint says to copy it from the sign-off sheet and it is not there, escalate. If **fingerprint of the signed test record** is asked for, escalate rather than guess.
5. If a warning lists tests with no CARE match, go back to **Check test names and units** and match or ignore them; otherwise they wait in Clinical review for every sample.
6. Tick the box confirming the results were checked against the printout, then select **Go live**.

![The Go live step, signed in as the approver](field-setup-go-live.png)

After go-live, a routine tube needs no action in Lab Connect. The lab runs it as usual, the result goes to CARE as **Preliminary**, and a clinician releases it there. **Bench overview** shows the analyzer as **Live**, when the lab PC was last seen and any problems to fix.

![Bench overview after go-live](field-setup-bench-overview.png)

## Troubleshooting

When no result arrives, check the network connection first: it is the cause far more often than the software. **Do not use a new sample to debug.** Work from results Lab Connect has already received, and use **Send a test copy** to re-check the path into CARE.

### The analyzer does not connect

| What you see | Likely cause | What to do |
| --- | --- | --- |
| **Waiting for the analyzer** never changes | A VPN on the lab PC, Wi-Fi between the PC and the router, the wrong LIS IP or port on the analyzer, or the port closed in the firewall | Check in this order: disconnect every VPN, including ones in other Windows accounts. Use a cable or a USB-to-LAN adapter to the same router as the analyzer. Check the analyzer against the [layout table](#point-the-analyzer-at-lab-connect). Check the port is open (see [Opening another port](#opening-another-port)). |
| **Refused a connection from** another IP | The analyzer sends from a different address than its screen shows | Select **Use &lt;that IP>**, then reserve that IP in the router. |
| **Port blocked** | Another program, often the vendor’s own LIS software, uses the port | Close that program, or choose a free port under **Change port or analyzer address** and set the same port on the analyzer. |
| **Lab PC** shows **Not responding** | The gateway service is stopped | Admin PowerShell: `Start-Service CareLabConnect`, then `lc status`. `lc logs gateway` shows when it stopped or crashed. |

### Install and running

| What you see | Likely cause | What to do |
| --- | --- | --- |
| 1-prepare stops: *Virtualization is off* | Virtualization is disabled in the BIOS/UEFI | Restart into the BIOS/UEFI, enable Intel VT-x or AMD SVM (often under CPU or Advanced), then run 1-prepare again. |
| Docker stuck on “Starting the Docker Engine” | Virtualization off, or WSL out of date | Check Task Manager > Performance > CPU shows **Virtualization: Enabled**. Then run `wsl --update` and `wsl --shutdown` as admin, and restart Docker Desktop. If still stuck, escalate. Do not use Docker’s **Clean / Purge data**: it can delete Lab Connect’s database. |
| 2-setup stops with an error | A missing permission or a wrong URL | Fix what it names and run it again. Finished steps are skipped. |
| Nothing works after a power cut or restart | Nobody signed in, so Docker has not started | Sign in, wait for Docker Desktop to start, then run `lc status`. Also check `Get-Service caddy` shows Running. |
| Status icon is amber | The worker stopped, CARE not reached, or an analyzer silent for 30 minutes in lab hours | Hover over the icon for the reason. Run `lc status`. If the worker is not running, `lc restart worker`; check `lc logs worker` for why. For a silent analyzer, see [The analyzer does not connect](#the-analyzer-does-not-connect). |
| Status icon is red | The gateway service is stopped, or the console is not answering | Check Docker Desktop is running, then `lc restart all`. `lc logs web` shows why the console stopped. |
| CARE refused the service account’s username or password | The password was changed in CARE, or is wrong on the lab PC | In `C:\LabConnect\private\labconnect.env`, fix `CARE_SERVICE_PASSWORD` (or `CARE_SERVICE_USERNAME`), then restart Lab Connect: `docker @dc up -d --force-recreate web worker` (set up `$dc` as in [Support commands](#support-commands)). |

### Matching tests

| What you see | Likely cause | What to do |
| --- | --- | --- |
| *An active facility definition is required: a quantity with a UCUM unit, or text with no unit* | The CARE observation definition is inactive, or of the wrong type | Ask the CARE team to set it active, with **Permitted Data Type** Quantity and a UCUM unit (or Text with no unit for a word result). |
| **No matching analyzer test** | The unit or code differs between CARE and the analyzer | Compare the analyzer’s unit setting with the CARE unit. Ask the CARE team if the CARE test is wrong. |
| Orders for a test go to a location this Lab Connect does not watch | That order location is not ticked | In the **Connect the lab PC** step, tick it under **Order locations** and select **Save and continue**. |

### Results do not reach CARE

Start at **Problems to fix** on the Bench overview: each line says what is wrong and what to do. Held results wait in **Clinical review**. Open it, find the sample ID and select **Review tests**: held tests are grouped under the reason. Find the reason below, fix the cause, then select **Retry this sample now**. **Dismiss** means the value is never sent: use it only after entering the value in CARE by hand, or deciding it is not needed.

| What you see | Likely cause | What to do |
| --- | --- | --- |
| CARE has no specimen with this sample ID | The tube was not collected in CARE yet, or its ID was mistyped | Check the tube’s ID and that it was collected in CARE. Lab Connect looks the tube up again for a day, so a late collection still goes through. |
| The sample is in CARE but the Lab Connect service account can’t read it | The order’s location is not under the lab’s department | Ask the CARE team to add the lab’s department to the patient’s encounter, or to put the order’s location under the lab’s department. |
| The sample ID is on more than one specimen or patient visit | The same sample ID was used twice in CARE | Give each tube its own sample ID in CARE. |
| Clinical review fills with tests CARE never orders | The analyzer sends extra tests, for example calculated values | In **Check test names and units**, tick them under **Analyzer tests not matched to CARE**, then select **Save tests**. |
| Only some results appear in CARE | The page was not reloaded, or a test is not matched | Reload with **Ctrl+F5**. Then check the test in **Check test names and units**. |

### Support commands

2-setup installs `lc`, a support command for the lab PC. Open PowerShell with **Run as administrator** and run `lc status` first. `lc` finds the settings file and Docker project itself.

| Command | What it does |
| --- | --- |
| `lc status` | Gateway service, containers, when the gateway last checked in, the newest result per analyzer, and how many samples are held. No patient data. |
| `lc logs [web\|worker\|gateway] [minutes]` | Logs for the last 30 minutes, or the number given. With no name: web and worker. `gateway` shows the service’s starts, stops and crashes from Windows; the gateway keeps no log file. |
| `lc ps` | The Docker containers. |
| `lc restart web\|worker\|all` | Restart one container, or web, worker and the gateway service. |
| `lc shell` | Django shell in the worker, for engineering. |

`lc` works in any PowerShell window opened after 2-setup. In a window opened before that, run `C:\LabConnect\bin\lc.cmd status`.

To check that Lab Connect is listening, and whether the analyzer is connected, use the analyzer’s port:

```powershell
netstat -an | findstr 2575
```

A `LISTENING` line on the port (`0.0.0.0` or `127.0.0.1`) means Lab Connect is ready. An `ESTABLISHED` line means the analyzer, or the middleware, is connected.

A few steps in this guide call Docker directly. They use `$dc`, set up like this in an admin PowerShell:

```powershell
$env:LABCONNECT_ENV_FILE='C:\LabConnect\private\labconnect.env'
$dc = @('compose','-p','labconnect','--env-file',$env:LABCONNECT_ENV_FILE,'-f','C:\LabConnect\src\deploy\standalone\compose.yaml')
```

## Handover, updates and escalation

### Before you leave the site

- [ ] The sign-off form is signed by the lab’s approver, and a copy is kept in the lab’s controlled records.
- [ ] `C:\LabConnect\private\labconnect.env` is copied off the PC to where engineering keeps site secrets. It holds passwords: never send it by chat or email.
- [ ] Lab staff know to keep the PC signed in to Windows and VPNs off, and not to change the analyzer’s LIS settings.
- [ ] Lab staff know where to see results: the **Preliminary** report in CARE, released there by a clinician.
- [ ] Lab staff know to copy `C:\LabConnect\backups` off the PC regularly.
- [ ] The site record is written down and given to engineering: analyzer model and firmware, analyzer IP, lab PC IP, port, layout (direct or through middleware), order locations and console usernames.

### Updating Lab Connect

Engineering sends each update as a package with its own `UPDATE.md`. Follow it, with these rules:

1. Do it between sample runs: results stop for about 15 minutes.
2. Back up the database first. Never skip this: 0.6.0 changes the database.
3. Follow `UPDATE.md` for the rest: replace `C:\LabConnect\src`, rebuild, and replace the gateway `labconnect-agent.exe` if it changed. It also has the steps to roll back.
4. If `UPDATE.md` asks you to run one sample, do not. Wait for the lab’s next routine tube, or use **Send a test copy**.

**After updating to 0.6.0**

Open **Settings** and the analyzer. In the **Connect the lab PC** step, confirm the lab’s **Order locations**. In **Check test names and units**, ignore unused analyzer tests.

### Escalate to engineering

- The analyzer model or workflow needs changing after the analyzer was added.
- A CARE test that cannot be matched after the CARE team has checked it.
- **Go live** has an empty slowest reply time or fingerprint, or is not offered for the model.
- Docker will not start after the steps in [Troubleshooting](#troubleshooting).
- Any error from 2-setup or the update steps that the message does not explain.

**When you escalate, send:**

- The site and the analyzer model and firmware.
- What you did, what you expected, and what you saw, with the exact message.
- A screenshot of the console page.
- The output of `lc status` and `lc logs`.
- The sample ID, if a result is involved. Never send patient names.

Engineering contact for escalations: to be confirmed.

### Known limits of the current version

- One facility per installation.
- Only the models in [Supported analyzer models](#supported-analyzer-models) are supported, and only with **Results only**. Do not promise barcode lookup or automatic orders.
- A CARE test can be linked to only one analyzer.
