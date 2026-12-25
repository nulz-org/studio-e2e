/*
 * mock_passthru.c - Cross-platform SAE J2534-1 (04.04) mock PassThru DLL.
 *
 * Bridges PassThru calls (CAN, ISO15765, ISO9141, ISO14230, READ_VBATT) to
 * VirtualEcuServer over persistent TCP JSON-lines sockets. Compiles as a
 * 32-bit Win32 DLL (mock_passthru_x86.dll) and as a POSIX .dylib/.so.
 */

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#define PT_API __declspec(dllexport) __stdcall
typedef SOCKET sock_t;
#define INVALID_SOCK INVALID_SOCKET
#define sock_close closesocket
#else
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#include <arpa/inet.h>
#include <errno.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>
#define PT_API __attribute__((visibility("default")))
typedef int sock_t;
#define INVALID_SOCK (-1)
#define sock_close close
#endif

#include <ctype.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* SAE J2534-1 (04.04) protocol, flag, filter, IOCTL, config, status IDs */
#define PROTO_ISO9141 3u
#define PROTO_ISO14230 4u
#define PROTO_CAN 5u
#define PROTO_ISO15765 6u
#define FLAG_ISO15765_FRAME_PAD 0x40u
#define FLAG_CAN_29BIT_ID 0x100u
#define FILTER_PASS 1u
#define FILTER_BLOCK 2u
#define FILTER_FLOW_CONTROL 3u
#define IOCTL_GET_CONFIG 0x01u
#define IOCTL_SET_CONFIG 0x02u
#define IOCTL_READ_VBATT 0x03u
#define IOCTL_FIVE_BAUD_INIT 0x04u
#define IOCTL_FAST_INIT 0x05u
#define IOCTL_CLEAR_TX_BUFFER 0x07u
#define IOCTL_CLEAR_RX_BUFFER 0x08u
#define IOCTL_CLEAR_PERIODIC_MSGS 0x09u
#define IOCTL_CLEAR_MSG_FILTERS 0x0Au
#define IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE 0x0Bu
#define CFG_DATA_RATE 0x01u
#define CFG_LOOPBACK 0x03u
#define CFG_P1_MAX 0x07u
#define CFG_P3_MIN 0x0Au
#define CFG_P4_MIN 0x0Cu
#define STATUS_NOERROR 0x00L
#define ERR_NOT_SUPPORTED 0x01L
#define ERR_INVALID_CHANNEL_ID 0x02L
#define ERR_INVALID_PROTOCOL_ID 0x03L
#define ERR_NULL_PARAMETER 0x04L
#define ERR_INVALID_IOCTL_VALUE 0x05L
#define ERR_FAILED 0x07L
#define ERR_DEVICE_NOT_CONNECTED 0x08L
#define ERR_INVALID_MSG 0x0AL
#define ERR_DEVICE_IN_USE 0x0EL
#define ERR_INVALID_IOCTL_ID 0x0FL
#define ERR_BUFFER_EMPTY 0x10L
#define ERR_INVALID_FILTER_ID 0x16L
#define ERR_NO_FLOW_CONTROL 0x17L
#define MAX_J2534_DATA_LEN 4128u
#define MAX_ISOTP_PDU_LEN 4095u
#define MAX_DEVICES 8u
#define MAX_CHANNELS 16u
#define MAX_FILTERS 16u
#define CAN_QUEUE_CAP 256u
#define KLINE_QUEUE_CAP 16u
#define LINE_BUF_CAP 16384u
#define LAST_ERR_CAP 80u
#define HOST_CAP 256u

typedef struct {
    uint32_t ProtocolID, RxStatus, TxFlags, Timestamp, DataSize, ExtraDataIndex;
    uint8_t  Data[MAX_J2534_DATA_LEN];
} PASSTHRU_MSG;
typedef struct { uint32_t Parameter, Value; } SCONFIG;
typedef struct { uint32_t NumOfParams; SCONFIG *ConfigPtr; } SCONFIG_LIST;
typedef struct { uint32_t NumOfBytes; uint8_t *BytePtr; } SBYTE_ARRAY;
typedef struct { char buf[LINE_BUF_CAP]; size_t len, pos; } LineReader;
typedef struct { uint32_t can_id, timestamp_us; uint8_t data[8], dlc, is_ext; } CanFrame;
typedef struct { uint8_t data[MAX_J2534_DATA_LEN]; uint32_t len, timestamp_us; } KlinePkt;

typedef struct {
    int active; uint32_t id, type, mask_id, pattern_id, fc_tx_id;
    uint16_t rx_expected, rx_len; uint8_t is_ext, rx_next_seq, rx_buf[MAX_ISOTP_PDU_LEN];
} MsgFilter;
typedef struct {
    int in_use; uint32_t id; char host[HOST_CAP]; uint16_t port; sock_t sock; LineReader reader;
} Device;
typedef struct {
    int in_use; uint32_t id, device_id, proto, flags, baud, cfg_loopback, cfg_p1_max, cfg_p3_min, cfg_p4_min;
    sock_t sock; LineReader reader; MsgFilter filters[MAX_FILTERS];
    CanFrame can_q[CAN_QUEUE_CAP]; size_t can_head, can_count;
    KlinePkt kline_q[KLINE_QUEUE_CAP]; size_t kline_head, kline_count;
} Channel;

static Device   g_devices[MAX_DEVICES];
static Channel *g_channels[MAX_CHANNELS];
static uint32_t g_next_dev_id = 1u, g_next_ch_id = 101u, g_next_filter_id = 1u;
static char     g_last_error[LAST_ERR_CAP];

#ifdef _WIN32
static CRITICAL_SECTION g_lock;
static int g_lock_ready = 0, g_wsa_refs = 0;
BOOL WINAPI DllMain(HINSTANCE h, DWORD reason, LPVOID r) {
    (void)h;
    if (reason == DLL_PROCESS_ATTACH) { InitializeCriticalSection(&g_lock); g_lock_ready = 1; }
    else if (reason == DLL_PROCESS_DETACH && r == NULL && g_lock_ready) { DeleteCriticalSection(&g_lock); g_lock_ready = 0; }
    return TRUE;
}
static void lock_state(void)   { if (g_lock_ready) EnterCriticalSection(&g_lock); }
static void unlock_state(void) { if (g_lock_ready) LeaveCriticalSection(&g_lock); }
static uint64_t now_us_64(void) {
    static LARGE_INTEGER freq; LARGE_INTEGER cnt;
    if (!freq.QuadPart) QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&cnt);
    return freq.QuadPart > 0 ? (uint64_t)(cnt.QuadPart / freq.QuadPart) * 1000000u + (uint64_t)((cnt.QuadPart % freq.QuadPart) * 1000000LL / freq.QuadPart) : 0u;
}
#else
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static void lock_state(void)   { (void)pthread_mutex_lock(&g_lock); }
static void unlock_state(void) { (void)pthread_mutex_unlock(&g_lock); }
static uint64_t now_us_64(void) {
    struct timespec ts;
    return clock_gettime(CLOCK_MONOTONIC, &ts) == 0 ? (uint64_t)ts.tv_sec * 1000000u + (uint64_t)(ts.tv_nsec / 1000L) : 0u;
}
#endif

static uint64_t now_ms_64(void) { return now_us_64() / 1000u; }
static uint32_t now_us_32(void) { return (uint32_t)(now_us_64() & 0xFFFFFFFFu); }

static void set_err(const char *msg) {
    if (!msg) { g_last_error[0] = '\0'; return; }
    size_t n = strlen(msg);
    if (n >= LAST_ERR_CAP) n = LAST_ERR_CAP - 1u;
    memcpy(g_last_error, msg, n); g_last_error[n] = '\0';
}
static long fail_msg(long st, const char *m) { set_err(m); return st; }
static long fail_unlock(long st, const char *m) { set_err(m); unlock_state(); return st; }
static uint32_t read_be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}
static void write_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v >> 24); p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);  p[3] = (uint8_t)v;
}

static void hex_encode(const uint8_t *src, size_t len, char *dst, size_t cap) {
    static const char kHex[] = "0123456789ABCDEF";
    size_t j = 0u;
    for (size_t i = 0u; i < len && (j + 2u) < cap; ++i) {
        dst[j++] = kHex[(src[i] >> 4) & 0x0Fu]; dst[j++] = kHex[src[i] & 0x0Fu];
    }
    if (cap > 0u) dst[j] = '\0';
}
static int hex_nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return (c >= 'A' && c <= 'F') ? (c - 'A' + 10) : -1;
}
static int hex_decode(const char *hex, uint8_t *dst, size_t cap, size_t *out_len) {
    size_t slen = strlen(hex), n = slen / 2u;
    if ((slen % 2u) != 0u || n > cap) return 0;
    for (size_t i = 0u; i < n; ++i) {
        int hi = hex_nibble(hex[i * 2u]), lo = hex_nibble(hex[i * 2u + 1u]);
        if (hi < 0 || lo < 0) return 0;
        dst[i] = (uint8_t)((hi << 4) | lo);
    }
    *out_len = n;
    return 1;
}

/* --- Minimal top-level JSON object parser --- */
static const char *skip_ws(const char *p) { while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') ++p; return p; }
static const char *skip_jstr(const char *p) {
    if (*p != '"') return NULL;
    for (++p; *p; ++p) { if (*p == '\\' && p[1]) ++p; else if (*p == '"') return p + 1; }
    return NULL;
}
static const char *skip_jval(const char *p) {
    p = skip_ws(p);
    if (*p == '"') return skip_jstr(p);
    if (*p == '{' || *p == '[') {
        int d = 1;
        for (++p; *p && d > 0; ++p) {
            if (*p == '"') { p = skip_jstr(p); if (!p) return NULL; --p; continue; }
            d += (*p == '{' || *p == '[') ? 1 : ((*p == '}' || *p == ']') ? -1 : 0);
        }
        return d == 0 ? p : NULL;
    }
    while (*p && *p != ',' && *p != '}' && *p != ']' && *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') ++p;
    return p;
}
static const char *json_find(const char *json, const char *key) {
    const char *p = skip_ws(json);
    if (*p++ != '{') return NULL;
    size_t klen = strlen(key);
    for (;;) {
        p = skip_ws(p); if (*p == '\0' || *p == '}') break;
        if (*p == ',') { ++p; continue; }
        const char *ks = p + 1, *ke = skip_jstr(p);
        if (!ke) return NULL;
        p = skip_ws(ke); if (*p != ':') return NULL;
        p = skip_ws(p + 1);
        if ((size_t)((ke - 1) - ks) == klen && memcmp(ks, key, klen) == 0) return p;
        p = skip_jval(p); if (!p) return NULL;
    }
    return NULL;
}
static int json_str(const char *json, const char *key, char *out, size_t cap) {
    const char *v = json_find(json, key);
    if (!v || *v != '"' || !cap) return 0;
    size_t n = 0u;
    for (++v; *v && *v != '"'; ++v) { if (*v == '\\' && v[1]) ++v; if (n + 1u < cap) out[n++] = *v; }
    return (out[n] = '\0', *v == '"');
}
static int json_u32(const char *j, const char *k, uint32_t *o) {
    const char *v = json_find(j, k); char *e = NULL;
    if (!v || !isdigit((unsigned char)*v)) return 0;
    unsigned long val = strtoul(v, &e, 10);
    return e != v ? (*o = (uint32_t)val, 1) : 0;
}
static int json_bool(const char *j, const char *k, int *o) {
    const char *v = json_find(j, k);
    return !v ? 0 : (!strncmp(v, "true", 4) ? (*o = 1, 1) : (!strncmp(v, "false", 5) ? (*o = 0, 1) : 0));
}
static int json_double(const char *j, const char *k, double *o) {
    const char *v = json_find(j, k); char *e = NULL;
    if (!v) return 0;
    double val = strtod(v, &e);
    return e != v ? (*o = val, 1) : 0;
}

/* --- TCP helpers --- */
#ifdef _WIN32
static int acquire_winsock(void) {
    if (!g_wsa_refs) { WSADATA wsa; if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) { set_err("WSAStartup failed"); return 0; } }
    ++g_wsa_refs; return 1;
}
static void release_winsock(void) { if (g_wsa_refs > 0 && --g_wsa_refs == 0) (void)WSACleanup(); }
#else
static int acquire_winsock(void) { return 1; }
static void release_winsock(void) {}
#endif
static int parse_host_port(const char *spec, char *host_out, size_t cap, uint16_t *port_out) {
    if (!spec || !spec[0]) return 0;
    const char *hs = spec, *he = NULL, *ps = NULL;
    if (spec[0] == '[') {
        const char *rb = strchr(spec + 1, ']');
        if (!rb || rb[1] != ':') return 0;
        hs = spec + 1; he = rb; ps = rb + 2;
    } else {
        he = strrchr(spec, ':'); if (!he) return 0;
        ps = he + 1;
    }
    size_t hlen = (size_t)(he - hs);
    if (!hlen || hlen >= cap || !ps[0]) return 0;
    for (const char *q = ps; *q; ++q) if (!isdigit((unsigned char)*q)) return 0;
    unsigned long p = strtoul(ps, NULL, 10);
    if (!p || p > 65535ul) return 0;
    memcpy(host_out, hs, hlen); host_out[hlen] = '\0'; *port_out = (uint16_t)p;
    return 1;
}
static sock_t tcp_connect(const char *host, uint16_t port) {
    char pbuf[16];
    (void)snprintf(pbuf, sizeof(pbuf), "%u", (unsigned)port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC; hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(host, pbuf, &hints, &res) != 0 || !res) return INVALID_SOCK;
    sock_t s = INVALID_SOCK;
    for (struct addrinfo *ai = res; ai; ai = ai->ai_next) {
        sock_t c = socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (c == INVALID_SOCK) continue;
        if (connect(c, ai->ai_addr, (int)ai->ai_addrlen) == 0) {
            int one = 1;
            (void)setsockopt(c, IPPROTO_TCP, TCP_NODELAY, (const char *)&one, sizeof(one));
#ifdef SO_NOSIGPIPE
            (void)setsockopt(c, SOL_SOCKET, SO_NOSIGPIPE, (const char *)&one, sizeof(one));
#endif
            s = c; break;
        }
        sock_close(c);
    }
    freeaddrinfo(res);
    return s;
}
static int sock_send_all(sock_t s, const char *data, size_t len) {
    size_t sent = 0u;
    int flags = 0;
#ifdef MSG_NOSIGNAL
    flags = MSG_NOSIGNAL;
#endif
    while (sent < len) {
        int n = (int)send(s, data + sent, (len - sent) > 65536u ? 65536 : (int)(len - sent), flags);
        if (n <= 0) return 0;
        sent += (size_t)n;
    }
    return 1;
}
static int sock_recv_line(sock_t s, LineReader *lr, char *out, size_t cap, uint64_t deadline_ms) {
    int tried_nonblock = 0;
    for (;;) {
        for (size_t i = lr->pos; i < lr->len; ++i) {
            if (lr->buf[i] == '\n') {
                size_t l = i - lr->pos, cp = l < (cap - 1u) ? l : (cap - 1u);
                memcpy(out, lr->buf + lr->pos, cp); out[cp] = '\0';
                lr->pos = i + 1u;
                if (lr->pos >= lr->len) lr->pos = lr->len = 0u;
                return 1;
            }
        }
        if (lr->pos) { memmove(lr->buf, lr->buf + lr->pos, lr->len - lr->pos); lr->len -= lr->pos; lr->pos = 0u; }
        if (lr->len >= LINE_BUF_CAP - 1u) { lr->len = lr->pos = 0u; return -1; }
        uint64_t now = now_ms_64(), rem = 0u;
        if (now >= deadline_ms) { if (tried_nonblock) return 0; tried_nonblock = 1; }
        else rem = (deadline_ms - now > 50u) ? 50u : (deadline_ms - now);
        fd_set rfds; FD_ZERO(&rfds);
#ifdef _MSC_VER
#pragma warning(push)
#pragma warning(disable: 4127)
#endif
        FD_SET(s, &rfds);
#ifdef _MSC_VER
#pragma warning(pop)
#endif
        struct timeval tv; tv.tv_sec = (long)(rem / 1000u); tv.tv_usec = (long)((rem % 1000u) * 1000u);
#ifdef _WIN32
        int ready = select(0, &rfds, NULL, NULL, &tv);
#else
        int ready = select(s + 1, &rfds, NULL, NULL, &tv);
#endif
        if (ready == 0) { if (now_ms_64() >= deadline_ms) return 0; continue; }
        if (ready < 0) {
#ifndef _WIN32
            if (errno == EINTR) continue;
#endif
            return -1;
        }
        int n = (int)recv(s, lr->buf + lr->len, (int)((LINE_BUF_CAP - 1u) - lr->len), 0);
        if (n <= 0) return -1;
        lr->len += (size_t)n;
    }
}

/* --- Lookup, queues, wire framing --- */
static Device *find_dev(uint32_t id) {
    for (size_t i = 0u; i < MAX_DEVICES; ++i) if (g_devices[i].in_use && g_devices[i].id == id) return &g_devices[i];
    return NULL;
}
static Channel *find_ch(uint32_t id) {
    for (size_t i = 0u; i < MAX_CHANNELS; ++i) if (g_channels[i] && g_channels[i]->in_use && g_channels[i]->id == id) return g_channels[i];
    return NULL;
}
static void free_ch(Channel *ch) { if (ch->sock != INVALID_SOCK) sock_close(ch->sock); free(ch); }
static void can_q_push(Channel *ch, const CanFrame *f) {
    if (ch->can_count == CAN_QUEUE_CAP) { ch->can_head = (ch->can_head + 1u) % CAN_QUEUE_CAP; --ch->can_count; }
    ch->can_q[(ch->can_head + ch->can_count++) % CAN_QUEUE_CAP] = *f;
}
static int can_q_pop(Channel *ch, CanFrame *out) {
    if (!ch->can_count) return 0;
    *out = ch->can_q[ch->can_head]; ch->can_head = (ch->can_head + 1u) % CAN_QUEUE_CAP; --ch->can_count; return 1;
}
static void kline_q_push(Channel *ch, const uint8_t *data, uint32_t len) {
    if (!len || len > MAX_J2534_DATA_LEN) return;
    if (ch->kline_count == KLINE_QUEUE_CAP) { ch->kline_head = (ch->kline_head + 1u) % KLINE_QUEUE_CAP; --ch->kline_count; }
    KlinePkt *dst = &ch->kline_q[(ch->kline_head + ch->kline_count++) % KLINE_QUEUE_CAP];
    memcpy(dst->data, data, len); dst->len = len; dst->timestamp_us = now_us_32();
}
static int kline_q_pop(Channel *ch, KlinePkt *out) {
    if (!ch->kline_count) return 0;
    *out = ch->kline_q[ch->kline_head]; ch->kline_head = (ch->kline_head + 1u) % KLINE_QUEUE_CAP; --ch->kline_count; return 1;
}
static int send_can_tx(sock_t s, uint32_t can_id, const uint8_t *data, size_t len, int is_ext) {
    char hex[32], line[256];
    if (len > 8u) return 0;
    hex_encode(data, len, hex, sizeof(hex));
    int n = snprintf(line, sizeof(line), "{\"type\":\"can_tx\",\"can_id\":%u,\"data_hex\":\"%s\",\"is_extended_id\":%s}\n",
                     can_id, hex, is_ext ? "true" : "false");
    return n > 0 && (size_t)n < sizeof(line) && sock_send_all(s, line, (size_t)n);
}
static int parse_can_frame(const char *line, CanFrame *out) {
    char mtype[32], hex[64];
    uint32_t can_id = 0u;
    int is_ext = 0;
    size_t dlen = 0u;
    if (!json_str(line, "type", mtype, sizeof(mtype)) || strcmp(mtype, "can_frame") != 0) return 0;
    if (!json_u32(line, "can_id", &can_id) || !json_str(line, "data_hex", hex, sizeof(hex))) return 0;
    (void)json_bool(line, "is_extended_id", &is_ext);
    if (!hex_decode(hex, out->data, sizeof(out->data), &dlen)) return 0;
    out->can_id = can_id; out->dlc = (uint8_t)dlen; out->is_ext = is_ext ? 1u : 0u; out->timestamp_us = now_us_32();
    return 1;
}
static int parse_kline_rx(const char *line, uint8_t *out, size_t cap, size_t *out_len) {
    char mtype[32], hex[MAX_J2534_DATA_LEN * 2u + 4u];
    return json_str(line, "type", mtype, sizeof(mtype)) && strcmp(mtype, "kline_rx") == 0 &&
           json_str(line, "data_hex", hex, sizeof(hex)) && hex_decode(hex, out, cap, out_len);
}
static int can_frame_allowed(const Channel *ch, const CanFrame *f) {
    int has_pass = 0, matched = 0;
    for (size_t i = 0u; i < MAX_FILTERS; ++i) {
        const MsgFilter *fl = &ch->filters[i];
        if (!fl->active) continue;
        int hit = ((f->can_id & fl->mask_id) == (fl->pattern_id & fl->mask_id));
        if (fl->type == FILTER_BLOCK && hit) return 0;
        if (fl->type == FILTER_PASS) { has_pass = 1; matched |= hit; }
    }
    return has_pass ? matched : 1;
}
static MsgFilter *find_fc_filter(Channel *ch, uint32_t id, int by_tx) {
    for (size_t i = 0u; i < MAX_FILTERS; ++i) {
        MsgFilter *fl = &ch->filters[i];
        if (fl->active && fl->type == FILTER_FLOW_CONTROL &&
            (by_tx ? (fl->fc_tx_id == id) : ((id & fl->mask_id) == (fl->pattern_id & fl->mask_id))))
            return fl;
    }
    return NULL;
}
static void fill_msg(PASSTHRU_MSG *dst, uint32_t proto, uint32_t can_id, uint8_t is_ext,
                     uint32_t ts_us, const uint8_t *payload, uint32_t plen) {
    memset(dst, 0, sizeof(*dst));
    dst->ProtocolID = proto; dst->RxStatus = is_ext ? FLAG_CAN_29BIT_ID : 0u; dst->Timestamp = ts_us;
    write_be32(dst->Data, can_id);
    if (plen) memcpy(dst->Data + 4u, payload, plen);
    dst->DataSize = 4u + plen; dst->ExtraDataIndex = dst->DataSize;
}

static int process_isotp_rx(Channel *ch, const CanFrame *f, PASSTHRU_MSG *out_msg) {
    MsgFilter *fl = find_fc_filter(ch, f->can_id, 0);
    if (!fl || !f->dlc) return 0;
    uint8_t pci = (uint8_t)(f->data[0] >> 4);
    if (pci == 0x0u) {
        uint8_t sf_len = (uint8_t)(f->data[0] & 0x0Fu);
        if (sf_len >= 1u && sf_len <= 7u && (uint8_t)(1u + sf_len) <= f->dlc) {
            fl->rx_expected = fl->rx_len = 0u;
            fill_msg(out_msg, PROTO_ISO15765, f->can_id, f->is_ext, f->timestamp_us, f->data + 1u, sf_len);
            return 1;
        }
    } else if (pci == 0x1u && f->dlc >= 8u) {
        uint16_t ff_len = (uint16_t)(((uint16_t)(f->data[0] & 0x0Fu) << 8) | f->data[1]);
        if (ff_len >= 8u && ff_len <= MAX_ISOTP_PDU_LEN) {
            fl->rx_expected = ff_len; fl->rx_len = 6u; fl->rx_next_seq = 1u;
            memcpy(fl->rx_buf, f->data + 2u, 6u);
            uint8_t fc[8] = {0x30u, 0u, 0u, 0u, 0u, 0u, 0u, 0u};
            (void)send_can_tx(ch->sock, fl->fc_tx_id, fc, 8u, fl->is_ext);
        }
    } else if (pci == 0x2u && fl->rx_expected > 0u) {
        if ((uint8_t)(f->data[0] & 0x0Fu) != fl->rx_next_seq) { fl->rx_expected = fl->rx_len = 0u; return 0; }
        size_t rem = (size_t)(fl->rx_expected - fl->rx_len), avail = (size_t)(f->dlc - 1u);
        size_t take = rem < avail ? rem : avail;
        if (take > 7u) take = 7u;
        memcpy(fl->rx_buf + fl->rx_len, f->data + 1u, take);
        fl->rx_len = (uint16_t)(fl->rx_len + take);
        fl->rx_next_seq = (uint8_t)((fl->rx_next_seq + 1u) & 0x0Fu);
        if (fl->rx_len >= fl->rx_expected) {
            uint32_t total = fl->rx_expected;
            fl->rx_expected = fl->rx_len = 0u;
            fill_msg(out_msg, PROTO_ISO15765, f->can_id, f->is_ext, f->timestamp_us, fl->rx_buf, total);
            return 1;
        }
    }
    return 0;
}

static long wait_for_fc(Channel *ch, const MsgFilter *fl, uint64_t deadline_ms, uint8_t *bs_out) {
    char line[LINE_BUF_CAP];
    for (;;) {
        int rc = sock_recv_line(ch->sock, &ch->reader, line, sizeof(line), deadline_ms);
        if (rc < 0) return fail_msg(ERR_DEVICE_NOT_CONNECTED, "VirtualEcuServer disconnected waiting for FC");
        if (rc == 0) return fail_msg(ERR_NO_FLOW_CONTROL, "ISO15765 flow control timeout");
        CanFrame cf;
        if (!parse_can_frame(line, &cf)) continue;
        if ((cf.can_id & fl->mask_id) == (fl->pattern_id & fl->mask_id) &&
            cf.dlc >= 3u && (cf.data[0] & 0xF0u) == 0x30u) {
            uint8_t fs = (uint8_t)(cf.data[0] & 0x0Fu);
            if (fs == 0x0u) { *bs_out = cf.data[1]; return STATUS_NOERROR; }
            if (fs == 0x1u) continue;
            return fail_msg(ERR_FAILED, "ISO15765 flow control overflow");
        }
        can_q_push(ch, &cf);
    }
}

static long write_isotp_msg(Channel *ch, const PASSTHRU_MSG *msg, uint32_t timeout_ms) {
    if (msg->DataSize < 5u || msg->DataSize > (4u + MAX_ISOTP_PDU_LEN))
        return fail_msg(ERR_INVALID_MSG, "invalid ISO15765 message size");
    uint32_t tx_id = read_be32(msg->Data), pdu_len = msg->DataSize - 4u;
    const uint8_t *pdu = msg->Data + 4u;
    int is_ext = (msg->TxFlags & FLAG_CAN_29BIT_ID) != 0u;
    int pad = (msg->TxFlags & FLAG_ISO15765_FRAME_PAD) != 0u;
    uint8_t frame[8];
    if (pdu_len <= 7u) {
        memset(frame, 0, sizeof(frame)); frame[0] = (uint8_t)pdu_len; memcpy(frame + 1u, pdu, pdu_len);
        return send_can_tx(ch->sock, tx_id, frame, pad ? 8u : (size_t)(1u + pdu_len), is_ext)
            ? STATUS_NOERROR : fail_msg(ERR_DEVICE_NOT_CONNECTED, "failed to send ISO15765 SF");
    }
    MsgFilter *fl = find_fc_filter(ch, tx_id, 1);
    if (!fl) return fail_msg(ERR_NO_FLOW_CONTROL, "no FLOW_CONTROL_FILTER for ISO15765 TX ID");
    frame[0] = (uint8_t)(0x10u | ((pdu_len >> 8) & 0x0Fu));
    frame[1] = (uint8_t)(pdu_len & 0xFFu);
    memcpy(frame + 2u, pdu, 6u);
    if (!send_can_tx(ch->sock, tx_id, frame, 8u, is_ext))
        return fail_msg(ERR_DEVICE_NOT_CONNECTED, "failed to send ISO15765 FF");
    uint64_t deadline = now_ms_64() + (uint64_t)(timeout_ms ? timeout_ms : 1000u);
    uint8_t bs = 0u, seq = 1u, sent_blk = 0u;
    long st = wait_for_fc(ch, fl, deadline, &bs);
    if (st != STATUS_NOERROR) return st;
    for (uint32_t off = 6u; off < pdu_len; ) {
        uint32_t chunk = (pdu_len - off > 7u) ? 7u : (pdu_len - off);
        memset(frame, 0, sizeof(frame));
        frame[0] = (uint8_t)(0x20u | (seq & 0x0Fu)); memcpy(frame + 1u, pdu + off, chunk);
        if (!send_can_tx(ch->sock, tx_id, frame, pad ? 8u : (size_t)(1u + chunk), is_ext))
            return fail_msg(ERR_DEVICE_NOT_CONNECTED, "failed to send ISO15765 CF");
        off += chunk; seq = (uint8_t)((seq + 1u) & 0x0Fu);
        if (off < pdu_len && bs > 0u && ++sent_blk >= bs) {
            sent_blk = 0u; st = wait_for_fc(ch, fl, deadline, &bs);
            if (st != STATUS_NOERROR) return st;
        }
    }
    return STATUS_NOERROR;
}

static long write_kline_msg(Channel *ch, const PASSTHRU_MSG *msg, uint32_t timeout_ms) {
    if (!msg->DataSize || msg->DataSize > MAX_J2534_DATA_LEN)
        return fail_msg(ERR_INVALID_MSG, "invalid K-Line message size");
    char hex[MAX_J2534_DATA_LEN * 2u + 4u], line[MAX_J2534_DATA_LEN * 2u + 64u], rx_line[LINE_BUF_CAP];
    hex_encode(msg->Data, msg->DataSize, hex, sizeof(hex));
    int n = snprintf(line, sizeof(line), "{\"type\":\"kline_tx\",\"data_hex\":\"%s\"}\n", hex);
    if (n <= 0 || (size_t)n >= sizeof(line) || !sock_send_all(ch->sock, line, (size_t)n))
        return fail_msg(ERR_DEVICE_NOT_CONNECTED, "failed to send K-Line request");
    uint64_t deadline = now_ms_64() + (uint64_t)(timeout_ms ? timeout_ms : 1000u);
    uint8_t pkt[MAX_J2534_DATA_LEN];
    size_t plen = 0u;
    int rc = 0;
    for (;;) {
        rc = sock_recv_line(ch->sock, &ch->reader, rx_line, sizeof(rx_line), deadline);
        if (rc <= 0) break;
        if (parse_kline_rx(rx_line, pkt, sizeof(pkt), &plen)) { if (plen) kline_q_push(ch, pkt, (uint32_t)plen); break; }
    }
    if (rc < 0) return fail_msg(ERR_DEVICE_NOT_CONNECTED, "VirtualEcuServer disconnected during K-Line exchange");
    return STATUS_NOERROR;
}

/* --- Exported SAE J2534-1 (04.04) API --- */
long PT_API PassThruOpen(void *pName, uint32_t *pDeviceID) {
    if (!pDeviceID) return fail_msg(ERR_NULL_PARAMETER, "pDeviceID is NULL");
    lock_state();
    if (!acquire_winsock()) { unlock_state(); return ERR_DEVICE_NOT_CONNECTED; }
    const char *spec = (pName && strchr((const char *)pName, ':')) ? (const char *)pName : getenv("NULZ_E2E_VIRTUAL_ECU_ADDR");
    char host[HOST_CAP]; uint16_t port = 0u;
    if (!parse_host_port(spec, host, sizeof(host), &port)) { release_winsock(); return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "invalid VIRTUAL_ECU_ADDR"); }
    size_t slot = MAX_DEVICES;
    for (size_t i = 0u; i < MAX_DEVICES; ++i) if (!g_devices[i].in_use) { slot = i; break; }
    if (slot == MAX_DEVICES) { release_winsock(); return fail_unlock(ERR_DEVICE_IN_USE, "no free device slots"); }
    sock_t s = tcp_connect(host, port);
    if (s == INVALID_SOCK) { release_winsock(); return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "VirtualEcuServer connect failed"); }
    Device *dev = &g_devices[slot];
    memset(dev, 0, sizeof(*dev)); dev->in_use = 1; dev->id = g_next_dev_id++; dev->port = port; dev->sock = s;
    memcpy(dev->host, host, strlen(host) + 1u); *pDeviceID = dev->id;
    unlock_state(); return STATUS_NOERROR;
}
long PT_API PassThruClose(uint32_t DeviceID) {
    lock_state();
    Device *dev = find_dev(DeviceID);
    if (!dev) return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "invalid DeviceID");
    for (size_t i = 0u; i < MAX_CHANNELS; ++i)
        if (g_channels[i] && g_channels[i]->device_id == DeviceID) { free_ch(g_channels[i]); g_channels[i] = NULL; }
    if (dev->sock != INVALID_SOCK) { sock_close(dev->sock); dev->sock = INVALID_SOCK; }
    dev->in_use = 0; release_winsock(); unlock_state(); return STATUS_NOERROR;
}
long PT_API PassThruConnect(uint32_t DeviceID, uint32_t ProtocolID, uint32_t Flags, uint32_t BaudRate, uint32_t *pChannelID) {
    if (!pChannelID) return fail_msg(ERR_NULL_PARAMETER, "pChannelID is NULL");
    if (ProtocolID != PROTO_CAN && ProtocolID != PROTO_ISO15765 && ProtocolID != PROTO_ISO9141 && ProtocolID != PROTO_ISO14230)
        return fail_msg(ERR_INVALID_PROTOCOL_ID, "unsupported J2534 protocol ID");
    lock_state();
    Device *dev = find_dev(DeviceID);
    if (!dev) return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "invalid DeviceID");
    size_t slot = MAX_CHANNELS;
    for (size_t i = 0u; i < MAX_CHANNELS; ++i) if (!g_channels[i]) { slot = i; break; }
    if (slot == MAX_CHANNELS) return fail_unlock(ERR_INVALID_CHANNEL_ID, "no free channel slots");
    sock_t s = tcp_connect(dev->host, dev->port);
    if (s == INVALID_SOCK) return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "channel connect failed");
    Channel *ch = (Channel *)calloc(1u, sizeof(Channel));
    if (!ch) { sock_close(s); return fail_unlock(ERR_FAILED, "out of memory"); }
    ch->in_use = 1; ch->id = g_next_ch_id++; ch->device_id = DeviceID; ch->proto = ProtocolID;
    ch->flags = Flags; ch->baud = BaudRate; ch->cfg_p1_max = 20u; ch->cfg_p3_min = 55u; ch->cfg_p4_min = 5u; ch->sock = s;
    if (ProtocolID == PROTO_CAN || ProtocolID == PROTO_ISO15765) {
        static const char kSub[] = "{\"type\":\"can_subscribe\",\"listen_only\":false}\n";
        char line[LINE_BUF_CAP], mtype[32]; int ok = 0; uint64_t deadline = now_ms_64() + 2000u;
        if (!sock_send_all(s, kSub, sizeof(kSub) - 1u)) { free_ch(ch); return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "can_subscribe send failed"); }
        while (!ok && sock_recv_line(s, &ch->reader, line, sizeof(line), deadline) > 0)
            ok = json_str(line, "type", mtype, sizeof(mtype)) && !strcmp(mtype, "subscribed");
        if (!ok) { free_ch(ch); return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "can_subscribe timeout"); }
    }
    g_channels[slot] = ch; *pChannelID = ch->id; unlock_state(); return STATUS_NOERROR;
}
long PT_API PassThruDisconnect(uint32_t ChannelID) {
    lock_state();
    for (size_t i = 0u; i < MAX_CHANNELS; ++i)
        if (g_channels[i] && g_channels[i]->id == ChannelID) { free_ch(g_channels[i]); g_channels[i] = NULL; unlock_state(); return STATUS_NOERROR; }
    return fail_unlock(ERR_INVALID_CHANNEL_ID, "invalid ChannelID");
}
long PT_API PassThruReadMsgs(uint32_t ChannelID, PASSTHRU_MSG *pMsg, uint32_t *pNumMsgs, uint32_t Timeout) {
    if (!pMsg || !pNumMsgs) return fail_msg(ERR_NULL_PARAMETER, "NULL in PassThruReadMsgs");
    uint32_t want = *pNumMsgs, count = 0u; *pNumMsgs = 0u;
    if (!want) return STATUS_NOERROR;
    lock_state();
    Channel *ch = find_ch(ChannelID);
    if (!ch) return fail_unlock(ERR_INVALID_CHANNEL_ID, "invalid ChannelID");
    uint64_t deadline = now_ms_64() + (uint64_t)Timeout; char line[LINE_BUF_CAP]; int disconnected = 0;
    if (ch->proto == PROTO_CAN || ch->proto == PROTO_ISO15765) {
        while (count < want) {
            CanFrame cf;
            if (!can_q_pop(ch, &cf)) {
                int rc = sock_recv_line(ch->sock, &ch->reader, line, sizeof(line), deadline); if (rc <= 0) { if (rc < 0) disconnected = 1; break; }
                if (!parse_can_frame(line, &cf)) continue;
            }
            if (ch->proto == PROTO_CAN) {
                if (can_frame_allowed(ch, &cf)) fill_msg(&pMsg[count++], PROTO_CAN, cf.can_id, cf.is_ext, cf.timestamp_us, cf.data, cf.dlc);
            } else if (process_isotp_rx(ch, &cf, &pMsg[count])) ++count;
        }
    } else {
        uint8_t pkt[MAX_J2534_DATA_LEN];
        while (count < want) {
            KlinePkt kp;
            if (!kline_q_pop(ch, &kp)) {
                size_t plen = 0u;
                int rc = sock_recv_line(ch->sock, &ch->reader, line, sizeof(line), deadline); if (rc <= 0) { if (rc < 0) disconnected = 1; break; }
                if (!parse_kline_rx(line, pkt, sizeof(pkt), &plen) || !plen) continue;
                kline_q_push(ch, pkt, (uint32_t)plen);
                if (!kline_q_pop(ch, &kp)) continue;
            }
            memset(&pMsg[count], 0, sizeof(pMsg[count]));
            pMsg[count].ProtocolID = ch->proto; pMsg[count].Timestamp = kp.timestamp_us;
            pMsg[count].DataSize = kp.len; pMsg[count].ExtraDataIndex = kp.len;
            memcpy(pMsg[count].Data, kp.data, kp.len); ++count;
        }
    }
    *pNumMsgs = count;
    if (count > 0u) { unlock_state(); return STATUS_NOERROR; }
    if (disconnected) return fail_unlock(ERR_DEVICE_NOT_CONNECTED, "VirtualEcuServer disconnected");
    unlock_state(); return ERR_BUFFER_EMPTY;
}
long PT_API PassThruWriteMsgs(uint32_t ChannelID, PASSTHRU_MSG *pMsg, uint32_t *pNumMsgs, uint32_t Timeout) {
    if (!pMsg || !pNumMsgs) return fail_msg(ERR_NULL_PARAMETER, "NULL in PassThruWriteMsgs");
    uint32_t total = *pNumMsgs, sent = 0u; *pNumMsgs = 0u;
    lock_state();
    Channel *ch = find_ch(ChannelID);
    if (!ch) return fail_unlock(ERR_INVALID_CHANNEL_ID, "invalid ChannelID");
    long st = STATUS_NOERROR;
    for (uint32_t i = 0u; i < total; ++i) {
        const PASSTHRU_MSG *m = &pMsg[i];
        if (ch->proto == PROTO_CAN) {
            if (m->DataSize < 4u || m->DataSize > 12u) { st = fail_msg(ERR_INVALID_MSG, "bad CAN DataSize"); break; }
            if (!send_can_tx(ch->sock, read_be32(m->Data), m->Data + 4u, m->DataSize - 4u, (m->TxFlags & FLAG_CAN_29BIT_ID) != 0u))
                { st = fail_msg(ERR_DEVICE_NOT_CONNECTED, "failed to send CAN frame"); break; }
        } else if (ch->proto == PROTO_ISO15765) { st = write_isotp_msg(ch, m, Timeout); if (st != STATUS_NOERROR) break; }
        else { st = write_kline_msg(ch, m, Timeout); if (st != STATUS_NOERROR) break; }
        ++sent;
    }
    *pNumMsgs = sent; unlock_state(); return st;
}
long PT_API PassThruStartMsgFilter(uint32_t ChannelID, uint32_t FilterType, PASSTHRU_MSG *pMaskMsg,
                                  PASSTHRU_MSG *pPatternMsg, PASSTHRU_MSG *pFlowControlMsg, uint32_t *pFilterID) {
    if (!pMaskMsg || !pPatternMsg || !pFilterID) return fail_msg(ERR_NULL_PARAMETER, "NULL in StartMsgFilter");
    if (FilterType == FILTER_FLOW_CONTROL && !pFlowControlMsg) return fail_msg(ERR_NULL_PARAMETER, "pFlowControlMsg is NULL");
    if (FilterType != FILTER_PASS && FilterType != FILTER_BLOCK && FilterType != FILTER_FLOW_CONTROL)
        return fail_msg(ERR_NOT_SUPPORTED, "unsupported filter type");
    lock_state();
    Channel *ch = find_ch(ChannelID);
    if (!ch) return fail_unlock(ERR_INVALID_CHANNEL_ID, "invalid ChannelID");
    size_t slot = MAX_FILTERS;
    for (size_t i = 0u; i < MAX_FILTERS; ++i) if (!ch->filters[i].active) { slot = i; break; }
    if (slot == MAX_FILTERS) return fail_unlock(ERR_FAILED, "no free filter slots");
    MsgFilter *fl = &ch->filters[slot];
    memset(fl, 0, sizeof(*fl)); fl->active = 1; fl->id = g_next_filter_id++; fl->type = FilterType;
    fl->mask_id = pMaskMsg->DataSize >= 4u ? read_be32(pMaskMsg->Data) : 0u;
    fl->pattern_id = pPatternMsg->DataSize >= 4u ? read_be32(pPatternMsg->Data) : 0u;
    if (FilterType == FILTER_FLOW_CONTROL) {
        if (pFlowControlMsg->DataSize < 4u) { fl->active = 0; return fail_unlock(ERR_INVALID_MSG, "bad FC size"); }
        fl->fc_tx_id = read_be32(pFlowControlMsg->Data);
        fl->is_ext = ((pPatternMsg->TxFlags | pFlowControlMsg->TxFlags) & FLAG_CAN_29BIT_ID) != 0u;
    } else fl->is_ext = (pPatternMsg->TxFlags & FLAG_CAN_29BIT_ID) != 0u;
    *pFilterID = fl->id; unlock_state(); return STATUS_NOERROR;
}
long PT_API PassThruStopMsgFilter(uint32_t ChannelID, uint32_t FilterID) {
    lock_state();
    Channel *ch = find_ch(ChannelID);
    if (!ch) return fail_unlock(ERR_INVALID_CHANNEL_ID, "invalid ChannelID");
    for (size_t i = 0u; i < MAX_FILTERS; ++i)
        if (ch->filters[i].active && ch->filters[i].id == FilterID) { memset(&ch->filters[i], 0, sizeof(ch->filters[i])); unlock_state(); return STATUS_NOERROR; }
    return fail_unlock(ERR_INVALID_FILTER_ID, "invalid FilterID");
}
static long ioctl_read_vbatt(uint32_t target_id, void *pOutput) {
    if (!pOutput) return fail_msg(ERR_NULL_PARAMETER, "pOutput is NULL for READ_VBATT");
    Device *dev = find_dev(target_id);
    if (!dev) { Channel *ch = find_ch(target_id); if (ch) dev = find_dev(ch->device_id); }
    if (!dev || dev->sock == INVALID_SOCK) return fail_msg(ERR_DEVICE_NOT_CONNECTED, "device not connected");
    static const char kCmd[] = "{\"type\":\"vbat_read\"}\n";
    if (!sock_send_all(dev->sock, kCmd, sizeof(kCmd) - 1u)) return fail_msg(ERR_DEVICE_NOT_CONNECTED, "vbat_read send failed");
    uint64_t deadline = now_ms_64() + 2000u; char line[LINE_BUF_CAP], mtype[32]; double voltage = 0.0;
    while (sock_recv_line(dev->sock, &dev->reader, line, sizeof(line), deadline) > 0)
        if (json_str(line, "type", mtype, sizeof(mtype)) && !strcmp(mtype, "vbat") && json_double(line, "voltage", &voltage))
            { *(uint32_t *)pOutput = (uint32_t)((voltage < 0.0 ? 0.0 : voltage) * 1000.0 + 0.5); return STATUS_NOERROR; }
    return fail_msg(ERR_DEVICE_NOT_CONNECTED, "timeout waiting for vbat");
}
static long ioctl_config(Channel *ch, uint32_t ioctl_id, void *pInput) {
    SCONFIG_LIST *list = (SCONFIG_LIST *)pInput;
    if (!list || (list->NumOfParams && !list->ConfigPtr)) return fail_msg(ERR_NULL_PARAMETER, "NULL in config IOCTL");
    for (uint32_t i = 0u; i < list->NumOfParams; ++i) {
        SCONFIG *item = &list->ConfigPtr[i]; uint32_t *slot = NULL;
        switch (item->Parameter) {
            case CFG_DATA_RATE: slot = &ch->baud; break;
            case CFG_LOOPBACK: slot = &ch->cfg_loopback; break;
            case CFG_P1_MAX: slot = &ch->cfg_p1_max; break;
            case CFG_P3_MIN: slot = &ch->cfg_p3_min; break;
            case CFG_P4_MIN: slot = &ch->cfg_p4_min; break;
            default: return fail_msg(ERR_INVALID_IOCTL_VALUE, "unsupported SCONFIG parameter");
        }
        if (ioctl_id == IOCTL_GET_CONFIG) item->Value = *slot; else *slot = item->Value;
    }
    return STATUS_NOERROR;
}
long PT_API PassThruIoctl(uint32_t ChannelID, uint32_t IoctlID, void *pInput, void *pOutput) {
    lock_state();
    if (IoctlID == IOCTL_READ_VBATT) { long st = ioctl_read_vbatt(ChannelID, pOutput); unlock_state(); return st; }
    Channel *ch = find_ch(ChannelID);
    if (!ch) return fail_unlock(ERR_INVALID_CHANNEL_ID, "invalid ChannelID for IOCTL");
    long st = STATUS_NOERROR;
    switch (IoctlID) {
        case IOCTL_GET_CONFIG: case IOCTL_SET_CONFIG: st = ioctl_config(ch, IoctlID, pInput); break;
        case IOCTL_CLEAR_RX_BUFFER:
            ch->can_head = ch->can_count = ch->kline_head = ch->kline_count = 0u;
            for (size_t i = 0u; i < MAX_FILTERS; ++i) ch->filters[i].rx_expected = ch->filters[i].rx_len = 0u;
            break;
        case IOCTL_CLEAR_TX_BUFFER: case IOCTL_CLEAR_PERIODIC_MSGS: case IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE: break;
        case IOCTL_CLEAR_MSG_FILTERS: memset(ch->filters, 0, sizeof(ch->filters)); break;
        case IOCTL_FIVE_BAUD_INIT: {
            SBYTE_ARRAY *o = (SBYTE_ARRAY *)pOutput;
            if (!o || !o->BytePtr) { st = fail_msg(ERR_NULL_PARAMETER, "NULL FIVE_BAUD_INIT"); break; }
            static const uint8_t kKey[2] = {0x08u, 0x08u};
            uint32_t cp = o->NumOfBytes < 2u ? o->NumOfBytes : 2u;
            memcpy(o->BytePtr, kKey, cp); o->NumOfBytes = cp; break;
        }
        case IOCTL_FAST_INIT: {
            const PASSTHRU_MSG *in_m = (const PASSTHRU_MSG *)pInput; PASSTHRU_MSG *out_m = (PASSTHRU_MSG *)pOutput;
            if (!in_m || !out_m) { st = fail_msg(ERR_NULL_PARAMETER, "NULL FAST_INIT"); break; }
            memset(out_m, 0, sizeof(*out_m)); out_m->ProtocolID = ch->proto; out_m->Timestamp = now_us_32();
            if (in_m->DataSize >= 4u && in_m->Data[0] == 0x81u && in_m->Data[3] == 0x81u) {
                out_m->Data[0] = 0x83u; out_m->Data[1] = in_m->Data[2]; out_m->Data[2] = in_m->Data[1];
                out_m->Data[3] = 0xC1u; out_m->Data[4] = 0xE9u; out_m->Data[5] = 0x8Fu; out_m->DataSize = 6u;
            } else {
                uint32_t n = in_m->DataSize <= MAX_J2534_DATA_LEN ? in_m->DataSize : MAX_J2534_DATA_LEN;
                if (n) memcpy(out_m->Data, in_m->Data, n);
                out_m->DataSize = n;
            }
            out_m->ExtraDataIndex = out_m->DataSize; break;
        }
        default: st = fail_msg(ERR_INVALID_IOCTL_ID, "unsupported IOCTL ID"); break;
    }
    unlock_state(); return st;
}
long PT_API PassThruGetLastError(char *pErrorDescription) {
    if (!pErrorDescription) return ERR_NULL_PARAMETER;
    lock_state();
    size_t n = strlen(g_last_error); if (n >= LAST_ERR_CAP) n = LAST_ERR_CAP - 1u;
    memcpy(pErrorDescription, g_last_error, n); pErrorDescription[n] = '\0';
    unlock_state(); return STATUS_NOERROR;
}
