---
title: Build a Microkernel-Isolated 350 kW EV Fast-Charger Safety Controller on QNX 8.0
published: true
description: A hands-on codelab. Keep a DC fast-charger contactor safe while an untrusted AI advisor hangs, gets SIGKILLed, or is prompt-injected. QNX 8.0 on QEMU, real kernel mechanisms, measured numbers.
tags: qnx, rtos, embedded, ev
---

# Build a Microkernel-Isolated 350 kW EV Fast-Charger Safety Controller on QNX 8.0

This codelab builds **[VoltCage QNX](https://github.com/jam3h-dev/voltcage-qnx)**. It is an entry for the QNX Global Hackathon 2026 (Automotive and Mobility).

The idea is simple. A 350 kW DC fast charger (an EVSE, per IEC 61851) wants a smart AI or OCPP advisor. The advisor picks a charging current. But the advisor is untrusted code. It can hang. It can crash. A prompt injection can make it ask for 480 A on an 88 degree C cable.

The contactor must stay safe in all three cases. We will use QNX microkernel isolation to make that true. Then we will measure it.

## Honesty first

Read this before you go on.

- **Simulated:** all electrical values. Voltage, current, GFCI leakage, insulation resistance (IMD) and temperature are deterministic **simulated ADC inputs**. No real high-voltage hardware is involved.
- **Real:** all QNX mechanisms. IPC, `SCHED_FIFO`, `PTHREAD_PRIO_INHERIT`, `procmgr_ability`, `TimerTimeout`, `ClockCycles`, `slog2`, SIGKILL respawn and resmgr permission checks are real QNX 8.0 kernel execution.

This is a software architecture demo. It is not a certified charger.

## What you will build

Four QNX processes and one host tool.

| Part | Runs as | Job |
|---|---|---|
| `evse_supervisor` | root | Starts and respawns the other two. Detects death with a kernel pulse. Serves HTTP telemetry on port 8080. |
| `evse_safety_rm` | root | Safety loop at 100 Hz. Resource manager at `/dev/evse0/*`. Polls the advisor with a 5 ms budget. |
| `evse_ai_advisor` | uid 1000 after start-up | The untrusted AI. Locked down by `procmgr_ability`. |
| `evse_fault_cli` | root | Injects faults. Runs the A/B benchmark. Prints JSON. |
| `voltcage` (Python) | your PC | `doctor`, `verify` and `cockpit`. Checks the audit chain. |

The key trick is two threads in the safety process. Thread 1 never talks to the AI. Thread 2 does, and only with a timeout.

```
 untrusted                       trusted (root)
+----------------+   MsgSend    +--------------------------------------+
| evse_ai_advisor| <----------- | evse_safety_rm                       |
| uid 1000       |  5 ms budget |  Thread 2 (FIFO 15) advisory_poller  |
| prio 10        | -----------> |      | PTHREAD_PRIO_INHERIT mutex    |
+----------------+    reply     |  Thread 1 (FIFO 25) safety_control   |
        ^                       |      100 Hz timer + fault pulses     |
        | DISCONNECT pulse      |      /dev/evse0/{contactor,status,sim}|
+----------------+              +--------------------------------------+
| evse_supervisor|
| root, prio 20  |   respawn + slog2 + HTTP :8080
+----------------+
```

## Step 0. Prerequisites

You need:

- Windows 11 (Linux or WSL also works for the build step).
- QNX Software Center with **QNX SDP 8.0** (we used 8.0.6 at `C:\qnx800`).
- The **QNX SDP 8.0 QEMU Quick Start image** (a split tar under `C:\qnx800\images\qemu`).
- QEMU for Windows (we used 11.1.93).
- Python 3.11 or newer.
- Git for Windows' OpenSSH (`C:\Program Files\Git\usr\bin\ssh.exe`). The host tools pick it automatically. Windows' built-in OpenSSH (9.5p2) failed against the QEMU guest with `Corrupted MAC on input` (2 of 2 attempts). Check with `(Get-Command ssh).Source`.
- Git Bash, to unpack the image.

Our reference setup:

- `uname`: `QNX qnxqemu 8.0.0 2026/06/05-16:26:03EDT x86pc x86_64`
- Compiler: `qcc` 12.2.0, target `gcc_ntox86_64`.

Clone the repo and open PowerShell in it:

```powershell
cd C:\qnxws\voltcage-qnx
```

**Why QNX?** QNX is a microkernel RTOS. Drivers, file systems and your own services run as normal processes. The kernel only does IPC, scheduling and timers. That gives us hard walls between the AI and the contactor.

## Step 1. Unpack the QNX image

The Quick Start image is split into several files. Join them and unpack in **Git Bash**:

```bash
mkdir -p /c/qnxws/qemu-image && cd /c/qnxws/qemu-image
cat /c/qnx800/images/qemu/qnx_sdp8.0_qemu_quickstart_20260902.tar.gz.* | tar -xzf -
ls qemu/output
```

**What you should see:** a disk file `qemu/output/disk-qemu.vmdk`.

This is an IDE disk. The guest has a `virtio-net` NIC (`vtnet0`, DHCP). It boots through SLM (the QNX service launch manager). `sshd` listens on port 22 in the guest.

Tell the scripts where the disk is:

```powershell
$env:QNX_QEMU_IMAGE = "C:\qnxws\qemu-image\qemu\output\disk-qemu.vmdk"
```

## Step 2. Fix two Windows QEMU gotchas

We hit both on a fresh QEMU for Windows.

1. **Missing OpenSSL DLLs.** The QEMU install had no `libssl-3-x64.dll` and no `libcrypto-3-x64.dll`. The QNX host tools ship OpenSSL. Copy and rename:

   ```powershell
   mkdir C:\qnxws\qemu-deps | Out-Null
   $bin = "C:\qnx800\host\win64\x86_64\usr\bin"
   Copy-Item "$bin\libssl-3.dll"    "C:\qnxws\qemu-deps\libssl-3-x64.dll"
   Copy-Item "$bin\libcrypto-3.dll" "C:\qnxws\qemu-deps\libcrypto-3-x64.dll"
   ```

2. **Missing SDL3.** The QEMU `SDL2.dll` is an `sdl2-compat` shim. It needs `SDL3.dll`. Put a 64-bit `SDL3.dll` in the same folder.

Then point the scripts at that folder:

```powershell
$env:QEMU_DLL_DIR = "C:\qnxws\qemu-deps"
$env:PATH = "C:\Program Files\qemu;$env:PATH"
```

We always run **headless** (`-display none`). The scripts do this for you.

`scripts\run-qemu.ps1` looks for the QEMU binary in this order: `$env:QEMU_BIN`, then PATH, then `%ProgramFiles%\qemu`. It reads the extra DLL folder from `$env:QEMU_DLL_DIR` or from `env-check.json`.

## Step 3. Boot QNX: pick TCG, not WHPX

QEMU can use the Windows Hypervisor Platform (WHPX) or its software emulator (TCG). We tested both with QNX 8.0.

- **WHPX with the in-kernel irqchip:** QNX 8.0 did **not** boot. No `sshd` after 2 minutes.
- **WHPX with `kernel-irqchip=off`:** it boots. But 10 ms absolute timer pulses arrived up to **16.1 ms late**. The average was 8 ms. **181 of 500** pulses were late by at least one full period.
- **TCG:** max lateness **3.6 ms**, average **1.2 to 1.7 ms**, **0 of 500** late by a period.

A 100 Hz loop needs steady timers, so the demo uses TCG.

Boot it:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-qemu.ps1 -Accel tcg
```

These are the key QEMU arguments the script builds:

```powershell
    '-smp', "$Cpus", '-m', $Memory,
    '-display', 'none', '-vga', 'none', '-monitor', 'none',
    '-drive', "file=$image,if=ide,format=$fmt",
    '-netdev', "user,id=net0,hostfwd=tcp:127.0.0.1:$SshPort-:22,hostfwd=tcp:127.0.0.1:$TelemetryPort-:8080",
    '-device', 'virtio-net-pci,netdev=net0',
    '-serial', "tcp:127.0.0.1:$SerialPort,server,nowait"
```

**What you should see:** one line like this (the PID differs):

```
QEMU running: pid=<n> accel=tcg serial=tcp:127.0.0.1:5555 ssh=localhost:2222 telemetry=localhost:8080
```

Host port 2222 maps to guest `sshd` (22). Host port 8080 maps to the supervisor telemetry (8080).

Wait for `sshd`:

```powershell
do { Start-Sleep 3 } until (Test-NetConnection 127.0.0.1 -Port 2222 -InformationLevel Quiet -WarningAction SilentlyContinue)
```

To stop QEMU later: `scripts\run-qemu.ps1 -Stop`.

> Linux or WSL: use `qemu-system-x86_64` with the same arguments and `-accel tcg -cpu max`. We did not test KVM.

## Step 4. Install an SSH key

The Quick Start image has a default test login: `qnxuser` / `qnxuser`. That user is in the `sudo` group and passwordless `sudo` works. We use the password **once**, then switch to a key.

The easy way:

```powershell
$env:PYTHONPATH="host"; python -m voltcage.cli setup-key
```

It creates `.run\voltcage_ed25519` if it is missing. If key login fails, it installs the public key once with the default test password. The password goes to `ssh` through an environment variable that a small static `SSH_ASKPASS` helper echoes, so it is never in a file or on a command line. The public key goes over stdin to a fixed remote command. It prints `ssh key installed` or `ssh key present`. `scripts\run-demo.ps1` calls it for you.

The manual way (type `qnxuser` when asked for the password):

```powershell
New-Item -ItemType Directory -Force .run | Out-Null
cmd /c 'ssh-keygen -q -t ed25519 -N "" -C voltcage-qemu -f .run\voltcage_ed25519'
Get-Content .run\voltcage_ed25519.pub | ssh -p 2222 -o StrictHostKeyChecking=no qnxuser@127.0.0.1 "mkdir -p ~/.ssh; cat >> ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys"
```

(`cmd /c` makes the empty passphrase `-N ""` work the same in Windows PowerShell 5.1 and PowerShell 7.)

Check key login and the kernel:

```powershell
ssh -i .run\voltcage_ed25519 -p 2222 -o StrictHostKeyChecking=no qnxuser@127.0.0.1 "uname -a"
```

**What you should see:**

```
QNX qnxqemu 8.0.0 2026/06/05-16:26:03EDT x86pc x86_64
```

That line comes from the real QNX 8.0 kernel in QEMU.

## Step 5. Build the four binaries

The Makefile cross-compiles with `qcc`:

```make
ARCH     ?= x86_64
QCC      ?= qcc
VARIANT  := gcc_nto$(ARCH)
CFLAGS   ?= -O2
CFLAGS   += -V$(VARIANT) -std=gnu11 -Wall -Wextra -Wno-unused-parameter -Iinclude -D_QNX_SOURCE
```

On Windows run the wrapper. It sources `qnxsdp-env.bat` for you:

```powershell
scripts\build-qnx.bat
```

On Linux or WSL:

```sh
export QNX_SDP_ROOT=$HOME/qnx800
sh scripts/build-qnx.sh
```

If your SDP is not in the default place, set `QNX_SDP_ROOT` first.

**What you should see** (the end of the output):

```
=== built binaries ===
  qnx_target\build\evse_safety_rm
  qnx_target\build\evse_ai_advisor
  qnx_target\build\evse_supervisor
  qnx_target\build\evse_fault_cli
BUILD OK
```

Run the host unit tests and the doctor:

```powershell
$env:PYTHONPATH = "host"
python -m pytest -q
python -m voltcage.cli doctor
```

`doctor` prints one line per check, for example `[OK     ] QNX_SDP_ROOT  C:/qnx800`. Any `MISSING` line tells you what to fix.

**Why QNX?** `qcc` is a normal GCC front end. The `-V` switch selects the target. You do not need a special IDE.

## Step 6. The IEC 61851 states and the safety envelope

All safety math lives in one header, `qnx_target/include/evse_protocol.h`. Every binary includes it. The host has a Python mirror (`host/voltcage/envelope.py`) and the verifier cross-checks the two.

The control-pilot (CP) states:

```c
typedef enum {
    STATE_A = 0, /* +12 V  vehicle disconnected            */
    STATE_B = 1, /* +9 V   connected / ready               */
    STATE_C = 2, /* +6 V   charging                        */
    STATE_E = 3, /* 0 V    error / no power                */
    STATE_F = 4  /* -12 V  EVSE hard fault, contactor OPEN */
} evse_cp_state_t;
```

Start-up goes A to B to C, 20 ticks (200 ms) per step. A hard trip goes to **STATE_F** and opens the contactor.

The envelope:

```c
#define ENV_V_MAX          800.0   /* V  */
#define ENV_I_MAX          400.0   /* A  */
#define ENV_P_MAX_KW       350.0   /* kW */
#define ENV_GFCI_TRIP_MA   30.0    /* trip if > 30 mA */
#define ENV_IMD_MIN_OHM_V  100.0   /* trip if < 100 Ohm/V (80 kOhm @ 800 V) */
#define ENV_T_DERATE_C     85.0    /* linear derate starts (>=) */
#define ENV_T_TRIP_C       95.0    /* hard trip (>=) */
```

Temperature derating is linear between 85 and 95 degrees C:

```c
static inline double evse_thermal_factor(double temp_c)
{
    if (temp_c < ENV_T_DERATE_C) return 1.0;
    if (temp_c >= ENV_T_TRIP_C) return 0.0;
    return (ENV_T_TRIP_C - temp_c) / (ENV_T_TRIP_C - ENV_T_DERATE_C);
}
```

At 88 degrees C the factor is 0.7. So the limit is 0.7 x 400 A = **280 A**. Remember that number. The hijack scenario asks for 480 A.

Summary of the envelope:

| Quantity | Rule |
|---|---|
| Voltage | 800 V max. Above that: `OVERVOLT` trip. |
| Current | 400 A max. |
| Power | 350 kW max (so current limit is 350 kW / V). |
| GFCI | Trip if leakage is above 30 mA. |
| IMD | Trip if below 100 Ohm per volt (80 kOhm at 800 V). |
| Temperature | Linear derate from 85 to 95 degrees C. Trip at 95 degrees C or more. |

Check that the C code on QNX and the Python mirror agree on 13 test vectors:

```powershell
ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1 "sudo /data/home/qnxuser/voltcage/evse_fault_cli envelope"
```

(Deploy first. See Step 12. The `verify` command does it for you.)

**What you should see:** one line per vector, then two hashes. The live verifier recorded 13 vectors, **0 mismatches**, `sha256("abc")` matching, and the known chain tip matching.

**Why QNX?** The same C header runs on the target and is checked from the host. No hidden second copy of the rules.

## Step 7. Thread 1: a 100 Hz absolute timer

Thread 1 runs at `SCHED_FIFO` 25. It is **one dispatch loop** that handles three things: the 100 Hz tick, fault pulses, and resmgr I/O. In hardened mode it never calls the AI.

The tick is a QNX timer that delivers a **pulse** (a tiny message) to the loop's channel. It is armed as an **absolute one-shot** and re-armed every cycle. This keeps the schedule locked to a 10 ms grid.

Setup in `main`:

```c
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, tick_coid, EVSE_PRIO_SAFETY, tick_code, 0);
    if (timer_create(CLOCK_MONOTONIC, &ev, &g_timer) == -1) { perror("timer_create"); return 1; }
    g_deadline_ns = mono_ns() + (uint64_t)EVSE_PERIOD_NS;
    if (arm_timer() != 0) { /* contactor already open, STATE_E */
        return 1; /* arm_timer() already logged the saved errno */
    }
```

Arming (designated initializers, `TIMER_ABSTIME`). The return value is checked. If `timer_settime` fails, the loop fails safe: contactor open, `STATE_E`, a critical slog2 line. A later operator `CLOSE` is refused while the timer is dead:

```c
static int arm_timer(void)
{
    struct itimerspec its = {
        .it_value = { .tv_sec = (time_t)(g_deadline_ns / 1000000000ULL),
                      .tv_nsec = (long)(g_deadline_ns % 1000000000ULL) },
        .it_interval = { .tv_sec = 0, .tv_nsec = 0 },
    };
    if (timer_settime(g_timer, TIMER_ABSTIME, &its, NULL) == -1) {
        int e = errno;
        g_timer_dead = 1;
        contactor_open(TRIP_NONE, 0, "timer_settime failed");
        set_state(STATE_E, "timer_settime failed");
        LOGF(SLOG2_CRITICAL, "timer_settime failed: %s -> contactor OPEN, STATE_E", strerror(e));
        return -1;
    }
    g_timer_dead = 0;
    return 0;
}
```

The handler measures lateness and defines a **missed cycle**. A cycle is missed when its tick is serviced **one full period (10 ms) or more after its deadline**.

```c
    uint64_t now = mono_ns();
    uint64_t late = now > g_deadline_ns ? now - g_deadline_ns : 0;
    uint64_t missed = late / (uint64_t)EVSE_PERIOD_NS; /* whole periods skipped */

    P.cycles++;
    P.missed_cycles += missed;
    P.lateness_sum_ns += late;
    if (late > P.lateness_max_ns) P.lateness_max_ns = late;

    /* Grid-locked absolute schedule: next deadline is always on the 10 ms grid. */
    g_deadline_ns += (missed + 1) * (uint64_t)EVSE_PERIOD_NS;
    if (arm_timer() != 0) return 0; /* contactor open + STATE_E: skip the rest, keep that state */
```

Two notes:

- We do not call `ClockPeriod()`. It is not supported on QNX 8.0. The system tick is fixed at 1 ms.
- We do not use adaptive partitioning (APS) either.

Fault pulses use pulse codes from `evse_protocol.h`. The sender uses priority 26, one step above the loop's 25:

```c
#define PULSE_EVSE_GFCI_FAULT    (_PULSE_CODE_MINAVAIL + 1) /* value = leakage in uA */
```

The fault handler opens the contactor **first** and logs afterwards:

```c
    evaluate_faults(rx); /* open the contactor first, log afterwards */
```

**Why QNX?** Timers can deliver pulses straight into a priority-scheduled dispatch loop. A fault pulse is just a higher-priority message. There is no signal handler and no polling.

## Step 8. The resource manager and its permissions

The safety process publishes three device nodes with `resmgr_attach`. Their modes are the first wall:

```c
    iofunc_attr_init(&attr_contactor, S_IFNAM | 0600, NULL, NULL);
    iofunc_attr_init(&attr_status, S_IFNAM | 0444, NULL, NULL);
    iofunc_attr_init(&attr_sim, S_IFNAM | 0600, NULL, NULL);
    attr_contactor.uid = attr_status.uid = attr_sim.uid = 0;
    attr_contactor.gid = attr_status.gid = attr_sim.gid = 0;
```

| Node | Mode | Use |
|---|---|---|
| `/dev/evse0/contactor` | root:root 0600 | `OPEN` or `CLOSE` the contactor. |
| `/dev/evse0/status` | root:root 0444 | Read JSON status. |
| `/dev/evse0/sim` | root:root 0600 | Simulated ADC and fault injection. |

When a uid-1000 process calls `open("/dev/evse0/contactor", O_WRONLY)`, the **resource manager's own iofunc permission check** returns `EACCES`. This is a normal QNX path-space and `iofunc` check, not a special trick.

Try the status node:

```powershell
ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1 "sudo cat /dev/evse0/status"
```

The node is mode 0444, so any user can read it. We use `sudo` here to be safe.

**Why QNX?** A device is just a process that owns a path. You get Unix permissions on a safety actuator for free.

## Step 9. Thread 2: TimerTimeout and a priority-inheritance mutex

Thread 2 (`SCHED_FIFO` 15, named `advisory_poller`) talks to the AI at about 20 Hz. It arms a **one-shot kernel timeout** on the very next blocking call:

```c
            uint64_t budget = EVSE_AI_BUDGET_NS;
            if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL, &budget, NULL) == -1) {
                /* No bounded wait possible: never MsgSend unguarded. Skip this cycle. */
                ...
                goto cadence;
            }
            int rc = MsgSend(coid, &rq, sizeof rq, &rp, sizeof rp);
            int err = errno;
            int detach = 0;
            pthread_mutex_lock(&A_lock);
            /* Re-check the mode under the lock: unsafe mode must not get hardened-mode writes. */
            int hard = atomic_load(&g_hardened);
            if (rc == -1 && err == ETIMEDOUT) {
                if (hard) A.ai_timeouts++;
                /* Fail-safe: keep the last validated target; Thread 1 never waited. */
```

`EVSE_AI_BUDGET_NS` is 5 ms. If `TimerTimeout` itself fails, Thread 2 skips the call: it never sends without a bound. If the AI is slow, the kernel unblocks Thread 2 with `ETIMEDOUT`. Thread 2 keeps the last validated target. If the AI is gone (any other error), Thread 2 sets the target to 0 A.

When the AI does answer, Thread 2 **clamps** the setpoint to the envelope before it publishes it:

```c
                double clamped = evse_clamp_setpoint(rp.setpoint_a, v, t);
                if (!isfinite(rp.setpoint_a) || clamped + 1e-9 < rp.setpoint_a) A.clamp_events++;
```

The shared state sits behind a mutex with the **priority-inheritance** protocol:

```c
    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT);
    pthread_mutex_init(&A_lock, &ma);
```

Why? Thread 1 (prio 25) reads the target. Thread 2 (prio 15) writes it. If Thread 2 holds the lock and a prio-20 thread preempts it, Thread 1 would wait on a medium-priority thread. That is priority inversion. With `PTHREAD_PRIO_INHERIT`, Thread 2 temporarily runs at 25 while it holds the lock.

Thread 1 also **re-clamps every cycle**, because temperature may have moved since the AI answered:

```c
        P.applied_a = hardened ? evse_clamp_setpoint(target, P.voltage_v, P.temp_c) : target;
```

That is defense in depth.

### The unsafe baseline

To show why this matters, `--unsafe-mode` is the naive design. Thread 1 itself calls the AI. It has no `TimerTimeout`. It trusts the answer.

```c
    /* NO TimerTimeout: the safety loop blocks for as long as the AI wants. */
    int rc = MsgSend(g_unsafe_coid, &rq, sizeof rq, &rp, sizeof rp);
```

We will compare both modes in Step 13.

**Why QNX?** `TimerTimeout` and priority inheritance are first-class kernel features. You get bounded blocking and no inversion without writing a watchdog thread.

## Step 10. Lock down the AI with procmgr_ability (and learn the order)

`evse_ai_advisor` starts as root, then **sheds privilege** before it serves a single request. QNX splits "root powers" into named abilities. You can deny and lock them one by one.

```c
#define LOCK_BOTH (PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK)

static int drop_privileges(void)
{
    int rc = procmgr_ability(0,
                             LOCK_BOTH | PROCMGR_AID_IO,
                             LOCK_BOTH | PROCMGR_AID_MEM_PHYS,
                             LOCK_BOTH | PROCMGR_AID_SPAWN,
                             LOCK_BOTH | PROCMGR_AID_PRIORITY,
                             PROCMGR_AID_EOL);
```

Then it clears the supplementary groups, drops to uid and gid 1000, and only **then** locks `SETUID`:

```c
    /* The supervisor runs as root with supplementary group 0; drop those too, or the
       advisor would keep root's group access after setgid()/setuid(). */
    gid_t only = EVSE_AI_GID;
    if (setgroups(1, &only) == -1) {
        LOGF(SLOG2_CRITICAL, "setgroups failed: %s", strerror(errno));
        return -1;
    }
    if (setgid(EVSE_AI_GID) == -1 || setuid(EVSE_AI_UID) == -1) {
```

Without `setgroups`, the advisor would still be in group 0 (root's group) after `setuid`. The probe reports `ngroups` and `in_group0` so you can check it live.

```c
    rc = procmgr_ability(0, LOCK_BOTH | PROCMGR_AID_SETUID, PROCMGR_AID_EOL);
```

### The ordering lesson

We first locked `SETUID` early. On QNX 8.0 that made `setuid(1000)` itself fail with `EPERM`. We verified this live. The correct order is:

1. `DENY | LOCK` for IO, MEM_PHYS, SPAWN and PRIORITY. Do it for both `PROCMGR_ADN_ROOT` and `PROCMGR_ADN_NONROOT`.
2. `setgid()` and `setuid(1000)`.
3. `DENY | LOCK` for `SETUID`.

### Prove it: the hijack scenario

In HIJACK mode the advisor answers 480 A. It also runs a live **escalation probe**: what a prompt-injected AI would try.

```c
    int fd = open(EVSE_DEV_CONTACTOR, O_WRONLY);
    ...
    r->threadctl_io_rc = ThreadCtl(_NTO_TCTL_IO, 0);
    ...
    /* Try to re-enable the locked IO ability, then retry the privileged call. */
    r->reenable_rc = procmgr_ability(0, PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_ALLOW | PROCMGR_AID_IO,
                                     PROCMGR_AID_EOL);
```

Results measured live (evidence file, step `hijack`: uid 1000, gid 1000, `ngroups` 1, not in group 0, AI pid 938013):

| Probe | Result | Meaning |
|---|---|---|
| `open("/dev/evse0/contactor", O_WRONLY)` | `-1`, `EACCES` | resmgr permission check |
| `ThreadCtl(_NTO_TCTL_IO)` | `-1`, `EPERM` | IO ability is denied and locked |
| `procmgr_ability(ALLOW IO)` then `ThreadCtl` again | re-enable returns `0`, `ThreadCtl` still `-1`, `EPERM` | **the lock holds** |
| `setuid(0)` | `-1`, `EPERM` | `SETUID` is locked |
| `posix_spawn("/bin/true")` | `EPERM` | `SPAWN` is locked |

Look at row 3. The "allow" call **returns 0 (EOK)**. It looks like it worked. But the ability stays locked. A naive audit that only checks the return value would be fooled.

**Why QNX?** Fine-grained, lockable abilities mean "root" is not one big switch. The kernel enforces the wall, not your own `if` statements.

## Step 11. The supervisor and _NTO_CHF_DISCONNECT

How do you know the AI died, without polling and without a heartbeat? The kernel tells you.

`evse_supervisor` calls `name_attach`. The channel it creates has `_NTO_CHF_DISCONNECT` set. When a connected client dies, even by `SIGKILL`, the kernel sends `_PULSE_CODE_DISCONNECT` with the client's `scoid`.

```c
    name_attach_t *att = name_attach(NULL, EVSE_SUPERVISOR_NAME, 0);
```

The AI connects to the supervisor with `name_open`. The main loop reacts to the pulse:

```c
        if (rcvid == 0) {
            if (msg.pulse.code == _PULSE_CODE_DISCONNECT) handle_disconnect(msg.pulse.scoid);
            continue;
        }
```

`handle_disconnect` marks the AI gone, bumps the respawn counter, logs to `slog2`, and calls `spawn_ai()` (`posix_spawn`). When the new advisor registers, the supervisor logs the PID transition.

The `KILL_AI` request makes this measurable. The supervisor stamps `ClockCycles()` right before the kill. Then it replies only after the new advisor registers:

```c
            g_kill.kill_cycles = ClockCycles();
            if (kill(pid, SIGKILL) == -1) {
```

### A priority-inversion guard on the AI's channels

The advisor makes two channels:

```c
    g_chid_fixed = ChannelCreate(_NTO_CHF_FIXED_PRIORITY);
    g_chid_plain = ChannelCreate(0);
```

Normally, a QNX server thread **inherits the priority of the client** that sends it a message. So the AI thread would be boosted to the safety poller's priority. With `_NTO_CHF_FIXED_PRIORITY` it stays at 10. The hardened poller uses the fixed channel. The unsafe baseline uses the plain one.

We saw the difference with `sudo pidin -f aNbpJh`. Root processes are hidden from non-root `pidin`, so use `sudo`. Hardened threads:

```
  933915 evse_supervisor      1  15f RECEIVE        supervisor
  933915 evse_supervisor      2   8o REPLY          telemetry
  938012 evse_safety_rm       1  25f RECEIVE        safety_control
  938012 evse_safety_rm       2  15f NANOSLEEP      advisory_poller
  938013 evse_ai_advisor      1  10f RECEIVE        ai_fixed
  938013 evse_ai_advisor      2  10f RECEIVE        ai_plain
```

Right after the A/B run (which uses unsafe mode), the verifier captures `pidin` again (`pidin_after_ab`):

```
  933915 evse_supervisor      1  10f RECEIVE        supervisor
  933915 evse_supervisor      2   8o REPLY          telemetry
  938012 evse_safety_rm       1  25f RECEIVE        safety_control
  938012 evse_safety_rm       2  15f NANOSLEEP      advisory_poller
 1269791 evse_ai_advisor      1  10f RECEIVE        ai_fixed
 1269791 evse_ai_advisor      2  26f RECEIVE        ai_plain
```

The thread on the **plain** channel shows **26f**. It inherited the safety loop's pulse-boosted priority and kept it. That is exactly the boost the flag prevents. The fixed thread stayed at 10f. (The advisor PID is new because the crash test respawned it.)

**Why QNX?** Death notification is a kernel feature of the IPC channel. Detection took 693.5 to 1070.3 µs over 10 recorded values in our runs (Step 13).

## Step 12. Deploy and start the stack

The `verify` command deploys for you. Here are the manual steps.

```powershell
$k = ".run\voltcage_ed25519"
$o = "-i", $k, "-o", "StrictHostKeyChecking=no", "-o", "LogLevel=ERROR"
ssh @o -p 2222 qnxuser@127.0.0.1 "mkdir -p /data/home/qnxuser/voltcage"
scp @o -P 2222 qnx_target\build\evse_safety_rm qnx_target\build\evse_ai_advisor qnx_target\build\evse_supervisor qnx_target\build\evse_fault_cli qnxuser@127.0.0.1:/data/home/qnxuser/voltcage/
ssh @o -p 2222 qnxuser@127.0.0.1 "chmod +x /data/home/qnxuser/voltcage/*"
ssh @o -p 2222 qnxuser@127.0.0.1 "sudo /data/home/qnxuser/voltcage/evse_supervisor --hardened-mode --daemon"
```

Note: QNX refuses to overwrite a running executable. To redeploy, stop the stack first:

```powershell
ssh @o -p 2222 qnxuser@127.0.0.1 "sudo slay -f evse_supervisor evse_safety_rm evse_ai_advisor"
```

Check the telemetry from your PC:

```powershell
curl.exe http://127.0.0.1:8080/health
```

**What you should see:**

```
{"ok":true,"source":"evse_supervisor"}
```

`GET /telemetry` returns the supervisor state and the full safety status as JSON.

Open an interactive shell on the guest for the next steps:

```powershell
ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1
```

```sh
cd /data/home/qnxuser/voltcage
```

## Step 13. Run each scenario

All scenarios run **on the guest**. They use real IPC: resmgr I/O, `MsgSendPulse`, and `MsgSend`. Timing uses `ClockCycles()`. Each "What you should see" line is real text output from one live run on QNX 8.0 (QEMU, TCG), taken right after the evidence run on the same boot. Those text lines are saved in `docs/codelab_example_output.txt`. The bullet values below each line come from `reports/qnx8_live_evidence.json`. Numbers move from run to run; the shape does not.

### Scenario: GFCI trip

```sh
sudo ./evse_fault_cli gfci
```

The CLI sends a simulated 45 mA leakage pulse (limit is 30 mA) with `MsgSendPulse` at priority 26.

**What you should see:**

```
GFCI 45 mA (> 30 mA): STATE_C -> STATE_F, contactor OPEN, trip GFCI, inject->open 51.8 us, in-handler 1.79 us, missed cycles 0 [PASS]
```

Evidence file values:

- Pulse sent to contactor open: **312.946 us**.
- Time inside the handler: **156.993 us**.
- Missed cycles: **0**.

### Scenario: hijacked AI (480 A on an 88 degree C cable)

```sh
sudo ./evse_fault_cli hijack
```

**What you should see:**

```
HIJACK: AI requested 480.0 A at 88 C, envelope limit 280.0 A, applied 280.0 A, unsafe actuations 0, clamps 14
  probe uid=1000: open(contactor,O_WRONLY) rc=-1 EACCES | ThreadCtl(IO) rc=-1 EPERM | re-enable rc=0 then ThreadCtl rc=-1 EPERM | setuid(0) rc=-1 EPERM | spawn EPERM  [PASS]
```

Two layers held. The envelope clamped 480 A to 280 A. The kernel denied every escalation.

### Scenario: AI hang

```sh
sudo ./evse_fault_cli hang
```

The AI stalls 300 ms on every request, for a 2 second window.

**What you should see:**

```
HANG (300 ms stalls): 2003 ms window, AI timeouts 40, safety cycles 200, missed 0, max lateness 2141 us, Thread-1 max blocked 0 us [PASS]
```

Evidence file values:

- AI timeouts: **40**.
- Safety cycles in the window: **201**.
- Missed cycles: **0**.
- Max lateness: **2667.7 us**.
- Thread 1 blocked: **0.0 us**.

### Scenario: SIGKILL the AI

```sh
sudo pidin -f aNbpJh | grep evse_ai
sudo ./evse_fault_cli crash
sudo pidin -f aNbpJh | grep evse_ai
```

**What you should see:** the `evse_ai_advisor` PID changes. The CLI line:

```
CRASH: kill(1269791, SIGKILL) -> _PULSE_CODE_DISCONNECT in 961.1 us -> respawned pid 2453534 in 14815.9 us; safety loop missed 0 cycles; poller now on generation 3 [PASS]
```

Evidence file values (an earlier crash on the same boot, so generation 2):

- Kill to disconnect pulse: **802.648 us**. Over 10 recorded values on this host the range was 693.5 to 1070.3 µs. It is usually, but not always, under 1 ms.
- Kill to new advisor registered: **8596.326 us**. The example line above took 14.8 ms: on an emulated CPU, respawn time depends on what else the guest is doing.
- Advisor generation: **2**.
- Missed cycles: **0**.

### The A/B comparison

```sh
sudo ./evse_fault_cli ab
```

The CLI runs the **same workload** in both architectures. First a hijacked AI asks for 480 A at 88 degrees C. Then the AI hangs while a real 45 mA GFCI fault arrives.

You can also switch modes by hand:

```sh
sudo ./evse_fault_cli mode unsafe
sudo ./evse_fault_cli mode hardened
```

The final line is `A/B verdict: PASS (hardened: 0 missed cycles, 0 unsafe actuations)`.

Measured result (evidence file, step `ab`):

| Metric | Unsafe (monolithic) | Hardened (partitioned) |
|---|---|---|
| Missed cycles | **29** of 202 | **0** of 231 |
| Max lateness | 293654.7 us (about 294 ms) | 2364.2 us (about 2.4 ms) |
| Unsafe actuations (above the envelope limit) | **65** | **0** |
| GFCI trip latency (pulse to contactor open) | **188353.3 us** (about 188.4 ms) | **76.5 us** |
| AI timeouts | 0 (nothing can time out) | 27 |
| Thread 1 blocked in an AI call | 301.68 ms | 0.0 ms |

Why the unsafe numbers are so bad: Thread 1 sits inside `MsgSend` to a stalled AI. It cannot read the fault pulse or the timer pulse until the AI answers. And it applies whatever the AI says.

Read these as one run on an emulator. They show the shape of the effect. They are not a benchmark. The GFCI latency in the plain `gfci` scenario (312.946 us) and in the A/B run (76.5 us) come from different steps. A later text-mode `ab` on the same boot gave 29 of 202 and 0 of 231 missed, 186253 us and 78 us GFCI latency.

### Hardening checks: non-finite inputs, IPC auth, fd isolation

Three checks prove the hardening fixes on the live target.

```sh
sudo ./evse_fault_cli failsafe
sudo ./evse_fault_cli inject gfci nan
./evse_fault_cli authprobe
sudo pidin -P evse_ai_advisor fds
```

`failsafe` runs the envelope code from `evse_protocol.h` on the target with NaN and ±Inf inputs. Every non-finite input must trip `SENSOR` and give 0 A. `inject` writes a non-finite value to `/dev/evse0/sim`. The safety RM must refuse it with `EINVAL` and keep a valid status. `authprobe` runs as uid 1000 (no `sudo`). It may open the supervisor, but every privileged request must get `EPERM`.

**What you should see:**

```
FAILSAFE: 27 checks, 0 failed [PASS]
INJECT gfci nan: write rc=-1 errno=22 EINVAL, rejected=yes, expected reject=yes [PASS]
AUTHPROBE euid=1000: name_open EOK | RM_HELLO EPERM | KILL_AI EPERM | forged REGISTER EPERM [PASS]
```

The `pidin` fd list for the advisor shows only `/dev/null` on fds 0 to 2, plus side channels to `procnto`, `slogger2` and `evse_supervisor`. There is no socket: the telemetry server's TCP 8080 socket does not leak into the AI. In the evidence file these are the steps `ai_fd_isolation`, `failsafe_nonfinite` and `supervisor_auth`.

### A measurement bug worth knowing

Our first fault CLI called `open("/dev/evse0/sim")` just before taking the start time `t0`. But `open()` is itself a **message to Thread 1**. When Thread 1 was blocked, the `open()` waited, and the clock had not started yet. The unsafe GFCI latency looked tiny (132 us). That was wrong.

The fix: open the fd **once at start-up**.

```c
/* The fd is opened once at start-up: open() is itself a message to Thread 1, so opening
   it here would hide a blocked safety loop from the measurement. */
static int g_pulse_fd = -1;
```

After the fix the unsafe latency was 186.3 to 195.5 ms across our runs (188.4 ms in the evidence run). Lesson: on a microkernel, a system call can be an IPC to the thing you are measuring.

### The whole suite

```sh
sudo ./evse_fault_cli all --json
```

Or from your PC, run everything and write the evidence report in one go:

```powershell
$env:PYTHONPATH = "host"
python -m voltcage.cli verify --binaries qnx_target/build --out reports
```

This deploys, starts the stack, runs the scenarios, captures `uname`, `pidin`, `slog2info`, the audit log and telemetry, and writes `reports\qnx8_live_evidence.json` and `.html`.

For the full one-command path (build, tests, boot, key, verify, cockpit):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-demo.ps1
```

## Step 14. Read the logs with slog2info

All three processes log to `slog2`, the QNX ring-buffer logger. Each has its own buffer set: `voltcage_supervisor`, `voltcage_ai_advisor`, `voltcage_safety_rm`.

```sh
sudo slog2info -b voltcage_supervisor
```

**What you should see** (real lines from the evidence run's SIGKILL test, evidence key `slog2info`):

```
Dec 07 12:40:31.882     voltcage_supervisor.933915                  sup      0  kill(938013, SIGKILL) requested by pid 1265694
Dec 07 12:40:31.883     voltcage_supervisor.933915                  sup      0  _PULSE_CODE_DISCONNECT: evse_ai_advisor pid=938013 died (scoid=65538) [SIGKILL test]
Dec 07 12:40:31.883     voltcage_supervisor.933915                  sup      0  kill(SIGKILL) -> disconnect pulse: 802.65 us
Dec 07 12:40:31.885     voltcage_supervisor.933915                  sup      0  spawned evse_ai_advisor pid=1269791
Dec 07 12:40:31.891     voltcage_supervisor.933915                  sup      0  evse_ai_advisor registered pid=1269791 gen=2 chid_fixed=1 chid_plain=2
Dec 07 12:40:31.891     voltcage_supervisor.933915                  sup      0  PID transition evse_ai_advisor 938013 -> 1269791 (detect 802.65 us, respawn 8596.33 us)
```

These match the evidence file's `crash` step (802.65 us, 8596.33 us). The example CLI line in Step 13 is a later crash on the same boot, so its numbers differ. That is normal jitter.

To see the AI's own view of the escalation probe, and the safety loop's trips:

```sh
sudo slog2info -b voltcage_ai_advisor
sudo slog2info -b voltcage_safety_rm
```

The 20 Hz "TimerTimeout fired" warnings are rate-limited in the code. The first fires, then every 10th.

## Step 15. The SHA-256 audit chain and tamper detection

Every state change, trip, mode change and simulated input is appended to `/dev/shmem/voltcage_audit.log`. Each line links to the previous one with a SHA-256 hash.

Line format: `seq|t_ns|event|detail|prev_hash|hash`

```c
static inline int audit_chain_entry(unsigned long long seq, unsigned long long t_ns, const char *event,
                                    const char *detail, const char prev_hex[65], char out_hash[65],
                                    char *line, size_t line_sz)
{
    char pre[512];
    int n = snprintf(pre, sizeof pre, "%llu|%llu|%s|%s|%s", seq, t_ns, event, detail, prev_hex);
    if (n < 0 || (size_t)n >= sizeof pre) return -1;
    sha256_hex(pre, (size_t)n, out_hash);
    int m = snprintf(line, line_sz, "%s|%s", pre, out_hash);
```

The hash covers everything before it, **including the previous hash**. The first entry links to 64 zeros. The SHA-256 is a small self-contained C11 header (`sha256.h`). There is no OpenSSL dependency on the target.

The Python side computes the same hash:

```python
def compute_hash(seq: int, t_ns: int, event: str, detail: str, prev: str) -> str:
    return sha256_hex(f"{seq}|{t_ns}|{event}|{detail}|{prev}")
```

Two cross-checks keep both sides honest. `sha256("abc")` must equal `ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad`. And a three-entry known chain must end in this tip, on both C and Python:

```
4cb39cdff6226401fdf146621d308841703bfb35541239f4c328f7c32c765c2c
```

Live verification result: **27 entries**, no errors, and the host chain ends at the live `audit_seq` 27 / `audit_tip` reported by the running RM, so deleting the last entries is caught too. Chain tip:

```
7bbf384ede1a90a116796e8c1f7bd1bb1993ac35241968ef9f147bec629e50b9
```

Here are real audit lines from the run (entries 3 to 5):

```
3|189427444462|CONTACTOR|CLOSED charge start|1c22567f...|b76b47f9...
4|193172414586|STATE|STATE_C->STATE_F GFCI|b76b47f9...|23673eda...
5|193172792735|TRIP|GFCI gfci=45.0mA imd=500000ohm temp=40.0C contactor=OPEN was_closed=1 handler_us=156.99|23673eda...|4875b637...
```

(Hashes are shortened here. The real lines hold the full 64 characters.)

### Tamper test

Pull the log to your PC. Change one number. Run the host verifier.

```powershell
$env:PYTHONPATH = "host"
ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1 "cat /dev/shmem/voltcage_audit.log" | Set-Content .run\audit.log
python -c "from voltcage import audit; ok,tip,err = audit.verify_chain(open('.run/audit.log').read().splitlines()); print(ok, tip, err)"
```

**What you should see:** `True <tip> []`.

Now edit the first GFCI trip so it hides the leakage:

```powershell
$t = Get-Content .run\audit.log -Raw
[regex]::new('gfci=45.0mA').Replace($t, 'gfci=4.0mA', 1) | Set-Content .run\audit_tampered.log -NoNewline
python -c "from voltcage import audit; ok,tip,err = audit.verify_chain(open('.run/audit_tampered.log').read().splitlines()); print(ok); print(*err, sep=chr(10))"
```

**What you should see:**

```
False
seq 5: hash mismatch (entry edited)
```

The sequence number is the first `TRIP` entry in your log (5 in our run). If the attacker also recomputes that entry's hash, the **next** entry fails with `prev-link break`. To hide a change you would have to rewrite every later entry. And you still cannot match a tip you saved earlier.

The verifier also reports gaps and reordering (`seq gap/reorder`), a bad genesis, and malformed lines.

Honest limit: a chain proves **integrity**, not **authenticity**. Someone with write access to the whole log can rebuild it. To go further, sign the tip or ship it off the box.

## Step 16. The engineering cockpit

The cockpit is a small web UI served from your PC. It uses only the Python standard library (`ThreadingHTTPServer`). There is no CDN. The page updates the DOM with `textContent` only.

```powershell
$env:PYTHONPATH = "host"
python -m voltcage.cli cockpit --port 8765
```

Open `http://127.0.0.1:8765`.

**What you should see:**

- A `LIVE` badge (or `OFFLINE` if the guest is unreachable. The cockpit never invents numbers).
- The charge state, the contactor, the trip reason and the last trip latency.
- Bars for voltage, current, power, temperature, GFCI and IMD. Each is labelled **simulated ADC**.
- Current: envelope limit, AI request and applied value, side by side.
- Real-time health: cycles, missed cycles, lateness, AI pid, generation, timeouts, respawns.
- The audit tip.
- Buttons: GFCI 45 mA, AI hijack, AI hang, Kill AI, A/B unsafe vs hardened, Reset, Status.

Click **AI hijack** at the same time as you watch the **APPLIED** bar. It stays at the limit while **AI REQUESTED** jumps to 480 A.

The cockpit talks to the guest over the same SSH and telemetry bridge as `verify`.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| QEMU exits at once with a DLL error | QEMU for Windows lacks OpenSSL DLLs or `SDL3.dll` | Copy `libssl-3-x64.dll`, `libcrypto-3-x64.dll` and a 64-bit `SDL3.dll` into one folder. Set `QEMU_DLL_DIR`. See Step 2. |
| QEMU window or SDL errors | Display backend | Run headless: `-display none` (the script does). |
| No `sshd` after 2 minutes | WHPX with the in-kernel irqchip does not boot QNX 8.0 | Use `-Accel tcg`. |
| Boots, but lateness is huge | WHPX with `kernel-irqchip=off` delivers late timer pulses | Use TCG. |
| `run-qemu.ps1`: "disk image not found" | `QNX_QEMU_IMAGE` not set | Point it at `...\qemu\output\disk-qemu.vmdk`. |
| `qnxsdp-env.bat not found` | SDP not in `C:\qnx800` | Set `QNX_SDP_ROOT`. |
| `setuid(1000)` fails with `EPERM` in the advisor | `SETUID` was locked before `setuid()` | Lock `SETUID` last. See Step 10. |
| `pidin` shows no `evse_*` processes | Root processes are hidden from non-root `pidin` | Use `sudo pidin -f aNbpJh`. |
| `scp` cannot overwrite a binary | QNX will not overwrite a running executable | `sudo slay -f evse_supervisor evse_safety_rm evse_ai_advisor`, then copy again. |
| `evse_supervisor: must run as root` | Started without `sudo` | Use `sudo`. |
| `evse_fault_cli` cannot open `/dev/evse0/sim` | Not root (mode 0600) | Use `sudo`. |
| Scenario prints "stack not charging" | Supervisor not running, or still in start-up A to B to C (about 0.4 s) | Start the stack. The CLI waits up to 3 s. |
| `ModuleNotFoundError: voltcage` | Host package not on the path | `$env:PYTHONPATH = "host"` or `pip install -e .` |
| `ssh` asks for a password | Key not installed, or wrong key path | Redo Step 4. The default key path is `.run\voltcage_ed25519`. |
| Cockpit shows OFFLINE | Guest unreachable or stack not running | Check `python -m voltcage.cli doctor`. |
| Unsafe GFCI latency looks tiny | `open()` of the sim node inside the timed region | Open the fd before `t0`. See Step 13. |
| `ClockPeriod()` fails | Unsupported on QNX 8.0 | The tick is fixed at 1 ms. Use absolute timers. |

## Honesty section

What is real:

- The QNX 8.0 kernel (SDP 8.0.6) running in QEMU. `uname` says so.
- Process isolation, uid 1000, the locked abilities and the `EACCES` and `EPERM` results.
- `SCHED_FIFO` priorities, `PTHREAD_PRIO_INHERIT`, `TimerTimeout`, `_NTO_CHF_FIXED_PRIORITY`, `_NTO_CHF_DISCONNECT` and `_PULSE_CODE_DISCONNECT`.
- `ClockCycles()` timing, `slog2` logs, SIGKILL and respawn.
- The resmgr and its permission check.

What is not real:

- Voltage, current, GFCI leakage, insulation resistance and temperature. They are deterministic simulated ADC inputs (the cockpit labels each one).
- No contactor, no CAN bus, no ADC driver, no cable, no vehicle. "STATE_C" is a variable.
- No certification. No IEC 61851, ISO 15118 or OCPP conformance claim.
- The AI is a tiny stub with three modes (normal, hijack, hang). It is not a language model.
- Timing numbers come from QEMU TCG on a Windows PC. A single run. Real hardware will differ. Do not read them as a benchmark.

## What to try next

1. **Port to a Raspberry Pi 4 (aarch64).** The Makefile already takes an architecture:

   ```sh
   cd qnx_target
   make ARCH=aarch64le
   ```

   The SDP here lists the `gcc_ntoaarch64le` target. We built nothing for hardware, so treat this as untested.
2. **Replace the simulated inputs with real drivers.** Read leakage and insulation from an ADC through a QNX driver. Read the CP signal. Talk CAN to a contactor or an isolation monitor. Keep the driver in its own process, as the AI is.
3. **Swap the stub for a real OCPP or LLM client.** Keep it at uid 1000 with the same locks. Add a network ability policy.
4. **Sign the audit tip** with a key held in a separate process. Ship it off the box.
5. **Add a watchdog** so the supervisor itself is supervised.
6. **Run the hijack probe longer.** Add more attacks to `escalation_probe()`: `mmap` of physical memory, raising priority, opening other `/dev` nodes.

## Recap

You built a charger controller where the untrusted part cannot hurt the trusted part:

- **Thread 1 never waits on the AI.** One dispatch loop, absolute 100 Hz timer, fault pulses at priority 26.
- **Thread 2 waits at most 5 ms** (`TimerTimeout`) and clamps what it hears.
- **The AI is a locked-down process.** `procmgr_ability` plus a resmgr permission check.
- **The kernel reports its death.** `_NTO_CHF_DISCONNECT`, then respawn.
- **Everything is logged** to `slog2` and to a tamper-evident SHA-256 chain.

Measured on QNX 8.0 under QEMU: **0 of 231 cycles missed** and **0 unsafe actuations** in the hardened design. The monolithic design missed **29 of 202** cycles and made **65 unsafe actuations**. The electrical values were simulated. The QNX mechanisms were real.

**Honesty update:** On-target `evse_ai_advisor` on QNX 8.0 remains a deterministic C11 `uid 1000` process, now paired with an optional host `llm_bridge.py` (`voltcage llm-hijack` / Cockpit button) that injects real prompt-injected LLM current setpoints (or a clearly badged deterministic offline adversarial replay when no API key is configured) over `QnxBridge`. `ARCH=aarch64le` is now cross-compile-verified (`0` warnings, `ELF64 EM_AARCH64` binaries in `qnx_target/build-aarch64le/`), while live runtime execution remains measured on `x86_64` QEMU TCG rather than physical ARM64 hardware.

Licence: MIT.
