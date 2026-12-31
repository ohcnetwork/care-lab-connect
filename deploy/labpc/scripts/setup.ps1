# Step 2 of 2: server (Docker), local HTTPS (Caddy), gateway service, firewall, backups.
# Safe to run again: finished steps are skipped.
$ErrorActionPreference = 'Stop'

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Start-Process powershell.exe -Verb RunAs -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    exit
}

$Bundle  = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$Root    = 'C:\LabConnect'
$Src     = Join-Path $Root 'src'
$Private = Join-Path $Root 'private'
$CaddyDir = Join-Path $Root 'caddy'
$Backups = Join-Path $Root 'backups'
$EnvFile = Join-Path $Private 'labconnect.env'
$Compose = Join-Path $Src 'deploy\standalone\compose.yaml'
$RootCa  = Join-Path $CaddyDir 'data\pki\authorities\local\root.crt'
$Url     = 'https://localhost'

function Step([string]$Name) { Write-Host ''; Write-Host "== $Name" -ForegroundColor Cyan }
function Check([string]$What) { if ($LASTEXITCODE -ne 0) { throw "$What failed (exit $LASTEXITCODE)." } }
function Dc {
    & docker.exe compose -p labconnect --env-file $EnvFile -f $Compose @args
    Check "docker compose $($args[0])"
}
function Find-Exe([string]$Name) {
    $c = Get-Command $Name -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $hit = Get-ChildItem -Path "$env:LOCALAPPDATA\Microsoft\WinGet" -Recurse -Filter $Name -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { return $hit.FullName }
    throw "$Name not found. Run 1-prepare first."
}

# Windows id to IANA name using the OS's own tables: .NET 6+ (PowerShell 7), else Windows' ICU (10 1903+).
function Get-IanaZone {
    $id = (Get-TimeZone).Id
    $iana = $null
    if ([TimeZoneInfo]::TryConvertWindowsIdToIanaId -and [TimeZoneInfo]::TryConvertWindowsIdToIanaId($id, [ref]$iana)) { return $iana }
    try {
        Add-Type -Namespace LabConnect -Name Icu -MemberDefinition @'
[DllImport("icu.dll", CharSet = CharSet.Unicode, CallingConvention = CallingConvention.Cdecl)]
public static extern int ucal_getTimeZoneIDForWindowsID(string winid, int len, IntPtr region, System.Text.StringBuilder id, int capacity, ref int status);
'@
        $buf = New-Object System.Text.StringBuilder 128
        $status = 0
        $n = [LabConnect.Icu]::ucal_getTimeZoneIDForWindowsID($id, -1, [IntPtr]::Zero, $buf, $buf.Capacity, [ref]$status)
        if ($status -le 0 -and $n -gt 0) { return $buf.ToString(0, $n) }
    } catch {}
    return $null
}

try {
    # Pick up py and caddy installed by 1-prepare without opening a new window.
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:LABCONNECT_ENV_FILE = $EnvFile
    New-Item -ItemType Directory -Force -Path $Root, $Private, $CaddyDir, $Backups | Out-Null
    # Only Administrators and SYSTEM can read the private folder (CARE password, DB secret, gateway code).
    & icacls.exe $Private '/inheritance:r' '/grant:r' '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
    Check 'Protecting the private folder'

    Step 'Server code'
    if (-not (Test-Path $Compose)) {
        Get-ChildItem -Recurse $Bundle | Unblock-File
        Expand-Archive -Path (Join-Path $Bundle 'payload\care-lab-connect-src.zip') -DestinationPath $Src -Force
    }
    Write-Host "Code in $Src"

    Step 'Docker'
    & cmd.exe /c "docker.exe info >nul 2>&1"
    if ($LASTEXITCODE -ne 0) {
        $dd = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
        if (-not (Test-Path $dd)) { throw 'Docker Desktop is not installed. Run 1-prepare first.' }
        Start-Process $dd
        Write-Host 'Starting Docker Desktop. If it asks you to accept its terms, do that now.'
        $deadline = (Get-Date).AddMinutes(10)
        do {
            Start-Sleep -Seconds 5
            & cmd.exe /c "docker.exe info >nul 2>&1"
        } while ($LASTEXITCODE -ne 0 -and (Get-Date) -lt $deadline)
        if ($LASTEXITCODE -ne 0) {
            throw ('Docker did not start. Try in order: (1) Task Manager > Performance > CPU must show Virtualization: Enabled, ' +
                'else enable it in the BIOS; (2) run "wsl --update" then "wsl --shutdown" and reopen Docker Desktop; ' +
                '(3) Docker Desktop > Troubleshoot (bug icon) > Clean / Purge data. Turn off any VPN while doing this.')
        }
    }
    # Start Docker Desktop at sign-in so the server comes back after a reboot.
    foreach ($f in @("$env:APPDATA\Docker\settings-store.json", "$env:APPDATA\Docker\settings.json")) {
        if (Test-Path $f) {
            $s = Get-Content $f -Raw | ConvertFrom-Json
            $s | Add-Member -NotePropertyName AutoStart -NotePropertyValue $true -Force
            [IO.File]::WriteAllText($f, ($s | ConvertTo-Json -Depth 20), [Text.UTF8Encoding]::new($false))
            break
        }
    }
    Write-Host 'Docker is running.'

    Step 'Connect to CARE'
    if (-not (Test-Path $EnvFile)) {
        # A database left from an earlier attempt uses that attempt's password; new settings cannot open it.
        & cmd.exe /c "docker.exe volume inspect labconnect_labdata >nul 2>&1"
        if ($LASTEXITCODE -eq 0) {
            throw ('A Lab Connect database exists but its settings file is missing. If this is a fresh install with no results yet, ' +
                'remove it with "docker compose -p labconnect down -v" (or "docker volume rm labconnect_labdata") and run 2-setup again. ' +
                'If it holds real data, restore labconnect.env from your copy instead.')
        }
        Write-Host 'Give the CARE API address, the CARE website address and the CARE service account.' -ForegroundColor Yellow
        Write-Host 'Your CARE administrator has these. Nothing shows while you type the password.' -ForegroundColor Yellow
        $name = 'labconnect-configure'
        & cmd.exe /c "docker.exe rm -f $name >nul 2>&1"
        & docker.exe run -it --name $name -v "${Src}:/src:ro" python:3.13-slim python /src/deploy/standalone/configure.py /tmp/labconnect.env --url $Url
        $ok = $LASTEXITCODE
        if ($ok -eq 0) { & docker.exe cp "${name}:/tmp/labconnect.env" $EnvFile; $ok = $LASTEXITCODE }
        & cmd.exe /c "docker.exe rm -f $name >nul 2>&1"
        if ($ok -ne 0) { throw 'CARE setup did not finish. Fix the reported problem and run 2-setup again.' }
    }
    if (-not (Select-String -Path $EnvFile -Pattern '^LABCONNECT_TIME_ZONE=' -Quiet)) {
        $zone = Get-IanaZone
        if (-not $zone) {
            throw ("Could not convert the Windows time zone '$((Get-TimeZone).Id)' to an IANA name. " +
                "Add a line LABCONNECT_TIME_ZONE=""Region/City"" (your lab's zone) to $EnvFile and run 2-setup again.")
        }
        $nl = if ((Get-Content $EnvFile -Raw) -match "\n$") { '' } else { "`r`n" }
        Add-Content -Path $EnvFile -Value "${nl}LABCONNECT_TIME_ZONE=`"$zone`"" -Encoding ascii
    }
    Write-Host "Settings in $EnvFile ($((Select-String -Path $EnvFile -Pattern '^LABCONNECT_TIME_ZONE=').Line))"

    Step 'Start the server (first run builds it, which takes several minutes)'
    Dc up --build -d

    Step 'Local HTTPS'
    $caddy = Join-Path $CaddyDir 'caddy.exe'
    if (-not (Test-Path $caddy)) { Copy-Item (Find-Exe 'caddy.exe') $caddy }
    $data = ($CaddyDir -replace '\\', '/') + '/data'
    $conf = @"
{
	storage file_system $data
	skip_install_trust
}
localhost {
	tls internal
	reverse_proxy 127.0.0.1:8000
}
"@
    [IO.File]::WriteAllText((Join-Path $CaddyDir 'Caddyfile'), $conf, [Text.UTF8Encoding]::new($false))
    if (-not (Get-Service caddy -ErrorAction SilentlyContinue)) {
        & sc.exe create caddy start= auto DisplayName= 'Lab Connect HTTPS (Caddy)' binPath= "`"$caddy`" run --config `"$CaddyDir\Caddyfile`"" | Out-Null
        Check 'Creating the Caddy service'
        & sc.exe failure caddy reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
    }
    Restart-Service caddy -ErrorAction SilentlyContinue
    if ((Get-Service caddy).Status -ne 'Running') { Start-Service caddy }
    $deadline = (Get-Date).AddMinutes(2)
    while (-not (Test-Path $RootCa) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 2 }
    if (-not (Test-Path $RootCa)) { throw "Caddy did not create its certificate. See: sc.exe query caddy" }
    # Trust Caddy's local certificate authority on this PC only, for https://localhost.
    $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2 $RootCa
    if (-not (Get-ChildItem Cert:\LocalMachine\Root | Where-Object Thumbprint -eq $cert.Thumbprint)) {
        Import-Certificate -FilePath $RootCa -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
    }

    Step 'Wait for the server'
    $deadline = (Get-Date).AddMinutes(10)
    $up = $false
    while (-not $up -and (Get-Date) -lt $deadline) {
        try { $up = (Invoke-WebRequest "$Url/health/" -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200 } catch { Start-Sleep -Seconds 5 }
    }
    if (-not $up) { throw "The server did not answer at $Url/health/. Check: docker compose -p labconnect logs web" }
    Write-Host "Server is up at $Url"

    Step 'Console login'
    $marker = Join-Path $Private 'operator.done'
    if (-not (Test-Path $marker)) {
        $user = Read-Host 'Console username to create [supervisor]'
        if (-not $user) { $user = 'supervisor' }
        Write-Host 'Choose a password for it: at least 8 characters, not only numbers, and not like the username. Nothing shows while you type.'
        Dc exec web labconnect-server labconnect_operator $user --roles read review approve manage
        Set-Content -Path $marker -Value $user
    }
    $user = (Get-Content $marker).Trim()
    Write-Host "Console user: $user"

    Step 'Gateway'
    if (-not (Get-Service CareLabConnect -ErrorAction SilentlyContinue)) {
        $gw = Join-Path $Root 'gateway'
        if (-not (Test-Path $gw)) {
            Expand-Archive -Path (Join-Path $Bundle 'payload\labconnect-agent-windows-amd64.zip') -DestinationPath $gw -Force
            Get-ChildItem -Recurse $gw | Unblock-File
        }
        $enrollment = Join-Path $Private 'enrollment'
        if (Test-Path $enrollment) { Remove-Item $enrollment -Force }
        $gname = Read-Host 'Gateway name [Lab PC]'
        if (-not $gname) { $gname = 'Lab PC' }
        Write-Host "Enter the password for console user $user."
        $py = Find-Exe 'py.exe'
        & $py -3 (Join-Path $gw 'enroll.py') --server $Url --username $user --name $gname --output $enrollment --ca-file $RootCa
        Check 'Gateway enrollment'
        & (Join-Path $gw 'install-windows.ps1') -Binary (Join-Path $gw 'labconnect-agent-windows-amd64.exe') -Server "$Url/api/labconnect/v1/edge/" -EnrollmentFile $enrollment -CaFile $RootCa
    }
    Write-Host "Gateway service: $((Get-Service CareLabConnect).Status)"

    Step 'Status icon'
    $tray = Join-Path $Root 'labconnect-tray.exe'
    Get-Process labconnect-tray -ErrorAction SilentlyContinue | Stop-Process -Force
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead((Join-Path $Bundle 'payload\labconnect-agent-windows-amd64.zip'))
    try { [IO.Compression.ZipFileExtensions]::ExtractToFile($zip.GetEntry('labconnect-tray.exe'), $tray, $true) } finally { $zip.Dispose() }
    Unblock-File $tray
    # Every user who signs in to this PC sees the icon.
    Set-ItemProperty 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'CARE Lab Connect status' -Value "`"$tray`" -console $Url"
    Start-Process $tray -ArgumentList '-console', $Url
    Write-Host 'The status icon by the clock starts at sign-in.'

    Step 'Firewall'
    $port = Read-Host 'Port the analyzer connects to [2575]'
    if (-not $port) { $port = '2575' }
    $rule = "Lab Connect analyzer $port"
    if (-not (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $rule -Direction Inbound -Protocol TCP -LocalPort $port -Action Allow | Out-Null
    }
    Write-Host "Inbound TCP $port allowed."

    Step 'Daily backup'
    $task = 'Lab Connect backup'
    if (-not (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)) {
        Copy-Item (Join-Path $Bundle 'scripts\backup.ps1') (Join-Path $Root 'backup.ps1') -Force
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Root\backup.ps1`""
        $trigger = New-ScheduledTaskTrigger -Daily -At '13:00'
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable
        Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings -User $env:USERNAME | Out-Null
    }
    # Without Highest the task cannot read the settings file, which only administrators can open.
    Set-ScheduledTask -TaskName $task -Principal (New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest) | Out-Null
    Write-Host "Backups go to $Backups (kept 14 days). Copy them off this PC regularly."

    Step 'Support command'
    # lc.cmd sits alone on PATH so "lc" runs it, not lc.ps1, which the default execution policy blocks.
    $bin = Join-Path $Root 'bin'
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    Copy-Item (Join-Path $Bundle 'scripts\lc.ps1') $Root -Force
    Copy-Item (Join-Path $Bundle 'scripts\lc.cmd') $bin -Force
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    if (($machinePath -split ';') -notcontains $bin) {
        [Environment]::SetEnvironmentVariable('Path', "$machinePath;$bin", 'Machine')
    }
    Write-Host 'In a new admin PowerShell, run: lc status'

    if ((Get-Service CareLabConnect).Status -ne 'Running') {
        throw 'The gateway service is not running, so no results can arrive. Restart this PC and run 2-setup again. If it fails again, call support.'
    }
    Write-Host ''
    Write-Host 'SETUP COMPLETE' -ForegroundColor Green
    Write-Host "1. Open $Url and sign in as $user."
    Write-Host '2. Press Settings, then Add an analyzer, and follow the five steps.'
    Write-Host "3. Copy $EnvFile to a safe place. Without it the database backups cannot be restored."
    Start-Process $Url
} catch {
    Write-Host ''
    Write-Host "FAILED: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host 'Fix the problem and run 2-setup again. Finished steps are skipped.'
}
Read-Host 'Press Enter to close'
