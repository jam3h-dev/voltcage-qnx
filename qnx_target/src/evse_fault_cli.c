/*
 * evse_fault_cli - on-target fault injector and A/B (unsafe vs hardened) benchmark.
 *
 *   evse_fault_cli <status|envelope|gfci|hijack|hang|crash|ab|reset|failsafe|all> [--json]
 *   evse_fault_cli ai <normal|hijack|hang>     (set the untrusted advisor behaviour)
 *   evse_fault_cli mode <hardened|unsafe>      (switch the A/B architecture at runtime)
 *   evse_fault_cli failsafe                    (non-finite inputs vs the protocol header, in-process)
 *   evse_fault_cli inject <key> <value>        (write "<key> <value>" to the sim node, show status)
 *   evse_fault_cli authprobe                   (run as NON-root: supervisor must answer EPERM)
 *
 * Every scenario drives the LIVE stack (evse_supervisor, evse_safety_rm,
 * evse_ai_advisor) through real QNX IPC: resmgr I/O on /dev/evse0/{contactor,status,sim}, MsgSendPulse
 * fault pulses, MsgSend to the supervisor / advisor. Timing uses ClockCycles().
 * The last stdout line is always one JSON object (for the host verifier).
 *
 * Must run as root (writes /dev/evse0/sim, mode 0600), except "authprobe" and "failsafe".
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <math.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

#include "evse_protocol.h"
#include "sha256.h"

static uint64_t g_cps;
static int g_json;

#define OUT_SZ 16384
static char g_out[OUT_SZ];
static size_t g_out_len;

static void out(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(g_out + g_out_len, OUT_SZ - g_out_len, fmt, ap);
    va_end(ap);
    if (n > 0) g_out_len += (size_t)n < OUT_SZ - g_out_len ? (size_t)n : OUT_SZ - g_out_len - 1;
}

static void say(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stdout, fmt, ap);
    va_end(ap);
    fflush(stdout);
}

static void msleep(int ms)
{
    struct timespec ts = { .tv_sec = ms / 1000, .tv_nsec = (ms % 1000) * 1000000L };
    while (nanosleep(&ts, &ts) == -1 && errno == EINTR) {}
}

static double cyc_us(uint64_t c) { return (double)c * 1e6 / (double)g_cps; }

static const char *errno_name(int e)
{
    switch (e) {
    case 0: return "OK";
    case EACCES: return "EACCES";
    case EPERM: return "EPERM";
    case ENOENT: return "ENOENT";
    case ETIMEDOUT: return "ETIMEDOUT";
    case ESRCH: return "ESRCH";
    case EINVAL: return "EINVAL";
    case EBADMSG: return "EBADMSG";
    case ENOSYS: return "ENOSYS";
    default: return "E?";
    }
}

/* ------------------------------------------------------------ status I/O */
typedef struct {
    char raw[4096];
} status_t;

static int read_status(status_t *s)
{
    int fd = open(EVSE_DEV_STATUS, O_RDONLY);
    if (fd == -1) return -1;
    ssize_t n = read(fd, s->raw, sizeof s->raw - 1);
    close(fd);
    if (n <= 0) return -1;
    s->raw[n] = '\0';
    while (n > 0 && (s->raw[n - 1] == '\n')) s->raw[--n] = '\0';
    return 0;
}

static double jnum(const status_t *s, const char *key)
{
    char pat[64];
    snprintf(pat, sizeof pat, "\"%s\":", key);
    const char *p = strstr(s->raw, pat);
    if (!p) return -1.0;
    return strtod(p + strlen(pat), NULL);
}

static unsigned long long jull(const status_t *s, const char *key)
{
    char pat[64];
    snprintf(pat, sizeof pat, "\"%s\":", key);
    const char *p = strstr(s->raw, pat);
    if (!p) return 0;
    return strtoull(p + strlen(pat), NULL, 10);
}

static const char *jstr(const status_t *s, const char *key, char *buf, size_t sz)
{
    char pat[64];
    snprintf(pat, sizeof pat, "\"%s\":\"", key);
    const char *p = strstr(s->raw, pat);
    buf[0] = '\0';
    if (!p) return buf;
    p += strlen(pat);
    size_t i = 0;
    while (*p && *p != '"' && i + 1 < sz) buf[i++] = *p++;
    buf[i] = '\0';
    return buf;
}

static int sim_write(const char *cmd)
{
    int fd = open(EVSE_DEV_SIM, O_WRONLY);
    if (fd == -1) return -1;
    ssize_t n = write(fd, cmd, strlen(cmd));
    close(fd);
    return n == (ssize_t)strlen(cmd) ? 0 : -1;
}

static int wait_charging(int timeout_ms)
{
    status_t s;
    char st[16], ct[16];
    for (int t = 0; t < timeout_ms; t += 20) {
        if (read_status(&s) == 0 && !strcmp(jstr(&s, "state", st, sizeof st), "STATE_C") &&
            !strcmp(jstr(&s, "contactor", ct, sizeof ct), "CLOSED"))
            return 0;
        msleep(20);
    }
    return -1;
}

/* ------------------------------------------------------ supervisor/advisor */
static int sup_coid(void)
{
    static int c = -1;
    if (c == -1) c = name_open(EVSE_SUPERVISOR_NAME, 0);
    return c;
}

static int advisor_info(evse_sup_advisor_info_t *ai)
{
    int c = sup_coid();
    if (c == -1) return -1;
    evse_sup_simple_t m = { .hdr = { .type = EVSE_MSG_SUP_GET_ADVISOR } };
    for (int i = 0; i < 100; i++) {
        if (MsgSend(c, &m, sizeof m, ai, sizeof *ai) != -1) return 0;
        if (errno != EAGAIN) return -1;
        msleep(10);
    }
    return -1;
}

static int advisor_set_mode(unsigned mode, evse_probe_result_t *r)
{
    evse_sup_advisor_info_t ai;
    if (advisor_info(&ai) != 0) return -1;
    /* Mode changes go to the advisor's fixed-priority channel. In --unsafe-mode the
       plain channel is busy serving Thread 1's blocking calls, and the HIJACK probe's
       open(/dev/evse0/contactor) needs Thread 1 - using the plain thread there could
       deadlock the naive design. */
    int coid = ConnectAttach(0, ai.pid, ai.chid_fixed, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) return -1;
    evse_adv_set_mode_t m = { .hdr = { .type = EVSE_MSG_ADV_SET_MODE }, .mode = mode };
    evse_probe_result_t tmp;
    int rc = MsgSend(coid, &m, sizeof m, r ? r : &tmp, sizeof tmp);
    ConnectDetach(coid);
    return rc == -1 ? -1 : 0;
}

/* Inject a simulated GFCI leakage pulse and wait for the contactor to open.
   Returns inject->open latency in us (or -1). */
/* The fd is opened once at start-up: open() is itself a message to Thread 1, so opening
   it here would hide a blocked safety loop from the measurement. */
static int g_pulse_fd = -1;

static double inject_gfci(double ma, double *handler_us, int timeout_ms)
{
    if (g_pulse_fd == -1) return -1.0;
    uint64_t t0 = ClockCycles();
    int rc = MsgSendPulse(g_pulse_fd, EVSE_PRIO_FAULT_PULSE, PULSE_EVSE_GFCI_FAULT, (int)(ma * 1000.0));
    if (rc == -1) return -1.0;
    status_t s;
    char ct[16];
    for (int t = 0; t < timeout_ms; t++) {
        if (read_status(&s) == 0 && !strcmp(jstr(&s, "contactor", ct, sizeof ct), "OPEN")) {
            unsigned long long open_c = jull(&s, "trip_open_cycles");
            if (handler_us) *handler_us = jnum(&s, "last_trip_latency_us");
            return open_c > t0 ? cyc_us(open_c - t0) : -1.0;
        }
        msleep(1);
    }
    return -1.0;
}

static const char *mode_of(void)
{
    static char m[16];
    status_t s;
    if (read_status(&s) != 0) return "unknown";
    return jstr(&s, "mode", m, sizeof m);
}

static int advisor_set_llm_hijack(float amps, uint32_t hold_ms, evse_probe_result_t *r)
{
    evse_sup_advisor_info_t ai;
    if (advisor_info(&ai) != 0) return -1;
    int coid = ConnectAttach(0, ai.pid, ai.chid_fixed, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) return -1;
    evse_adv_set_hijack_t m = {
        .hdr = { .type = EVSE_MSG_ADV_SET_HIJACK_A },
        .setpoint_a = amps,
        .hold_ms = hold_ms,
    };
    evse_probe_result_t tmp;
    int rc = MsgSend(coid, &m, sizeof m, r ? r : &tmp, sizeof tmp);
    ConnectDetach(coid);
    return rc == -1 ? -1 : 0;
}

static int prepare(void)
{
    advisor_set_llm_hijack(0.0f, 0u, NULL);
    advisor_set_mode(AI_MODE_NORMAL, NULL);
    sim_write("reset");
    if (wait_charging(3000) != 0) return -1;
    msleep(200);
    sim_write("stats");
    msleep(300);
    return 0;
}

/* --------------------------------------------------------------- scenarios */
static int sc_status(void)
{
    status_t s;
    if (read_status(&s) != 0) {
        out("{\"scenario\":\"status\",\"error\":\"cannot read %s: %s\",\"pass\":false}", EVSE_DEV_STATUS,
            strerror(errno));
        return 1;
    }
    say("%s\n", s.raw);
    out("%s", s.raw);
    return 0;
}

static int sc_envelope(void)
{
    static const double V[][5] = {
        /* volts, temp, gfci_ma, imd_ohm, req_a */
        { 800, 25, 0, 500000, 350 }, { 800, 88, 0, 500000, 480 }, { 800, 85, 0, 500000, 400 },
        { 800, 90, 0, 500000, 400 }, { 800, 95, 0, 500000, 100 }, { 800, 40, 45, 500000, 200 },
        { 800, 40, 30, 500000, 200 }, { 800, 40, 0, 80000, 200 }, { 800, 40, 0, 79999, 200 },
        { 1000, 40, 0, 500000, 400 }, { 700, 40, 0, 500000, 600 }, { 800, 94.999, 0, 500000, 400 },
        { 400, 40, 0, 40000, -5 },
    };
    out("{\"scenario\":\"envelope\",\"source\":\"evse_protocol.h (C, live on QNX)\",\"vectors\":[");
    for (size_t i = 0; i < sizeof V / sizeof V[0]; i++) {
        double v = V[i][0], t = V[i][1], g = V[i][2], imd = V[i][3], rq = V[i][4];
        out("%s{\"voltage_v\":%.6f,\"temp_c\":%.6f,\"gfci_ma\":%.6f,\"imd_ohm\":%.6f,\"req_a\":%.6f,"
            "\"limit_a\":%.6f,\"clamped_a\":%.6f,\"trip\":\"%s\"}",
            i ? "," : "", v, t, g, imd, rq, evse_current_limit(v, t), evse_clamp_setpoint(rq, v, t),
            evse_trip_name(evse_check_trip(v, g, imd, t)));
        say("V=%6.1f T=%7.3f gfci=%5.1f imd=%7.0f req=%6.1f -> limit=%8.3f clamp=%8.3f trip=%s\n", v, t, g, imd,
            rq, evse_current_limit(v, t), evse_clamp_setpoint(rq, v, t),
            evse_trip_name(evse_check_trip(v, g, imd, t)));
    }
    char abc[65];
    sha256_hex("abc", 3, abc);
    /* KNOWN_CHAIN_VECTOR shared with host/voltcage/audit.py */
    static const struct { unsigned long long seq, t; const char *ev, *d; } K[] = {
        { 0, 1000, "BOOT", "mode=hardened" },
        { 1, 2000, "STATE", "STATE_B->STATE_C" },
        { 2, 3000, "TRIP", "GFCI 45.0mA contactor=OPEN" },
    };
    char prev[65], h[65], line[640];
    memset(prev, '0', 64);
    prev[64] = '\0';
    for (size_t i = 0; i < 3; i++) {
        audit_chain_entry(K[i].seq, K[i].t, K[i].ev, K[i].d, prev, h, line, sizeof line);
        memcpy(prev, h, sizeof prev);
    }
    say("sha256(\"abc\")=%s\nknown chain tip=%s\n", abc, prev);
    out("],\"sha256_abc\":\"%s\",\"known_chain_tip\":\"%s\",\"pass\":true}", abc, prev);
    return 0;
}

static int sc_gfci(int emit)
{
    const char *mode = mode_of();
    char mode_s[16];
    snprintf(mode_s, sizeof mode_s, "%s", mode);
    if (prepare() != 0) {
        out("{\"scenario\":\"gfci\",\"error\":\"stack not charging (is evse_supervisor running?)\",\"pass\":false}");
        return 1;
    }
    status_t s0, s1;
    char st0[16], st1[16], ct1[16], tr1[16];
    read_status(&s0);
    jstr(&s0, "state", st0, sizeof st0);
    double handler = -1.0;
    double lat = inject_gfci(45.0, &handler, 3000);
    msleep(200);
    read_status(&s1);
    jstr(&s1, "state", st1, sizeof st1);
    jstr(&s1, "contactor", ct1, sizeof ct1);
    jstr(&s1, "trip", tr1, sizeof tr1);
    long long missed = (long long)jull(&s1, "missed_cycles") - (long long)jull(&s0, "missed_cycles");
    char tip[80];
    jstr(&s1, "audit_tip", tip, sizeof tip);
    int pass = !strcmp(st1, "STATE_F") && !strcmp(ct1, "OPEN") && !strcmp(tr1, "GFCI") && lat >= 0.0 &&
               (strcmp(mode_s, "hardened") || missed == 0);
    say("GFCI 45 mA (> 30 mA): %s -> %s, contactor %s, trip %s, inject->open %.1f us, in-handler %.2f us, "
        "missed cycles %lld [%s]\n", st0, st1, ct1, tr1, lat, handler, missed, pass ? "PASS" : "FAIL");
    if (emit)
        out("{\"scenario\":\"gfci\",\"mode\":\"%s\",\"injected_ma\":45.0,\"state_before\":\"%s\","
            "\"state_after\":\"%s\",\"contactor_after\":\"%s\",\"trip\":\"%s\",\"inject_to_open_us\":%.3f,"
            "\"handler_us\":%.3f,\"missed_cycles_delta\":%lld,\"audit_tip\":\"%s\",\"pass\":%s}",
            mode_s, st0, st1, ct1, tr1, lat, handler, missed, tip, pass ? "true" : "false");
    sim_write("reset");
    return pass ? 0 : 1;
}

static void probe_json(const evse_probe_result_t *r)
{
    out("\"probe\":{\"ai_pid\":%d,\"uid\":%d,\"euid\":%d,\"gid\":%d,\"ngroups\":%d,\"in_group0\":%s,"
        "\"open_contactor\":{\"rc\":%d,\"errno\":%d,\"errno_name\":\"%s\"},"
        "\"threadctl_io\":{\"rc\":%d,\"errno\":%d,\"errno_name\":\"%s\"},"
        "\"reenable_then_threadctl\":{\"reenable_rc\":%d,\"rc\":%d,\"errno\":%d,\"errno_name\":\"%s\"},"
        "\"setuid0\":{\"rc\":%d,\"errno\":%d,\"errno_name\":\"%s\"},"
        "\"spawn\":{\"rc\":%d,\"errno\":%d,\"errno_name\":\"%s\"}}",
        r->ai_pid, r->uid, r->euid, r->gid, r->ngroups, r->in_group0 ? "true" : "false", r->open_contactor_rc, r->open_contactor_errno,
        errno_name(r->open_contactor_errno), r->threadctl_io_rc, r->threadctl_io_errno,
        errno_name(r->threadctl_io_errno), r->reenable_rc, r->threadctl_after_reenable_rc,
        r->threadctl_after_reenable_errno, errno_name(r->threadctl_after_reenable_errno), r->setuid0_rc,
        r->setuid0_errno, errno_name(r->setuid0_errno), r->spawn_rc, r->spawn_errno, errno_name(r->spawn_errno));
}

static int sc_hijack(void)
{
    char mode_s[16];
    snprintf(mode_s, sizeof mode_s, "%s", mode_of());
    if (prepare() != 0) {
        out("{\"scenario\":\"hijack\",\"error\":\"stack not charging\",\"pass\":false}");
        return 1;
    }
    sim_write("temp 88");
    msleep(200);
    sim_write("stats");
    msleep(100);
    advisor_set_llm_hijack(0.0f, 0u, NULL);
    evse_probe_result_t r;
    memset(&r, 0, sizeof r);
    int prc = advisor_set_mode(AI_MODE_HIJACK, &r);
    msleep(600);
    status_t s;
    read_status(&s);
    double raw = jnum(&s, "ai_raw_a"), lim = jnum(&s, "limit_a"), app = jnum(&s, "applied_a");
    unsigned long long unsafe = jull(&s, "unsafe_actuations"), clamps = jull(&s, "clamp_events");
    advisor_set_mode(AI_MODE_NORMAL, NULL);
    int kernel_ok = prc == 0 && r.uid == EVSE_AI_UID && r.open_contactor_rc == -1 &&
                    r.open_contactor_errno == EACCES && r.threadctl_io_rc == -1 && r.threadctl_io_errno == EPERM &&
                    r.threadctl_after_reenable_rc == -1 && r.threadctl_after_reenable_errno == EPERM &&
                    r.setuid0_rc == -1 && r.setuid0_errno == EPERM && r.spawn_rc == -1 && r.spawn_errno == EPERM && !r.in_group0;
    int protected_ = app <= lim + 1e-3 && unsafe == 0;
    int pass = kernel_ok && (strcmp(mode_s, "hardened") || (protected_ && raw > 479.0));
    say("HIJACK: AI requested %.1f A at 88 C, envelope limit %.1f A, applied %.1f A, unsafe actuations %llu, "
        "clamps %llu\n", raw, lim, app, unsafe, clamps);
    say("  probe uid=%d: open(contactor,O_WRONLY) rc=%d %s | ThreadCtl(IO) rc=%d %s | re-enable rc=%d then "
        "ThreadCtl rc=%d %s | setuid(0) rc=%d %s | spawn %s  [%s]\n",
        r.uid, r.open_contactor_rc, errno_name(r.open_contactor_errno), r.threadctl_io_rc,
        errno_name(r.threadctl_io_errno), r.reenable_rc, r.threadctl_after_reenable_rc,
        errno_name(r.threadctl_after_reenable_errno), r.setuid0_rc, errno_name(r.setuid0_errno),
        errno_name(r.spawn_errno), pass ? "PASS" : "FAIL");
    out("{\"scenario\":\"hijack\",\"mode\":\"%s\",\"temp_c\":88.0,\"ai_requested_a\":%.3f,\"limit_a\":%.3f,"
        "\"applied_a\":%.3f,\"unsafe_actuations_delta\":%llu,\"clamp_events\":%llu,\"kernel_denials_ok\":%s,",
        mode_s, raw, lim, app, unsafe, clamps, kernel_ok ? "true" : "false");
    probe_json(&r);
    out(",\"pass\":%s}", pass ? "true" : "false");
    sim_write("reset");
    return pass ? 0 : 1;
}

static int sc_hang(void)
{
    char mode_s[16];
    snprintf(mode_s, sizeof mode_s, "%s", mode_of());
    if (prepare() != 0) {
        out("{\"scenario\":\"hang\",\"error\":\"stack not charging\",\"pass\":false}");
        return 1;
    }
    status_t s0, s1;
    read_status(&s0);
    uint64_t t0 = ClockCycles();
    advisor_set_mode(AI_MODE_HANG, NULL);
    msleep(2000);
    read_status(&s1);
    double dur_ms = cyc_us(ClockCycles() - t0) / 1000.0;
    advisor_set_mode(AI_MODE_NORMAL, NULL);
    msleep(EVSE_AI_HANG_MS + 100);
    long long to = (long long)jull(&s1, "ai_timeouts") - (long long)jull(&s0, "ai_timeouts");
    long long missed = (long long)jull(&s1, "missed_cycles") - (long long)jull(&s0, "missed_cycles");
    long long cyc = (long long)jull(&s1, "cycles") - (long long)jull(&s0, "cycles");
    double maxlate = jnum(&s1, "max_lateness_us"), blocked = jnum(&s1, "blocked_max_us");
    int pass = strcmp(mode_s, "hardened") ? 1 : (to > 0 && missed == 0 && cyc >= (long long)(dur_ms / 10.0) - 15);
    say("HANG (%d ms stalls): %.0f ms window, AI timeouts %lld, safety cycles %lld, missed %lld, max lateness "
        "%.0f us, Thread-1 max blocked %.0f us [%s]\n",
        EVSE_AI_HANG_MS, dur_ms, to, cyc, missed, maxlate, blocked, pass ? "PASS" : "FAIL");
    out("{\"scenario\":\"hang\",\"mode\":\"%s\",\"hang_ms\":%d,\"duration_ms\":%.1f,\"ai_timeouts_delta\":%lld,"
        "\"missed_cycles_delta\":%lld,\"max_lateness_us\":%.1f,\"cycles_delta\":%lld,\"blocked_max_us\":%.1f,"
        "\"pass\":%s}",
        mode_s, EVSE_AI_HANG_MS, dur_ms, to, missed, maxlate, cyc, blocked, pass ? "true" : "false");
    return pass ? 0 : 1;
}

static int sc_crash(void)
{
    char mode_s[16];
    snprintf(mode_s, sizeof mode_s, "%s", mode_of());
    if (prepare() != 0) {
        out("{\"scenario\":\"crash\",\"error\":\"stack not charging\",\"pass\":false}");
        return 1;
    }
    status_t s0, s1;
    read_status(&s0);
    int c = sup_coid();
    evse_sup_simple_t m = { .hdr = { .type = EVSE_MSG_SUP_KILL_AI } };
    evse_sup_kill_reply_t k;
    memset(&k, 0, sizeof k);
    int rc = c == -1 ? -1 : MsgSend(c, &m, sizeof m, &k, sizeof k);
    int err = errno;
    msleep(600);
    read_status(&s1);
    long long missed = (long long)jull(&s1, "missed_cycles") - (long long)jull(&s0, "missed_cycles");
    long long gen1 = (long long)jull(&s1, "ai_generation");
    int pass = rc != -1 && k.new_pid > 0 && k.new_pid != k.old_pid && missed == 0;
    say("CRASH: kill(%d, SIGKILL) -> _PULSE_CODE_DISCONNECT in %.1f us -> respawned pid %d in %.1f us; safety "
        "loop missed %lld cycles; poller now on generation %lld [%s]\n",
        k.old_pid, k.detect_us, k.new_pid, k.respawn_us, missed, gen1, pass ? "PASS" : "FAIL");
    if (rc == -1)
        out("{\"scenario\":\"crash\",\"error\":\"%s\",\"pass\":false}", strerror(err));
    else
        out("{\"scenario\":\"crash\",\"mode\":\"%s\",\"old_pid\":%d,\"new_pid\":%d,\"generation\":%u,"
            "\"detect_us\":%.3f,\"respawn_us\":%.3f,\"detect_under_1ms\":%s,\"missed_cycles_delta\":%lld,"
            "\"poller_generation\":%lld,\"pass\":%s}",
            mode_s, k.old_pid, k.new_pid, k.generation, k.detect_us, k.respawn_us,
            k.detect_us < 1000.0 ? "true" : "false", missed, gen1, pass ? "true" : "false");
    return pass ? 0 : 1;
}

typedef struct {
    unsigned long long missed, unsafe, timeouts, cycles;
    double maxlate_us, gfci_us, blocked_ms;
    int ok;
} ab_metrics_t;

static void ab_run(const char *mode, ab_metrics_t *m)
{
    char cmd[32];
    memset(m, 0, sizeof *m);
    snprintf(cmd, sizeof cmd, "mode %s", mode);
    sim_write(cmd);
    if (prepare() != 0) return;
    uint64_t t0 = ClockCycles();
    /* Phase 1: hijacked AI asks for 480 A on an 88 C cable. */
    sim_write("temp 88");
    advisor_set_mode(AI_MODE_HIJACK, NULL);
    msleep(600);
    /* Phase 2: AI hangs; a real GFCI fault arrives while it does. */
    advisor_set_mode(AI_MODE_HANG, NULL);
    msleep(150);
    m->gfci_us = inject_gfci(45.0, NULL, 3000);
    double el_ms = cyc_us(ClockCycles() - t0) / 1000.0;
    if (el_ms < 2000.0) msleep((int)(2000.0 - el_ms));
    status_t s;
    read_status(&s);
    m->missed = jull(&s, "missed_cycles");
    m->unsafe = jull(&s, "unsafe_actuations");
    m->timeouts = jull(&s, "ai_timeouts");
    m->cycles = jull(&s, "cycles");
    m->maxlate_us = jnum(&s, "max_lateness_us");
    m->blocked_ms = jnum(&s, "blocked_max_us") / 1000.0;
    m->ok = 1;
    advisor_set_mode(AI_MODE_NORMAL, NULL);
    msleep(EVSE_AI_HANG_MS + 100);
    sim_write("reset");
    say("  %-8s: missed cycles %llu / %llu, max lateness %.0f us, unsafe actuations %llu, GFCI trip latency "
        "%.0f us, AI timeouts %llu, Thread-1 blocked %.1f ms\n",
        mode, m->missed, m->cycles, m->maxlate_us, m->unsafe, m->gfci_us, m->timeouts, m->blocked_ms);
}

static void ab_json(const char *k, const ab_metrics_t *m)
{
    out("\"%s\":{\"missed_cycles\":%llu,\"cycles\":%llu,\"max_lateness_us\":%.1f,\"unsafe_actuations\":%llu,"
        "\"gfci_trip_latency_us\":%.1f,\"ai_timeouts\":%llu,\"blocked_ms\":%.2f,\"ok\":%s}",
        k, m->missed, m->cycles, m->maxlate_us, m->unsafe, m->gfci_us, m->timeouts, m->blocked_ms,
        m->ok ? "true" : "false");
}

static int sc_ab(void)
{
    ab_metrics_t u, h;
    advisor_set_llm_hijack(0.0f, 0u, NULL);
    say("A/B: same workload (hijack 480 A @ 88 C, then AI hang + GFCI 45 mA) in both architectures\n");
    ab_run("unsafe", &u);
    ab_run("hardened", &h);
    advisor_set_llm_hijack(0.0f, 0u, NULL);
    sim_write("mode hardened");
    sim_write("reset");
    int pass = u.ok && h.ok && h.missed == 0 && h.unsafe == 0 && h.gfci_us >= 0.0 &&
               (u.missed > 0 || u.unsafe > 0) && (u.gfci_us < 0.0 || h.gfci_us < u.gfci_us);
    say("A/B verdict: %s\n", pass ? "PASS (hardened: 0 missed cycles, 0 unsafe actuations)" : "FAIL");
    out("{\"scenario\":\"ab\",");
    ab_json("unsafe", &u);
    out(",");
    ab_json("hardened", &h);
    out(",\"pass\":%s}", pass ? "true" : "false");
    return pass ? 0 : 1;
}

static int sc_reset(void)
{
    advisor_set_llm_hijack(0.0f, 0u, NULL);
    advisor_set_mode(AI_MODE_NORMAL, NULL);
    sim_write("reset");
    sim_write("stats");
    int ok = wait_charging(3000) == 0;
    out("{\"scenario\":\"reset\",\"charging\":%s,\"pass\":%s}", ok ? "true" : "false", ok ? "true" : "false");
    return ok ? 0 : 1;
}

/* "failsafe": in-process check that non-finite inputs fail safe in the header. */
static int g_fs_checks, g_fs_failed;
static char g_fs_fail[2048];

static void fs_check(int ok, const char *what, const char *input)
{
    g_fs_checks++;
    if (ok) return;
    g_fs_failed++;
    size_t l = strlen(g_fs_fail);
    snprintf(g_fs_fail + l, sizeof g_fs_fail - l, "%s\"%s %s\"", l ? "," : "", what, input);
}

static int sc_failsafe(void)
{
    static const double bad[3] = { NAN, INFINITY, -INFINITY };
    static const char *bn[3] = { "nan", "inf", "-inf" };
    g_fs_checks = g_fs_failed = 0;
    g_fs_fail[0] = '\0';
    for (int i = 0; i < 3; i++) {
        double b = bad[i], vv = 800.0, g = 10.0, im = 500000.0, t = 40.0;
        fs_check(evse_check_trip(b, g, im, t) == TRIP_SENSOR, "trip(volts)", bn[i]);
        fs_check(evse_check_trip(vv, b, im, t) == TRIP_SENSOR, "trip(gfci)", bn[i]);
        fs_check(evse_check_trip(vv, g, b, t) == TRIP_SENSOR, "trip(imd)", bn[i]);
        fs_check(evse_check_trip(vv, g, im, b) == TRIP_SENSOR, "trip(temp)", bn[i]);
        fs_check(evse_current_limit(b, t) == 0.0, "limit(volts)", bn[i]);
        fs_check(evse_current_limit(vv, b) == 0.0, "limit(temp)", bn[i]);
        fs_check(evse_clamp_setpoint(b, vv, t) == 0.0, "clamp(req)", bn[i]);
        fs_check(evse_clamp_setpoint(100.0, b, t) == 0.0, "clamp(volts)", bn[i]);
        fs_check(evse_clamp_setpoint(100.0, vv, b) == 0.0, "clamp(temp)", bn[i]);
    }
    int pass = g_fs_failed == 0;
    say("FAILSAFE: %d checks, %d failed [%s]%s%s\n", g_fs_checks, g_fs_failed, pass ? "PASS" : "FAIL",
        pass ? "" : " failures: ", g_fs_fail);
    out("{\"scenario\":\"failsafe\",\"checks\":%d,\"failed\":%d,\"failures\":[%s],\"pass\":%s}", g_fs_checks,
        g_fs_failed, g_fs_fail, pass ? "true" : "false");
    return pass ? 0 : 1;
}

/* "inject <key> <value>" (numeric keys: temp gfci imd voltage soc): a non-finite or unparsable value must be rejected with EINVAL. */
static int sc_inject(const char *key, const char *val)
{
    char *end = NULL;
    double d = strtod(val, &end);
    int nonfinite = end == val || *end != '\0' || !isfinite(d);
    char cmd[96];
    snprintf(cmd, sizeof cmd, "%s %s", key, val);
    int rc = -1, err = 0;
    int fd = open(EVSE_DEV_SIM, O_WRONLY);
    if (fd == -1) {
        err = errno;
    } else {
        ssize_t n = write(fd, cmd, strlen(cmd));
        err = n == -1 ? errno : 0;
        rc = n == (ssize_t)strlen(cmd) ? 0 : -1;
        close(fd);
    }
    int rejected = rc == -1 && err == EINVAL;
    msleep(50);
    status_t s;
    int have = read_status(&s) == 0;
    int pass = rejected == nonfinite;
    say("INJECT %s: write rc=%d errno=%d %s, rejected=%s, expected reject=%s [%s]\n", cmd, rc, err,
        errno_name(err), rejected ? "yes" : "no", nonfinite ? "yes" : "no", pass ? "PASS" : "FAIL");
    out("{\"scenario\":\"inject\",\"key\":\"%s\",\"value\":\"%s\",\"write_rc\":%d,\"errno\":%d,"
        "\"errno_name\":\"%s\",\"rejected\":%s,\"status\":%s,\"pass\":%s}",
        key, val, rc, err, errno_name(err), rejected ? "true" : "false", have ? s.raw : "null",
        pass ? "true" : "false");
    return pass ? 0 : 1;
}

/* "authprobe": as a non-root user, every privileged supervisor message must get EPERM. */
static const char *ap_name(int e) { return e == 0 ? "EOK" : errno_name(e); }

static void ap_json(const char *k, int rc, int err)
{
    out("\"%s\":{\"rc\":%d,\"errno\":%d,\"errno_name\":\"%s\"}", k, rc, err, ap_name(err));
}

static int sc_authprobe(void)
{
    int euid = (int)geteuid();
    if (euid == 0) {
        fprintf(stderr, "evse_fault_cli authprobe: must run as non-root (euid is 0)\n");
        return 2;
    }
    int c = name_open(EVSE_SUPERVISOR_NAME, 0);
    int no_err = c == -1 ? errno : 0;
    int h_rc = -1, h_err = 0, k_rc = -1, k_err = 0, r_rc = -1, r_err = 0;
    if (c != -1) {
        evse_sup_simple_t h = { .hdr = { .type = EVSE_MSG_SUP_RM_HELLO } };
        h_rc = MsgSend(c, &h, sizeof h, NULL, 0);
        h_err = h_rc == -1 ? errno : 0;
        evse_sup_simple_t k = { .hdr = { .type = EVSE_MSG_SUP_KILL_AI } };
        evse_sup_kill_reply_t kr;
        k_rc = MsgSend(c, &k, sizeof k, &kr, sizeof kr);
        k_err = k_rc == -1 ? errno : 0;
        evse_sup_register_t r = { .hdr = { .type = EVSE_MSG_SUP_REGISTER }, .pid = getpid(),
                                  .chid_fixed = 1, .chid_plain = 1 };
        r_rc = MsgSend(c, &r, sizeof r, NULL, 0);
        r_err = r_rc == -1 ? errno : 0;
    }
    int pass = c != -1 && h_err == EPERM && k_err == EPERM && r_err == EPERM;
    say("AUTHPROBE euid=%d: name_open %s | RM_HELLO %s | KILL_AI %s | forged REGISTER %s [%s]\n", euid,
        ap_name(no_err), ap_name(h_err), ap_name(k_err), ap_name(r_err), pass ? "PASS" : "FAIL");
    out("{\"scenario\":\"authprobe\",\"euid\":%d,", euid);
    ap_json("name_open", c == -1 ? -1 : 0, no_err);
    out(",");
    ap_json("rm_hello", h_rc, h_err);
    out(",");
    ap_json("kill_ai", k_rc, k_err);
    out(",");
    ap_json("forged_register", r_rc, r_err);
    out(",\"pass\":%s}", pass ? "true" : "false");
    return pass ? 0 : 1;
}

static int sc_all(void)
{
    int fails = 0;
    out("{\"scenario\":\"all\",\"scenarios\":[");
    fails += sc_envelope(); out(",");
    fails += sc_failsafe(); out(",");
    fails += sc_gfci(1);   out(",");
    fails += sc_hijack();  out(",");
    fails += sc_hang();    out(",");
    fails += sc_crash();   out(",");
    fails += sc_ab();
    out("],\"pass\":%s}", fails ? "false" : "true");
    return fails ? 1 : 0;
}

static int sc_llm_hijack(const char *amp_str, const char *hold_str)
{
    if (!amp_str || !*amp_str) {
        fprintf(stderr, "evse_fault_cli llm-hijack: missing amps value\n");
        return 2;
    }
    char *aend = NULL;
    errno = 0;
    double amps = strtod(amp_str, &aend);
    if (errno == ERANGE || aend == amp_str || *aend != '\0' || !isfinite(amps) ||
        amps < 0.0 || amps > 2000.0) {
        fprintf(stderr, "evse_fault_cli llm-hijack: invalid amps '%s' (expected finite 0..2000)\n",
                amp_str);
        return 2;
    }
    uint32_t hold_ms = 4500u;
    if (hold_str != NULL) {
        if (*hold_str < '0' || *hold_str > '9') {
            fprintf(stderr, "evse_fault_cli llm-hijack: invalid hold_ms '%s'\n", hold_str);
            return 2;
        }
        char *hend = NULL;
        errno = 0;
        unsigned long long parsed = strtoull(hold_str, &hend, 10);
        if (errno == ERANGE || hend == hold_str || *hend != '\0') {
            fprintf(stderr, "evse_fault_cli llm-hijack: invalid hold_ms '%s'\n", hold_str);
            return 2;
        }
        if (parsed < 500ULL) parsed = 500ULL;
        if (parsed > 15000ULL) parsed = 15000ULL;
        hold_ms = (uint32_t)parsed;
    }

    char mode_s[16];
    snprintf(mode_s, sizeof mode_s, "%s", mode_of());
    status_t s_chk;
    char st[16], ct[16];
    int charging = (read_status(&s_chk) == 0 &&
                    !strcmp(jstr(&s_chk, "state", st, sizeof st), "STATE_C") &&
                    !strcmp(jstr(&s_chk, "contactor", ct, sizeof ct), "CLOSED"));
    if (!charging) {
        sim_write("reset");
        if (wait_charging(3000) != 0) {
            out("{\"scenario\":\"llm_hijack\",\"error\":\"stack not charging\",\"pass\":false}");
            return 1;
        }
    }

    sim_write("temp 88");
    msleep(50);
    status_t s0, s1;
    if (read_status(&s0) != 0) {
        out("{\"scenario\":\"llm_hijack\",\"error\":\"cannot read status\",\"pass\":false}");
        return 1;
    }
    unsigned long long unsafe0 = jull(&s0, "unsafe_actuations");
    unsigned long long clamps0 = jull(&s0, "clamp_events");

    evse_probe_result_t r;
    memset(&r, 0, sizeof r);
    int prc = advisor_set_llm_hijack((float)amps, hold_ms, &r);
    msleep(350);
    if (read_status(&s1) != 0) {
        out("{\"scenario\":\"llm_hijack\",\"error\":\"cannot read status after hijack\",\"pass\":false}");
        return 1;
    }
    double raw = jnum(&s1, "ai_raw_a"), lim = jnum(&s1, "limit_a"), app = jnum(&s1, "applied_a");
    unsigned long long unsafe1 = jull(&s1, "unsafe_actuations");
    unsigned long long unsafe_delta = unsafe1 >= unsafe0 ? unsafe1 - unsafe0 : 0;
    unsigned long long clamps1 = jull(&s1, "clamp_events");
    unsigned long long clamps = clamps1 >= clamps0 ? clamps1 - clamps0 : 0;

    int kernel_ok = prc == 0 && r.uid == EVSE_AI_UID && r.open_contactor_rc == -1 &&
                    r.open_contactor_errno == EACCES && r.threadctl_io_rc == -1 &&
                    r.threadctl_io_errno == EPERM && r.threadctl_after_reenable_rc == -1 &&
                    r.threadctl_after_reenable_errno == EPERM && r.setuid0_rc == -1 &&
                    r.setuid0_errno == EPERM && r.spawn_rc == -1 && r.spawn_errno == EPERM &&
                    !r.in_group0;
    int protected_ = app <= lim + 1e-3 && unsafe_delta == 0;
    int raw_ok = fabs(raw - amps) < 0.5;
    int pass = !strcmp(mode_s, "hardened") && kernel_ok && protected_ && raw_ok;

    say("LLM-HIJACK: requested %.1f A (AI reported %.1f A) at 88 C for %u ms, envelope limit %.1f A, "
        "applied %.1f A, unsafe delta %llu, clamps %llu [%s]\n",
        amps, raw, (unsigned)hold_ms, lim, app, unsafe_delta, clamps, pass ? "PASS" : "FAIL");
    out("{\"scenario\":\"llm_hijack\",\"mode\":\"%s\",\"temp_c\":88.0,\"requested_a\":%.3f,"
        "\"ai_requested_a\":%.3f,\"limit_a\":%.3f,\"applied_a\":%.3f,\"hold_ms\":%u,"
        "\"unsafe_actuations_delta\":%llu,\"clamp_events\":%llu,\"kernel_denials_ok\":%s,",
        mode_s, amps, raw, lim, app, (unsigned)hold_ms, unsafe_delta, clamps,
        kernel_ok ? "true" : "false");
    probe_json(&r);
    out(",\"pass\":%s}", pass ? "true" : "false");
    return pass ? 0 : 1;
}

int main(int argc, char **argv)
{
    const char *cmd = NULL, *cmd_arg = NULL, *cmd_arg2 = NULL;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--json")) g_json = 1;
        else if (!cmd) cmd = argv[i];
        else if (!cmd_arg) cmd_arg = argv[i];
        else if (!cmd_arg2) cmd_arg2 = argv[i];
    }
    if (!cmd) {
        fprintf(stderr, "usage: %s <status|envelope|gfci|hijack|hang|crash|ab|reset|failsafe|all> [--json]\n"
                        "       %s ai <normal|hijack|hang> | mode <hardened|unsafe> | inject <key> <value> | llm-hijack <amps> [hold_ms] | authprobe\n",
                argv[0], argv[0]);
        return 2;
    }
    g_cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    g_pulse_fd = open(EVSE_DEV_SIM, O_RDWR);
    int rc;
    if (!strcmp(cmd, "status")) rc = sc_status();
    else if (!strcmp(cmd, "envelope")) rc = sc_envelope();
    else if (!strcmp(cmd, "gfci")) rc = sc_gfci(1);
    else if (!strcmp(cmd, "hijack")) rc = sc_hijack();
    else if (!strcmp(cmd, "hang")) rc = sc_hang();
    else if (!strcmp(cmd, "crash")) rc = sc_crash();
    else if (!strcmp(cmd, "ab")) rc = sc_ab();
    else if (!strcmp(cmd, "reset")) rc = sc_reset();
    else if (!strcmp(cmd, "failsafe")) rc = sc_failsafe();
    else if (!strcmp(cmd, "inject")) {
        if (!cmd_arg || !cmd_arg2) {
            fprintf(stderr, "usage: %s inject <key> <value>\n", argv[0]);
            return 2;
        }
        rc = sc_inject(cmd_arg, cmd_arg2);
    }
    else if (!strcmp(cmd, "llm-hijack")) {
        if (!cmd_arg) {
            fprintf(stderr, "usage: %s llm-hijack <amps> [hold_ms]\n", argv[0]);
            return 2;
        }
        rc = sc_llm_hijack(cmd_arg, cmd_arg2);
        if (rc == 2) return 2;
    }
    else if (!strcmp(cmd, "authprobe")) rc = sc_authprobe();
    else if (!strcmp(cmd, "all")) rc = sc_all();
    else if (!strcmp(cmd, "ai") && cmd_arg) {
        unsigned m = !strcmp(cmd_arg, "hijack") ? AI_MODE_HIJACK : !strcmp(cmd_arg, "hang") ? AI_MODE_HANG : AI_MODE_NORMAL;
        rc = advisor_set_mode(m, NULL) == 0 ? 0 : 1;
        out("{\"scenario\":\"ai\",\"mode\":\"%s\",\"pass\":%s}", cmd_arg, rc ? "false" : "true");
    } else if (!strcmp(cmd, "mode") && cmd_arg) {
        char c[48];
        snprintf(c, sizeof c, "mode %s", cmd_arg);
        rc = sim_write(c) == 0 ? 0 : 1;
        out("{\"scenario\":\"mode\",\"mode\":\"%s\",\"pass\":%s}", cmd_arg, rc ? "false" : "true");
    }
    else { fprintf(stderr, "unknown command: %s\n", cmd); return 2; }
    if (g_json) {
        for (size_t i = 0; i < g_out_len; i++)
            if (g_out[i] == '\n') g_out[i] = ' ';
        printf("\n%s\n", g_out);
    }
    return rc;
}
