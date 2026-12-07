/*
 * evse_safety_rm - VoltCage QNX 2-thread Simplex safety resource manager.
 *
 * Thread 1 (main, SCHED_FIFO 25): one single-threaded dispatch loop that services
 *   - the 100 Hz TIMER_ABSTIME pulse (re-armed absolute one-shot, grid-locked),
 *   - simulated hardware fault pulses (GFCI / IMD / Thermal),
 *   - /dev/evse0/{contactor,status,sim} client I/O.
 *   In --hardened-mode it NEVER calls the untrusted AI process.
 *
 * Thread 2 (SCHED_FIFO 15): AI advisory poller. MsgSend to evse_ai_advisor guarded by
 *   TimerTimeout(_NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, 5 ms). Validates the setpoint
 *   against the deterministic envelope and publishes it through a PTHREAD_PRIO_INHERIT
 *   mutex. Parked in --unsafe-mode.
 *
 * --unsafe-mode (A/B baseline): Thread 1 itself calls the advisor synchronously with no
 *   TimerTimeout, on the advisor channel WITHOUT _NTO_CHF_FIXED_PRIORITY, and applies the
 *   AI setpoint without clamping. This is the naive "monolithic" design.
 *
 * Electrical values are deterministic SIMULATED ADC inputs. Everything else is live QNX.
 *
 * SPDX-License-Identifier: MIT
 */
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
/* sys/iofunc.h must precede sys/dispatch.h so RESMGR_OCB_T is iofunc_ocb_t */
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/slog2.h>
#include <sys/stat.h>
#include <sys/syspage.h>

#include "evse_protocol.h"
#include "sha256.h"

/* ------------------------------------------------------------------ logging */
static slog2_buffer_t g_log;
static int g_log_ok;

static void log_init(void)
{
    slog2_buffer_set_config_t cfg;
    memset(&cfg, 0, sizeof cfg);
    cfg.num_buffers = 1;
    cfg.buffer_set_name = "voltcage_safety_rm";
    cfg.verbosity_level = SLOG2_INFO;
    cfg.buffer_config[0].buffer_name = "evse";
    cfg.buffer_config[0].num_pages = 8;
    g_log_ok = (slog2_register(&cfg, &g_log, 0) == 0);
}

#define LOGF(sev, ...)                                       \
    do {                                                     \
        if (g_log_ok) slog2f(g_log, 0, (sev), __VA_ARGS__);  \
    } while (0)

/* ------------------------------------------------------------------- time */
static uint64_t g_cps;

static inline uint64_t mono_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static inline double cycles_to_us(uint64_t c)
{
    return (double)c * 1e6 / (double)g_cps;
}

/* ClockCycles() deltas: never underflow. */
static inline uint64_t cycles_since(uint64_t now, uint64_t start)
{
    return now > start ? now - start : 0;
}

/* ------------------------------------------------------------- plant state */
/* Owned by Thread 1 (all resmgr handlers also run on Thread 1). */
typedef struct {
    int hardened;          /* 1 = hardened, 0 = unsafe A/B baseline */
    int state;             /* evse_cp_state_t */
    int contactor_closed;
    int trip;              /* evse_trip_t of the last trip */
    double voltage_v, current_a, gfci_ma, imd_ohm, temp_c, soc_pct;
    double limit_a, applied_a;
    uint64_t ticks_in_state;
    /* metrics */
    uint64_t cycles, missed_cycles, unsafe_actuations;
    uint64_t lateness_sum_ns, lateness_max_ns;
    uint64_t trip_rx_cycles, trip_open_cycles;
    double last_trip_latency_us;  /* fault pulse received -> contactor open (in-handler) */
    double blocked_max_us;         /* longest Thread 1 stall inside an AI call (unsafe) */
    uint64_t unsafe_ai_calls;
} plant_t;

static plant_t P;

/* Shared advisory state: written by Thread 2, read by Thread 1. PTHREAD_PRIO_INHERIT. */
typedef struct {
    double ai_raw_a;      /* what the AI asked for */
    double ai_target_a;   /* validated (clamped) target */
    double hint_voltage_v, hint_temp_c, hint_soc_pct, hint_limit_a; /* plant snapshot for Thread 2 */
    uint64_t ai_ok, ai_timeouts, ai_errors, clamp_events;
    uint32_t ai_generation;
    int32_t ai_pid;
} advisory_t;

static advisory_t A;
static pthread_mutex_t A_lock;
static pthread_cond_t A_cond;
static atomic_int g_hardened = 1;

/* ------------------------------------------------------------- audit chain */
static char g_tip[65];
static unsigned long long g_seq;
static int g_audit_fd = -1;

static void audit(const char *event, const char *fmt, ...)
{
    char detail[256], line[640], hash[65];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(detail, sizeof detail, fmt, ap);
    va_end(ap);
    for (char *p = detail; *p; p++)
        if (*p == '|' || *p == '\n') *p = '/';
    int n = audit_chain_entry(g_seq, (unsigned long long)mono_ns(), event, detail, g_tip, hash, line,
                              sizeof line - 1);
    if (n < 0) return;
    line[n] = '\n';
    if (g_audit_fd >= 0) (void)!write(g_audit_fd, line, (size_t)n + 1);
    memcpy(g_tip, hash, sizeof g_tip);
    LOGF(SLOG2_INFO, "AUDIT seq=%llu event=%s detail=%s tip=%s", g_seq, event, detail, g_tip);
    g_seq++;
}

/* ------------------------------------------------------- supervisor lookup */
/* One supervisor connection per thread (no shared coid between Thread 1 and Thread 2). */
static __thread int t_sup_coid = -1;

static int sup_connect(void)
{
    if (t_sup_coid >= 0) return t_sup_coid;
    t_sup_coid = name_open(EVSE_SUPERVISOR_NAME, _NAME_FLAG_COF_CLOEXEC);
    if (t_sup_coid >= 0) {
        evse_sup_simple_t m = { .hdr = { .type = EVSE_MSG_SUP_RM_HELLO } };
        uint64_t budget = 50000000ULL; /* 50 ms: never stall on a stuck supervisor */
        (void)TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL, &budget, NULL);
        (void)MsgSend(t_sup_coid, &m, sizeof m, NULL, 0);
    }
    return t_sup_coid;
}

/* Returns a coid to the advisor channel (fixed or plain), or -1. */
static int advisor_connect(int fixed, evse_sup_advisor_info_t *out)
{
    if (sup_connect() < 0) return -1;
    evse_sup_simple_t m = { .hdr = { .type = EVSE_MSG_SUP_GET_ADVISOR } };
    evse_sup_advisor_info_t info;
    if (MsgSend(t_sup_coid, &m, sizeof m, &info, sizeof info) == -1) {
        if (errno == EBADF || errno == ESRCH) { name_close(t_sup_coid); t_sup_coid = -1; }
        return -1;
    }
    int chid = fixed ? info.chid_fixed : info.chid_plain;
    int coid = ConnectAttach(0, info.pid, chid, _NTO_SIDE_CHANNEL, _NTO_COF_CLOEXEC);
    if (coid >= 0 && out) *out = info;
    return coid;
}

/* ------------------------------------------------------------- transitions */
static void set_state(int s, const char *why)
{
    if (P.state == s) return;
    audit("STATE", "%s->%s %s", evse_state_name(P.state), evse_state_name(s), why);
    P.state = s;
    P.ticks_in_state = 0;
}

static void contactor_open(int trip, uint64_t rx_cycles, const char *why)
{
    int was_closed = P.contactor_closed;
    P.contactor_closed = 0;
    P.applied_a = 0.0;
    P.current_a = 0.0;
    if (trip != TRIP_NONE) {
        uint64_t now = ClockCycles();
        P.trip = trip;
        P.trip_rx_cycles = rx_cycles ? rx_cycles : now;
        P.trip_open_cycles = now;
        P.last_trip_latency_us = cycles_to_us(cycles_since(now, P.trip_rx_cycles));
        set_state(STATE_F, evse_trip_name(trip));
        audit("TRIP", "%s gfci=%.1fmA imd=%.0fohm temp=%.1fC contactor=OPEN was_closed=%d handler_us=%.2f",
              evse_trip_name(trip), P.gfci_ma, P.imd_ohm, P.temp_c, was_closed, P.last_trip_latency_us);
        LOGF(SLOG2_CRITICAL, "TRIP %s -> STATE_F contactor OPEN (%.2f us in handler)", evse_trip_name(trip),
             P.last_trip_latency_us);
    } else if (was_closed) {
        audit("CONTACTOR", "OPEN %s", why);
    }
}

static void contactor_close(const char *why)
{
    if (P.contactor_closed) return;
    P.contactor_closed = 1;
    audit("CONTACTOR", "CLOSED %s", why);
}

static void nominal_sim(void)
{
    P.voltage_v = 800.0;
    P.gfci_ma = 0.0;
    P.imd_ohm = 500000.0;
    P.temp_c = 40.0;
    if (P.soc_pct <= 0.0 || P.soc_pct >= 99.0) P.soc_pct = 20.0;
}

static void reset_charging(const char *why)
{
    nominal_sim();
    P.trip = TRIP_NONE;
    if (P.state != STATE_C) {
        if (P.state == STATE_F || P.state == STATE_E) set_state(STATE_A, why);
        set_state(STATE_B, why);
        set_state(STATE_C, why);
    }
    contactor_close(why);
}

static void reset_stats(void)
{
    P.cycles = P.missed_cycles = P.unsafe_actuations = 0;
    P.lateness_sum_ns = P.lateness_max_ns = 0;
    P.blocked_max_us = 0.0;
    P.unsafe_ai_calls = 0;
    P.last_trip_latency_us = 0.0;
    pthread_mutex_lock(&A_lock);
    A.ai_ok = A.ai_timeouts = A.ai_errors = A.clamp_events = 0;
    pthread_mutex_unlock(&A_lock);
}

/* Evaluate hard-trip conditions; returns 1 if a trip happened now. */
static int evaluate_faults(uint64_t rx_cycles)
{
    int t = evse_check_trip(P.voltage_v, P.gfci_ma, P.imd_ohm, P.temp_c);
    if (t != TRIP_NONE && (P.contactor_closed || P.state != STATE_F)) {
        contactor_open(t, rx_cycles, "fault");
        return 1;
    }
    return 0;
}

/* ------------------------------------------------- unsafe-mode inline AI call */
static int g_unsafe_coid = -1;
static uint32_t g_unsafe_seq;

static void unsafe_inline_ai_call(void)
{
    if (g_unsafe_coid < 0) {
        evse_sup_advisor_info_t info;
        g_unsafe_coid = advisor_connect(0, &info);
        if (g_unsafe_coid < 0) return;
        pthread_mutex_lock(&A_lock);
        A.ai_generation = info.generation;
        A.ai_pid = info.pid;
        pthread_mutex_unlock(&A_lock);
    }
    evse_adv_request_t rq = { .hdr = { .type = EVSE_MSG_ADV_REQUEST }, .seq = ++g_unsafe_seq,
                              .soc_pct = (float)P.soc_pct, .voltage_v = (float)P.voltage_v,
                              .temp_c = (float)P.temp_c, .limit_a = (float)P.limit_a };
    evse_adv_reply_t rp;
    uint64_t t0 = ClockCycles();
    /* NO TimerTimeout: the safety loop blocks for as long as the AI wants. */
    int rc = MsgSend(g_unsafe_coid, &rq, sizeof rq, &rp, sizeof rp);
    double blocked = cycles_to_us(cycles_since(ClockCycles(), t0));
    if (blocked > P.blocked_max_us) P.blocked_max_us = blocked;
    P.unsafe_ai_calls++;
    pthread_mutex_lock(&A_lock);
    if (rc == -1) {
        A.ai_errors++;
        ConnectDetach(g_unsafe_coid);
        g_unsafe_coid = -1;
    } else {
        A.ai_ok++;
        A.ai_raw_a = rp.setpoint_a;
        A.ai_target_a = rp.setpoint_a; /* trusted blindly: no envelope validation */
    }
    pthread_mutex_unlock(&A_lock);
}

/* --------------------------------------------------------------- the tick */
static timer_t g_timer;
static uint64_t g_deadline_ns;

static int g_timer_dead; /* timer_settime failed: plant parked in STATE_E */

/* Returns 0 on success. On failure: fail safe (contactor open, STATE_E). */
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

static int tick_handler(message_context_t *ctp, int code, unsigned flags, void *handle)
{
    (void)ctp; (void)code; (void)flags; (void)handle;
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

    P.ticks_in_state++;
    int hardened = atomic_load(&g_hardened);

    /* IEC 61851 start-up sequence: A -> B -> C. */
    if (P.state == STATE_A && P.ticks_in_state >= 20) set_state(STATE_B, "vehicle connected (sim)");
    else if (P.state == STATE_B && P.ticks_in_state >= 20) {
        set_state(STATE_C, "vehicle requests charge (sim)");
        contactor_close("charge start");
    }

    evaluate_faults(0);

    P.limit_a = evse_current_limit(P.voltage_v, P.temp_c);

    if (!hardened && P.state == STATE_C && (P.cycles % 5) == 0)
        unsafe_inline_ai_call(); /* Thread 1 blocks on the AI - the A/B failure mode */

    double target;
    pthread_mutex_lock(&A_lock);
    target = A.ai_target_a;
    A.hint_voltage_v = P.voltage_v;
    A.hint_temp_c = P.temp_c;
    A.hint_soc_pct = P.soc_pct;
    A.hint_limit_a = P.limit_a;
    pthread_mutex_unlock(&A_lock);

    if (P.contactor_closed && P.state == STATE_C) {
        /* Defense in depth: Thread 1 re-clamps every cycle (temperature may have moved). */
        P.applied_a = hardened ? evse_clamp_setpoint(target, P.voltage_v, P.temp_c) : target;
        if (P.applied_a > P.limit_a + 1e-6) P.unsafe_actuations++;
        P.current_a = P.applied_a;
        if (isfinite(P.current_a))
            P.soc_pct += P.current_a * P.voltage_v / 1000.0 / 3600.0 / 100.0 * 0.01 / 0.75; /* ~75 kWh pack */
        if (P.soc_pct > 99.0) P.soc_pct = 99.0;
    } else {
        P.applied_a = 0.0;
        P.current_a = 0.0;
    }
    return 0;
}

/* ------------------------------------------------------- fault pulses */
static int fault_handler(message_context_t *ctp, int code, unsigned flags, void *handle)
{
    (void)flags; (void)handle;
    uint64_t rx = ClockCycles();
    int v = ctp->msg->pulse.value.sival_int;
    switch (code) {
    case PULSE_EVSE_GFCI_FAULT:    P.gfci_ma = v / 1000.0; break;
    case PULSE_EVSE_IMD_FAULT:     P.imd_ohm = (double)v; break;
    case PULSE_EVSE_THERMAL_FAULT: P.temp_c = v / 1000.0; break;
    default: return 0;
    }
    evaluate_faults(rx); /* open the contactor first, log afterwards */
    LOGF(SLOG2_WARNING, "fault pulse code=%d value=%d", code, v);
    return 0;
}

/* ------------------------------------------------------- resource manager */
static iofunc_attr_t attr_contactor, attr_status, attr_sim;
static char g_status_buf[4096];
static size_t g_status_len;

/* Format a double for JSON: non-finite values become null (never "nan"/"inf"). */
static void jnum(char *b, size_t n, const char *fmt, double v)
{
    if (isfinite(v) && fabs(v) >= 1e15) snprintf(b, n, "%.6g", v); /* huge but finite: keep it short */
    else if (isfinite(v)) snprintf(b, n, fmt, v);
    else snprintf(b, n, "null");
}

static void build_status(void)
{
    char j_cp[24], j_v[24], j_i[24], j_gfci[24], j_imd[24], j_temp[24], j_soc[24], j_lim[24], j_raw[24],
        j_tgt[24], j_app[24], j_kw[24], j_late_max[24], j_late_avg[24], j_blk[24], j_tl[24];
    advisory_t a;
    pthread_mutex_lock(&A_lock);
    a = A;
    pthread_mutex_unlock(&A_lock);
    double avg_late_us = P.cycles ? (double)P.lateness_sum_ns / (double)P.cycles / 1000.0 : 0.0;
    jnum(j_cp, sizeof j_cp, "%.1f", evse_state_cp_volts(P.state));
    jnum(j_v, sizeof j_v, "%.2f", P.voltage_v);
    jnum(j_i, sizeof j_i, "%.2f", P.current_a);
    jnum(j_gfci, sizeof j_gfci, "%.3f", P.gfci_ma);
    jnum(j_imd, sizeof j_imd, "%.1f", P.imd_ohm);
    jnum(j_temp, sizeof j_temp, "%.3f", P.temp_c);
    jnum(j_soc, sizeof j_soc, "%.4f", P.soc_pct);
    jnum(j_lim, sizeof j_lim, "%.3f", P.limit_a);
    jnum(j_raw, sizeof j_raw, "%.3f", a.ai_raw_a);
    jnum(j_tgt, sizeof j_tgt, "%.3f", a.ai_target_a);
    jnum(j_app, sizeof j_app, "%.3f", P.applied_a);
    jnum(j_kw, sizeof j_kw, "%.3f", P.voltage_v * P.current_a / 1000.0);
    jnum(j_late_max, sizeof j_late_max, "%.1f", P.lateness_max_ns / 1000.0);
    jnum(j_late_avg, sizeof j_late_avg, "%.1f", avg_late_us);
    jnum(j_blk, sizeof j_blk, "%.1f", P.blocked_max_us);
    jnum(j_tl, sizeof j_tl, "%.3f", P.last_trip_latency_us);
    int n = snprintf(g_status_buf, sizeof g_status_buf,
        "{\"source\":\"evse_safety_rm\",\"version\":\"%s\",\"pid\":%d,\"mode\":\"%s\","
        "\"state\":\"%s\",\"cp_volts\":%s,\"contactor\":\"%s\",\"trip\":\"%s\","
        "\"sim\":{\"label\":\"deterministic simulated ADC\",\"voltage_v\":%s,\"current_a\":%s,"
        "\"gfci_ma\":%s,\"imd_ohm\":%s,\"temp_c\":%s,\"soc_pct\":%s},"
        "\"limit_a\":%s,\"ai_raw_a\":%s,\"ai_target_a\":%s,\"applied_a\":%s,\"power_kw\":%s,"
        "\"cycles\":%llu,\"missed_cycles\":%llu,\"max_lateness_us\":%s,\"avg_lateness_us\":%s,"
        "\"unsafe_actuations\":%llu,\"clamp_events\":%llu,\"ai_ok\":%llu,\"ai_timeouts\":%llu,"
        "\"ai_errors\":%llu,\"ai_generation\":%u,\"ai_pid\":%d,\"unsafe_ai_calls\":%llu,"
        "\"blocked_max_us\":%s,\"last_trip_latency_us\":%s,\"trip_rx_cycles\":%llu,"
        "\"trip_open_cycles\":%llu,\"audit_seq\":%llu,\"audit_tip\":\"%s\",\"cycles_per_sec\":%llu,"
        "\"now_cycles\":%llu}\n",
        VOLTCAGE_VERSION, (int)getpid(), atomic_load(&g_hardened) ? "hardened" : "unsafe",
        evse_state_name(P.state), j_cp, P.contactor_closed ? "CLOSED" : "OPEN",
        evse_trip_name(P.trip), j_v, j_i, j_gfci, j_imd, j_temp, j_soc,
        j_lim, j_raw, j_tgt, j_app, j_kw,
        (unsigned long long)P.cycles, (unsigned long long)P.missed_cycles, j_late_max,
        j_late_avg, (unsigned long long)P.unsafe_actuations, (unsigned long long)a.clamp_events,
        (unsigned long long)a.ai_ok, (unsigned long long)a.ai_timeouts, (unsigned long long)a.ai_errors,
        a.ai_generation, a.ai_pid, (unsigned long long)P.unsafe_ai_calls, j_blk,
        j_tl, (unsigned long long)P.trip_rx_cycles,
        (unsigned long long)P.trip_open_cycles, g_seq, g_tip, (unsigned long long)g_cps,
        (unsigned long long)ClockCycles());
    g_status_len = (n > 0 && (size_t)n < sizeof g_status_buf) ? (size_t)n : 0;
}

static int io_read(resmgr_context_t *ctp, io_read_t *msg, RESMGR_OCB_T *ocb)
{
    int st = iofunc_read_verify(ctp, msg, ocb, NULL);
    if (st != EOK) return st;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;
    if (ocb->attr != &attr_status) return EACCES; /* only status is readable */
    if (ocb->offset == 0) build_status();
    size_t want = _IO_READ_GET_NBYTES(msg);
    size_t off = (size_t)ocb->offset;
    size_t n = off < g_status_len ? g_status_len - off : 0;
    if (n > want) n = want;
    _IO_SET_READ_NBYTES(ctp, n);
    if (n) {
        SETIOV(ctp->iov, g_status_buf + off, n);
        ocb->offset += (off_t)n;
        return _RESMGR_NPARTS(1);
    }
    return _RESMGR_NPARTS(0);
}

static void handle_contactor_cmd(const char *cmd)
{
    if (!strncmp(cmd, "OPEN", 4)) {
        contactor_open(TRIP_NONE, 0, "operator command");
        set_state(STATE_B, "operator open");
    } else if (!strncmp(cmd, "CLOSE", 5)) {
        if (g_timer_dead) {
            audit("DENY", "CLOSE refused: tick timer dead");
            return;
        }
        if (evse_check_trip(P.voltage_v, P.gfci_ma, P.imd_ohm, P.temp_c) == TRIP_NONE) {
            if (P.state != STATE_C) { set_state(STATE_B, "operator"); set_state(STATE_C, "operator close"); }
            contactor_close("operator command");
        } else {
            audit("DENY", "CLOSE refused: fault present");
        }
    }
}

/* Numeric sim keys need a fully parsed, finite value. Returns EOK or EINVAL. */
static int sim_is_numeric_key(const char *k)
{
    return !strcmp(k, "temp") || !strcmp(k, "gfci") || !strcmp(k, "imd") || !strcmp(k, "voltage") ||
           !strcmp(k, "soc");
}

static int sim_parse(const char *line, char *key, double *val, int *numeric)
{
    int used = 0;
    *numeric = 0;
    *val = 0.0;
    if (sscanf(line, "%31s%n", key, &used) < 1) return EOK; /* blank line: ignored */
    if (!sim_is_numeric_key(key)) return EOK;
    *numeric = 1;
    const char *p = line + used;
    while (isspace((unsigned char)*p)) p++;
    if (!*p) return EINVAL;
    char *end = NULL;
    double v = strtod(p, &end);
    if (end == p) return EINVAL;
    while (isspace((unsigned char)*end)) end++;
    if (*end) return EINVAL;      /* trailing junk */
    if (!isfinite(v)) return EINVAL; /* nan / inf / overflow */
    *val = v;
    return EOK;
}

static void handle_sim_cmd(char *line)
{
    char key[32];
    double val;
    int numeric;
    if (sim_parse(line, key, &val, &numeric) != EOK) return; /* validated earlier in io_write */
    if (numeric) {
        if (!strcmp(key, "temp")) P.temp_c = val;
        else if (!strcmp(key, "gfci")) P.gfci_ma = val;
        else if (!strcmp(key, "imd")) P.imd_ohm = val;
        else if (!strcmp(key, "voltage")) P.voltage_v = val;
        else P.soc_pct = val;
        audit("SIM", "%s=%.3f", key, val);
        evaluate_faults(ClockCycles());
    } else if (!strcmp(key, "reset")) {
        if (g_timer_dead) { /* try to bring the tick back before resuming */
            g_deadline_ns = mono_ns() + (uint64_t)EVSE_PERIOD_NS;
            if (arm_timer() != 0) return;
        }
        reset_charging("sim reset");
    } else if (!strcmp(key, "stats")) {
        reset_stats();
    } else if (!strcmp(key, "mode")) {
        char m[32] = { 0 };
        if (sscanf(line, "%*s %31s", m) == 1) {
            int h = strcmp(m, "unsafe") != 0;
            if (h != atomic_load(&g_hardened)) {
                atomic_store(&g_hardened, h);
                pthread_mutex_lock(&A_lock);
                A.ai_target_a = 0.0;
                A.ai_raw_a = 0.0;
                pthread_cond_broadcast(&A_cond);
                pthread_mutex_unlock(&A_lock);
                audit("MODE", "%s", h ? "hardened" : "unsafe");
                LOGF(SLOG2_WARNING, "mode -> %s", h ? "hardened" : "unsafe");
            }
        }
    }
}

static int io_write(resmgr_context_t *ctp, io_write_t *msg, RESMGR_OCB_T *ocb)
{
    int st = iofunc_write_verify(ctp, msg, ocb, NULL);
    if (st != EOK) return st;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;
    if (ocb->attr == &attr_status) return EROFS;
    size_t nbytes = _IO_WRITE_GET_NBYTES(msg);
    char buf[256], chk[256];
    if (nbytes >= sizeof buf) return EMSGSIZE; /* never truncate silently */
    if (resmgr_msgget(ctp, buf, nbytes, sizeof msg->i) == -1) return errno;
    buf[nbytes] = '\0';
    char *save = NULL;
    if (ocb->attr == &attr_sim) {
        /* Pass 1: validate every line; reject the whole write before any state change. */
        memcpy(chk, buf, nbytes + 1);
        for (char *line = strtok_r(chk, "\n;", &save); line; line = strtok_r(NULL, "\n;", &save)) {
            char key[32];
            double val;
            int numeric;
            if (sim_parse(line, key, &val, &numeric) != EOK) {
                audit("SIM_REJECT", "%.64s", line);
                LOGF(SLOG2_WARNING, "sim write rejected: non-finite or unparsable value (key=%s)", key);
                return EINVAL;
            }
        }
    }
    save = NULL;
    for (char *line = strtok_r(buf, "\n;", &save); line; line = strtok_r(NULL, "\n;", &save)) {
        if (ocb->attr == &attr_contactor) handle_contactor_cmd(line);
        else handle_sim_cmd(line);
    }
    _IO_SET_WRITE_NBYTES(ctp, nbytes);
    return _RESMGR_NPARTS(0);
}

/* ------------------------------------------------------ Thread 2: advisor */
static void *advisory_thread(void *arg)
{
    (void)arg;
    int coid = -1;
    uint32_t seq = 0;
    uint64_t next = mono_ns();
    for (;;) {
        pthread_mutex_lock(&A_lock);
        while (!atomic_load(&g_hardened)) pthread_cond_wait(&A_cond, &A_lock); /* parked in unsafe */
        evse_adv_request_t rq = { .hdr = { .type = EVSE_MSG_ADV_REQUEST }, .seq = ++seq,
                                  .soc_pct = (float)A.hint_soc_pct, .voltage_v = (float)A.hint_voltage_v,
                                  .temp_c = (float)A.hint_temp_c, .limit_a = (float)A.hint_limit_a };
        pthread_mutex_unlock(&A_lock);

        if (coid < 0) {
            evse_sup_advisor_info_t info;
            coid = advisor_connect(1, &info);
            if (coid >= 0) {
                pthread_mutex_lock(&A_lock);
                A.ai_generation = info.generation;
                A.ai_pid = info.pid;
                pthread_mutex_unlock(&A_lock);
                LOGF(SLOG2_INFO, "advisory: connected to evse_ai_advisor pid=%d gen=%u", info.pid,
                     info.generation);
            }
        }
        if (coid >= 0) {
            evse_adv_reply_t rp;
            uint64_t budget = EVSE_AI_BUDGET_NS;
            if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL, &budget, NULL) == -1) {
                /* No bounded wait possible: never MsgSend unguarded. Skip this cycle. */
                static uint64_t n_tt;
                pthread_mutex_lock(&A_lock);
                A.ai_errors++;
                pthread_mutex_unlock(&A_lock);
                if ((++n_tt % 10) == 1) /* rate-limited: first, then every 10th */
                    LOGF(SLOG2_ERROR, "advisory: TimerTimeout failed (%s), cycle skipped total=%llu",
                         strerror(errno), (unsigned long long)n_tt);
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
            } else if (rc == -1) {
                if (hard) {
                    A.ai_errors++;
                    A.ai_target_a = 0.0; /* advisor gone: fall back to a safe 0 A target */
                }
                detach = 1;
            } else if (hard) {
                double v = A.hint_voltage_v, t = A.hint_temp_c;
                double clamped = evse_clamp_setpoint(rp.setpoint_a, v, t);
                if (!isfinite(rp.setpoint_a) || clamped + 1e-9 < rp.setpoint_a) A.clamp_events++;
                A.ai_raw_a = rp.setpoint_a;
                A.ai_target_a = clamped; /* only validated targets ever reach Thread 1 */
                A.ai_ok++;
            }
            pthread_mutex_unlock(&A_lock);
            if (detach) {
                ConnectDetach(coid);
                coid = -1;
            }
            if (rc == -1 && err == ETIMEDOUT) {
                static uint64_t n_to;
                if ((++n_to % 10) == 1) /* rate-limited: first, then every 10th */
                    LOGF(SLOG2_WARNING, "advisory: TimerTimeout fired (5 ms budget) seq=%u total=%llu", rq.seq,
                         (unsigned long long)n_to);
            }
        }
cadence:
        /* 20 Hz advisory cadence on an absolute schedule. */
        next += 50000000ULL;
        uint64_t now = mono_ns();
        if (next < now) next = now;
        struct timespec ts = { .tv_sec = (time_t)(next / 1000000000ULL), .tv_nsec = (long)(next % 1000000000ULL) };
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
    }
    return NULL;
}

/* ------------------------------------------------------------------- main */
static int set_fifo(pthread_t th, int prio)
{
    struct sched_param sp = { .sched_priority = prio };
    int rc = pthread_setschedparam(th, SCHED_FIFO, &sp);
    if (rc != EOK) LOGF(SLOG2_ERROR, "pthread_setschedparam(%d) failed: %s", prio, strerror(rc));
    return rc;
}

static void usage(const char *p)
{
    fprintf(stderr, "usage: %s [--hardened-mode | --unsafe-mode]\n", p);
}

int main(int argc, char **argv)
{
    int hardened = 1;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--unsafe-mode")) hardened = 0;
        else if (!strcmp(argv[i], "--hardened-mode")) hardened = 1;
        else { usage(argv[0]); return 2; }
    }
    atomic_store(&g_hardened, hardened);
    g_cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    log_init();
    memset(g_tip, '0', 64);
    g_tip[64] = '\0';
    g_audit_fd = open(EVSE_AUDIT_LOG, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (g_audit_fd < 0) {
        perror("open " EVSE_AUDIT_LOG);
        LOGF(SLOG2_CRITICAL, "cannot open audit log: %s", strerror(errno));
        return 1;
    }

    /* Shared advisory state guarded by a priority-inheritance mutex. */
    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT);
    pthread_mutex_init(&A_lock, &ma);
    pthread_cond_init(&A_cond, NULL);

    memset(&P, 0, sizeof P);
    P.state = STATE_A;
    nominal_sim();
    P.soc_pct = 20.0;

    audit("BOOT", "evse_safety_rm %s pid=%d mode=%s cps=%llu", VOLTCAGE_VERSION, (int)getpid(),
          hardened ? "hardened" : "unsafe", (unsigned long long)g_cps);

    /* Eager supervisor connect before FIFO 25 and the timer (non-fatal; retried lazily). */
    if (sup_connect() < 0) LOGF(SLOG2_WARNING, "evse_supervisor not reachable yet (will retry lazily)");

    /* Thread 1 = this thread. */
    int frc = set_fifo(pthread_self(), EVSE_PRIO_SAFETY);
    if (frc != EOK) {
        fprintf(stderr, "pthread_setschedparam(SCHED_FIFO %d): %s (need root)\n", EVSE_PRIO_SAFETY, strerror(frc));
        return 1;
    }

    dispatch_t *dpp = dispatch_create();
    if (!dpp) { perror("dispatch_create"); return 1; }

    static resmgr_connect_funcs_t cfuncs;
    static resmgr_io_funcs_t iofuncs;
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &cfuncs, _RESMGR_IO_NFUNCS, &iofuncs);
    iofuncs.read = io_read;
    iofuncs.write = io_write;

    resmgr_attr_t rattr;
    memset(&rattr, 0, sizeof rattr);
    rattr.nparts_max = 1;
    rattr.msg_max_size = 2048;

    iofunc_attr_init(&attr_contactor, S_IFNAM | 0600, NULL, NULL);
    iofunc_attr_init(&attr_status, S_IFNAM | 0444, NULL, NULL);
    iofunc_attr_init(&attr_sim, S_IFNAM | 0600, NULL, NULL);
    attr_contactor.uid = attr_status.uid = attr_sim.uid = 0;
    attr_contactor.gid = attr_status.gid = attr_sim.gid = 0;

    if (resmgr_attach(dpp, &rattr, EVSE_DEV_CONTACTOR, _FTYPE_ANY, 0, &cfuncs, &iofuncs, &attr_contactor) == -1 ||
        resmgr_attach(dpp, &rattr, EVSE_DEV_STATUS, _FTYPE_ANY, 0, &cfuncs, &iofuncs, &attr_status) == -1 ||
        resmgr_attach(dpp, &rattr, EVSE_DEV_SIM, _FTYPE_ANY, 0, &cfuncs, &iofuncs, &attr_sim) == -1) {
        perror("resmgr_attach (need root)");
        return 1;
    }

    /* Fault pulses first (fixed codes), then allocate the tick code. */
    if (pulse_attach(dpp, 0, PULSE_EVSE_GFCI_FAULT, fault_handler, NULL) == -1 ||
        pulse_attach(dpp, 0, PULSE_EVSE_IMD_FAULT, fault_handler, NULL) == -1 ||
        pulse_attach(dpp, 0, PULSE_EVSE_THERMAL_FAULT, fault_handler, NULL) == -1) {
        perror("pulse_attach (fault)");
        LOGF(SLOG2_CRITICAL, "fault pulse_attach failed: %s", strerror(errno));
        return 1;
    }
    int tick_code = pulse_attach(dpp, MSG_FLAG_ALLOC_PULSE, 0, tick_handler, NULL);
    int tick_coid = message_connect(dpp, MSG_FLAG_SIDE_CHANNEL);
    if (tick_code == -1 || tick_coid == -1) { perror("pulse_attach/message_connect"); return 1; }

    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, tick_coid, EVSE_PRIO_SAFETY, tick_code, 0);
    if (timer_create(CLOCK_MONOTONIC, &ev, &g_timer) == -1) { perror("timer_create"); return 1; }
    g_deadline_ns = mono_ns() + (uint64_t)EVSE_PERIOD_NS;
    if (arm_timer() != 0) { /* contactor already open, STATE_E */
        return 1; /* arm_timer() already logged the saved errno */
    }

    /* Thread 2: AI advisory poller at SCHED_FIFO 15. */
    pthread_attr_t ta;
    pthread_attr_init(&ta);
    pthread_attr_setinheritsched(&ta, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&ta, SCHED_FIFO);
    struct sched_param sp2 = { .sched_priority = EVSE_PRIO_ADVISORY };
    pthread_attr_setschedparam(&ta, &sp2);
    pthread_t th2;
    if (pthread_create(&th2, &ta, advisory_thread, NULL) != EOK) { perror("pthread_create"); return 1; }
    pthread_setname_np(th2, "advisory_poller");
    pthread_setname_np(pthread_self(), "safety_control");

    LOGF(SLOG2_INFO, "evse_safety_rm up: mode=%s /dev/evse0/{contactor 0600,status 0444,sim 0600} 100Hz",
         hardened ? "hardened" : "unsafe");
    printf("evse_safety_rm: running (%s mode), pid %d\n", hardened ? "hardened" : "unsafe", (int)getpid());
    fflush(stdout);

    dispatch_context_t *ctp = dispatch_context_alloc(dpp);
    if (!ctp) { perror("dispatch_context_alloc"); return 1; }
    for (;;) {
        dispatch_context_t *c = dispatch_block(ctp);
        if (!c) {
            if (errno == EINTR) continue;
            perror("dispatch_block");
            break;
        }
        ctp = c;
        dispatch_handler(ctp);
    }
    return 1;
}
