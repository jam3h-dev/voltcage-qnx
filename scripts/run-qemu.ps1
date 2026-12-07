<#
.SYNOPSIS
  Boot the QNX SDP 8.0 Quick Start x86_64 image in QEMU on Windows (headless).

.DESCRIPTION
  - Accelerator: default is TCG (-cpu max), the verified path. -Accel auto tries WHPX first and
    falls back to TCG if QEMU exits early (WHPX is NOT TESTED end to end).
  - Always headless (-display none). The guest serial console (an SLM
    'login:' prompt, not a root shell) is a TCP server on 127.0.0.1:<SerialPort>.
    All automation uses SSH on localhost:<SshPort>.
  - User-mode networking forwards 127.0.0.1:2222 -> guest 22 (sshd) and
    127.0.0.1:8080 -> guest 8080 (evse_supervisor telemetry). Loopback only, never the LAN.
  - No machine-specific paths are hardcoded. Resolution order:
      QEMU binary : $env:QEMU_BIN, PATH, "$env:ProgramFiles\qemu"
      Disk image  : $env:QNX_QEMU_IMAGE, env-check.json (qnx_qemu_image)
      Extra DLLs  : $env:QEMU_DLL_DIR, env-check.json (qemu_dll_dir)  (optional)

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\run-qemu.ps1
  powershell -ExecutionPolicy Bypass -File scripts\run-qemu.ps1 -Accel tcg
  powershell -ExecutionPolicy Bypass -File scripts\run-qemu.ps1 -Stop
#>
[CmdletBinding()]
param(
    [ValidateSet('auto', 'whpx', 'tcg')] [string] $Accel = 'tcg',
    [int] $SerialPort = 5555,
    [int] $SshPort = 2222,
    [int] $TelemetryPort = 8080,
    [string] $Memory = '2G',
    [int] $Cpus = 2,
    [switch] $Stop
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $RepoRoot '.run'
$PidFile = Join-Path $RunDir 'qemu.pid'
New-Item -ItemType Directory -Force $RunDir | Out-Null

function Get-EnvCheck {
    $p = Join-Path $RepoRoot 'env-check.json'
    if (Test-Path $p) { return Get-Content $p -Raw | ConvertFrom-Json }
    return $null
}

if ($Stop) {
    if (Test-Path $PidFile) {
        $qpid = [int](Get-Content $PidFile)
        try { Stop-Process -Id $qpid -Force -ErrorAction Stop; Write-Host "Stopped QEMU pid $qpid" } catch { Write-Host "QEMU pid $qpid not running" }
        Remove-Item $PidFile -Force
    } else { Write-Host 'No QEMU pid file.' }
    return
}

$envCheck = Get-EnvCheck

# --- Resolve QEMU binary -------------------------------------------------------
$qemu = $env:QEMU_BIN
if (-not $qemu) { $c = Get-Command qemu-system-x86_64 -ErrorAction SilentlyContinue; if ($c) { $qemu = $c.Source } }
if (-not $qemu) { $qemu = Join-Path $env:ProgramFiles 'qemu\qemu-system-x86_64.exe' }
if (-not (Test-Path $qemu)) { throw "qemu-system-x86_64.exe not found. Set QEMU_BIN." }
$qemuDir = Split-Path -Parent $qemu

# --- Resolve DLL search path (QEMU dir always first; optional extra DLL dir) ---
$dllDir = $env:QEMU_DLL_DIR
if (-not $dllDir -and $envCheck -and $envCheck.qemu_dll_dir) { $dllDir = $envCheck.qemu_dll_dir }
$env:PATH = "$qemuDir;$env:PATH"
if ($dllDir -and (Test-Path $dllDir)) { $env:PATH = "$qemuDir;$dllDir;$env:PATH" }

# --- Resolve disk image --------------------------------------------------------
$image = $env:QNX_QEMU_IMAGE
if (-not $image -and $envCheck -and $envCheck.qnx_qemu_image) { $image = $envCheck.qnx_qemu_image }
if (-not $image -or -not (Test-Path $image)) {
    throw "QNX Quick Start disk image not found. Set QNX_QEMU_IMAGE to ...\qemu\output\disk-qemu.vmdk (run 'voltcage doctor')."
}
$fmt = if ($image -like '*.vmdk') { 'vmdk' } else { 'raw' }

if (Test-Path $PidFile) {
    $old = [int](Get-Content $PidFile)
    if (Get-Process -Id $old -ErrorAction SilentlyContinue) { Write-Host "QEMU already running (pid $old)."; return }
}

$common = @(
    '-smp', "$Cpus", '-m', $Memory,
    '-display', 'none', '-vga', 'none', '-monitor', 'none',
    '-drive', "file=$image,if=ide,format=$fmt",
    '-netdev', "user,id=net0,hostfwd=tcp:127.0.0.1:$SshPort-:22,hostfwd=tcp:127.0.0.1:$TelemetryPort-:8080",
    '-device', 'virtio-net-pci,netdev=net0',
    '-serial', "tcp:127.0.0.1:$SerialPort,server,nowait"
)

$order = switch ($Accel) { 'auto' { @('whpx', 'tcg') } default { @($Accel) } }
$logOut = Join-Path $RunDir 'qemu.stdout.log'
$logErr = Join-Path $RunDir 'qemu.stderr.log'

foreach ($a in $order) {
    # WHPX note: QNX 8.0 hangs at boot with the WHPX in-kernel irqchip (verified 2026-12-07),
    # so the userspace irqchip (kernel-irqchip=off) is used.
    $accelArgs = if ($a -eq 'whpx') { @('-accel', 'whpx,kernel-irqchip=off', '-cpu', 'max') } else { @('-accel', 'tcg', '-cpu', 'max') }
    $qargs = $accelArgs + $common
    Write-Host "Starting QEMU ($a): $qemu $($qargs -join ' ')"
    $p = Start-Process -FilePath $qemu -ArgumentList $qargs -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput $logOut -RedirectStandardError $logErr
    # Windows 11 EcoQoS revokes 1 ms timer resolution (forcing 15.625 ms ticks and missed 100 Hz QNX cycles)
    # on hidden background processes whenever a foreground GUI window (e.g. browser cockpit / OBS) is active.
    try { $p.PriorityClass = 'High' } catch {}
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $oldEap = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
        try {
            $py = "import ctypes,ctypes.wintypes as w;k=ctypes.WinDLL('kernel32');S=type('S',(ctypes.Structure,),{'_fields_':[('V',w.ULONG),('C',w.ULONG),('M',w.ULONG)]});h=k.OpenProcess(0x0200,0,$($p.Id));h and (k.SetProcessInformation(h,4,ctypes.byref(S(1,5,0)),12),k.CloseHandle(h))"
            & python -c $py 2>$null | Out-Null
        } finally { $ErrorActionPreference = $oldEap }
    }
    Start-Sleep -Seconds 6
    if (-not $p.HasExited) {
        Set-Content $PidFile $p.Id
        Set-Content (Join-Path $RunDir 'qemu.accel') $a
        Write-Host "QEMU running: pid=$($p.Id) accel=$a serial=tcp:127.0.0.1:$SerialPort ssh=localhost:$SshPort telemetry=localhost:$TelemetryPort"
        return
    }
    Write-Warning "QEMU ($a) exited with code $($p.ExitCode). stderr:"
    Get-Content $logErr -ErrorAction SilentlyContinue | ForEach-Object { Write-Warning $_ }
}
throw 'QEMU failed to start with every accelerator tried. See .run\qemu.stderr.log'
