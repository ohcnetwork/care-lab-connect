# Lab Connect on one Windows lab PC

Everything runs on this PC: the server (in Docker), local HTTPS at `https://localhost`, and the gateway that talks to the analyzer.

## Before you start

- Windows 10/11 64-bit, admin account, virtualization enabled in BIOS, internet access.
- A static IP on this PC (Settings > Network & internet > Ethernet > IP assignment > Edit > Manual). Use the LIS IP set on the analyzer, and copy the current gateway and DNS from `ipconfig /all` so internet keeps working.
- A CARE instance on a recent `develop` build. CARE 3.0.x has no lab APIs and will not work.
- CARE API URL and CARE website URL: scheme and host only, no `/api`.
- A CARE **service account** (see below).
- Docker Desktop is free only for small organisations (under 250 staff and under USD 10M revenue), education and personal use. Check this applies before installing.

## CARE service account

1. In CARE, open the facility organization > **Service Accounts** > **Add Service Account**. This form sets no password: a CARE admin sets one with `python manage.py changepassword <username>` on the CARE server (or creates the account with `POST /api/v1/users/`, `is_service_account: true` and a `password`).
2. **Service Accounts** > **Link Service Account**: assign a facility role with `can_read_activity_definition`, `can_read_specimen_definition`, `can_read_observation_definition`, `can_read_service_request`, `can_read_specimen`, `can_view_clinical_data`, `can_read_diagnostic_report`, `can_write_diagnostic_report`, `can_list_facility_locations`.

2-setup checks these grants and names any that are missing.

## Install

1. Right-click this ZIP > **Extract All**, then open the `LabConnectSetup` folder inside the extracted folder (the one with **1-prepare** and **2-setup**).
2. Double-click **1-prepare**. Accept the admin prompt. It installs WSL, Docker Desktop, Caddy and Python, skipping any already installed. The Docker download is several hundred MB with no progress shown; its installer window opens when it finishes. When that window shows **Close and restart**, close it with the **X** instead: 1-prepare still has to install Caddy and Python, and asks to restart at the end.
3. After the restart, sign in and open **Docker Desktop** once. Click **Skip** on its sign-in screen (and accept its terms if shown). Wait until it no longer says "Starting the Docker Engine".
4. Double-click **2-setup**. Answer the prompts:
   - Public Lab Connect URL: exactly `https://localhost` (not the CARE URL)
   - CARE API URL, CARE website URL, service account, facility and order locations.
   - A console username and password (default `supervisor`).
   - Gateway name, then the console password again.
   - The analyzer port (ADX-340: `2575`).
5. The console opens at `https://localhost`.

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

## Add the analyzer (in the console)

1. Open the gateway and add a machine with profile `adx-heme-340-v1`.
2. Listen on `0.0.0.0:2575`. Leave push off.
3. Peer IP: the address the analyzer **connects from**, which is not always the IP on its screen. If unsure, leave a placeholder, send one result, and read the rejected IP from the console's issue list.
4. Choose the CARE activities for the machine and approve the mappings.
5. Keep VPNs off on this PC. They break the analyzer connection.

## Status icon

The CARE logo by the clock (it may be under the **^** arrow) shows whether Lab Connect is running, by the coloured dot on it. It starts when anyone signs in. Hover over it for the reason and how many samples are held in Clinical review:

- **Green**: the gateway service, the console and the worker are running and CARE can be reached. Held samples alone do not change the colour.
- **Amber**: something needs attention: the worker is not running, CARE could not be reached, or an analyzer has sent no results for 30 minutes (check the middleware is open). For an analyzer that takes a worklist this needs collected work waiting for it. For a results-only analyzer it applies only during lab hours, 08:00–18:00 local time by default. To change the hours, set `LABCONNECT_LAB_HOURS` in the private environment file to two local hours, for example `LABCONNECT_LAB_HOURS=7,20`; set it to `off` to turn this warning off for results-only analyzers. `LABCONNECT_SILENCE_MINUTES` changes the 30 minutes. Restart Lab Connect after changing either.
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
