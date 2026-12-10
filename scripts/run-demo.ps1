<#
.SYNOPSIS
  One command: build -> boot QNX 8.0 in QEMU -> SSH key -> deploy -> live A/B proof -> cockpit.

.DESCRIPTION
  1. scripts\build-qnx.bat            (4 QNX 8.0 x86_64 ELF binaries)
  2. python -m pytest                 (host unit tests)
  3. scripts\run-qemu.ps1             (headless QEMU; TCG by default - see note)
  4. voltcage setup-key               (first run only: creates .run\voltcage_ed25519 and
                                       trusts it for qnxuser on the guest)
  5. voltcage verify                  (deploy + all live scenarios + A/B -> .run\verify_live\)
  6. voltcage cockpit                 (http://127.0.0.1:8765)

  Accelerator note: on the reference Windows 11 host, WHPX (kernel-irqchip=off)
  delivered 10 ms timer pulses up to 16 ms late (181/500 late by >= 1 period),
  while TCG stayed under 3.6 ms (0/500). The demo therefore defaults to TCG.
  Pass -Accel auto to try WHPX first (that fallback path is NOT TESTED end to end).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\run-demo.ps1
  powershell -ExecutionPolicy Bypass -File scripts\run-demo.ps1 -NoCockpit
#>
[CmdletBinding()]
param(
    [ValidateSet('auto', 'whpx', 'tcg')] [string] $Accel = 'tcg',
    [switch] $NoCockpit,
    [int] $CockpitPort = 8765,
    [int] $BootTimeoutMinutes = 10,
    [string] $OutDir = '.run\verify_live'
)
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$env:PYTHONPATH = Join-Path $Repo 'host'

# Native tools write to stderr in normal use. In Windows PowerShell 5.1 that is a
# terminating error under 'Stop', so run them with 'Continue' and check the exit code.
function Invoke-Native([scriptblock] $Block) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Block | Out-Host; return $LASTEXITCODE } finally { $ErrorActionPreference = $old }
}

# QEMU's hostfwd accepts TCP on 2222 at once, before the guest runs, so a plain
# port check proves nothing. Wait until the guest's sshd sends its "SSH-" banner.
function Test-SshBanner([int] $Port) {
    $c = New-Object Net.Sockets.TcpClient
    try {
        $c.Connect('127.0.0.1', $Port)
        $s = $c.GetStream(); $s.ReadTimeout = 4000
        $buf = New-Object byte[] 64
        $n = $s.Read($buf, 0, 64)
        return ($n -gt 0 -and [Text.Encoding]::ASCII.GetString($buf, 0, $n).StartsWith('SSH-'))
    } catch { return $false } finally { $c.Close() }
}

Write-Host '== 1/6 build ==' -ForegroundColor Cyan
cmd /c "scripts\build-qnx.bat"
if ($LASTEXITCODE -ne 0) { throw 'QNX build failed' }

Write-Host '== 2/6 host tests ==' -ForegroundColor Cyan
if ((Invoke-Native { python -m pytest -q }) -ne 0) { throw 'pytest failed' }

Write-Host '== 3/6 boot QNX 8.0 in QEMU ==' -ForegroundColor Cyan
& (Join-Path $PSScriptRoot 'run-qemu.ps1') -Accel $Accel

Write-Host '   waiting for guest sshd banner...' -NoNewline
$deadline = (Get-Date).AddMinutes($BootTimeoutMinutes)
$up = $false
while (-not $up -and (Get-Date) -lt $deadline) {
    $up = Test-SshBanner 2222
    if (-not $up) { Start-Sleep -Seconds 3; Write-Host '.' -NoNewline }
}
Write-Host ''
if (-not $up) { throw "guest sshd did not answer within $BootTimeoutMinutes minutes (see .run\qemu.stderr.log)" }

Write-Host '== 4/6 SSH key ==' -ForegroundColor Cyan
if ((Invoke-Native { python -m voltcage.cli setup-key }) -ne 0) { throw 'SSH key setup failed' }

Write-Host '== 5/6 live verification on QNX 8.0 ==' -ForegroundColor Cyan
$verifyRc = Invoke-Native { python -m voltcage.cli verify --binaries qnx_target/build --out $OutDir }
$resolvedOut = if ([IO.Path]::IsPathRooted($OutDir)) { $OutDir } else { Join-Path $Repo $OutDir }
Write-Host "Report: $(Join-Path $resolvedOut 'qnx8_live_evidence.html')"
if ($verifyRc -ne 0) { Write-Warning 'QNX_LIVE_QEMU_VERIFIED is not PASS - see the report.' }

if (-not $NoCockpit) {
    Write-Host "== 6/6 cockpit on http://127.0.0.1:$CockpitPort ==" -ForegroundColor Cyan
    python -m voltcage.cli cockpit --port $CockpitPort
}
exit $verifyRc
