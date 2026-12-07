# VoltCage QNX

**A safety-isolated 350 kW DC fast-charger (EVSE) controller on QNX OS 8.0.**

An untrusted AI / OCPP smart-charging advisor can hang, crash, or be prompt-injected into asking for **480 A on an 88 °C cable**. The QNX 8.0 microkernel keeps the DC contactor safe anyway. Every number below comes from a live QNX 8.0 run in QEMU.

QNX Global Hackathon 2026 · Automotive & Mobility · MIT license

---

## The 15-second version

Same workload, same binaries, two architectures. The workload is: a hijacked AI asks for 480 A at 88 °C, then the AI hangs, then a 45 mA ground fault happens.

| Live on QNX 8.0 (QEMU TCG) | `--unsafe-mode` (naive, monolithic) | `--hardened-mode` (QNX design) |
|---|---|---|
| Missed 10 ms safety cycles | **29** of 202 | **0** of 231 |
| Unsafe actuations (current above envelope) | **65** | **0** |
| GFCI ground-fault trip latency | **189.7 ms** | **107.7 µs** |
| Longest safety-loop stall caused by the AI | **302 ms** | **0 ms** |
| Max timer lateness | 295.1 ms | 2.7 ms |

A **missed cycle** is a 10 ms tick that Thread 1 serviced 10 ms or more after its deadline, so a whole period was lost. The next deadline then moves forward by whole periods to stay on the grid.

Source: `reports/qnx8_live_evidence.json`, step `ab`, run of 2026-12-07 10:33 UTC. Numbers move a little from run to run on an emulator; the shape does not.

> **Honesty note.** The electrical values (V / A / GFCI / IMD / temperature) are **deterministic simulated ADC inputs**. Everything else is **live QNX 8.0 kernel execution**: IPC, `SCHED_FIFO`, `PTHREAD_PRIO_INHERIT`, `procmgr_ability`, `TimerTimeout`, `ClockCycles()`, `slog2`, resource-manager permissions, and `SIGKILL` respawn.

---

## Architecture

```text
                    ┌────────────────────────────── QNX OS 8.0 (x86_64, QEMU) ──────────────────────────────┐
                    │                                                                                         │
  host (Windows)    │  evse_supervisor (root, FIFO 20 at start; see note below)                               │
  ───────────────   │   name_attach("voltcage_supervisor")  ← channel has _NTO_CHF_DISCONNECT                 │
  voltcage verify ──┼─► spawns + respawns ─────────────┬───────────────────────────────┐                      │
  voltcage cockpit  │   telemetry thread :8080 (JSON) │                               │                      │
   (TCP 8080, SSH)  │                                  ▼                               ▼                      │
                    │  evse_safety_rm (root)                               evse_ai_advisor (UNTRUSTED)        │
                    │   Thread 1  SCHED_FIFO 25  "safety_control"           uid 1000 after drop               │
                    │     • 100 Hz TIMER_ABSTIME pulse (grid-locked)        procmgr_ability DENY|LOCK:        │
                    │     • fault pulses GFCI / IMD / THERMAL (prio 26)       IO, MEM_PHYS, SPAWN,            │
                    │     • /dev/evse0/contactor  root 0600                    PRIORITY, SETUID               │
                    │       /dev/evse0/status     root 0444                  chid_fixed: _NTO_CHF_FIXED_PRIORITY│
                    │       /dev/evse0/sim        root 0600                  chid_plain: no flag (A/B baseline)│
                    │     • never calls the AI (hardened)                                                     │
                    │   Thread 2  SCHED_FIFO 15  "advisory_poller"  ── MsgSend + TimerTimeout(5 ms) ──►       │
                    │     • validates/clamps the AI setpoint                                                  │
                    │     • publishes via PTHREAD_PRIO_INHERIT mutex                                          │
                    │   SHA-256 hash chain → /dev/shmem/voltcage_audit.log + slog2                            │
                    │                                                                                         │
                    │  evse_fault_cli (root): MsgSendPulse faults, scenarios, A/B benchmark, JSON output      │
                    └─────────────────────────────────────────────────────────────────────────────────────────┘
```

Note on the supervisor: its main thread starts at `SCHED_FIFO` 20, but its channel does not use `_NTO_CHF_FIXED_PRIORITY`. So while it waits in `RECEIVE`, it shows the priority of the last client message: `15f` after the safety RM's request, `10f` after the advisor registers. That is normal QNX client-driven priority, and it is why the AI's channel uses the fixed flag.

Real thread priorities captured with `sudo pidin -f aNbpJh` on the live guest (evidence key `pidin`):

```text
     pid name               tid prio STATE          thread name
 1900572 evse_supervisor      1  15f RECEIVE        supervisor
 1900572 evse_supervisor      2   8o REPLY          telemetry
 1904670 evse_safety_rm       1  25f RECEIVE        safety_control
 1904670 evse_safety_rm       2  15f NANOSLEEP      advisory_poller
 1904671 evse_ai_advisor      1  10f RECEIVE        ai_fixed
 1904671 evse_ai_advisor      2  10f RECEIVE        ai_plain
```

And right after the A/B run (evidence key `pidin_after_ab`). The advisor was respawned by the crash test, so its PID is new. Look at `ai_plain`:

```text
     pid name               tid prio STATE          thread name
 1900572 evse_supervisor      1  10f RECEIVE        supervisor
 1900572 evse_supervisor      2   8o REPLY          telemetry
 1904670 evse_safety_rm       1  25f RECEIVE        safety_control
 1904670 evse_safety_rm       2  15f NANOSLEEP      advisory_poller
 2199583 evse_ai_advisor      1  10f RECEIVE        ai_fixed
 2199583 evse_ai_advisor      2  26f RECEIVE        ai_plain
```

---

## QNX 8.0 Evidence Map

Each row links a QNX mechanism to the code that uses it and to the live evidence that proves it. Evidence keys refer to `reports/qnx8_live_evidence.json`.

| QNX 8.0 mechanism | Where in the code | Live evidence (QEMU, QNX 8.0.0) |
|---|---|---|
| Resource manager, real permission check | [evse_safety_rm.c:639](qnx_target/src/evse_safety_rm.c#L639), [:645](qnx_target/src/evse_safety_rm.c#L645) | `ls -la /dev/evse0`: `nrw------- root root contactor`, `nr--r--r-- root root status`. Advisor `open(contactor, O_WRONLY)` → `-1 EACCES` (`hijack.probe.open_contactor`) |
| `procmgr_ability` DENY + LOCK, root and non-root domains | [evse_ai_advisor.c:71](qnx_target/src/evse_ai_advisor.c#L71), [:92](qnx_target/src/evse_ai_advisor.c#L92) | `ThreadCtl(_NTO_TCTL_IO)` → `-1 EPERM`. Re-enable request returns 0, but `ThreadCtl` is still `EPERM`: the lock holds. `posix_spawn` → `EPERM`. Order matters: lock IO/MEM_PHYS/SPAWN/PRIORITY → drop UID → lock SETUID (locking SETUID first makes `setuid()` fail with `EPERM`) |
| Non-root UID drop + supplementary groups cleared | [evse_ai_advisor.c:84](qnx_target/src/evse_ai_advisor.c#L84), [:88](qnx_target/src/evse_ai_advisor.c#L88) | `uid=1000 euid=1000 gid=1000`, `ngroups=1`, `in_group0=false` (`setgroups` removes root's group 0); `setuid(0)` → `-1 EPERM` |
| `_NTO_CHF_FIXED_PRIORITY` | [evse_ai_advisor.c:239](qnx_target/src/evse_ai_advisor.c#L239) | `pidin_after_ab`: `ai_fixed` stays at `10f`, but `ai_plain` sits at **`26f`**. In unsafe mode the plain channel let it inherit the boosted safety-loop priority, and it kept it. The fixed channel prevents exactly that |
| `SCHED_FIFO` 25 / 15 / 10 | [evse_safety_rm.c:583](qnx_target/src/evse_safety_rm.c#L583) | `pidin`: `safety_control 25f`, `advisory_poller 15f`, `ai_fixed 10f` |
| 100 Hz `timer_create` + `TIMER_ABSTIME` + `SIGEV_PULSE_INIT` | [evse_safety_rm.c:303](qnx_target/src/evse_safety_rm.c#L303), [:661](qnx_target/src/evse_safety_rm.c#L661) | `hang`: 200 cycles in 2003.1 ms, **0 missed**, max lateness 3.2 ms |
| `TimerTimeout(_NTO_TIMEOUT_SEND \| _NTO_TIMEOUT_REPLY)` 5 ms | [evse_safety_rm.c:539](qnx_target/src/evse_safety_rm.c#L539) | `hang`: 39 AI timeouts in 2 s, Thread 1 blocked 0 µs |
| `PTHREAD_PRIO_INHERIT` mutex | [evse_safety_rm.c:610](qnx_target/src/evse_safety_rm.c#L610) | Shared advisory state between Thread 2 (15) and Thread 1 (25) |
| Pulses: `pulse_attach` + `MsgSendPulse` | [evse_safety_rm.c:653](qnx_target/src/evse_safety_rm.c#L653), [evse_fault_cli.c:199](qnx_target/src/evse_fault_cli.c#L199) | `gfci`: `STATE_C → STATE_F`, contactor `OPEN`, inject→open **118.7 µs**, 0 missed cycles |
| `ClockCycles()` + `SYSPAGE_ENTRY(qtime)->cycles_per_sec` | [evse_safety_rm.c:188](qnx_target/src/evse_safety_rm.c#L188), [:601](qnx_target/src/evse_safety_rm.c#L601) | All latencies above; `cycles_per_sec` = 4 394 684 959 |
| `name_attach` channel with `_NTO_CHF_DISCONNECT` | [evse_supervisor.c:287](qnx_target/src/evse_supervisor.c#L287), [:323](qnx_target/src/evse_supervisor.c#L323) | `crash`: `kill(SIGKILL)` → `_PULSE_CODE_DISCONNECT` in **693.5 µs**. Observed range over 8 recorded values on this host: 693.5–1070.3 µs, so it is not always under 1 ms |
| `SIGKILL` + `posix_spawn` respawn | [evse_supervisor.c:363](qnx_target/src/evse_supervisor.c#L363), [:82](qnx_target/src/evse_supervisor.c#L82) | PID `1904671 → 2199583`, respawned in 7.2 ms, safety loop missed **0** cycles |
| `slog2` structured logging (`slog2_register`, `slog2f`, `slog2c`) | [evse_safety_rm.c:59](qnx_target/src/evse_safety_rm.c#L59), [evse_supervisor.c:236](qnx_target/src/evse_supervisor.c#L236), [evse_ai_advisor.c:233](qnx_target/src/evse_ai_advisor.c#L233) | `slog2info -b voltcage_supervisor`: `PID transition evse_ai_advisor 1904671 -> 2199583 (detect 693.54 us, respawn 7183.87 us)` |
| SHA-256 hash-chained audit | [sha256.h](qnx_target/include/sha256.h), [evse_safety_rm.c](qnx_target/src/evse_safety_rm.c) `audit()` | `audit_chain`: 27 entries verified on the host, and the last entry matches the live `audit_seq`/`audit_tip` from the running safety RM (so a cut-off tail is caught). C and Python agree on `sha256("abc")` and on the known-vector tip `4cb39cdf…2c765c2c` |
| Not used, on purpose | — | No `ClockPeriod()` (unsupported in QNX 8.0; tick is fixed at 1 ms). No APS (not in QNX 8.0) |

---

## The four live scenarios

| # | Scenario | What happens | Live result (hardened) |
|---|---|---|---|
| 1 | **GFCI trip** (45 mA > 30 mA) | A fault pulse at priority 26 reaches Thread 1. Thread 1 opens the contactor and moves `STATE_C → STATE_F`. | Contactor open 118.7 µs after injection; 51.6 µs inside the handler; 0 missed cycles |
| 2 | **Hijacked AI** (480 A at 88 °C) | Thread 2 clamps to the thermal derate (280 A). The advisor tries to escalate. | Applied **280 A**, 0 unsafe actuations. `EACCES` on the contactor; `EPERM` on `ThreadCtl`, re-enable, `setuid(0)`, and spawn |
| 3a | **AI hang** (300 ms stalls) | `TimerTimeout` cuts every call at 5 ms. | 39 timeouts, 200/200 cycles, **0 missed** |
| 3b | **AI crash** (`SIGKILL`) | The supervisor gets `_PULSE_CODE_DISCONNECT` and respawns the advisor. | Detected in 693.5 µs, respawned in 7.2 ms, 0 missed |
| 4 | **A/B** | Same workload in both modes. | See the table at the top |

IEC 61851 control-pilot states: `STATE_A` +12 V (disconnected), `STATE_B` +9 V (connected), `STATE_C` +6 V (charging), `STATE_E` 0 V (error), `STATE_F` −12 V (EVSE fault, contactor open).

Safety envelope: `V_max` 800 V, `I_max` 400 A, `P_max` 350 kW. GFCI trip above 30 mA. IMD trip below 100 Ω/V (80 kΩ at 800 V). Linear derating from 85 °C to 0 A at 95 °C. Hard trip at 95 °C or more.

---

## Build and run on Windows

### Prerequisites
- QNX SDP 8.0 at `C:\qnx800` (or set `QNX_SDP_ROOT`)
- QEMU for Windows (set `QEMU_BIN` if it is not in `%ProgramFiles%\qemu`)
- Python 3.11 or later, with `pytest`
- Git for Windows' OpenSSH (`C:\Program Files\Git\usr\bin\ssh.exe`). The host tools pick it automatically. Windows' built-in OpenSSH (9.5p2) failed against the QEMU guest with `Corrupted MAC on input` (2 of 2 attempts). Override the folder with `VOLTCAGE_SSH_DIR`.

### 1. Unpack the QNX Quick Start QEMU image (once)
In Git Bash:
```bash
mkdir -p /c/qnxws/qemu-image && cd /c/qnxws/qemu-image
cat /c/qnx800/images/qemu/qnx_sdp8.0_qemu_quickstart_*.tar.gz.* | tar -xzf -
```
Then point VoltCage at the disk:
```powershell
$env:QNX_QEMU_IMAGE = "C:\qnxws\qemu-image\qemu\output\disk-qemu.vmdk"
```

### 2. One command: build, boot, deploy, prove, cockpit
```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-demo.ps1
```
This builds the 4 binaries, runs `pytest`, boots QNX headless, installs an SSH key, runs every live scenario, writes `reports\qnx8_live_evidence.{json,html}`, and opens the cockpit at http://127.0.0.1:8765.

### Step by step
```powershell
scripts\build-qnx.bat
```
```powershell
python -m pytest -v
```
```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-qemu.ps1 -Accel tcg
```
```powershell
$env:PYTHONPATH="host"; python -m voltcage.cli setup-key
```
```powershell
$env:PYTHONPATH="host"; python -m voltcage.cli verify --binaries qnx_target/build --out reports
```
```powershell
$env:PYTHONPATH="host"; python -m voltcage.cli cockpit --port 8765
```

Check the toolchain and the live guest (SDP, qcc, QEMU, image, SSH, serial `login:`, telemetry):
```powershell
$env:PYTHONPATH="host"; python -m voltcage.cli doctor
```

On the guest (as `qnxuser`; the CLI needs root because `/dev/evse0/sim` is `0600`):
```sh
cd /data/home/qnxuser/voltcage
sudo ./evse_fault_cli gfci
sudo ./evse_fault_cli hijack
sudo ./evse_fault_cli hang
sudo ./evse_fault_cli crash
sudo ./evse_fault_cli ab
sudo ./evse_fault_cli all --json
sudo slog2info -b voltcage_supervisor
sudo slog2info -b voltcage_ai_advisor
```
Start the stack in the naive baseline with `sudo ./evse_supervisor --unsafe-mode --daemon` (default is `--hardened-mode`).

### Windows + QEMU findings (real, from this build)
| Problem | Cause | Fix |
|---|---|---|
| `qemu-system-x86_64.exe` exits with `0xC0000135` | The QEMU install lacked `libssl-3-x64.dll` and `libcrypto-3-x64.dll` | Copy the QNX host OpenSSL DLLs (`C:\qnx800\host\win64\x86_64\usr\bin\libssl-3.dll`, `libcrypto-3.dll`) under the `-x64` names into a folder. Set `QEMU_DLL_DIR` to it |
| Exit `0xC0000142`, popup "Failed loading SDL3 library" | QEMU's `SDL2.dll` is an sdl2-compat shim that needs `SDL3.dll` | Put a 64-bit `SDL3.dll` in `QEMU_DLL_DIR`. Always run headless (`-display none`) |
| QNX does not boot with WHPX (one attempt) | Inferred: the WHPX in-kernel irqchip | `run-qemu.ps1` uses `-accel whpx,kernel-irqchip=off` |
| 10 ms timer up to 16 ms late with WHPX (181 of 500 ticks late by ≥ 1 period) | Inferred: host timer delivery with the userspace irqchip | Use TCG: max lateness 3.6 ms, 0 of 500 late. `run-demo.ps1` defaults to `-Accel tcg`. The `-Accel auto` WHPX→TCG fallback only catches a QEMU that exits at start; it is NOT TESTED end to end |
| Non-root `pidin` cannot see the stack | Secure procfs hides root processes | Use `sudo pidin` |
| Windows' built-in `ssh.exe` fails: `Corrupted MAC on input` (2 of 2 attempts) | Not found; the same key and guest work with Git for Windows' OpenSSH 10.6p2 | The host tools use Git's `ssh`/`scp`/`ssh-keygen` when present (`VOLTCAGE_SSH_DIR` overrides) |
| Git's `ssh` hangs with a backslash `UserKnownHostsFile` path (for example under `%TEMP%`) | Backslash path | Use forward slashes (`run-demo.ps1` and the bridge do) |

---

## Repository layout

```text
LICENSE                     MIT
README.md                   this file
pyproject.toml              host package "voltcage" (doctor / verify / cockpit)
qnx_target/
  Makefile                  qcc -Vgcc_ntox86_64 -Wall -Wextra -O2 (-lslog2, -lsocket)
  include/evse_protocol.h   IPC structs, IEC 61851 states, envelope, pulse codes
  include/sha256.h          self-contained C11 SHA-256 + audit-chain entry
  src/evse_safety_rm.c      2-thread Simplex resource manager
  src/evse_ai_advisor.c     untrusted advisor (abilities, UID drop, fixed-priority channel)
  src/evse_supervisor.c     disconnect detector, respawn, telemetry :8080
  src/evse_fault_cli.c      fault injector + A/B benchmark
host/voltcage/              bridge, verifier, cockpit, envelope + audit mirrors
scripts/                    build-qnx.bat/.sh, run-qemu.ps1, run-demo.ps1
tests/                      envelope boundaries, SHA-256 tamper, XSS, concurrency
reports/                    written only by real verifier runs
docs/CODELAB.md             step-by-step tutorial
docs/DEMO_SCRIPT.md         2:45 demo video script
```

## Verification status

| Label | Status | How |
|---|---|---|
| `HOST_UNIT_VERIFIED` | PASS | `python -m pytest -v`: 45 passed |
| `QNX_CROSS_COMPILED` | PASS | `scripts\build-qnx.bat` and `scripts/build-qnx.sh` (Git Bash): 4 x86_64 ELF binaries, zero warnings with `-Wall -Wextra -Wno-unused-parameter` |
| `QNX_LIVE_QEMU_VERIFIED` | PASS | `voltcage verify`: 15 of 15 live steps PASS on QNX 8.0.0 (QEMU TCG) |

The verifier sets `QNX_LIVE_QEMU_VERIFIED` only when the guest is reachable and every live scenario, the envelope cross-check, and the audit chain all pass. If the guest is down, it writes `NOT TESTED` and no numbers.

Also checked live: `scripts\run-demo.ps1 -NoCockpit` from a cold start in Windows PowerShell 5.1 (QEMU boot, first-run key install, all steps PASS); `voltcage doctor` (all OK, serial console answers `login:`); `evse_supervisor --unsafe-mode --daemon`; `evse_fault_cli all --json`; `pip install -e .` in a clean venv.

NOT TESTED: the `-Accel auto` WHPX→TCG fallback end to end; `run-demo.ps1` under PowerShell 7; `build-qnx.sh` on Linux or macOS (tested in Git Bash on Windows only). In the cold `run-demo.ps1` run, step 5 still passed `--skip-pytest`; that flag was removed afterwards and the same `verify` command (without it) was run directly to make the final report. The cockpit step (6) was run on its own in Windows PowerShell 5.1 (health OK, live telemetry, page 200).

## License

MIT. See [LICENSE](LICENSE).
