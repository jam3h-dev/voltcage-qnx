# VoltCage QNX - YouTube Demo Script

**Target length: 2:45 maximum.** QNX Global Hackathon 2026, Automotive and Mobility.

**One-line pitch:** an untrusted AI advisor can hang, die, or be prompt-injected. The QNX microkernel keeps the charger contactor safe anyway.

## Honesty rule (say it, show it)

- **Simulated:** voltage, current, GFCI, IMD and temperature. They are deterministic simulated ADC inputs.
- **Live QNX 8.0 kernel execution:** IPC, `SCHED_FIFO`, `PTHREAD_PRIO_INHERIT`, `procmgr_ability`, `TimerTimeout`, `ClockCycles`, `slog2`, SIGKILL respawn, resmgr permissions.

Put the line **"Electrical values: simulated. QNX mechanisms: live."** on screen as a lower third from 0:15 to the end. Say it once in the voice-over (0:15 shot).

All numbers below come from `reports/qnx8_live_evidence.json` (QNX 8.0, QEMU, TCG). Do not round them up or invent others.

## Timing table

| Time | On screen | Voice-over | Exact command typed |
|---|---|---|---|
| 0:00 - 0:15 | **Judge hook.** Full-screen two-column table, big type. Left: UNSAFE. Right: HARDENED. Rows: missed cycles `29 / 202` vs `0 / 231`. Unsafe actuations `65` vs `0`. GFCI trip `188.4 ms` vs `76.5 us`. | "Same workload. Same QNX 8.0 kernel. Left: one process. Twenty-nine missed real-time cycles, sixty-five unsafe current commands, a ground fault answered in 188 milliseconds. Right: isolated by QNX. Zero. Zero. About seventy-seven microseconds." | (none) |
| 0:15 - 0:30 | **Architecture diagram.** Four boxes: `evse_ai_advisor` (uid 1000, prio 10), `evse_safety_rm` (Thread 1 FIFO 25, Thread 2 FIFO 15), `evse_supervisor` (root), `/dev/evse0/contactor` (root 0600). Arrows: MsgSend with 5 ms TimerTimeout. DISCONNECT pulse. Lower third: "Electrical values: simulated. QNX mechanisms: live." | "This is a 350 kilowatt DC fast charger controller. The AI advisor is untrusted. Thread 1 never waits for it. Thread 2 asks with a five millisecond timeout. The supervisor watches it die. Electrical values are simulated. Every QNX mechanism you will see is live." | (none) |
| 0:30 - 0:45 | **Terminal:** SSH into the QEMU guest. `uname` output, then `pidin` with the four evse threads and their priorities. | "Real QNX 8.0 under QEMU. The safety loop runs at priority 25. The poller at 15. The AI at 10." | `ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1` then `uname -a` then `cd /data/home/qnxuser/voltcage` then `sudo pidin -f aNbpJh \| grep -E "evse\|pid"` |
| 0:45 - 1:05 | **GFCI trip.** Output line. Highlight `STATE_C -> STATE_F`, `contactor OPEN`, `inject->open` time, `missed cycles 0`. | "Inject forty-five milliamps of leakage. The limit is thirty. STATE C to STATE F. Contactor open in about a third of a millisecond. Zero missed cycles." | `sudo ./evse_fault_cli gfci` |
| 1:05 - 1:30 | **Hijack.** Highlight `AI requested 480.0 A`, `limit 280.0 A`, `applied 280.0 A`, `unsafe actuations 0`. Then the probe line: highlight `EACCES`, `EPERM`, and `re-enable rc=0 then ThreadCtl rc=-1 EPERM`. | "A prompt-injected AI asks for 480 amps on an 88 degree cable. The envelope allows 280. Applied: 280. Then it tries to break out. Open the contactor: EACCES, from the resource manager. Raise IO privilege: EPERM. It even re-enables the ability. The call returns zero, but the lock holds. EPERM again. Root, spawn: denied." | `sudo ./evse_fault_cli hijack` |
| 1:30 - 1:50 | **Hang.** Highlight `AI timeouts` (about 40), `missed 0`, `Thread-1 max blocked 0 us`. | "Now the AI freezes for three hundred milliseconds, over and over. TimerTimeout fires about forty times. The safety loop misses nothing. Zero blocked microseconds." | `sudo ./evse_fault_cli hang` |
| 1:50 - 2:10 | **SIGKILL + respawn.** Split screen. Before: `pidin` shows `evse_ai_advisor` PID `A`. Run crash line. After: `pidin` shows PID `B`. Then `slog2info` lines: `_PULSE_CODE_DISCONNECT` and `PID transition A -> B`. | "Now kill the AI with SIGKILL. The kernel sends a disconnect pulse in about one millisecond. The supervisor respawns it. New PID. Zero missed cycles. The PID transition is in slog2." | `sudo pidin -f aNbpJh \| grep evse_ai` then `sudo ./evse_fault_cli crash` then `sudo pidin -f aNbpJh \| grep evse_ai` then `sudo slog2info -b voltcage_supervisor \| tail -6` |
| 2:10 - 2:25 | **A/B table.** Run the command (cut to the finished output). Show the full side-by-side table and the line `A/B verdict: PASS`. | "The full A/B, same workload both ways. Unsafe: 29 missed cycles, 294 milliseconds of lateness. Hardened: zero missed, about two and a half milliseconds." | `sudo ./evse_fault_cli ab` |
| 2:25 - 2:33 | **Cockpit.** Browser at `127.0.0.1:8765`. `LIVE` badge, charge state, contactor, current bars (limit, AI requested, applied). Click **AI hijack**. Every gauge shows the "simulated ADC" tag. | "The cockpit shows it live. Click hijack: AI requested jumps to 480. Applied stays at the limit." | `python -m voltcage.cli cockpit` (started before recording; show the browser) |
| 2:33 - 2:39 | **Evidence report.** Open `reports/qnx8_live_evidence.html`. Show the three green labels: `HOST_UNIT_VERIFIED`, `QNX_CROSS_COMPILED`, `QNX_LIVE_QEMU_VERIFIED`. Show audit chain: 27 entries, no errors. | "Everything is recorded in an evidence report, with a SHA-256 audit chain. Twenty-seven entries. Verified from the host." | `start reports\qnx8_live_evidence.html` |
| 2:39 - 2:45 | **Closing card.** Logo text "VoltCage QNX". Repo path. Lines: "QNX isolation, measured." and "Electrical values simulated. QNX live." | "VoltCage QNX. Don't trust the AI. Let the kernel isolate it." | (none) |

Total: 2:45. If you run long, cut the cockpit shot first, then trim the architecture shot.

## Voice-over only (read in one go, about 2:40)

> Same workload. Same QNX 8.0 kernel. Left: one process. Twenty-nine missed real-time cycles, sixty-five unsafe current commands, a ground fault answered in 188 milliseconds. Right: isolated by QNX. Zero. Zero. About seventy-seven microseconds.
>
> This is a 350 kilowatt DC fast charger controller. The AI advisor is untrusted. Thread 1 never waits for it. Thread 2 asks with a five millisecond timeout. The supervisor watches it die. Electrical values are simulated. Every QNX mechanism you will see is live.
>
> Real QNX 8.0 under QEMU. The safety loop runs at priority 25. The poller at 15. The AI at 10.
>
> Inject forty-five milliamps of leakage. The limit is thirty. STATE C to STATE F. Contactor open in about a third of a millisecond. Zero missed cycles.
>
> A prompt-injected AI asks for 480 amps on an 88 degree cable. The envelope allows 280. Applied: 280. Then it tries to break out. Open the contactor: EACCES, from the resource manager. Raise IO privilege: EPERM. It even re-enables the ability. The call returns zero, but the lock holds. EPERM again. Root, spawn: denied.
>
> Now the AI freezes for three hundred milliseconds, over and over. TimerTimeout fires about forty times. The safety loop misses nothing. Zero blocked microseconds.
>
> Now kill the AI with SIGKILL. The kernel sends a disconnect pulse in about one millisecond. The supervisor respawns it. New PID. Zero missed cycles. The PID transition is in slog2.
>
> The full A/B, same workload both ways. Unsafe: 29 missed cycles, 294 milliseconds of lateness. Hardened: zero missed, about two and a half milliseconds.
>
> The cockpit shows it live. Click hijack: AI requested jumps to 480. Applied stays at the limit.
>
> Everything is recorded in an evidence report, with a SHA-256 audit chain. Twenty-seven entries. Verified from the host.
>
> VoltCage QNX. Don't trust the AI. Let the kernel isolate it.

## Source numbers for each shot

These come straight from `reports/qnx8_live_evidence.json`. Your live run will differ slightly. **If a live number differs, say your live number or say "about".** Do not read a number from this table that is not on the screen.

| Shot | Value in the evidence file |
|---|---|
| Hook and A/B: missed cycles | unsafe 29 of 202, hardened 0 of 231 |
| Hook and A/B: unsafe actuations | unsafe 65, hardened 0 |
| Hook and A/B: GFCI trip latency | unsafe 188353.3 us, hardened 76.5 us |
| A/B: max lateness | unsafe 293654.7 us, hardened 2364.2 us |
| A/B: Thread 1 blocked | unsafe 301.68 ms, hardened 0.0 ms |
| A/B: AI timeouts | unsafe 0, hardened 27 |
| GFCI | inject to open 312.946 us, handler 156.993 us, missed 0 |
| Hijack | requested 480.0 A, limit 280.0 A, applied 280.0 A, unsafe actuations 0, clamp events 15. Probe: `open` EACCES, `ThreadCtl` EPERM, re-enable rc 0 then EPERM, `setuid(0)` EPERM, spawn EPERM |
| Hang | 300 ms stalls, 2003.3 ms window, AI timeouts 40, cycles 201, missed 0, max lateness 2667.7 us, blocked 0.0 us |
| Crash | old PID 938013, new PID 1269791, generation 2, detect 802.648 us, respawn 8596.326 us, missed 0. Range over 10 recorded values: 693.5 to 1070.3 us |
| Audit chain | 27 entries, 0 errors |

The numbers in the voice-over are rounded from these: 188353.3 us as "188 milliseconds", 76.5 us as "about seventy-seven microseconds", 312.946 us as "about a third of a millisecond", 693.5 to 1070.3 us as "about one millisecond", 293654.7 us as "294 milliseconds", 2364.2 us as "about two and a half milliseconds" (earlier runs gave 2671.8 us and 3124 us). The hook and A/B numbers on screen come from the evidence file; the live take will differ a little, so read the hook from the still image, not from the take.

## Pre-recording checklist

Do this in order. Plan for a clean start so the counters and PIDs are fresh.

**Host**

- [ ] Close heavy apps. QEMU TCG is software emulation, and a busy PC adds timer jitter.
- [ ] QEMU folder on `PATH`. `QEMU_DLL_DIR` set to the folder with `libssl-3-x64.dll`, `libcrypto-3-x64.dll` and `SDL3.dll`.
- [ ] `QNX_QEMU_IMAGE` set to `...\qemu\output\disk-qemu.vmdk`.
- [ ] `(Get-Command ssh).Source` is Git for Windows' `ssh.exe`. Windows' built-in `ssh.exe` fails with `Corrupted MAC on input`.
- [ ] Build: `scripts\build-qnx.bat` ends with `BUILD OK`.
- [ ] Host tests pass: `$env:PYTHONPATH = "host"; python -m pytest -q`.
- [ ] Boot with TCG (never WHPX): `powershell -ExecutionPolicy Bypass -File scripts\run-qemu.ps1 -Accel tcg`.
- [ ] `.run\voltcage_ed25519` key installed (the first `scripts\run-demo.ps1` run does this).
- [ ] `python -m voltcage.cli doctor` shows no `MISSING` line.
- [ ] Dry run once: `python -m voltcage.cli verify --binaries qnx_target/build --out reports`. Check `QNX_LIVE_QEMU_VERIFIED` is PASS. This also leaves the hardened stack running.

**Clean state for the take**

- [ ] Restart the stack so the PID is new and counters are zero:
  `ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1 "sudo slay -f evse_supervisor evse_safety_rm evse_ai_advisor"`
  then
  `ssh -i .run\voltcage_ed25519 -p 2222 qnxuser@127.0.0.1 "sudo /data/home/qnxuser/voltcage/evse_supervisor --hardened-mode --daemon"`
- [ ] `curl.exe http://127.0.0.1:8080/health` returns `{"ok":true,"source":"evse_supervisor"}`.
- [ ] Open the SSH session once and `cd /data/home/qnxuser/voltcage`. Run each scenario once off-camera so the guest is warm. Re-run the stack restart above before recording.
- [ ] Cockpit running in another window: `python -m voltcage.cli cockpit` shows `LIVE`.
- [ ] `reports\qnx8_live_evidence.html` open in a browser tab, scrolled to the top.

**Screen**

- [ ] Terminal font large (at least 18 pt). Dark theme. One window, no notifications.
- [ ] Browser zoom 125 percent for the cockpit and the report.
- [ ] Prepare the hook table and the architecture diagram as still images (see the shot list).
- [ ] Lower third text ready: "Electrical values: simulated. QNX mechanisms: live."
- [ ] Record the `ab` shot as a separate take. Cut the waiting time in the edit. Do not speed up the output lines.

**After recording**

- [ ] Every number said in the voice-over matches a number on screen.
- [ ] The words "simulated" appear in the voice-over and on screen.
- [ ] Length is 2:45 or less.

## Rules for what you may say

Do say:

- "Simulated ADC inputs." "Live QNX 8.0 kernel."
- "Measured on QEMU with TCG."
- "The kernel enforced it." (for EACCES and EPERM)

Do not say:

- That this is a certified or production charger.
- That it ran on real high-voltage hardware.
- That WHPX works well. (It booted only with `kernel-irqchip=off`, and timer pulses arrived up to 16.1 ms late.)
- That the AI is a language model. It is a stub with three modes: normal, hijack, hang.
- Any number that is not on screen.

## B-roll and on-screen text ideas (optional, if time allows)

- Zoom on the `pidin` priority column: `25f`, `15f`, `10f`.
- Highlight the code line `TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL, &budget, NULL);` for two seconds in the hang shot.
- Highlight `procmgr_ability(0, LOCK_BOTH | PROCMGR_AID_SETUID, PROCMGR_AID_EOL);` in the hijack shot.
- The ordering lesson as one caption: "Lock SETUID last. Locked first, setuid() itself fails with EPERM."

## Title, description and tags (copy-paste)

**Title:** VoltCage QNX: an AI can't crash this 350 kW EV charger (QNX 8.0)

**Description:**

```
VoltCage QNX keeps a DC fast-charger contactor safe while an untrusted AI advisor hangs, is SIGKILLed, or is prompt-injected into asking 480 A on an 88 C cable.

Measured on QNX 8.0 under QEMU (TCG), same workload in two designs:
- Monolithic: 29 of 202 cycles missed, 65 unsafe actuations, GFCI trip in 188.4 ms
- QNX-isolated: 0 of 231 cycles missed, 0 unsafe actuations, GFCI trip in 76.5 us

Honesty: electrical values (V, A, GFCI, IMD, temperature) are simulated ADC inputs. IPC, SCHED_FIFO, PTHREAD_PRIO_INHERIT, procmgr_ability, TimerTimeout, ClockCycles, slog2, SIGKILL respawn and resmgr permissions are live QNX 8.0 kernel execution.

Codelab: docs/CODELAB.md
QNX Global Hackathon 2026 - Automotive and Mobility
```

**Tags:** QNX, RTOS, embedded, EV charging, functional safety, microkernel, hackathon
