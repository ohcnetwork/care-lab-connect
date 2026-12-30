# Edge gateway

The Go gateway runs as a local operating-system service. It uses an outbound TLS connection to its enrolled standalone Lab Connect server. That server communicates with CARE through the facility’s configured clinical adapter. Device connections stay on the laboratory network. The CBC reference driver accepts MLLP sessions from one configured IP and connects to that same IP for push orders. Configure an IP literal and port for the push destination. A distinct listening port per CBC instrument and dedicated serial port per chemistry instrument identify the connection. Reserve the instrument address and isolate the instrument VLAN. These reference protocols provide no instrument cryptographic identity.

## Install and operate

Build from the repository root with Go 1.25.5 on PATH.

```sh
deploy/agent/build.sh
(cd dist && sha256sum -c SHA256SUMS-agent)
```

The script produces standalone Linux amd64 and Windows amd64 binaries. The agent uses bbolt for local transactions, golang.org/x/sys/unix for Linux termios and polling, and go.bug.st/serial for Windows COM ports. Sign in to the standalone Lab Connect console using a local facility manager account, create the gateway and configure its instruments. Provision an encrypted OS volume (LUKS on Linux, BitLocker on Windows). Limit login and administrator access on shared workstations. Place each tenant's gateway on a separate OS principal, private state directory and dedicated device bindings.

Each `dist/labconnect-agent-OS-amd64.zip` includes the executable, native installer, enrollment helper, this guide and redistribution notices. Extract it into a private directory. From that directory use `sudo ./install-linux.sh ./labconnect-agent-linux-amd64 HTTPS_EDGE_URL ENROLLMENT_FILE [CA_PEM]` on Linux or `.\install-windows.ps1 -Binary .\labconnect-agent-windows-amd64.exe -Server HTTPS_EDGE_URL -EnrollmentFile ENROLLMENT_FILE [-CaFile CA_PEM]` in elevated Windows PowerShell.

## Issue a standalone enrollment code

The facility manager can also issue a code using the bundled Python 3 helper. It authenticates to Lab Connect with its own session and CSRF token, then writes the code directly to the requested new file. Use the same public Lab Connect host for the gateway. CARE credentials belong to the server-side clinical adapter.

```sh
mkdir -p -m 0700 "$HOME/labconnect-provisioning"
python3 deploy/agent/enroll.py \
  --server https://labconnect.example.org --username lab-manager \
  --name "Haematology room" --output "$HOME/labconnect-provisioning/enrollment" \
  --ca-file /secure/facility-ca.pem
```

The helper prompts for the manager password. The output directory must be private to the installer account. In an extracted ZIP, run `python3 enroll.py` from the bundle directory. On Windows use `py -3 enroll.py` and choose an administrator-private output folder. The printed gateway UUID identifies the binding in the console. Install the service before the displayed credential expiry. The optional `--ca-file` adds the facility TLS CA to the operating system trust roots.

## Start and stop the native service

For Debian-family Linux workstations with systemd, run as administrator:

```sh
sudo deploy/agent/install-linux.sh dist/labconnect-agent-linux-amd64 \
  https://labconnect.example.org/api/labconnect/v1/edge/ "$HOME/labconnect-provisioning/enrollment" /secure/facility-ca.pem
sudo systemctl status care-labconnect
sudo systemctl stop care-labconnect
sudo systemctl start care-labconnect
```

The optional final argument adds a trusted facility CA. The unit uses a dedicated service account, dialout group, restrictive umask and a private state directory. Assign a stable serial path such as a udev by-id link. On Linux the gateway takes a nonblocking exclusive `flock` on the opened character device. A competing Lab Connect process cannot take that port; process death releases the lock even while the analyzer remains powered. This is an advisory lock. Restrict device-node access with a facility-specific udev rule, for example matching the approved USB adapter serial number and setting `OWNER="root", GROUP="care-labconnect", MODE="0660"`. Reserve the port for the gateway and exclude other serial drivers and probing applications. Linux opens the line in raw 9600 8N1 mode, with software and hardware flow control disabled, and polls in 250 ms intervals so service shutdown can interrupt an idle receive.

For Windows, open PowerShell as an administrator:

```powershell
.\deploy\agent\install-windows.ps1 -Binary .\dist\labconnect-agent-windows-amd64.exe `
    -Server 'https://labconnect.example.org/api/labconnect/v1/edge/' `
    -EnrollmentFile C:\Provisioning\enrollment -CaFile C:\Provisioning\facility-ca.pem
Get-Service CareLabConnect
Stop-Service CareLabConnect
Start-Service CareLabConnect
```

The installer creates an automatically started native service under LocalService and grants its unique service SID access to the state directory. Configuration resides under ProgramData. Restrict the COM port to approved local users. Run the CI service smoke on a disposable VM of the corresponding OS. It registers a real service, enrols with a synthetic TLS endpoint and stops and restarts the service. An installed physical port requires a separate bench test.

If a binding has a `program` path, the Windows gateway reports with each check-in whether a program with that file name is `running`, `closed` or `missing` (not running and no such file). It never starts or reads the program. The Linux gateway does not check it.

For a foreground commissioning session use `labconnect-agent run -config /private/agent.json` after stopping the service. A second writer times out on the database lock. Example configuration:

```json
{
  "server": "https://labconnect.example.org/api/labconnect/v1/edge/",
  "state_dir": "/var/lib/care-labconnect",
  "credential_file": "/etc/care-labconnect/enrollment",
  "ca_file": "/etc/care-labconnect/ca.pem",
  "poll_ms": 2000
}
```

The server URL must use HTTPS. The client verifies the host and certificate chain and refuses redirects. The facility manager can revoke a gateway in the standalone console. To rotate, stop the service, obtain a new short-lived enrollment code for **the same gateway**, replace the file at credential_file and run `labconnect-agent rotate -config PATH` (as the service account on Linux, local administrator on Windows). Then restart the service. The agent verifies the returned gateway ID and keeps outstanding deliveries. Use a new empty private state directory to enroll a different gateway. A credential lost between server enrollment and local commit requires another enrollment code.

## Power and network recovery

MLLP custody commits the exact received wire bytes, capture time, bound device/profile, SHA-256 and stable receipt UUID in a synced database transaction before returning CA. A storage failure returns CE or closes the connection if the medium prevents a reply. ORU custody does not imply clinical posting. ASTM commits each accepted frame and its sequencing state before ACK. EOT after the complete final frame atomically creates a receipt. A duplicate of the most recent accepted frame is acknowledged without adding new clinical bytes. Incomplete and expired assemblies stay in the interrupted bucket. Delivery rolls through devices in turn; a failed item is retried on a 1 to 64 second backoff. A server receipt with matching idempotency evidence completes local custody. Failed deliveries, including conflicts, remain queued.

On a WAN failure the gateway continues custody on its last assigned receivers. Queries receive the unavailable response until the standalone server can confirm eligibility against the CARE order and collected specimen. A push connection, fresh server confirmation and durable attempt record precede any byte written to the analyzer. After a transmission the agent reports the number of bytes accepted by the local transport, expected wire length, acknowledgement classification and observed native response bytes. An interrupted frame is retained up to the declared 1 MiB bound. A crash between writing and recording evidence leaves the byte count unknown. A disconnect or wrong instrument response after transmission leaves the attempt unknown. A restart recovers armed attempts as unknown and reports them. A previously staged unsent order must obtain a fresh confirmation. The standalone console records operator-authorized reruns. A cancellation after confirmation requires reconciliation at the workstation. The gateway logs bounded status codes. Raw payloads, accession identifiers and credentials stay out of service logs.

## Backup, retention and upgrades

Stop the service and verify that it exited before copying the entire private state directory and the protected configuration and trust bundle. Use an encrypted backup with the same access limitations as the protected volume. Keep backups associated with the Lab Connect gateway, CARE tenant, facility and server recovery point. The database holds credentials and pending wire payloads. Restore onto only one active gateway and compare server receipts and uncertain attempts before reconnecting the instrument. Device writes after an old backup cannot be reconstructed solely from the backup.

Successful server receipts and reported outcomes remove local outbox payloads. Reusable pages may still contain old data. Attempt tombstones, interrupted sessions, undelivered receipts and unresolved outcomes have no automatic expiry. Budget disk for the longest outage and stop new transmissions if the disk reports a custody failure. Archive the entire state directory under facility retention policy before decommissioning. Destroy retired encrypted volumes and backups under that policy. Inspect raw data only through authorized Lab Connect access or an administrator-controlled offline investigation.

To upgrade, stop the service, make a consistent backup, verify the replacement artifact checksum, replace only the executable and restart under the original identity. Verify the heartbeat, queue depth and a designated commissioning barcode. To roll back, stop the service. A compatible release can reopen the current state. If the previous release cannot read that schema, preserve the newer state and reconcile outstanding receipts and attempts before restoring the paired backup. Rebuilding an empty state to bypass a failed upgrade discards custody evidence.

An enrolled Linux or Windows gateway can receive stable patch releases through its native scheduler. [Enable gateway updates](updates.md#gateway-on-linux-or-windows-amd64)
