# Lab PC support helper, installed by 2-setup as C:\LabConnect\lc.ps1 (run it as "lc" from an admin PowerShell).
$ErrorActionPreference = 'Stop'
$piped = @($input)
$Root = 'C:\LabConnect'
$env:LABCONNECT_ENV_FILE = Join-Path $Root 'private\labconnect.env'
$dc = @('compose', '-p', 'labconnect', '--env-file', $env:LABCONNECT_ENV_FILE, '-f', (Join-Path $Root 'src\deploy\standalone\compose.yaml'))
$usage = 'Usage: lc status | lc logs [web|worker|gateway] [minutes] | lc shell | lc ps | lc restart web|worker|all'

function Fail([string]$Message) {
    Write-Host "lc: $Message" -ForegroundColor Red
    exit 1
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Fail 'Run this from PowerShell opened with "Run as administrator".' }
if (-not (Test-Path $env:LABCONNECT_ENV_FILE)) { Fail "$env:LABCONNECT_ENV_FILE is missing. Run 2-setup, or restore the file from your copy." }

# Counts and times only: no accessions or patient details.
$statusPy = @'
from django.conf import settings
from django.db.models import Max
from django.utils import timezone
from standalone.clinical_views import held
from standalone.models import Device, Gateway

def at(t):
    return timezone.localtime(t).strftime("%Y-%m-%d %H:%M") if t else "never"

for g in Gateway.objects.filter(revoked=False).order_by("name"):
    print(f"Gateway {g.name}: last check-in {at(g.last_seen)}")
for d in Device.objects.annotate(last=Max("receipt__received_at")).order_by("name"):
    print(f"Analyzer {d.name} ({d.status}): newest result {at(d.last)}")
held_samples = held(settings.LABCONNECT_FACILITY_ID).values("run__accession", "run__device").distinct().count()
print(f"Samples held in Clinical review: {held_samples}")
'@

$command = $args[0]
$rest = @($args | Select-Object -Skip 1)
switch ($command) {
    'status' {
        $svc = Get-Service CareLabConnect -ErrorAction SilentlyContinue
        Write-Host "Gateway service: $(if ($svc) { $svc.Status } else { 'not installed' })"
        & docker.exe @dc ps
        if ($LASTEXITCODE -ne 0) { Fail 'Docker did not answer. Is Docker Desktop running?' }
        $statusPy | & docker.exe @dc exec -T worker labconnect-server shell -v 0
    }
    'logs' {
        $target = 'all'
        $minutes = 30
        foreach ($a in $rest) {
            if ($a -match '^\d+$') { $minutes = [int]$a }
            elseif ($a -in 'web', 'worker', 'gateway', 'all') { $target = $a }
            else { Fail $usage }
        }
        if ($target -eq 'gateway') {
            # The gateway service writes no log file; Windows records its starts, stops and crashes.
            Write-Host "Gateway service events, last $minutes minutes:"
            Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Service Control Manager'; StartTime = (Get-Date).AddMinutes(-$minutes) } -ErrorAction SilentlyContinue |
                Where-Object Message -like '*CARE Lab Connect*' | Format-Table TimeCreated, Message -AutoSize -Wrap
        } else {
            $services = if ($target -eq 'all') { @('web', 'worker') } else { @($target) }
            & docker.exe @dc logs --timestamps --since "${minutes}m" @services
        }
    }
    'shell' {
        if ($piped.Count) { $piped | & docker.exe @dc exec -T worker labconnect-server shell }
        elseif ([Console]::IsInputRedirected) { & docker.exe @dc exec -T worker labconnect-server shell }
        else { & docker.exe @dc exec worker labconnect-server shell }
    }
    'ps' { & docker.exe @dc ps }
    'restart' {
        $target = $rest[0]
        if ($target -notin 'web', 'worker', 'all') { Fail $usage }
        if ($target -eq 'all') {
            & docker.exe @dc restart web worker
            if ($LASTEXITCODE -ne 0) { Fail 'Restarting web and worker failed.' }
            Restart-Service CareLabConnect
            Write-Host 'Restarted web, worker and the gateway service.'
        } else {
            & docker.exe @dc restart $target
        }
    }
    default { Write-Host $usage; exit 1 }
}
exit $LASTEXITCODE
