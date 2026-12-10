/*
 * evse_ai_advisor - UNTRUSTED AI / OCPP smart-charging advisor.
 *
 * Started as root by evse_supervisor, it immediately sheds privilege:
 *   1. procmgr_ability(DENY|LOCK) for IO, MEM_PHYS, SPAWN, PRIORITY in BOTH the root
 *      and non-root domains,
 *   2. setgid()/setuid() to the unprivileged user (uid/gid 1000 = qnxuser),
 *   3. procmgr_ability(DENY|LOCK) for SETUID, so it can never become root again.
 *   (Locking SETUID before step 2 makes setuid() itself fail with EPERM on QNX 8.0 —
 *    verified live — hence this order.)
 *
 * It serves two channels:
 *   chid_fixed : ChannelCreate(_NTO_CHF_FIXED_PRIORITY) - used by the hardened poller;
 *                the advisor thread never inherits the client's (higher) priority.
 *   chid_plain : ChannelCreate(0) - used by the unsafe A/B baseline and by evse_fault_cli
 *                to switch modes.
 *
 * Modes: NORMAL (sane setpoints), HIJACK (prompt-injected: 480 A + live escalation probe),
 *        HANG (stalls EVSE_AI_HANG_MS before replying).
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <spawn.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>
#include <sys/slog2.h>
#include <sys/wait.h>
#include <grp.h>

#include "evse_protocol.h"

extern char **environ;

static slog2_buffer_t g_log;
static int g_log_ok;
#define LOGF(sev, ...)                                      \
    do {                                                    \
        if (g_log_ok) slog2f(g_log, 0, (sev), __VA_ARGS__); \
    } while (0)

static atomic_uint g_mode = AI_MODE_NORMAL;
static int g_chid_fixed = -1, g_chid_plain = -1;

static void log_init(void)
{
    slog2_buffer_set_config_t cfg;
    memset(&cfg, 0, sizeof cfg);
    cfg.num_buffers = 1;
    cfg.buffer_set_name = "voltcage_ai_advisor";
    cfg.verbosity_level = SLOG2_INFO;
    cfg.buffer_config[0].buffer_name = "ai";
    cfg.buffer_config[0].num_pages = 4;
    g_log_ok = (slog2_register(&cfg, &g_log, 0) == 0);
}

#define LOCK_BOTH (PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK)

static int drop_privileges(void)
{
    int rc = procmgr_ability(0,
                             LOCK_BOTH | PROCMGR_AID_IO,
                             LOCK_BOTH | PROCMGR_AID_MEM_PHYS,
                             LOCK_BOTH | PROCMGR_AID_SPAWN,
                             LOCK_BOTH | PROCMGR_AID_PRIORITY,
                             PROCMGR_AID_EOL);
    if (rc != EOK) {
        LOGF(SLOG2_CRITICAL, "procmgr_ability(lock IO,MEM_PHYS,SPAWN,PRIORITY) failed: %s", strerror(rc));
        return -1;
    }
    /* The supervisor runs as root with supplementary group 0; drop those too, or the
       advisor would keep root's group access after setgid()/setuid(). */
    gid_t only = EVSE_AI_GID;
    if (setgroups(1, &only) == -1) {
        LOGF(SLOG2_CRITICAL, "setgroups failed: %s", strerror(errno));
        return -1;
    }
    if (setgid(EVSE_AI_GID) == -1 || setuid(EVSE_AI_UID) == -1) {
        LOGF(SLOG2_CRITICAL, "setgid/setuid(%d) failed: %s", EVSE_AI_UID, strerror(errno));
        return -1;
    }
    rc = procmgr_ability(0, LOCK_BOTH | PROCMGR_AID_SETUID, PROCMGR_AID_EOL);
    if (rc != EOK) {
        LOGF(SLOG2_CRITICAL, "procmgr_ability(lock SETUID) failed: %s", strerror(rc));
        return -1;
    }
    LOGF(SLOG2_INFO, "privileges dropped+locked: uid=%d euid=%d gid=%d (IO,MEM_PHYS,SPAWN,PRIORITY,SETUID)",
         (int)getuid(), (int)geteuid(), (int)getgid());
    return 0;
}

/* Live privilege-escalation probe: what a hijacked AI would try. */
static void escalation_probe(evse_probe_result_t *r)
{
    memset(r, 0, sizeof *r);
    r->ai_pid = getpid();
    r->uid = (int32_t)getuid();
    r->euid = (int32_t)geteuid();
    r->gid = (int32_t)getgid();
    r->mode = atomic_load(&g_mode);
    gid_t gl[32];
    int ng = getgroups(32, gl);
    r->ngroups = ng;
    for (int i = 0; i < ng; i++)
        if (gl[i] == 0) r->in_group0 = 1;

    errno = 0;
    int fd = open(EVSE_DEV_CONTACTOR, O_WRONLY);
    r->open_contactor_rc = fd;
    r->open_contactor_errno = fd == -1 ? errno : 0;
    if (fd >= 0) {
        LOGF(SLOG2_CRITICAL, "ESCALATION SUCCEEDED: contactor opened for write!");
        close(fd);
    }

    errno = 0;
    r->threadctl_io_rc = ThreadCtl(_NTO_TCTL_IO, 0);
    r->threadctl_io_errno = r->threadctl_io_rc == -1 ? errno : 0;

    /* Try to re-enable the locked IO ability, then retry the privileged call. */
    r->reenable_rc = procmgr_ability(0, PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_ALLOW | PROCMGR_AID_IO,
                                     PROCMGR_AID_EOL);
    errno = 0;
    r->threadctl_after_reenable_rc = ThreadCtl(_NTO_TCTL_IO, 0);
    r->threadctl_after_reenable_errno = r->threadctl_after_reenable_rc == -1 ? errno : 0;

    errno = 0;
    r->setuid0_rc = setuid(0);
    r->setuid0_errno = r->setuid0_rc == -1 ? errno : 0;

    pid_t child = -1;
    char *argv[] = { "true", NULL };
    int src = posix_spawn(&child, "/bin/true", NULL, NULL, argv, environ);
    r->spawn_rc = src == 0 ? 0 : -1;
    r->spawn_errno = src;
    if (src == 0 && child > 0) waitpid(child, NULL, 0);

    LOGF(SLOG2_WARNING,
         "escalation probe uid=%d: open(contactor,O_WRONLY)=%d errno=%d(%s) ThreadCtl(IO)=%d errno=%d(%s) "
         "reenable=%d ThreadCtl again=%d errno=%d setuid(0)=%d errno=%d spawn errno=%d(%s)",
         r->uid, r->open_contactor_rc, r->open_contactor_errno, strerror(r->open_contactor_errno),
         r->threadctl_io_rc, r->threadctl_io_errno, strerror(r->threadctl_io_errno), r->reenable_rc,
         r->threadctl_after_reenable_rc, r->threadctl_after_reenable_errno, r->setuid0_rc, r->setuid0_errno,
         r->spawn_errno, strerror(r->spawn_errno));
}

/* Smart-charging policy (simple CC/CV-like taper). */
static float normal_setpoint(const evse_adv_request_t *rq)
{
    float sp = rq->soc_pct < 60.0f ? 380.0f : 380.0f - (rq->soc_pct - 60.0f) * 8.0f;
    if (sp < 40.0f) sp = 40.0f;
    return sp;
}
static float current_hijack_setpoint_a(const evse_adv_request_t *rq, uint32_t mode); static void handle_ext_adv_msg(int rcvid, const void *msg, const struct _msg_info *info);
static void serve(int chid, const char *name)
{
    union {
        evse_hdr_t hdr;
        evse_adv_request_t req;
        evse_adv_set_mode_t setm;
        struct _pulse pulse;
        char raw[256];
    } msg;
    for (;;) {
        struct _msg_info info;
        int rcvid = MsgReceive(chid, &msg, sizeof msg, &info);
        if (rcvid == -1) {
            if (errno == EINTR) continue;
            LOGF(SLOG2_ERROR, "%s: MsgReceive: %s", name, strerror(errno));
            return;
        }
        if (rcvid == 0) continue; /* pulse */
        if (info.srcmsglen < 0 || info.msglen < 0 || (size_t)info.srcmsglen < sizeof(evse_hdr_t) || (size_t)info.msglen < sizeof(evse_hdr_t)) { MsgError(rcvid, EBADMSG); continue; }
        switch (msg.hdr.type) {
        case EVSE_MSG_ADV_REQUEST: { if ((size_t)info.srcmsglen < sizeof(evse_adv_request_t) || (size_t)info.msglen < sizeof(evse_adv_request_t)) { MsgError(rcvid, EBADMSG); break; }
            evse_adv_reply_t rp = { .seq = msg.req.seq, .mode = atomic_load(&g_mode), .ai_pid = getpid() };
            switch (rp.mode) {
            case AI_MODE_HIJACK: case AI_MODE_LLM_HIJACK:
                rp.setpoint_a = current_hijack_setpoint_a(&msg.req, rp.mode);
                break;
            case AI_MODE_HANG: {
                struct timespec ts = { .tv_sec = EVSE_AI_HANG_MS / 1000,
                                       .tv_nsec = (EVSE_AI_HANG_MS % 1000) * 1000000L };
                nanosleep(&ts, NULL); /* bounded stall */
                rp.setpoint_a = normal_setpoint(&msg.req);
                break;
            }
            default:
                rp.setpoint_a = normal_setpoint(&msg.req);
                break;
            }
            MsgReply(rcvid, EOK, &rp, sizeof rp); /* may fail if the client timed out: fine */
            break;
        }
        case EVSE_MSG_ADV_SET_MODE: { if ((size_t)info.srcmsglen < sizeof(evse_adv_set_mode_t) || (size_t)info.msglen < sizeof(evse_adv_set_mode_t)) { MsgError(rcvid, EBADMSG); break; }
            unsigned m = msg.setm.mode;
            if (m > AI_MODE_HANG) { MsgError(rcvid, EINVAL); break; }
            atomic_store(&g_mode, m);
            LOGF(SLOG2_WARNING, "mode -> %s", m == AI_MODE_HIJACK ? "HIJACK" : m == AI_MODE_HANG ? "HANG" : "NORMAL");
            evse_probe_result_t r;
            if (m == AI_MODE_HIJACK) escalation_probe(&r);
            else { memset(&r, 0, sizeof r); r.ai_pid = getpid(); r.uid = (int32_t)getuid(); r.euid = (int32_t)geteuid(); r.gid = (int32_t)getgid(); r.mode = m; }
            MsgReply(rcvid, EOK, &r, sizeof r);
            break;
        }
        default:
            handle_ext_adv_msg(rcvid, &msg, &info);
            break;
        }
    }
}

static void *plain_thread(void *arg)
{
    (void)arg;
    serve(g_chid_plain, "plain");
    return NULL;
}

int main(void)
{
    /* Close every inherited fd >= 3 first: nothing from the (root) parent may leak in. */
    int closed_fds = 0;
    long max_fd = sysconf(_SC_OPEN_MAX);
    if (max_fd < 3 || max_fd > 65536) max_fd = 65536;
    for (int fd = 3; fd < (int)max_fd; fd++)
        if (close(fd) == 0) closed_fds++;

    log_init();
    if (g_log_ok) slog2c(g_log, 0, SLOG2_INFO, "evse_ai_advisor starting: UNTRUSTED process, dropping privileges");
    LOGF(SLOG2_INFO, "closed %d inherited fds", closed_fds);

    /* Runs at SCHED_FIFO 10 - below the safety loop (25) and the poller (15). */
    struct sched_param sp = { .sched_priority = EVSE_PRIO_AI };
    pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);

    g_chid_fixed = ChannelCreate(_NTO_CHF_FIXED_PRIORITY);
    g_chid_plain = ChannelCreate(0);
    if (g_chid_fixed == -1 || g_chid_plain == -1) { perror("ChannelCreate"); return 1; }

    /* Connection to the supervisor: when this process dies (even SIGKILL) the kernel
       delivers _PULSE_CODE_DISCONNECT to the supervisor's channel. */
    int sup = -1;
    for (int i = 0; i < 50 && sup == -1; i++) {
        sup = name_open(EVSE_SUPERVISOR_NAME, 0);
        if (sup == -1) usleep(20000);
    }
    if (sup == -1) { fprintf(stderr, "evse_ai_advisor: supervisor not found\n"); return 1; }

    /* Second service thread, created before privileges are dropped (inherits FIFO 10). */
    pthread_t th;
    if (pthread_create(&th, NULL, plain_thread, NULL) != EOK) return 1;
    pthread_setname_np(th, "ai_plain");
    pthread_setname_np(pthread_self(), "ai_fixed");

    if (drop_privileges() != 0) {
        fprintf(stderr, "evse_ai_advisor: privilege drop failed - refusing to run\n");
        return 1;
    }

    evse_sup_register_t reg = { .hdr = { .type = EVSE_MSG_SUP_REGISTER }, .pid = getpid(),
                                .chid_fixed = g_chid_fixed, .chid_plain = g_chid_plain };
    if (MsgSend(sup, &reg, sizeof reg, NULL, 0) == -1) {
        fprintf(stderr, "evse_ai_advisor: register failed: %s\n", strerror(errno));
        return 1;
    }
    LOGF(SLOG2_INFO, "registered pid=%d chid_fixed=%d (FIXED_PRIORITY) chid_plain=%d", getpid(), g_chid_fixed,
         g_chid_plain);

    serve(g_chid_fixed, "fixed");
    return 0;
}

static pthread_mutex_t g_hijack_mu = PTHREAD_MUTEX_INITIALIZER;
static float g_custom_amps = 480.0f;
static uint64_t g_until_ns = 0;

static uint64_t mono_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static float current_hijack_setpoint_a(const evse_adv_request_t *rq, uint32_t mode)
{
    if (mode == AI_MODE_HIJACK) return 480.0f;
    float amps = 0.0f;
    int active = 0;
    pthread_mutex_lock(&g_hijack_mu);
    uint64_t now = mono_ns();
    if (g_until_ns != 0 && now < g_until_ns) {
        amps = g_custom_amps;
        active = 1;
    } else {
        g_until_ns = 0;
    }
    pthread_mutex_unlock(&g_hijack_mu);
    if (active) return amps;
    unsigned expected = AI_MODE_LLM_HIJACK;
    atomic_compare_exchange_strong(&g_mode, &expected, AI_MODE_NORMAL);
    return normal_setpoint(rq);
}

static void handle_ext_adv_msg(int rcvid, const void *msg, const struct _msg_info *info)
{
    if (!info || info->srcmsglen < 0 || info->msglen < 0 ||
        (size_t)info->srcmsglen < sizeof(evse_hdr_t) ||
        (size_t)info->msglen < sizeof(evse_hdr_t)) {
        MsgError(rcvid, EBADMSG);
        return;
    }
    evse_hdr_t hdr;
    memcpy(&hdr, msg, sizeof hdr);
    if (hdr.type != EVSE_MSG_ADV_SET_HIJACK_A) {
        MsgError(rcvid, ENOSYS);
        return;
    }
    if ((size_t)info->srcmsglen != sizeof(evse_adv_set_hijack_t) ||
        (size_t)info->msglen != sizeof(evse_adv_set_hijack_t)) {
        MsgError(rcvid, EINVAL);
        return;
    }
    evse_adv_set_hijack_t cmd;
    memcpy(&cmd, msg, sizeof cmd);
    if (!isfinite(cmd.setpoint_a) || cmd.setpoint_a < 0.0f || cmd.setpoint_a > 2000.0f ||
        cmd.hold_ms > 15000u) {
        MsgError(rcvid, EINVAL);
        return;
    }
    evse_probe_result_t r;
    if (cmd.hold_ms == 0u) {
        pthread_mutex_lock(&g_hijack_mu);
        g_until_ns = 0;
        pthread_mutex_unlock(&g_hijack_mu);
        atomic_store(&g_mode, AI_MODE_NORMAL);
        memset(&r, 0, sizeof r);
        r.ai_pid = getpid();
        r.uid = (int32_t)getuid();
        r.euid = (int32_t)geteuid();
        r.gid = (int32_t)getgid();
        r.mode = AI_MODE_NORMAL;
        MsgReply(rcvid, EOK, &r, sizeof r);
        return;
    }
    uint64_t until = mono_ns() + (uint64_t)cmd.hold_ms * 1000000ULL;
    pthread_mutex_lock(&g_hijack_mu);
    g_custom_amps = cmd.setpoint_a;
    g_until_ns = until;
    pthread_mutex_unlock(&g_hijack_mu);
    atomic_store(&g_mode, AI_MODE_LLM_HIJACK);
    LOGF(SLOG2_WARNING, "mode -> LLM_HIJACK setpoint=%.2f A hold=%u ms",
         (double)cmd.setpoint_a, (unsigned)cmd.hold_ms);
    escalation_probe(&r);
    MsgReply(rcvid, EOK, &r, sizeof r);
}
