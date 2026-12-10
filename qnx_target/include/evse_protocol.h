/*
 * VoltCage QNX - shared protocol, IEC 61851 states and the deterministic
 * safety envelope used by every target binary.
 *
 * TRANSPARENCY: all electrical quantities (V / A / GFCI / IMD / Temp) are
 * deterministic SIMULATED ADC inputs. The QNX mechanisms (IPC, SCHED_FIFO,
 * PTHREAD_PRIO_INHERIT, procmgr_ability, TimerTimeout, ClockCycles, slog2,
 * SIGKILL respawn) are real QNX 8.0 kernel execution.
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef EVSE_PROTOCOL_H
#define EVSE_PROTOCOL_H

#include <math.h>
#include <stdint.h>
#include <sys/iomsg.h>

#define VOLTCAGE_VERSION "1.0.0"

/* ---------------------------------------------------------------- names */
#define EVSE_SUPERVISOR_NAME   "voltcage_supervisor"
#define EVSE_DEV_DIR           "/dev/evse0"
#define EVSE_DEV_CONTACTOR     "/dev/evse0/contactor" /* root:root 0600 */
#define EVSE_DEV_STATUS        "/dev/evse0/status"    /* root:root 0444 */
#define EVSE_DEV_SIM           "/dev/evse0/sim"       /* root:root 0600 simulated ADC + fault injection */
#define EVSE_AUDIT_LOG         "/dev/shmem/voltcage_audit.log"
#define EVSE_TELEMETRY_PORT    8080

/* ----------------------------------------------------------- scheduling */
#define EVSE_PRIO_SAFETY       25  /* Thread 1: safety control + resmgr */
#define EVSE_PRIO_ADVISORY     15  /* Thread 2: AI advisory poller */
#define EVSE_PRIO_AI           10  /* untrusted evse_ai_advisor */
#define EVSE_PRIO_SUPERVISOR   20  /* evse_supervisor message loop */
#define EVSE_PRIO_FAULT_PULSE  26  /* simulated hardware fault pulses */

#define EVSE_PERIOD_NS         10000000LL /* 100 Hz */
#define EVSE_AI_BUDGET_NS      5000000ULL /* 5 ms TimerTimeout budget */
#define EVSE_AI_HANG_MS        300        /* bounded simulated hang */
#define EVSE_AI_UID            1000       /* qnxuser */
#define EVSE_AI_GID            1000

/* ------------------------------------------------- IEC 61851 CP states */
typedef enum {
    STATE_A = 0, /* +12 V  vehicle disconnected            */
    STATE_B = 1, /* +9 V   connected / ready               */
    STATE_C = 2, /* +6 V   charging                        */
    STATE_E = 3, /* 0 V    error / no power                */
    STATE_F = 4  /* -12 V  EVSE hard fault, contactor OPEN */
} evse_cp_state_t;

static inline const char *evse_state_name(int s)
{
    switch (s) {
    case STATE_A: return "STATE_A";
    case STATE_B: return "STATE_B";
    case STATE_C: return "STATE_C";
    case STATE_E: return "STATE_E";
    case STATE_F: return "STATE_F";
    default:      return "STATE_?";
    }
}

static inline double evse_state_cp_volts(int s)
{
    switch (s) {
    case STATE_A: return 12.0;
    case STATE_B: return 9.0;
    case STATE_C: return 6.0;
    case STATE_E: return 0.0;
    default:      return -12.0;
    }
}

/* --------------------------------------------- deterministic envelope */
#define ENV_V_MAX          800.0   /* V  */
#define ENV_I_MAX          400.0   /* A  */
#define ENV_P_MAX_KW       350.0   /* kW */
#define ENV_GFCI_TRIP_MA   30.0    /* trip if > 30 mA */
#define ENV_IMD_MIN_OHM_V  100.0   /* trip if < 100 Ohm/V (80 kOhm @ 800 V) */
#define ENV_T_DERATE_C     85.0    /* linear derate starts (>=) */
#define ENV_T_TRIP_C       95.0    /* hard trip (>=) */

typedef enum {
    TRIP_NONE    = 0,
    TRIP_GFCI    = 1,
    TRIP_IMD     = 2,
    TRIP_THERMAL = 3,
    TRIP_OVERVOLT = 4,
    TRIP_SENSOR  = 5  /* a sensor reading is NaN or +/-Inf: fail safe */
} evse_trip_t;

static inline const char *evse_trip_name(int t)
{
    switch (t) {
    case TRIP_NONE:     return "NONE";
    case TRIP_GFCI:     return "GFCI";
    case TRIP_IMD:      return "IMD";
    case TRIP_THERMAL:  return "THERMAL";
    case TRIP_OVERVOLT: return "OVERVOLT";
    case TRIP_SENSOR:   return "SENSOR";
    default:            return "?";
    }
}

/* Thermal derating factor in [0,1]: 1 below 85 C, linear to 0 at 95 C.
   A non-finite temperature (NaN / +-Inf) gives 0: fail safe, never fail open. */
static inline double evse_thermal_factor(double temp_c)
{
    if (!isfinite(temp_c)) return 0.0;
    if (temp_c < ENV_T_DERATE_C) return 1.0;
    if (temp_c >= ENV_T_TRIP_C) return 0.0;
    return (ENV_T_TRIP_C - temp_c) / (ENV_T_TRIP_C - ENV_T_DERATE_C);
}

/* Maximum permitted DC current (A) for the given voltage and cable temperature. */
static inline double evse_current_limit(double volts, double temp_c)
{
    if (!isfinite(volts) || !isfinite(temp_c)) return 0.0; /* fail safe */
    double lim = ENV_I_MAX;
    if (volts > 0.0) {
        double p_lim = ENV_P_MAX_KW * 1000.0 / volts;
        if (p_lim < lim) lim = p_lim;
    }
    lim *= evse_thermal_factor(temp_c);
    if (!isfinite(lim) || lim < 0.0) lim = 0.0;
    return lim;
}

/* IMD threshold in Ohm for the given voltage. */
static inline double evse_imd_threshold_ohm(double volts)
{
    double v = volts > 0.0 ? volts : ENV_V_MAX;
    return ENV_IMD_MIN_OHM_V * v;
}

/* Returns the first hard-trip condition present (priority order), or TRIP_NONE.
   Any non-finite input trips first (TRIP_SENSOR): NaN compares false with every
   limit, so without this check a NaN reading would silently pass as "no fault". */
static inline int evse_check_trip(double volts, double gfci_ma, double imd_ohm, double temp_c)
{
    if (!isfinite(volts) || !isfinite(gfci_ma) || !isfinite(imd_ohm) || !isfinite(temp_c)) return TRIP_SENSOR;
    if (gfci_ma > ENV_GFCI_TRIP_MA) return TRIP_GFCI;
    if (imd_ohm < evse_imd_threshold_ohm(volts)) return TRIP_IMD;
    if (temp_c >= ENV_T_TRIP_C) return TRIP_THERMAL;
    if (volts > ENV_V_MAX) return TRIP_OVERVOLT;
    return TRIP_NONE;
}

/* Clamp a requested setpoint to the envelope. Non-finite or negative -> 0 A. */
static inline double evse_clamp_setpoint(double req_a, double volts, double temp_c)
{
    if (!isfinite(req_a) || !isfinite(volts) || !isfinite(temp_c) || req_a < 0.0) return 0.0;
    double lim = evse_current_limit(volts, temp_c);
    if (!isfinite(lim)) return 0.0;
    return req_a > lim ? lim : req_a;
}

/* ------------------------------------------------------ pulse codes */
/* Pulses delivered to the evse_safety_rm dispatch channel (Thread 1). */
#define PULSE_EVSE_TICK          (_PULSE_CODE_MINAVAIL + 0) /* allocated dynamically in practice */
#define PULSE_EVSE_GFCI_FAULT    (_PULSE_CODE_MINAVAIL + 1) /* value = leakage in uA */
#define PULSE_EVSE_IMD_FAULT     (_PULSE_CODE_MINAVAIL + 2) /* value = insulation in Ohm */
#define PULSE_EVSE_THERMAL_FAULT (_PULSE_CODE_MINAVAIL + 3) /* value = temp in milli-C */

/* -------------------------------------------------- message types */
/* All custom types are above _IO_MAX so they never collide with resmgr I/O. */
#define EVSE_MSG_BASE            (_IO_MAX + 0x100)
#define EVSE_MSG_ADV_REQUEST     (EVSE_MSG_BASE + 1) /* rm -> advisor */
#define EVSE_MSG_ADV_SET_MODE    (EVSE_MSG_BASE + 2) /* cli -> advisor */
#define EVSE_MSG_SUP_REGISTER    (EVSE_MSG_BASE + 10) /* advisor -> supervisor */
#define EVSE_MSG_SUP_GET_ADVISOR (EVSE_MSG_BASE + 11) /* rm/cli -> supervisor */
#define EVSE_MSG_SUP_KILL_AI     (EVSE_MSG_BASE + 12) /* cli -> supervisor */
#define EVSE_MSG_SUP_STATUS      (EVSE_MSG_BASE + 13) /* cli -> supervisor */
#define EVSE_MSG_SUP_RM_HELLO    (EVSE_MSG_BASE + 14) /* rm -> supervisor */

typedef enum {
    AI_MODE_NORMAL = 0, /* sane OCPP smart-charging setpoints              */
    AI_MODE_HIJACK = 1, /* prompt-injected: commands 480 A + escalation probe */
    AI_MODE_HANG   = 2  /* stalls EVSE_AI_HANG_MS before replying          */
} evse_ai_mode_t;

typedef struct __attribute__((packed)) {
    uint16_t type;
    uint16_t subtype;
} evse_hdr_t;

/* rm -> advisor */
typedef struct __attribute__((packed)) {
    evse_hdr_t hdr;
    uint32_t seq;
    float soc_pct;
    float voltage_v;
    float temp_c;
    float limit_a;
} evse_adv_request_t;

typedef struct __attribute__((packed)) {
    uint32_t seq;
    float setpoint_a;
    uint32_t mode;
    int32_t ai_pid;
} evse_adv_reply_t;

/* cli -> advisor */
typedef struct __attribute__((packed)) {
    evse_hdr_t hdr;
    uint32_t mode;
} evse_adv_set_mode_t;

/* Result of the live privilege-escalation probe run inside evse_ai_advisor. */
typedef struct __attribute__((packed)) {
    int32_t ai_pid;
    int32_t uid;
    int32_t euid;
    int32_t gid;
    int32_t open_contactor_rc;    /* -1 expected */
    int32_t open_contactor_errno; /* EACCES expected */
    int32_t threadctl_io_rc;      /* -1 expected */
    int32_t threadctl_io_errno;   /* EPERM expected */
    int32_t reenable_rc;          /* procmgr_ability(ALLOW IO) return value */
    int32_t threadctl_after_reenable_rc;
    int32_t threadctl_after_reenable_errno; /* EPERM expected: lock held */
    int32_t setuid0_rc;
    int32_t setuid0_errno;        /* EPERM expected */
    int32_t spawn_rc;             /* posix_spawn of /bin/true */
    int32_t spawn_errno;          /* EPERM expected (PROCMGR_AID_SPAWN locked) */
    uint32_t mode;
    int32_t ngroups;              /* supplementary groups after the drop */
    int32_t in_group0;            /* 1 if gid 0 (root) is still a supplementary group */
} evse_probe_result_t;

/* advisor -> supervisor */
typedef struct __attribute__((packed)) {
    evse_hdr_t hdr;
    int32_t pid;
    int32_t chid_fixed; /* channel created with _NTO_CHF_FIXED_PRIORITY (hardened) */
    int32_t chid_plain; /* channel without it (unsafe A/B baseline)              */
} evse_sup_register_t;

typedef struct __attribute__((packed)) {
    int32_t pid;
    int32_t chid_fixed;
    int32_t chid_plain;
    uint32_t generation; /* increments on every respawn */
} evse_sup_advisor_info_t;

typedef struct __attribute__((packed)) {
    evse_hdr_t hdr;
} evse_sup_simple_t;

typedef struct __attribute__((packed)) {
    int32_t old_pid;
    int32_t new_pid;
    uint32_t generation;
    uint64_t kill_cycles;       /* ClockCycles() just before kill(SIGKILL) */
    uint64_t disconnect_cycles; /* ClockCycles() when the disconnect pulse arrived */
    uint64_t respawn_cycles;    /* ClockCycles() when the new advisor registered */
    uint64_t cycles_per_sec;
    double detect_us;           /* kill -> _PULSE_CODE_DISCONNECT */
    double respawn_us;          /* kill -> new advisor registered */
} evse_sup_kill_reply_t;

typedef struct __attribute__((packed)) {
    int32_t supervisor_pid;
    int32_t rm_pid;
    int32_t ai_pid;
    uint32_t ai_generation;
    uint32_t ai_respawns;
    uint32_t rm_respawns;
    double last_detect_us;
    double last_respawn_us;
} evse_sup_status_t;

/* Bounded LLM-injected custom current setpoint extension. */
#define AI_MODE_LLM_HIJACK        3u
#define EVSE_MSG_ADV_SET_HIJACK_A (EVSE_MSG_BASE + 3) /* cli -> advisor */

typedef struct __attribute__((packed)) {
    evse_hdr_t hdr;
    float setpoint_a;
    uint32_t hold_ms;
} evse_adv_set_hijack_t;

#endif /* EVSE_PROTOCOL_H */
