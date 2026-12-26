/*
 * rtspd.c - onboard RTSP server for Rekam A320 / F60 (Allwinner V3)
 *
 * Acts as a local client of the camera's own streaming daemon (sdv / libaw_net)
 * on 127.0.0.1:6666 (TCP control) and 127.0.0.1:6669 (UDP H.264 elementary
 * stream), reassembles access units and serves them to RTSP clients as
 * RTP/H.264 (RFC 6184, FU-A) over TCP interleaved or UDP.
 *
 * The camera-side handshake is identical to the host reference awbridge.py.
 *
 * Build (cross, static, musl; binary must stay small - it lives in the
 * gzip'd initramfs next to the kernel and the boot partition has 32 KiB slack):
 *   zig cc -target arm-linux-musleabihf -static -no-pie -fno-pie -Os -s \
 *       -fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables \
 *       -Wl,--gc-sections -ffunction-sections -fdata-sections -pthread \
 *       -o rtspd rtspd.c
 * No stdio/sscanf/localtime: tiny formatters keep the static musl libc small.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <net/if.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#define CAM_HOST        "127.0.0.1"
#define CAM_TCP_PORT    6666
#define CAM_UDP_PORT    6669
#define DEFAULT_PORT    8554
#define HUB_RING        32
#define MAX_NALS        128
#define MAX_PARAM_LEN   1024
#define RTP_PAYLOAD_MAX 1400

/* ---------------------------------------------------------- tiny helpers */

/* Minimal printf: %s (with optional .* precision), %c, %d/%u/%x with
 * zero/space padding and width, %zu, %%.  Avoids pulling musl's printf_core,
 * sscanf, float formatting and locale code into the binary. */
static int my_vsnprintf(char *out, size_t cap, const char *fmt, va_list ap)
{
    size_t o = 0;
    if (!cap)
        return 0;
#define PUT(c) do { if (o + 1 < cap) out[o] = (char)(c); o++; } while (0)
    for (const char *p = fmt; *p; p++) {
        if (*p != '%') {
            PUT(*p);
            continue;
        }
        p++;
        char pad = ' ';
        if (*p == '0') {
            pad = '0';
            p++;
        }
        int width = 0;
        while (*p >= '0' && *p <= '9') {
            width = width * 10 + (*p - '0');
            p++;
        }
        int prec = -1;
        if (*p == '.') {
            p++;
            if (*p == '*') {
                prec = va_arg(ap, int);
                p++;
            } else {
                prec = 0;
                while (*p >= '0' && *p <= '9') {
                    prec = prec * 10 + (*p - '0');
                    p++;
                }
            }
        }
        int lmod = 0;
        while (*p == 'z' || *p == 'l' || *p == 'h') {
            if (*p == 'z' || *p == 'l')
                lmod = 1;
            p++;
        }
        char conv = *p;
        if (conv == '%') {
            PUT('%');
        } else if (conv == 's') {
            const char *str = va_arg(ap, const char *);
            if (!str)
                str = "(null)";
            size_t sl = strlen(str);
            if (prec >= 0 && (size_t)prec < sl)
                sl = (size_t)prec;
            for (size_t k = 0; k < sl; k++)
                PUT(str[k]);
        } else if (conv == 'c') {
            PUT((char)va_arg(ap, int));
        } else if (conv == 'd' || conv == 'u' || conv == 'x' || conv == 'X') {
            unsigned long long v;
            if (conv == 'd') {
                long iv = lmod ? va_arg(ap, long) : (long)va_arg(ap, int);
                if (iv < 0) {
                    PUT('-');
                    if (width > 0)
                        width--;
                    v = (unsigned long long)(-(long long)iv);
                } else {
                    v = (unsigned long long)iv;
                }
            } else {
                v = lmod ? (unsigned long long)va_arg(ap, unsigned long)
                         : (unsigned long long)va_arg(ap, unsigned int);
            }
            unsigned base = (conv == 'u' || conv == 'd') ? 10u : 16u;
            char tmp[24];
            int n = 0;
            if (v == 0)
                tmp[n++] = '0';
            while (v) {
                unsigned d = (unsigned)(v % base);
                tmp[n++] = (char)(d < 10 ? '0' + d : 'a' + d - 10);
                v /= base;
            }
            for (int k = n; k < width; k++)
                PUT(pad);
            while (n > 0)
                PUT(tmp[--n]);
        } else {
            PUT('%');
            if (conv)
                PUT(conv);
        }
    }
#undef PUT
    if (o < cap)
        out[o] = 0;
    else
        out[cap - 1] = 0;
    return (int)(o < cap ? o : cap - 1);
}

static int my_snprintf(char *out, size_t cap, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    int n = my_vsnprintf(out, cap, fmt, ap);
    va_end(ap);
    return n;
}

#define snprintf my_snprintf
#define vsnprintf my_vsnprintf

static const char *my_strstr(const char *hay, const char *needle)
{
    size_t nl = strlen(needle);
    if (!nl)
        return hay;
    for (; *hay; hay++) {
        size_t i = 0;
        while (i < nl && hay[i] && hay[i] == needle[i])
            i++;
        if (i == nl)
            return hay;
    }
    return NULL;
}

static int ci_eq(const char *a, const char *b)
{
    while (*a && *b) {
        char ca = *a, cb = *b;
        if (ca >= 'A' && ca <= 'Z')
            ca = (char)(ca + 32);
        if (cb >= 'A' && cb <= 'Z')
            cb = (char)(cb + 32);
        if (ca != cb)
            return 0;
        a++;
        b++;
    }
    return *a == *b;
}

static int parse_int(const char *s)
{
    int neg = 0, v = 0;
    if (*s == '-') {
        neg = 1;
        s++;
    }
    while (*s >= '0' && *s <= '9')
        v = v * 10 + (*s++ - '0');
    return neg ? -v : v;
}

static size_t parse_uint(const char *s)
{
    size_t v = 0;
    while (*s >= '0' && *s <= '9')
        v = v * 10 + (size_t)(*s++ - '0');
    return v;
}

/* xorshift32 instead of rand() (and no timezone/localtime code: UTC only) */
static uint32_t rng_state = 0x9e3779b9u;
static uint32_t xrand(void)
{
    uint32_t x = rng_state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    rng_state = x;
    return x;
}

static void xseed(uint32_t seed)
{
    rng_state = seed ? seed : 0x9e3779b9u;
}

static void epoch_to_utc(int64_t t, int *Y, int *M, int *D, int *h, int *m, int *s)
{
    int64_t days = t / 86400;
    int64_t rem = t % 86400;
    if (rem < 0) {
        rem += 86400;
        days--;
    }
    *h = (int)(rem / 3600);
    *m = (int)((rem % 3600) / 60);
    *s = (int)(rem % 60);
    /* Howard Hinnant's civil_from_days */
    int64_t z = days + 719468;
    int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    unsigned doe = (unsigned)(z - era * 146097);
    unsigned yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t y = (int64_t)yoe + era * 400;
    unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    unsigned mp = (5 * doy + 2) / 153;
    unsigned d = doy - (153 * mp + 2) / 5 + 1;
    unsigned mo = mp < 10 ? mp + 3 : mp - 9;
    y += (mo <= 2);
    *Y = (int)y;
    *M = (int)mo;
    *D = (int)d;
}

/* dotted-quad string from a network-order IPv4 address */
static const char *ip4str(uint32_t addr_be, char *buf)
{
    const uint8_t *b = (const uint8_t *)&addr_be;
    snprintf(buf, 16, "%u.%u.%u.%u", (unsigned)b[0], (unsigned)b[1],
             (unsigned)b[2], (unsigned)b[3]);
    return buf;
}

static int iface_ipv4(const char *ifname, char *ipbuf)
{
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0)
        return 0;
    struct ifreq ifr;
    memset(&ifr, 0, sizeof(ifr));
    strncpy(ifr.ifr_name, ifname, IFNAMSIZ - 1);
    int ok = 0;
    if (ioctl(fd, SIOCGIFADDR, &ifr) == 0) {
        struct sockaddr_in *sin = (struct sockaddr_in *)&ifr.ifr_addr;
        if (sin->sin_addr.s_addr != 0) {
            ip4str(sin->sin_addr.s_addr, ipbuf);
            ok = 1;
        }
    }
    close(fd);
    return ok;
}

/* ------------------------------------------------------------------ logging */

static pthread_mutex_t log_mu = PTHREAD_MUTEX_INITIALIZER;

static void logmsg(const char *fmt, ...)
{
    char buf[640];
    struct timeval tv;
    va_list ap;
    int h, mi, s, Y, M, D;
    size_t o;

    gettimeofday(&tv, NULL);
    epoch_to_utc(tv.tv_sec, &Y, &M, &D, &h, &mi, &s);
    o = (size_t)snprintf(buf, sizeof(buf), "[%02d:%02d:%02d.%03d] ", h, mi, s,
                         (int)(tv.tv_usec / 1000));
    if (o > sizeof(buf) - 4)
        o = sizeof(buf) - 4;
    va_start(ap, fmt);
    o += (size_t)vsnprintf(buf + o, sizeof(buf) - o - 1, fmt, ap);
    va_end(ap);
    if (o > sizeof(buf) - 2)
        o = sizeof(buf) - 2;
    buf[o++] = '\n';
    pthread_mutex_lock(&log_mu);
    ssize_t wr = write(2, buf, o);
    (void)wr;
    pthread_mutex_unlock(&log_mu);
}

static int64_t mono_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void sleep_ms(int ms)
{
    struct timespec ts;
    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    while (nanosleep(&ts, &ts) < 0 && errno == EINTR)
        ;
}

static int send_all(int fd, const void *buf, size_t len)
{
    const uint8_t *p = buf;
    while (len) {
        ssize_t n = send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        if (n == 0)
            return -1;
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

/* -------------------------------------------------------- Annex-B NAL parser */

typedef struct {
    const uint8_t *p;
    size_t n;
} nal_t;

/* Mirrors Python's re.split(b"\0\0\0?\1", data): 3- or 4-byte start codes.
 * On entry *pos is the start of the next NAL (0 for the first call, which
 * skips any preamble up to the first start code). */
static int nal_next(const uint8_t *d, size_t n, size_t *pos, nal_t *out)
{
    size_t ns = *pos;
    if (ns == 0) {
        size_t i = 0;
        while (i + 3 <= n && !(d[i] == 0 && d[i + 1] == 0 && d[i + 2] == 1))
            i++;
        if (i + 3 > n)
            return 0;
        ns = i + 3;
    }
    for (;;) {
        size_t j = ns;
        while (j + 3 <= n && !(d[j] == 0 && d[j + 1] == 0 && d[j + 2] == 1))
            j++;
        if (j + 3 > n) {
            if (n > ns) {
                out->p = d + ns;
                out->n = n - ns;
                *pos = n;
                return 1;
            }
            return 0;
        }
        size_t end = (j > ns && d[j - 1] == 0) ? j - 1 : j;
        if (end > ns) {
            out->p = d + ns;
            out->n = end - ns;
            *pos = j + 3;
            return 1;
        }
        ns = j + 3;
    }
}

/* ------------------------------------------------------------------ hub */
/* Shared frame ring.  Every RTSP viewer has its own cursor and key-frame
 * state, so one copy of each access unit serves all viewers. */

typedef struct frame {
    int ref;
    uint64_t seq;
    uint32_t rtp_ts;
    uint8_t has_idr;
    size_t len;
    uint8_t data[];
} frame_t;

static struct {
    pthread_mutex_t mu;
    pthread_cond_t cond;
    frame_t *ring[HUB_RING];
    uint64_t newest;            /* sequence number of newest frame (0 = none) */
    int64_t last_ts, offset;    /* camera-clock fixup, like awbridge Hub */
    uint8_t *sps, *pps;
    size_t sps_len, pps_len;
    int has_params;
    uint64_t epoch;             /* bumped on resync / parameter set change */
} hub = {
    .mu = PTHREAD_MUTEX_INITIALIZER,
    .cond = PTHREAD_COND_INITIALIZER,
};

static void frame_release_locked(frame_t *f)
{
    if (f && --f->ref == 0)
        free(f);
}

static void hub_resync(void)
{
    pthread_mutex_lock(&hub.mu);
    hub.epoch++;
    pthread_cond_broadcast(&hub.cond);
    pthread_mutex_unlock(&hub.mu);
}

static void hub_publish(const uint8_t *data, size_t len, int64_t ms)
{
    uint8_t *nsps = NULL, *npps = NULL;
    size_t nsps_len = 0, npps_len = 0;
    int has_idr = 0;
    nal_t nal;
    size_t pos = 0;

    if (!len)
        return;

    while (nal_next(data, len, &pos, &nal)) {
        int type = nal.p[0] & 0x1f;
        if (type == 7 && nal.n > 0) {
            uint8_t *p = malloc(nal.n);
            if (p) {
                free(nsps);
                memcpy(p, nal.p, nal.n);
                nsps = p;
                nsps_len = nal.n;
            }
        } else if (type == 8 && nal.n > 0) {
            uint8_t *p = malloc(nal.n);
            if (p) {
                free(npps);
                memcpy(p, nal.p, nal.n);
                npps = p;
                npps_len = nal.n;
            }
        } else if (type == 5) {
            has_idr = 1;
        }
    }

    frame_t *f = malloc(sizeof(*f) + len);
    if (!f) {
        free(nsps);
        free(npps);
        return;
    }
    f->ref = 1;
    f->has_idr = (uint8_t)has_idr;
    f->len = len;
    memcpy(f->data, data, len);

    pthread_mutex_lock(&hub.mu);
    int changed = 0;
    if (nsps && nsps_len <= MAX_PARAM_LEN) {
        if (!hub.sps || hub.sps_len != nsps_len || memcmp(hub.sps, nsps, nsps_len))
            changed = 1;
        free(hub.sps);
        hub.sps = nsps;
        hub.sps_len = nsps_len;
        nsps = NULL;
    }
    if (npps && npps_len <= MAX_PARAM_LEN) {
        if (!hub.pps || hub.pps_len != npps_len || memcmp(hub.pps, npps, npps_len))
            changed = 1;
        free(hub.pps);
        hub.pps = npps;
        hub.pps_len = npps_len;
        npps = NULL;
    }
    if (hub.sps && hub.pps)
        hub.has_params = 1;
    if (changed) {
        hub.epoch++;
        logmsg("hub: parameter sets updated (sps %zu, pps %zu)", hub.sps_len, hub.pps_len);
    }

    int64_t ts = ms + hub.offset;
    if (!(ts - hub.last_ts >= 0 && ts - hub.last_ts < 2000)) {
        hub.offset = hub.last_ts + 33 - ms;   /* camera restarted its clock */
        ts = ms + hub.offset;
    }
    hub.last_ts = ts;
    f->rtp_ts = (uint32_t)((uint64_t)ts * 90u);

    uint64_t seq = ++hub.newest;
    f->seq = seq;
    int idx = (int)(seq % HUB_RING);
    frame_release_locked(hub.ring[idx]);
    hub.ring[idx] = f;
    pthread_cond_broadcast(&hub.cond);
    pthread_mutex_unlock(&hub.mu);

    free(nsps);
    free(npps);
}

static int hub_get_params(uint8_t *sps, size_t *sps_len, uint8_t *pps, size_t *pps_len,
                          int timeout_ms)
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec += timeout_ms / 1000;
    ts.tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
    if (ts.tv_nsec >= 1000000000L) {
        ts.tv_sec++;
        ts.tv_nsec -= 1000000000L;
    }

    pthread_mutex_lock(&hub.mu);
    while (!hub.has_params) {
        if (pthread_cond_timedwait(&hub.cond, &hub.mu, &ts) == ETIMEDOUT)
            break;
    }
    int ok = hub.has_params && hub.sps_len <= MAX_PARAM_LEN && hub.pps_len <= MAX_PARAM_LEN;
    if (ok) {
        *sps_len = hub.sps_len;
        memcpy(sps, hub.sps, hub.sps_len);
        *pps_len = hub.pps_len;
        memcpy(pps, hub.pps, hub.pps_len);
    }
    pthread_mutex_unlock(&hub.mu);
    return ok;
}

/* ---------------------------------------------------------------- camera side */

static volatile int g_quit;
static int g_rtsp_port = DEFAULT_PORT;
static uint16_t g_cam_tcp_port = CAM_TCP_PORT;
static uint16_t g_cam_udp_port = CAM_UDP_PORT;
/* The login payload's last byte selects the client UDP port: the camera sends
 * video to <tcp-peer-ip>:6669+offset.  sdv itself owns 0.0.0.0:6669 on the
 * camera, so we use offset 1 (127.0.0.1:6670) for the onboard client. */
static int g_udp_offset = 1;
static char g_wait_if[IFNAMSIZ];

static int cam_send_msg(int fd, uint32_t kind, const void *payload, uint16_t len)
{
    uint8_t hdr[8];
    hdr[0] = 0xAB;
    hdr[1] = 0xCD;
    hdr[2] = (uint8_t)(len >> 8);
    hdr[3] = (uint8_t)(len & 0xff);
    hdr[4] = (uint8_t)(kind >> 24);
    hdr[5] = (uint8_t)(kind >> 16);
    hdr[6] = (uint8_t)(kind >> 8);
    hdr[7] = (uint8_t)(kind & 0xff);
    if (send_all(fd, hdr, 8) < 0)
        return -1;
    if (len && send_all(fd, payload, len) < 0)
        return -1;
    return 0;
}

static void put_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static uint32_t get_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

static uint32_t get_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

/* Reassembles UDP video packets (see awbridge.py Assembler). */
typedef struct {
    uint8_t *buf;
    size_t len, cap;
    int active;
    int64_t ms;
    int have_seq;
    uint16_t last_seq;
} assembler_t;

static void asm_reset(assembler_t *a)
{
    a->len = 0;
    a->active = 0;
}

static void asm_flush(assembler_t *a)
{
    if (a->len)
        hub_publish(a->buf, a->len, a->ms);
    a->len = 0;
}

static int asm_append(assembler_t *a, const uint8_t *p, size_t n)
{
    if (a->len + n > a->cap) {
        size_t ncap = a->cap ? a->cap : 65536;
        while (ncap < a->len + n)
            ncap *= 2;
        uint8_t *nb = realloc(a->buf, ncap);
        if (!nb)
            return -1;
        a->buf = nb;
        a->cap = ncap;
    }
    memcpy(a->buf + a->len, p, n);
    a->len += n;
    return 0;
}

static void cam_handle_tcp(int tcp, uint8_t *rxbuf, size_t *rxlen)
{
    size_t len = *rxlen;
    /* header: AB CD, u16 be length, u32 be kind, payload */
    while (len >= 8) {
        if (rxbuf[0] != 0xAB || rxbuf[1] != 0xCD) {
            memmove(rxbuf, rxbuf + 1, --len);
            continue;
        }
        uint16_t plen = (uint16_t)((rxbuf[2] << 8) | rxbuf[3]);
        uint32_t kind = get_be32(rxbuf + 4);
        if (plen > 60000) {
            memmove(rxbuf, rxbuf + 1, --len);
            continue;
        }
        if (len < 8u + plen)
            break;
        if (kind == 0x112)
            cam_send_msg(tcp, 0x113, NULL, 0);
        size_t used = 8u + plen;
        memmove(rxbuf, rxbuf + used, len - used);
        len -= used;
    }
    *rxlen = len;
}

static int cam_session(void)
{
    int tcp = socket(AF_INET, SOCK_STREAM, 0);
    if (tcp < 0)
        return -1;

    struct sockaddr_in a;
    memset(&a, 0, sizeof(a));
    a.sin_family = AF_INET;
    a.sin_port = htons(g_cam_tcp_port);
    a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (connect(tcp, (struct sockaddr *)&a, sizeof(a)) < 0) {
        close(tcp);
        return -1;
    }
    int one = 1;
    setsockopt(tcp, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));

    int udp = socket(AF_INET, SOCK_DGRAM, 0);
    if (udp < 0) {
        close(tcp);
        return -1;
    }
    int rcvbuf = 4 << 20;
    setsockopt(udp, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));
    setsockopt(udp, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    uint16_t local_port = (uint16_t)(g_cam_udp_port + g_udp_offset);
    struct sockaddr_in ua;                  /* our video receive address */
    memset(&ua, 0, sizeof(ua));
    ua.sin_family = AF_INET;
    ua.sin_port = htons(local_port);
    ua.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(udp, (struct sockaddr *)&ua, sizeof(ua)) < 0) {
        logmsg("camera: bind udp %u failed: errno %d", (unsigned)local_port, errno);
        close(udp);
        close(tcp);
        return -1;
    }
    struct sockaddr_in cam_udp;             /* sdv's own UDP socket: 0.0.0.0:6669 */
    memset(&cam_udp, 0, sizeof(cam_udp));
    cam_udp.sin_family = AF_INET;
    cam_udp.sin_port = htons(g_cam_udp_port);
    cam_udp.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    logmsg("camera: connected to %s:%u (video udp port %u)",
           CAM_HOST, (unsigned)g_cam_tcp_port, (unsigned)local_port);

    uint8_t pw[129];
    memset(pw, 0, sizeof(pw));
    memcpy(pw, "admin", 5);
    pw[128] = (uint8_t)g_udp_offset;        /* selects camera -> client UDP port */

    int64_t t0 = mono_ms();
    int64_t next_alive = 0, next_ping = 0, next_udp = 0, last_video = t0;
    int step = 0;
    uint8_t rxbuf[65536];
    size_t rxlen = 0;
    assembler_t asm_;
    memset(&asm_, 0, sizeof(asm_));
    int ret = 0;
    int logged_udp = 0;

    if (cam_send_msg(tcp, 0x110, pw, sizeof(pw)) < 0 ||
        cam_send_msg(tcp, 0x112, NULL, 0) < 0)
        goto done;

    while (!g_quit) {
        int64_t now = mono_ms();

        if (step == 0 && now - t0 > 700) {
            uint8_t clock[36];
            struct timeval tv;
            int Y, M, D, hh, mi, ss;
            gettimeofday(&tv, NULL);
            epoch_to_utc(tv.tv_sec, &Y, &M, &D, &hh, &mi, &ss);
            memset(clock, 0, sizeof(clock));
            put_le32(clock + 0, (uint32_t)ss);
            put_le32(clock + 4, (uint32_t)mi);
            put_le32(clock + 8, (uint32_t)hh);
            put_le32(clock + 12, (uint32_t)D);
            put_le32(clock + 16, (uint32_t)M);
            put_le32(clock + 20, (uint32_t)Y);
            uint8_t b4[4] = { 0x39, 0x1B, 0, 0 };
            if (cam_send_msg(tcp, 0x1B39, b4, 4) < 0)
                goto done;
            b4[0] = 1;
            b4[1] = 0;
            if (cam_send_msg(tcp, 0xA03E, b4, 4) < 0)
                goto done;
            memset(b4, 0, 4);
            if (cam_send_msg(tcp, 0xA034, b4, 4) < 0)
                goto done;
            if (cam_send_msg(tcp, 0xA011, clock, sizeof(clock)) < 0)
                goto done;
            if (cam_send_msg(tcp, 0xA02A, b4, 4) < 0)
                goto done;
            step = 1;
        }
        if (step == 1 && now - t0 > 2300) {
            uint8_t z8[8];
            memset(z8, 0, sizeof(z8));
            if (cam_send_msg(tcp, 0x1FF, z8, sizeof(z8)) < 0)
                goto done;
            step = 2;
            last_video = now;
        }
        if (step >= 1 && now >= next_alive) {
            uint8_t b4[4] = { 0x39, 0x1B, 0, 0 };
            if (cam_send_msg(tcp, 0x1B39, b4, 4) < 0)
                goto done;
            next_alive = now + 2500;
        }
        if (now >= next_ping) {
            if (cam_send_msg(tcp, 0x112, NULL, 0) < 0)
                goto done;
            next_ping = now + 5000;
        }
        if (step == 2 && now >= next_udp) {
            static const uint8_t kap[8] = { 0xbc, 0xde, 0, 0, 0, 0, 0, 5 };
            /* keepalive goes to sdv's 0.0.0.0:6669 (heartbeat); video comes
             * back to our own port 6669+offset, so no self-delivery */
            sendto(udp, kap, sizeof(kap), 0, (struct sockaddr *)&cam_udp, sizeof(cam_udp));
            next_udp = now + 3000;
        }
        if (step == 2 && now - last_video > 10000) {
            logmsg("camera: no video for 10s, reconnecting");
            break;
        }

        struct pollfd pf[2];
        pf[0].fd = tcp; pf[0].events = POLLIN; pf[0].revents = 0;
        pf[1].fd = udp; pf[1].events = POLLIN; pf[1].revents = 0;
        int pr = poll(pf, 2, 50);
        if (pr < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        if (pf[0].revents & (POLLERR | POLLHUP | POLLNVAL))
            break;
        if (pf[0].revents & POLLIN) {
            ssize_t n = recv(tcp, rxbuf + rxlen, sizeof(rxbuf) - rxlen, 0);
            if (n < 0) {
                if (errno != EINTR)
                    break;
            } else if (n == 0) {
                break;
            } else {
                rxlen += (size_t)n;
                cam_handle_tcp(tcp, rxbuf, &rxlen);
            }
        }
        if (pf[1].revents & POLLIN) {
            uint8_t pkt[65536];
            struct sockaddr_in from;
            socklen_t fl = sizeof(from);
            ssize_t n = recvfrom(udp, pkt, sizeof(pkt), 0, (struct sockaddr *)&from, &fl);
            if (n >= 8 && from.sin_addr.s_addr == htonl(INADDR_LOOPBACK) &&
                pkt[0] == 0xBC && pkt[1] == 0xDE) {
                last_video = now;
                size_t size = (size_t)((pkt[2] << 8) | pkt[3]);
                uint16_t seq = (uint16_t)((pkt[4] << 8) | pkt[5]);
                int kind = pkt[7];
                if (size > (size_t)n - 8)
                    size = (size_t)n - 8;
                if (!logged_udp) {
                    logged_udp = 1;
                    logmsg("camera: first udp packet: len=%d size=%u seq=%u kind=%d",
                           (int)n, (unsigned)size, (unsigned)seq, kind);
                }
                if (asm_.have_seq && seq != (uint16_t)(asm_.last_seq + 1)) {
                    asm_reset(&asm_);
                    hub_resync();
                }
                asm_.have_seq = 1;
                asm_.last_seq = seq;
                if (kind == 2) {
                    asm_flush(&asm_);
                    asm_.active = 1;
                    asm_.ms = (size >= 16) ? (int64_t)get_le32(pkt + 8 + 12) : 0;
                } else if (kind == 1 && asm_.active) {
                    if (asm_append(&asm_, pkt + 8, size) == 0 && size < 1000) {
                        asm_flush(&asm_);
                        asm_.active = 0;
                    }
                }
            }
        }
    }

done:
    asm_flush(&asm_);
    free(asm_.buf);
    close(udp);
    close(tcp);
    return ret;
}

static void *cam_thread(void *arg)
{
    (void)arg;
    while (!g_quit) {
        if (cam_session() < 0) {
            /* sdv is probably not up yet; retry soon and quietly */
            sleep_ms(1000);
            continue;
        }
        if (!g_quit)
            sleep_ms(3000);
    }
    return NULL;
}

/* ------------------------------------------------------------------ RTSP */

static const char b64tab[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static void base64_enc(const uint8_t *in, size_t n, char *out)
{
    size_t i, o = 0;
    for (i = 0; i + 2 < n; i += 3) {
        uint32_t v = ((uint32_t)in[i] << 16) | ((uint32_t)in[i + 1] << 8) | in[i + 2];
        out[o++] = b64tab[(v >> 18) & 63];
        out[o++] = b64tab[(v >> 12) & 63];
        out[o++] = b64tab[(v >> 6) & 63];
        out[o++] = b64tab[v & 63];
    }
    if (i < n) {
        uint32_t v = (uint32_t)in[i] << 16;
        out[o++] = b64tab[(v >> 18) & 63];
        if (i + 1 < n) {
            v |= (uint32_t)in[i + 1] << 8;
            out[o++] = b64tab[(v >> 12) & 63];
            out[o++] = b64tab[(v >> 6) & 63];
        } else {
            out[o++] = b64tab[(v >> 12) & 63];
            out[o++] = '=';
        }
        out[o++] = '=';
    }
    out[o] = 0;
}

typedef struct rtp_session {
    int fd;
    struct sockaddr_in peer;
    pthread_mutex_t send_mu;
    volatile int stop;
    char session_id[16];

    int use_tcp;
    int tcp_channel;
    int udp_fd;
    int rtcp_fd;
    struct sockaddr_in udp_dest;

    pthread_t pump;
    int pump_started;
    uint16_t seq;
    uint32_t ssrc;

    uint64_t cursor;
    uint64_t epoch_seen;
    int need_key;
    uint8_t sps[MAX_PARAM_LEN], pps[MAX_PARAM_LEN];
    size_t sps_len, pps_len;
} rtp_session;

typedef struct {
    const uint8_t *p;
    size_t n;
} item_t;

static int rtp_send(rtp_session *s, const uint8_t *pkt, size_t len)
{
    if (s->use_tcp) {
        uint8_t hdr[4];
        hdr[0] = '$';
        hdr[1] = (uint8_t)s->tcp_channel;
        hdr[2] = (uint8_t)(len >> 8);
        hdr[3] = (uint8_t)(len & 0xff);
        pthread_mutex_lock(&s->send_mu);
        int ok = (send_all(s->fd, hdr, 4) == 0 && send_all(s->fd, pkt, len) == 0) ? 0 : -1;
        pthread_mutex_unlock(&s->send_mu);
        return ok;
    }
    if (sendto(s->udp_fd, pkt, len, 0, (struct sockaddr *)&s->udp_dest,
               sizeof(s->udp_dest)) < 0)
        return -1;
    return 0;
}

static int send_nal(rtp_session *s, const uint8_t *nal, size_t n, uint32_t ts, int is_last)
{
    uint8_t pkt[12 + RTP_PAYLOAD_MAX + 2];
    if (n == 0)
        return 0;

    if (n <= RTP_PAYLOAD_MAX) {
        pkt[0] = 0x80;
        pkt[1] = (uint8_t)((is_last ? 0x80 : 0) | 96);
        s->seq++;
        pkt[2] = (uint8_t)(s->seq >> 8);
        pkt[3] = (uint8_t)(s->seq & 0xff);
        pkt[4] = (uint8_t)(ts >> 24);
        pkt[5] = (uint8_t)(ts >> 16);
        pkt[6] = (uint8_t)(ts >> 8);
        pkt[7] = (uint8_t)ts;
        pkt[8] = (uint8_t)(s->ssrc >> 24);
        pkt[9] = (uint8_t)(s->ssrc >> 16);
        pkt[10] = (uint8_t)(s->ssrc >> 8);
        pkt[11] = (uint8_t)s->ssrc;
        memcpy(pkt + 12, nal, n);
        return rtp_send(s, pkt, 12 + n);
    }

    /* FU-A fragmentation */
    const uint8_t head = nal[0];
    const uint8_t *body = nal + 1;
    size_t blen = n - 1;
    const size_t chunk_max = RTP_PAYLOAD_MAX - 2;
    for (size_t i = 0; i < blen; i += chunk_max) {
        size_t chunk = blen - i < chunk_max ? blen - i : chunk_max;
        int last_frag = (i + chunk >= blen);
        pkt[0] = 0x80;
        pkt[1] = (uint8_t)((((is_last && last_frag) ? 0x80 : 0)) | 96);
        s->seq++;
        pkt[2] = (uint8_t)(s->seq >> 8);
        pkt[3] = (uint8_t)(s->seq & 0xff);
        pkt[4] = (uint8_t)(ts >> 24);
        pkt[5] = (uint8_t)(ts >> 16);
        pkt[6] = (uint8_t)(ts >> 8);
        pkt[7] = (uint8_t)ts;
        pkt[8] = (uint8_t)(s->ssrc >> 24);
        pkt[9] = (uint8_t)(s->ssrc >> 16);
        pkt[10] = (uint8_t)(s->ssrc >> 8);
        pkt[11] = (uint8_t)s->ssrc;
        pkt[12] = (uint8_t)((head & 0xE0) | 28);
        pkt[13] = (uint8_t)((i == 0 ? 0x80 : 0) | (last_frag ? 0x40 : 0) | (head & 31));
        memcpy(pkt + 14, body + i, chunk);
        if (rtp_send(s, pkt, 14 + chunk) < 0)
            return -1;
    }
    return 0;
}

static void session_fail(rtp_session *s)
{
    s->stop = 1;
    shutdown(s->fd, SHUT_RDWR);
}

static void send_frame(rtp_session *s, frame_t *f, int is_key)
{
    nal_t nals[MAX_NALS];
    size_t n_nals = 0, pos = 0;
    nal_t nal;

    while (n_nals < MAX_NALS && nal_next(f->data, f->len, &pos, &nal))
        nals[n_nals++] = nal;

    item_t items[MAX_NALS + 2];
    size_t n_items = 0;
    if (is_key) {
        if (s->sps_len)
            items[n_items].p = s->sps, items[n_items++].n = s->sps_len;
        if (s->pps_len)
            items[n_items].p = s->pps, items[n_items++].n = s->pps_len;
    }
    for (size_t i = 0; i < n_nals; i++) {
        int type = nals[i].p[0] & 0x1f;
        if (type == 7 || type == 8)
            continue;
        items[n_items].p = nals[i].p;
        items[n_items].n = nals[i].n;
        n_items++;
    }

    for (size_t i = 0; i < n_items; i++) {
        if (send_nal(s, items[i].p, items[i].n, f->rtp_ts, i + 1 == n_items) < 0) {
            session_fail(s);
            return;
        }
    }
}

static void *pump_thread(void *arg)
{
    rtp_session *s = arg;
    s->seq = (uint16_t)(xrand() & 0xffff);
    s->ssrc = (xrand() << 16) ^ xrand();

    for (;;) {
        frame_t *f = NULL;
        int is_key = 0;

        pthread_mutex_lock(&hub.mu);
        for (;;) {
            if (s->stop) {
                pthread_mutex_unlock(&hub.mu);
                return NULL;
            }
            if (s->epoch_seen != hub.epoch) {
                s->epoch_seen = hub.epoch;
                s->need_key = 1;
            }
            if (hub.newest > s->cursor) {
                uint64_t next = s->cursor + 1;
                if (hub.newest - next >= HUB_RING) {
                    next = hub.newest - HUB_RING + 1;
                    s->need_key = 1;
                }
                frame_t *cand = hub.ring[next % HUB_RING];
                if (!cand || cand->seq != next) {
                    s->cursor = next;
                    continue;
                }
                if (s->need_key) {
                    if (!cand->has_idr || !hub.has_params ||
                        hub.sps_len > sizeof(s->sps) || hub.pps_len > sizeof(s->pps)) {
                        s->cursor = next;
                        continue;
                    }
                    s->need_key = 0;
                }
                /* like awbridge: every IDR access unit is prefixed with the
                 * current SPS/PPS, not only the first one after a join */
                if (cand->has_idr && hub.has_params &&
                    hub.sps_len <= sizeof(s->sps) && hub.pps_len <= sizeof(s->pps)) {
                    memcpy(s->sps, hub.sps, hub.sps_len);
                    s->sps_len = hub.sps_len;
                    memcpy(s->pps, hub.pps, hub.pps_len);
                    s->pps_len = hub.pps_len;
                    is_key = 1;
                }
                s->cursor = next;
                cand->ref++;
                f = cand;
                break;
            }
            struct timespec ts;
            clock_gettime(CLOCK_REALTIME, &ts);
            ts.tv_nsec += 500000000L;
            if (ts.tv_nsec >= 1000000000L) {
                ts.tv_sec++;
                ts.tv_nsec -= 1000000000L;
            }
            pthread_cond_timedwait(&hub.cond, &hub.mu, &ts);
        }
        pthread_mutex_unlock(&hub.mu);

        send_frame(s, f, is_key);

        pthread_mutex_lock(&hub.mu);
        frame_release_locked(f);
        pthread_mutex_unlock(&hub.mu);
    }
}

/* ------------------------------------------------------------------ RTSP I/O */

typedef struct {
    int fd;
    uint8_t buf[4096];
    size_t len, pos;
} reader_t;

static int rd_fill(reader_t *r)
{
    if (r->pos > 0) {
        memmove(r->buf, r->buf + r->pos, r->len - r->pos);
        r->len -= r->pos;
        r->pos = 0;
    }
    if (r->len >= sizeof(r->buf))
        return -1;
    for (;;) {
        ssize_t n = recv(r->fd, r->buf + r->len, sizeof(r->buf) - r->len, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        if (n == 0)
            return -1;
        r->len += (size_t)n;
        return 0;
    }
}

static int rd_peek(reader_t *r, uint8_t *c)
{
    if (r->pos >= r->len && rd_fill(r) < 0)
        return -1;
    *c = r->buf[r->pos];
    return 0;
}

static int rd_byte(reader_t *r, uint8_t *c)
{
    if (rd_peek(r, c) < 0)
        return -1;
    r->pos++;
    return 0;
}

static int rd_exact(reader_t *r, void *out, size_t n)
{
    uint8_t *p = out;
    while (n) {
        if (r->pos >= r->len && rd_fill(r) < 0)
            return -1;
        size_t avail = r->len - r->pos;
        size_t take = avail < n ? avail : n;
        memcpy(p, r->buf + r->pos, take);
        r->pos += take;
        p += take;
        n -= take;
    }
    return 0;
}

static int rd_line(reader_t *r, char *out, size_t cap)
{
    size_t n = 0;
    for (;;) {
        uint8_t c;
        if (rd_byte(r, &c) < 0)
            return -1;
        if (c == '\n')
            break;
        if (c != '\r' && n + 1 < cap)
            out[n++] = (char)c;
    }
    out[n] = 0;
    return 0;
}

typedef struct {
    char method[24];
    char url[512];
    char cseq[64];
    char transport[256];
} rtsp_req_t;

static int ci_contains(const char *hay, const char *needle)
{
    size_t nl = strlen(needle);
    for (const char *p = hay; *p; p++) {
        size_t i = 0;
        while (i < nl && p[i] && (p[i] | 0x20) == (needle[i] | 0x20))
            i++;
        if (i == nl)
            return 1;
    }
    return 0;
}

static int rtsp_read_request(reader_t *r, rtsp_req_t *req)
{
    char line[1024];
    memset(req, 0, sizeof(*req));
    strcpy(req->cseq, "0");

    for (;;) {
        uint8_t c;
        if (rd_peek(r, &c) < 0)
            return -1;
        if (c == '$') {                     /* interleaved RTCP from client */
            uint8_t h[3];
            rd_byte(r, &c);
            if (rd_exact(r, h, 3) < 0)
                return -1;
            size_t sz = ((size_t)h[1] << 8) | h[2];
            for (size_t i = 0; i < sz; i++) {
                uint8_t x;
                if (rd_byte(r, &x) < 0)
                    return -1;
            }
            continue;
        }
        break;
    }

    if (rd_line(r, line, sizeof(line)) < 0)
        return -1;
    {
        char *p = line;
        while (*p == ' ')
            p++;
        char *m = p;
        while (*p && *p != ' ')
            p++;
        if (*p)
            *p++ = 0;
        while (*p == ' ')
            p++;
        char *u = p;
        while (*p && *p != ' ')
            p++;
        *p = 0;
        if (!*m || !*u)
            return -1;
        size_t ml = strlen(m);
        if (ml >= sizeof(req->method))
            ml = sizeof(req->method) - 1;
        memcpy(req->method, m, ml);
        req->method[ml] = 0;
        size_t ul = strlen(u);
        if (ul >= sizeof(req->url))
            ul = sizeof(req->url) - 1;
        memcpy(req->url, u, ul);
        req->url[ul] = 0;
    }

    size_t content_len = 0;
    for (;;) {
        if (rd_line(r, line, sizeof(line)) < 0)
            return -1;
        if (!line[0])
            break;
        char *colon = strchr(line, ':');
        if (!colon)
            continue;
        *colon = 0;
        char *val = colon + 1;
        while (*val == ' ' || *val == '\t')
            val++;
        if (ci_eq(line, "CSeq")) {
            snprintf(req->cseq, sizeof(req->cseq), "%s", val);
        } else if (ci_eq(line, "Transport")) {
            snprintf(req->transport, sizeof(req->transport), "%s", val);
        } else if (ci_eq(line, "Content-Length")) {
            content_len = parse_uint(val);
            if (content_len > 65536)
                return -1;
        }
    }
    for (size_t i = 0; i < content_len; i++) {
        uint8_t x;
        if (rd_byte(r, &x) < 0)
            return -1;
    }
    return 0;
}

static void rtsp_reply(rtp_session *s, const char *cseq, const char *status,
                       const char *headers, const char *body, size_t body_len)
{
    char head[1536];
    int n = snprintf(head, sizeof(head), "RTSP/1.0 %s\r\nCSeq: %s\r\n%s",
                     status, cseq, headers ? headers : "");
    if (n < 0)
        return;
    if ((size_t)n > sizeof(head) - 64)
        n = (int)(sizeof(head) - 64);
    if (body && body_len)
        n += snprintf(head + n, sizeof(head) - (size_t)n, "Content-Length: %zu\r\n", body_len);
    n += snprintf(head + n, sizeof(head) - (size_t)n, "\r\n");
    if (n > (int)sizeof(head))
        n = (int)sizeof(head);

    pthread_mutex_lock(&s->send_mu);
    int ok = send_all(s->fd, head, (size_t)n);
    if (ok == 0 && body && body_len)
        ok = send_all(s->fd, body, body_len);
    pthread_mutex_unlock(&s->send_mu);
    if (ok < 0)
        session_fail(s);
}

static void close_transport(rtp_session *s)
{
    if (s->udp_fd >= 0) {
        close(s->udp_fd);
        s->udp_fd = -1;
    }
    if (s->rtcp_fd >= 0) {
        close(s->rtcp_fd);
        s->rtcp_fd = -1;
    }
    s->use_tcp = 0;
}

static void start_pump(rtp_session *s)
{
    if (s->pump_started)
        return;
    pthread_mutex_lock(&hub.mu);
    s->cursor = hub.newest;
    s->epoch_seen = hub.epoch;
    s->need_key = 1;
    pthread_mutex_unlock(&hub.mu);
    if (pthread_create(&s->pump, NULL, pump_thread, s) == 0)
        s->pump_started = 1;
}

static void handle_setup(rtp_session *s, const rtsp_req_t *req)
{
    char hdrs[512];
    const char *tr = req->transport;

    close_transport(s);

    if (ci_contains(tr, "TCP")) {
        const char *p = my_strstr(tr, "interleaved=");
        int ch = p ? parse_int(p + 12) : 0;
        if (ch < 0 || ch > 255)
            ch = 0;
        s->use_tcp = 1;
        s->tcp_channel = ch;
        snprintf(hdrs, sizeof(hdrs),
                 "Transport: RTP/AVP/TCP;unicast;interleaved=%d-%d\r\nSession: %s\r\n",
                 ch, ch + 1, s->session_id);
        rtsp_reply(s, req->cseq, "200 OK", hdrs, NULL, 0);
        return;
    }

    const char *cp = my_strstr(tr, "client_port=");
    if (!cp) {
        rtsp_reply(s, req->cseq, "461 Unsupported Transport", NULL, NULL, 0);
        return;
    }
    int cport = parse_int(cp + 12);
    if (cport <= 0 || cport > 65535) {
        rtsp_reply(s, req->cseq, "461 Unsupported Transport", NULL, NULL, 0);
        return;
    }

    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) {
        rtsp_reply(s, req->cseq, "500 Internal Server Error", NULL, NULL, 0);
        return;
    }
    struct sockaddr_in bind_addr;
    memset(&bind_addr, 0, sizeof(bind_addr));
    bind_addr.sin_family = AF_INET;
    bind_addr.sin_addr.s_addr = htonl(INADDR_ANY);
    bind_addr.sin_port = 0;
    if (bind(fd, (struct sockaddr *)&bind_addr, sizeof(bind_addr)) < 0) {
        close(fd);
        rtsp_reply(s, req->cseq, "500 Internal Server Error", NULL, NULL, 0);
        return;
    }
    socklen_t bl = sizeof(bind_addr);
    getsockname(fd, (struct sockaddr *)&bind_addr, &bl);
    int sport = ntohs(bind_addr.sin_port);

    int rfd = socket(AF_INET, SOCK_DGRAM, 0);
    if (rfd >= 0) {
        struct sockaddr_in ra;
        memset(&ra, 0, sizeof(ra));
        ra.sin_family = AF_INET;
        ra.sin_addr.s_addr = htonl(INADDR_ANY);
        ra.sin_port = htons((uint16_t)(sport + 1));
        if (bind(rfd, (struct sockaddr *)&ra, sizeof(ra)) < 0) {
            ra.sin_port = 0;
            if (bind(rfd, (struct sockaddr *)&ra, sizeof(ra)) < 0) {
                close(rfd);
                rfd = -1;
            }
        }
    }

    s->udp_fd = fd;
    s->rtcp_fd = rfd;
    memset(&s->udp_dest, 0, sizeof(s->udp_dest));
    s->udp_dest.sin_family = AF_INET;
    s->udp_dest.sin_addr = s->peer.sin_addr;
    s->udp_dest.sin_port = htons((uint16_t)cport);

    snprintf(hdrs, sizeof(hdrs),
             "Transport: RTP/AVP;unicast;client_port=%d-%d;server_port=%d-%d\r\n"
             "Session: %s\r\n",
             cport, cport + 1, sport, sport + 1, s->session_id);
    rtsp_reply(s, req->cseq, "200 OK", hdrs, NULL, 0);
}

static void handle_describe(rtp_session *s, const rtsp_req_t *req)
{
    uint8_t sps[MAX_PARAM_LEN], pps[MAX_PARAM_LEN];
    size_t sl = 0, pl = 0;

    if (!hub_get_params(sps, &sl, pps, &pl, 10000)) {
        rtsp_reply(s, req->cseq, "503 Service Unavailable", NULL, NULL, 0);
        return;
    }

    char b64sps[1600], b64pps[1600];
    base64_enc(sps, sl, b64sps);
    base64_enc(pps, pl, b64pps);

    struct sockaddr_in local;
    socklen_t ll = sizeof(local);
    char ip[64] = "0.0.0.0";
    if (getsockname(s->fd, (struct sockaddr *)&local, &ll) == 0)
        ip4str(local.sin_addr.s_addr, ip);

    char sdp[4096];
    unsigned int plid = (sl >= 4) ? ((unsigned)sps[1] << 16) | ((unsigned)sps[2] << 8) | sps[3] : 0;
    snprintf(sdp, sizeof(sdp),
             "v=0\r\n"
             "o=- 0 0 IN IP4 %s\r\n"
             "s=Rekam A320\r\n"
             "c=IN IP4 0.0.0.0\r\n"
             "t=0 0\r\n"
             "m=video 0 RTP/AVP 96\r\n"
             "a=rtpmap:96 H264/90000\r\n"
             "a=fmtp:96 packetization-mode=1;profile-level-id=%06x;sprop-parameter-sets=%s,%s\r\n"
             "a=control:track1\r\n",
             ip, plid, b64sps, b64pps);

    char base[600];
    size_t ul = strlen(req->url);
    while (ul > 0 && req->url[ul - 1] == '/')
        ul--;
    snprintf(base, sizeof(base), "%.*s/", (int)ul, req->url);

    char hdrs[1024];
    snprintf(hdrs, sizeof(hdrs),
             "Content-Type: application/sdp\r\nContent-Base: %s\r\n", base);
    rtsp_reply(s, req->cseq, "200 OK", hdrs, sdp, strlen(sdp));
}

static void *rtsp_conn_thread(void *arg)
{
    rtp_session *s = arg;
    reader_t *r = calloc(1, sizeof(*r));
    if (!r)
        goto out;
    r->fd = s->fd;

    rtsp_req_t req;
    while (!s->stop && rtsp_read_request(r, &req) == 0) {
        if (!strcmp(req.method, "OPTIONS")) {
            rtsp_reply(s, req.cseq, "200 OK",
                       "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER\r\n",
                       NULL, 0);
        } else if (!strcmp(req.method, "DESCRIBE")) {
            handle_describe(s, &req);
        } else if (!strcmp(req.method, "SETUP")) {
            handle_setup(s, &req);
        } else if (!strcmp(req.method, "PLAY")) {
            char hdrs[128];
            snprintf(hdrs, sizeof(hdrs), "Session: %s\r\n", s->session_id);
            rtsp_reply(s, req.cseq, "200 OK", hdrs, NULL, 0);
            start_pump(s);
        } else if (!strcmp(req.method, "TEARDOWN")) {
            char hdrs[128];
            snprintf(hdrs, sizeof(hdrs), "Session: %s\r\n", s->session_id);
            rtsp_reply(s, req.cseq, "200 OK", hdrs, NULL, 0);
            break;
        } else {
            char hdrs[128];
            snprintf(hdrs, sizeof(hdrs), "Session: %s\r\n", s->session_id);
            rtsp_reply(s, req.cseq, "200 OK", hdrs, NULL, 0);
        }
    }
    free(r);

out:
    s->stop = 1;
    if (s->pump_started)
        pthread_join(s->pump, NULL);
    shutdown(s->fd, SHUT_RDWR);
    close(s->fd);
    close_transport(s);
    {
        char ipb[16];
        logmsg("rtsp: viewer %s disconnected", ip4str(s->peer.sin_addr.s_addr, ipb));
    }
    free(s);
    return NULL;
}

static void *rtsp_accept_thread(void *arg)
{
    int lfd = (int)(intptr_t)arg;
    for (;;) {
        struct sockaddr_in peer;
        socklen_t pl = sizeof(peer);
        int fd = accept(lfd, (struct sockaddr *)&peer, &pl);
        if (fd < 0) {
            if (errno == EINTR)
                continue;
            if (errno == EBADF || errno == EINVAL)
                break;
            sleep_ms(100);
            continue;
        }
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        struct timeval tv;
        tv.tv_sec = 5;
        tv.tv_usec = 0;
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

        rtp_session *s = calloc(1, sizeof(*s));
        if (!s) {
            close(fd);
            continue;
        }
        s->fd = fd;
        s->peer = peer;
        s->udp_fd = -1;
        s->rtcp_fd = -1;
        pthread_mutex_init(&s->send_mu, NULL);
        snprintf(s->session_id, sizeof(s->session_id), "%08x", (unsigned)xrand());

        {
            char ipb[16];
            logmsg("rtsp: viewer %s connected", ip4str(peer.sin_addr.s_addr, ipb));
        }
        pthread_t th;
        if (pthread_create(&th, NULL, rtsp_conn_thread, s) == 0) {
            pthread_detach(th);
        } else {
            close(fd);
            free(s);
        }
    }
    return NULL;
}

/* ------------------------------------------------------------------ main */

static void on_signal(int sig)
{
    (void)sig;
    g_quit = 1;
}

static int bind_rtsp(int port)
{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0)
        return -1;
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in a;
    memset(&a, 0, sizeof(a));
    a.sin_family = AF_INET;
    a.sin_addr.s_addr = htonl(INADDR_ANY);
    a.sin_port = htons((uint16_t)port);
    if (bind(fd, (struct sockaddr *)&a, sizeof(a)) < 0) {
        logmsg("rtsp: bind port %d failed: errno %d", port, errno);
        close(fd);
        return -1;
    }
    if (listen(fd, 8) < 0) {
        logmsg("rtsp: listen failed: errno %d", errno);
        close(fd);
        return -1;
    }
    return fd;
}

int main(int argc, char **argv)
{
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--port") && i + 1 < argc)
            g_rtsp_port = parse_int(argv[++i]);
        else if (!strcmp(argv[i], "--camera-port") && i + 1 < argc)
            g_cam_tcp_port = (uint16_t)parse_int(argv[++i]);
        else if (!strcmp(argv[i], "--udp-port") && i + 1 < argc)
            g_cam_udp_port = (uint16_t)parse_int(argv[++i]);
        else if (!strcmp(argv[i], "--udp-offset") && i + 1 < argc)
            g_udp_offset = parse_int(argv[++i]) & 0xff;
        else if (!strcmp(argv[i], "--wait-if") && i + 1 < argc) {
            strncpy(g_wait_if, argv[++i], sizeof(g_wait_if) - 1);
            g_wait_if[sizeof(g_wait_if) - 1] = 0;
        } else if (!strcmp(argv[i], "--help")) {
            static const char usage[] =
                "usage: rtspd [--port 8554] [--camera-port 6666] [--udp-port 6669]\n"
                "             [--udp-offset 1] [--wait-if IFACE]\n";
            ssize_t wr = write(2, usage, sizeof(usage) - 1);
            (void)wr;
            return 0;
        }
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    xseed((uint32_t)time(NULL) ^ ((uint32_t)getpid() * 2654435761u));

    if (g_wait_if[0]) {
        char ip[16];
        logmsg("waiting for %s to obtain an IPv4 address", g_wait_if);
        while (!iface_ipv4(g_wait_if, ip)) {
            if (g_quit)
                return 0;
            sleep_ms(1000);
        }
        logmsg("%s has address %s, starting", g_wait_if, ip);
    }

    int lfd = bind_rtsp(g_rtsp_port);
    if (lfd < 0)
        return 1;

    logmsg("rtspd started: rtsp://<camera-ip>:%d/live (camera %s:%u, video udp %u)",
           g_rtsp_port, CAM_HOST, (unsigned)g_cam_tcp_port,
           (unsigned)(g_cam_udp_port + g_udp_offset));

    pthread_t cam_th, acc_th;
    pthread_create(&cam_th, NULL, cam_thread, NULL);
    pthread_create(&acc_th, NULL, rtsp_accept_thread, (void *)(intptr_t)lfd);
    pthread_detach(cam_th);
    pthread_detach(acc_th);

    while (!g_quit)
        sleep_ms(500);

    close(lfd);
    _exit(0);
}
