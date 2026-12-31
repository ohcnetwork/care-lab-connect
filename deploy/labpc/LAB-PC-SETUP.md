# Lab Connect on one Windows lab PC

Everything runs on this PC: the server (in Docker), local HTTPS at `https://localhost`, and the gateway that talks to the analyzer.

## Collect these first

Setup stops half-way without them, so ask before you begin.

| Ask | For |
| --- | --- |
| **CARE administrator** | The CARE API address and the CARE website address (for example `https://care.example.org`, nothing after the name). The username and password of a **service account** (they need the next section). Which facility and which lab locations the orders come from. A collected test sample in CARE. |
| **IT person** | A Windows account with administrator rights on this PC. A fixed IP address for this PC that the analyzer can reach. |
| **Analyzer engineer** | Where the analyzer's LIS (host) settings are, and its IP address. |

This PC needs Windows 10 or 11 (64-bit), internet access, and virtualization turned on in the BIOS.

To set the fixed IP: Settings > Network & internet > Ethernet > IP assignment > Edit > Manual. Copy the current gateway and DNS from `ipconfig /all` so internet keeps working.

For the CARE administrator: CARE must run a recent `develop` build. CARE 3.0.x has no lab APIs and will not work. Docker Desktop is free only for small organisations (under 250 staff and under USD 10M revenue), education and personal use; check this applies before installing.

## CARE service account (for the CARE administrator)

1. In CARE, open the facility organization > **Service Accounts** > **Add Service Account**. This form sets no password: a CARE admin sets one with `python manage.py changepassword <username>` on the CARE server (or creates the account with `POST /api/v1/users/`, `is_service_account: true` and a `password`).
2. **Service Accounts** > **Link Service Account**: assign a facility role with `can_read_activity_definition`, `can_read_specimen_definition`, `can_read_observation_definition`, `can_read_service_request`, `can_read_specimen`, `can_view_clinical_data`, `can_read_diagnostic_report`, `can_write_diagnostic_report`, `can_list_facility_locations`.

2-setup checks these grants and names any that are missing.

## Install

1. Right-click this ZIP > **Extract All**, then open the `LabConnectSetup` folder inside the extracted folder (the one with **1-prepare** and **2-setup**).
2. Double-click **1-prepare**. Accept the admin prompt. It installs WSL, Docker Desktop, Caddy and Python, skipping any already installed. The Docker download is several hundred MB with no progress shown; its installer window opens when it finishes. When that window shows **Close and restart**, close it with the **X** instead: 1-prepare still has to install Caddy and Python, and asks to restart at the end.
3. After the restart, sign in and open **Docker Desktop** once. Click **Skip** on its sign-in screen (and accept its terms if shown). Wait until it no longer says "Starting the Docker Engine".
4. Double-click **2-setup**. Answer the prompts:
   - CARE API address, CARE website address, service account, facility and order locations.
   - A username and password for signing in to Lab Connect (default `supervisor`). At least 8 characters, not only numbers. Nothing shows while you type a password.
   - A name for this PC, then the same Lab Connect password again.
   - The port the analyzer connects to. Press Enter for `2575`. For a second analyzer, run 2-setup again and enter its port.
5. Lab Connect opens at `https://localhost`. Sign in with the username and password you chose.

2-setup also saves this PC's Windows time zone, converted by Windows to a name like `Asia/Kolkata` (Windows may write the older `Asia/Calcutta`; both work), as `LABCONNECT_TIME_ZONE` so the console shows local time. Set the Windows time zone before running it. If Windows cannot convert it, 2-setup stops and asks you to add that line to `labconnect.env` yourself. To change it later, edit that line and run 2-setup again.

If 2-setup fails, fix the reported problem and run it again. Finished steps are skipped.

If double-clicking does nothing or closes at once, run the scripts from an admin PowerShell in this folder:

```powershell
Get-ChildItem -Recurse | Unblock-File
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\prepare.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

## If Docker is stuck on "Starting the Docker Engine"

1. Task Manager > Performance > CPU must show **Virtualization: Enabled**. If not, enable Intel VT-x / AMD SVM in the BIOS.
2. Admin PowerShell: `wsl --update`, then `wsl --shutdown`. Quit Docker Desktop from the tray and open it again. `wsl -l -v` should show `docker-desktop` Running, version 2.
3. Docker Desktop > bug icon (Troubleshoot) > **Clean / Purge data**.
4. Turn off any VPN, proxy or strict antivirus while it starts.
5. Still stuck: `Get-Content "$env:LOCALAPPDATA\Docker\log\host\com.docker.backend.exe.log" -Tail 40` shows why.

## Add the analyzer

In Lab Connect, press **Settings**, then **Add an analyzer**. There are five steps. You can stop and come back: Settings shows the next one.

1. **Connect the lab PC.** 2-setup already did this.
2. **Choose the analyzer.** Pick the model, press **Next**, and fill in the name and the analyzer's IP address. Leave **Listen on** as it is unless its port differs from the one you gave 2-setup. The model and workflow can't be changed later. If the analyzer company's program on this PC passes the results on, also enter its full path in **Analyzer company's program**: find its `.exe` in File Explorer, hold **Shift**, right-click it and choose **Copy as path** (a desktop shortcut ends in `.lnk` and is refused). Lab Connect then warns you when that program is closed. It only looks; it never opens or closes the program. Leave it empty if there is no such program, or if it runs on another PC.
3. **Check test names and units.** Tick the CARE tests this analyzer runs and match each one to the name the analyzer uses. If a match is marked **Check this match**, look at it again before you tick the box to accept it: a wrong match puts one test's value under another test in CARE. Tick **Ignore** for tests the lab does not report.
4. **Send a test sample.** On the analyzer, set the LIS address to this PC's IP address and the LIS port to the one in the first line of this step. Run one sample. Nothing goes to CARE unless you press **Send a test copy**. If the page says it refused a connection right after you sent the result, press **Use** next to that address.
5. **Go live.** Compare the results with the analyzer's printout, attach the signed sign-off sheet (photo or PDF) and press **Go live**. From then on results go to CARE by themselves.

Keep VPNs off on this PC. They break the analyzer connection.

## If results are not reaching CARE

1. Open Lab Connect and look at **Problems to fix** on the Bench overview. Each line says what is wrong and what to do.
2. Results on hold are under **Clinical review**, with the reason for each sample. Do what the reason says, then press **Retry this sample now**. If one sample ID is on more than one patient visit, fix the IDs in CARE and mark the problem as done on the Bench overview first. **Dismiss** means the value is never sent, so use it only after entering the value in CARE by hand or deciding it is not needed.
3. Nothing listed there, and nothing new under **Recent messages from analyzers**? The analyzer is not reaching this PC. Check that it is on, its network cable is in, and its LIS settings have not changed.
4. If Lab Connect does not open, restart this PC, sign in to Windows and wait 10 minutes.

Results that reached Lab Connect are kept and sent when the cause is fixed. Results the analyzer could not deliver are not: send them again from the analyzer's stored results. The sample does not need a second run.

If a patient can't wait, enter the value in CARE by hand.

## Status icon

The CARE logo by the clock (it may be under the **^** arrow) shows whether Lab Connect is running, by the coloured dot on it. It starts when anyone signs in. Hover over it for the reason and how many samples are held in Clinical review:

- **Green**: the gateway service, the console and the worker are running and CARE can be reached. Held samples alone do not change the colour.
- **Amber**: something needs attention: the worker is not running, CARE could not be reached, the analyzer company's program is closed (only if you entered its path), or an analyzer has sent no results for 30 minutes (open Lab Connect to see what to check). For the last one, an analyzer that takes a worklist needs collected work waiting for it. For a results-only analyzer it applies only during lab hours, 08:00–18:00 local time by default. To change the hours, set `LABCONNECT_LAB_HOURS` in the private environment file to two local hours, for example `LABCONNECT_LAB_HOURS=7,20`; set it to `0,24` for a lab that is open all day, or `off` to turn this warning off for results-only analyzers. `LABCONNECT_SILENCE_MINUTES` changes the 30 minutes. Restart Lab Connect after changing either.
- **Red**: the gateway service is stopped or the console is not answering.

Right-click it for **Open console** or **Quit**. It only reports; it never starts or stops anything.

## Support commands

Open PowerShell with **Run as administrator** and use `lc`. It finds the settings file and Docker project itself; nothing needs setting first.

| Command | What it does |
| --- | --- |
| `lc status` | Gateway service, containers, gateway check-in, newest result per analyzer, samples held. No patient data. |
| `lc logs [web\|worker\|gateway] [minutes]` | Logs for the last 30 minutes (or the number given). No name: web and worker. `gateway` shows the service's starts, stops and crashes from Windows; the gateway keeps no log file. |
| `lc ps` | The Docker containers. |
| `lc restart web\|worker\|all` | Restart one container, or web, worker and the gateway service. |
| `lc shell` | Django shell in the worker. Also takes a script: `Get-Content check.py \| lc shell`. |

`lc` works after 2-setup in any new window. In a window opened before that, run `C:\LabConnect\bin\lc.cmd status`. Running `C:\LabConnect\lc.ps1` directly needs `powershell -ExecutionPolicy Bypass -File C:\LabConnect\lc.ps1 status`, because Windows blocks scripts by default.

## Where things are

| What | Where |
| --- | --- |
| Settings and secrets | `C:\LabConnect\private\labconnect.env` (copy it somewhere safe) |
| Daily backups | `C:\LabConnect\backups` (13:00, kept 14 days; copy them off the PC) |
| Server code | `C:\LabConnect\src` |
| Gateway service | `CareLabConnect` in Services |
| HTTPS service | `caddy` in Services |
| Status icon | `C:\LabConnect\labconnect-tray.exe` |
| Support command | `C:\LabConnect\lc.ps1` (`lc` runs it via `C:\LabConnect\bin\lc.cmd`) |

## Keep in mind

- Docker Desktop starts at sign-in. The PC must stay signed in for the server to run.
- Server updates are manual: replace `C:\LabConnect\src` with the new release, then run 2-setup from the new release's setup bundle.
