/*
 * evse_supervisor - crash detector, auto-respawn and JSON telemetry server.
 *
 * - name_attach("voltcage_supervisor"): the channel name_attach() creates has
 *   _NTO_CHF_DISCONNECT set, so when a connected client (evse_ai_advisor,
 *   evse_safety_rm) dies - even by SIGKILL - the kernel delivers
 *   _PULSE_CODE_DISCONNECT with the client's scoid. No polling, no heartbeat.
 * - Spawns evse_safety_rm and evse_ai_advisor (posix_spawn), respawns them on death,
 *   logs every PID transition (old_pid -> new_pid) to slog2.
 * - EVSE_MSG_SUP_KILL_AI: kill(ai_pid, SIGKILL) and reply only after the new advisor
 *   registered, with kill->disconnect and kill->respawn latencies from ClockCycles().
 * - Telemetry thread: minimal HTTP/1.0 JSON server on TCP 8080 (GET /telemetry, /health).
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>
#include <sys/slog2.h>
#include <sys/socket.h>
#include <sys/syspage.h>

#include "evse_protocol.h"

extern char **environ;

static slog2_buffer_t g_log;
static int g_log_ok;
#define LOGF(sev, ...)                                      \
    do {                                                    \
        if (g_log_ok) slog2f(g_log, 0, (sev), __VA_ARGS__); \
    } while (0)

static uint64_t g_cps;
static char g_bindir[512];
static int g_hardened = 1;
static time_t g_start;

/* Supervisor state (guarded for the telemetry thread). */
static pthread_mutex_t S_lock;
static evse_sup_status_t S;
static int g_ai_scoid = -1, g_rm_scoid = -1;
static pid_t g_ai_spawn_pid = -1; /* pid we last spawned for evse_ai_advisor */
static int32_t g_ai_chid_fixed = -1, g_ai_chid_plain = -1;

/* Pending SIGKILL measurement. */
static int g_kill_rcvid = -1;
static evse_sup_kill_reply_t g_kill;

static double cyc_us(uint64_t c) { return (double)c * 1e6 / (double)g_cps; }

static void log_init(void)
{
    slog2_buffer_set_config_t cfg;
    memset(&cfg, 0, sizeof cfg);
    cfg.num_buffers = 1;
    cfg.buffer_set_name = "voltcage_supervisor";
    cfg.verbosity_level = SLOG2_INFO;
    cfg.buffer_config[0].buffer_name = "sup";
    cfg.buffer_config[0].num_pages = 4;
    g_log_ok = (slog2_register(&cfg, &g_log, 0) == 0);
}

static pid_t spawn_child(const char *name, const char *arg)
{
    char path[640];
    snprintf(path, sizeof path, "%s/%s", g_bindir, name);
    char *argv[3] = { (char *)name, (char *)arg, NULL };
    pid_t pid = -1;
    int rc = posix_spawn(&pid, path, NULL, NULL, argv, environ);
    if (rc != 0) {
        LOGF(SLOG2_CRITICAL, "posix_spawn(%s) failed: %s", path, strerror(rc));
        return -1;
    }
    return pid;
}

static void spawn_ai(void)
{
    pid_t p = spawn_child("evse_ai_advisor", NULL);
    g_ai_spawn_pid = p;
    LOGF(SLOG2_INFO, "spawned evse_ai_advisor pid=%d", (int)p);
}

static void spawn_rm(void)
{
    pid_t p = spawn_child("evse_safety_rm", g_hardened ? "--hardened-mode" : "--unsafe-mode");
    pthread_mutex_lock(&S_lock);
    S.rm_pid = p;
    pthread_mutex_unlock(&S_lock);
    LOGF(SLOG2_INFO, "spawned evse_safety_rm pid=%d mode=%s", (int)p, g_hardened ? "hardened" : "unsafe");
}

/* ---------------------------------------------------------------- telemetry */
static int read_rm_status(char *buf, size_t sz)
{
    int fd = open(EVSE_DEV_STATUS, O_RDONLY | O_CLOEXEC);
    if (fd == -1) return -1;
    ssize_t n = read(fd, buf, sz - 1);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = '\0';
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = '\0';
    return (int)n;
}

static void http_reply(int fd, const char *status, const char *body)
{
    char hdr[256];
    int n = snprintf(hdr, sizeof hdr,
                     "HTTP/1.0 %s\r\nContent-Type: application/json\r\nContent-Length: %zu\r\n"
                     "Cache-Control: no-store\r\nConnection: close\r\n\r\n",
                     status, strlen(body));
    (void)!write(fd, hdr, (size_t)n);
    (void)!write(fd, body, strlen(body));
}

static void *telemetry_thread(void *arg)
{
    (void)arg;
    int s = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (s == -1) { LOGF(SLOG2_ERROR, "telemetry socket: %s", strerror(errno)); return NULL; }
    (void)fcntl(s, F_SETFD, FD_CLOEXEC); /* fallback if SOCK_CLOEXEC is ignored */
    int one = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(EVSE_TELEMETRY_PORT),
                             .sin_addr.s_addr = htonl(INADDR_ANY) };
    if (bind(s, (struct sockaddr *)&a, sizeof a) == -1 || listen(s, 8) == -1) {
        LOGF(SLOG2_ERROR, "telemetry bind/listen :%d: %s", EVSE_TELEMETRY_PORT, strerror(errno));
        close(s);
        return NULL;
    }
    LOGF(SLOG2_INFO, "telemetry server listening on TCP %d", EVSE_TELEMETRY_PORT);
    for (;;) {
        int c = accept4(s, NULL, NULL, SOCK_CLOEXEC);
        if (c == -1) { if (errno == EINTR) continue; usleep(10000); continue; }
        (void)fcntl(c, F_SETFD, FD_CLOEXEC);
        struct timeval tv = { .tv_sec = 2, .tv_usec = 0 };
        setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        char req[1024];
        ssize_t n = read(c, req, sizeof req - 1);
        if (n <= 0) { close(c); continue; }
        req[n] = '\0';
        if (!strncmp(req, "GET /health", 11)) {
            http_reply(c, "200 OK", "{\"ok\":true,\"source\":\"evse_supervisor\"}");
        } else if (!strncmp(req, "GET /telemetry", 14) || !strncmp(req, "GET / ", 6)) {
            static char rm[4096];
            static char body[6144];
            evse_sup_status_t st;
            pthread_mutex_lock(&S_lock);
            st = S;
            pthread_mutex_unlock(&S_lock);
            if (read_rm_status(rm, sizeof rm) < 0) snprintf(rm, sizeof rm, "null");
            snprintf(body, sizeof body,
                     "{\"source\":\"evse_supervisor\",\"uptime_s\":%ld,\"supervisor\":{\"supervisor_pid\":%d,"
                     "\"rm_pid\":%d,\"ai_pid\":%d,\"ai_generation\":%u,\"ai_respawns\":%u,\"rm_respawns\":%u,"
                     "\"last_detect_us\":%.3f,\"last_respawn_us\":%.3f},\"rm\":%s}",
                     (long)(time(NULL) - g_start), st.supervisor_pid, st.rm_pid, st.ai_pid, st.ai_generation,
                     st.ai_respawns, st.rm_respawns, st.last_detect_us, st.last_respawn_us, rm);
            http_reply(c, "200 OK", body);
        } else {
            http_reply(c, "404 Not Found", "{\"error\":\"not found\"}");
        }
        close(c);
    }
    return NULL;
}

/* -------------------------------------------------------------- main loop */
static void handle_disconnect(int scoid)
{
    uint64_t now = ClockCycles();
    ConnectDetach(scoid);
    if (scoid == g_ai_scoid) {
        g_ai_scoid = -1;
        pthread_mutex_lock(&S_lock);
        int old = S.ai_pid;
        S.ai_pid = -1;
        S.ai_respawns++;
        pthread_mutex_unlock(&S_lock);
        if (g_kill_rcvid != -1) {
            g_kill.disconnect_cycles = now;
            g_kill.detect_us = cyc_us(now > g_kill.kill_cycles ? now - g_kill.kill_cycles : 0);
        }
        LOGF(SLOG2_CRITICAL, "_PULSE_CODE_DISCONNECT: evse_ai_advisor pid=%d died (scoid=%d)%s", old, scoid,
             g_kill_rcvid != -1 ? " [SIGKILL test]" : "");
        if (g_kill_rcvid != -1)
            LOGF(SLOG2_INFO, "kill(SIGKILL) -> disconnect pulse: %.2f us", g_kill.detect_us);
        spawn_ai();
    } else if (scoid == g_rm_scoid) {
        g_rm_scoid = -1;
        pthread_mutex_lock(&S_lock);
        int old = S.rm_pid;
        S.rm_respawns++;
        pthread_mutex_unlock(&S_lock);
        LOGF(SLOG2_CRITICAL, "_PULSE_CODE_DISCONNECT: evse_safety_rm pid=%d died - respawning", old);
        spawn_rm();
    }
}

static void handle_register(int rcvid, const struct _msg_info *info, const evse_sup_register_t *r)
{
    uint64_t now = ClockCycles();
    /* Authenticate with the kernel-supplied pid, never the payload alone. */
    if (r->pid != info->pid || info->pid <= 0 || info->pid != g_ai_spawn_pid) {
        LOGF(SLOG2_WARNING, "REGISTER rejected: payload pid=%d kernel pid=%d spawned pid=%d", (int)r->pid,
             (int)info->pid, (int)g_ai_spawn_pid);
        MsgError(rcvid, EPERM);
        return;
    }
    pthread_mutex_lock(&S_lock);
    int old = S.ai_pid;
    S.ai_pid = r->pid;
    S.ai_generation++;
    uint32_t gen = S.ai_generation;
    pthread_mutex_unlock(&S_lock);
    g_ai_scoid = info->scoid;
    g_ai_chid_fixed = r->chid_fixed;
    g_ai_chid_plain = r->chid_plain;
    MsgReply(rcvid, EOK, NULL, 0);
    LOGF(SLOG2_INFO, "evse_ai_advisor registered pid=%d gen=%u chid_fixed=%d chid_plain=%d", r->pid, gen,
         r->chid_fixed, r->chid_plain);

    if (g_kill_rcvid != -1) {
        g_kill.new_pid = r->pid;
        g_kill.generation = gen;
        g_kill.respawn_cycles = now;
        g_kill.respawn_us = cyc_us(now > g_kill.kill_cycles ? now - g_kill.kill_cycles : 0);
        g_kill.cycles_per_sec = g_cps;
        pthread_mutex_lock(&S_lock);
        S.last_detect_us = g_kill.detect_us;
        S.last_respawn_us = g_kill.respawn_us;
        pthread_mutex_unlock(&S_lock);
        LOGF(SLOG2_CRITICAL, "PID transition evse_ai_advisor %d -> %d (detect %.2f us, respawn %.2f us)",
             g_kill.old_pid, g_kill.new_pid, g_kill.detect_us, g_kill.respawn_us);
        MsgReply(g_kill_rcvid, EOK, &g_kill, sizeof g_kill);
        g_kill_rcvid = -1;
    } else if (old > 0) {
        LOGF(SLOG2_INFO, "PID transition evse_ai_advisor %d -> %d", old, r->pid);
    }
}

static void usage(const char *p)
{
    fprintf(stderr, "usage: %s [--hardened-mode | --unsafe-mode] [--daemon]\n", p);
}

int main(int argc, char **argv)
{
    int daemonize = 0;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--unsafe-mode")) g_hardened = 0;
        else if (!strcmp(argv[i], "--hardened-mode")) g_hardened = 1;
        else if (!strcmp(argv[i], "--daemon")) daemonize = 1;
        else { usage(argv[0]); return 2; }
    }
    if (geteuid() != 0) { fprintf(stderr, "evse_supervisor: must run as root\n"); return 1; }

    /* Directory holding the sibling binaries. */
    char self[512];
    if (_cmdname(self) == NULL) snprintf(self, sizeof self, "%s", argv[0]);
    snprintf(g_bindir, sizeof g_bindir, "%s", self);
    char *slash = strrchr(g_bindir, '/');
    if (slash) *slash = '\0'; else snprintf(g_bindir, sizeof g_bindir, ".");

    if (daemonize && procmgr_daemon(EXIT_SUCCESS, PROCMGR_DAEMON_NOCHDIR) == -1) {
        perror("procmgr_daemon");
        return 1;
    }

    g_cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    g_start = time(NULL);
    log_init();
    signal(SIGCHLD, SIG_IGN); /* auto-reap children */
    signal(SIGPIPE, SIG_IGN);
    pthread_mutexattr_t ma;
    int mrc = pthread_mutexattr_init(&ma);
    if (mrc == 0) mrc = pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT);
    if (mrc == 0) mrc = pthread_mutex_init(&S_lock, &ma);
    if (mrc != 0) {
        LOGF(SLOG2_CRITICAL, "S_lock init (PRIO_INHERIT) failed: %s", strerror(mrc));
        fprintf(stderr, "evse_supervisor: mutex init: %s\n", strerror(mrc));
        return 1;
    }
    pthread_mutexattr_destroy(&ma);
    memset(&S, 0, sizeof S);
    S.supervisor_pid = getpid();
    S.ai_pid = -1;
    S.rm_pid = -1;

    struct sched_param sp = { .sched_priority = EVSE_PRIO_SUPERVISOR };
    pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);

    name_attach_t *att = name_attach(NULL, EVSE_SUPERVISOR_NAME, 0);
    if (!att) { perror("name_attach"); return 1; }
    LOGF(SLOG2_INFO, "evse_supervisor up pid=%d chid=%d bindir=%s mode=%s", getpid(), att->chid, g_bindir,
         g_hardened ? "hardened" : "unsafe");

    pthread_t th;
    pthread_attr_t ta;
    pthread_attr_init(&ta);
    pthread_attr_setinheritsched(&ta, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&ta, SCHED_OTHER);
    struct sched_param tsp = { .sched_priority = 8 };
    pthread_attr_setschedparam(&ta, &tsp);
    int prc = pthread_create(&th, &ta, telemetry_thread, NULL);
    if (prc != 0) {
        LOGF(SLOG2_CRITICAL, "pthread_create(telemetry) failed: %s", strerror(prc));
        fprintf(stderr, "evse_supervisor: pthread_create: %s\n", strerror(prc));
        return 1;
    }
    pthread_setname_np(th, "telemetry");
    pthread_setname_np(pthread_self(), "supervisor");

    spawn_rm();
    spawn_ai();
    if (!daemonize) { printf("evse_supervisor: running pid %d\n", getpid()); fflush(stdout); }

    union {
        struct _pulse pulse;
        evse_hdr_t hdr;
        evse_sup_register_t reg;
        char raw[512];
    } msg;

    for (;;) {
        struct _msg_info info;
        int rcvid = MsgReceive(att->chid, &msg, sizeof msg, &info);
        if (rcvid == -1) {
            if (errno == EINTR) continue;
            perror("MsgReceive");
            break;
        }
        if (rcvid == 0) {
            if (msg.pulse.code == _PULSE_CODE_DISCONNECT) handle_disconnect(msg.pulse.scoid);
            continue;
        }
        if (info.srcmsglen < (int)sizeof(evse_hdr_t)) { MsgError(rcvid, EBADMSG); continue; }
        if (msg.hdr.type == _IO_CONNECT) { MsgReply(rcvid, EOK, NULL, 0); continue; }
        if (msg.hdr.type > _IO_BASE && msg.hdr.type <= _IO_MAX) { MsgError(rcvid, ENOSYS); continue; }

        /* Exact size check per message type, before any field is used. */
        size_t want;
        switch (msg.hdr.type) {
        case EVSE_MSG_SUP_REGISTER: want = sizeof(evse_sup_register_t); break;
        case EVSE_MSG_SUP_RM_HELLO:
        case EVSE_MSG_SUP_GET_ADVISOR:
        case EVSE_MSG_SUP_KILL_AI:
        case EVSE_MSG_SUP_STATUS: want = sizeof(evse_sup_simple_t); break;
        default: MsgError(rcvid, ENOSYS); continue;
        }
        if ((size_t)info.srcmsglen != want || (size_t)info.msglen != want) { MsgError(rcvid, EBADMSG); continue; }

        /* RM_HELLO and KILL_AI are privileged: root clients only. */
        if (msg.hdr.type == EVSE_MSG_SUP_RM_HELLO || msg.hdr.type == EVSE_MSG_SUP_KILL_AI) {
            struct _client_info ci;
            int euid = ConnectClientInfo(info.scoid, &ci, 0) == -1 ? -1 : (int)ci.cred.euid;
            if (euid != 0) {
                LOGF(SLOG2_WARNING, "msg type %u denied: client pid=%d euid=%d", (unsigned)msg.hdr.type,
                     (int)info.pid, euid);
                MsgError(rcvid, EPERM);
                continue;
            }
        }

        switch (msg.hdr.type) {
        case EVSE_MSG_SUP_REGISTER:
            handle_register(rcvid, &info, &msg.reg);
            break;
        case EVSE_MSG_SUP_RM_HELLO:
            g_rm_scoid = info.scoid;
            pthread_mutex_lock(&S_lock);
            S.rm_pid = info.pid;
            pthread_mutex_unlock(&S_lock);
            MsgReply(rcvid, EOK, NULL, 0);
            LOGF(SLOG2_INFO, "evse_safety_rm connected pid=%d", info.pid);
            break;
        case EVSE_MSG_SUP_GET_ADVISOR: {
            evse_sup_advisor_info_t ai;
            pthread_mutex_lock(&S_lock);
            ai.pid = S.ai_pid;
            ai.generation = S.ai_generation;
            pthread_mutex_unlock(&S_lock);
            ai.chid_fixed = g_ai_chid_fixed;
            ai.chid_plain = g_ai_chid_plain;
            if (ai.pid <= 0 || g_ai_scoid == -1) MsgError(rcvid, EAGAIN);
            else MsgReply(rcvid, EOK, &ai, sizeof ai);
            break;
        }
        case EVSE_MSG_SUP_KILL_AI: {
            pthread_mutex_lock(&S_lock);
            int pid = S.ai_pid;
            pthread_mutex_unlock(&S_lock);
            if (pid <= 0 || g_kill_rcvid != -1) { MsgError(rcvid, EBUSY); break; }
            memset(&g_kill, 0, sizeof g_kill);
            g_kill.old_pid = pid;
            g_kill_rcvid = rcvid; /* reply when the new advisor registers */
            LOGF(SLOG2_WARNING, "kill(%d, SIGKILL) requested by pid %d", pid, info.pid);
            g_kill.kill_cycles = ClockCycles();
            if (kill(pid, SIGKILL) == -1) {
                int e = errno;
                g_kill_rcvid = -1;
                MsgError(rcvid, e);
            }
            break;
        }
        case EVSE_MSG_SUP_STATUS: {
            evse_sup_status_t st;
            pthread_mutex_lock(&S_lock);
            st = S;
            pthread_mutex_unlock(&S_lock);
            MsgReply(rcvid, EOK, &st, sizeof st);
            break;
        }
        default:
            MsgError(rcvid, ENOSYS);
            break;
        }
    }
    return 1;
}
