/* gilla-servers - list GILLA (com.playgilla.gilla) Photon rooms with N players.
 *
 * what it does:
 *   1. pulls the Photon Fusion app id (and build stamp) out of the game's APK
 *      (resources.assets holds the PhotonAppSettings strings) - or takes
 *      --appid / gilla-servers.cfg to skip the scan;
 *   2. connects to the Photon Name Server (TCP, Photon Realtime Core v6 wire),
 *      authenticates with the game's app id + app version (build code), hops
 *      to the region master (default usw);
 *   3. asks for lobby statistics (op 221) to discover the live lobby names,
 *      joins each lobby, collects the room list (event 230) and prints the
 *      rooms that have exactly --count players online (default 1).
 *
 * wire crib: pyPhotonRealtime (Michael-K-Stein) + GillaOnline.cs from
 * Tdiz-1/Gilla-Project-Open-Source. behaviour crib: Gilla's own GillaOnline
 * counting client (a bare LoadBalancingClient, anonymous, no auth ticket).
 *
 * no crypto on the wire (the game runs encryptionMode 0); fail closed on
 * anything unexpected. risk line: a future server-side enforcement of payload
 * encryption would make every op fail - the tool says so instead of guessing.
 */

#define _CRT_SECURE_NO_WARNINGS
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>
#include <stdarg.h>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#ifdef _MSC_VER
#pragma comment(lib, "ws2_32.lib")
#endif
typedef SOCKET sock_t;
#define SOCK_BAD INVALID_SOCKET
static int net_init(void) { WSADATA w; return WSAStartup(MAKEWORD(2,2), &w); }
static void net_done(void) { WSACleanup(); }
static int sk_send_all(sock_t s, const unsigned char *p, int n) {
    while (n > 0) { int r = send(s, (const char *)p, n, 0); if (r <= 0) return -1; p += r; n -= r; } return 0;
}
static int sk_recv_some(sock_t s, unsigned char *p, int n) { return recv(s, (char *)p, n, 0); }
static void sk_close(sock_t s) { closesocket(s); }
static int sk_timed(sock_t s, int ms) {
    fd_set r; struct timeval tv; FD_ZERO(&r); FD_SET(s, &r);
    tv.tv_sec = ms / 1000; tv.tv_usec = (ms % 1000) * 1000;
    return select(0, &r, NULL, NULL, &tv) > 0;
}
#else
#include <sys/socket.h>
#include <netdb.h>
#include <unistd.h>
#include <sys/select.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/time.h>
#include <errno.h>
typedef int sock_t;
#define SOCK_BAD (-1)
static int net_init(void) { return 0; }
static void net_done(void) {}
static int sk_send_all(sock_t s, const unsigned char *p, int n) {
    while (n > 0) { ssize_t r = send(s, p, n, 0); if (r <= 0) return -1; p += r; n -= r; } return 0;
}
static int sk_recv_some(sock_t s, unsigned char *p, int n) { return (int)recv(s, p, n, 0); }
static void sk_close(sock_t s) { close(s); }
static int sk_timed(sock_t s, int ms) {
    fd_set r; struct timeval tv; FD_ZERO(&r); FD_SET(s, &r);
    tv.tv_sec = ms / 1000; tv.tv_usec = (ms % 1000) * 1000;
    return select(s + 1, &r, NULL, NULL, &tv) > 0;
}
#endif

/* every console line also lands in gilla-servers.log next to the exe, so a
   double-click run that closes instantly still leaves the whole story. */
static FILE *g_log;
static int xprintf(const char *fmt, ...) {
    va_list ap; va_start(ap, fmt);
    int r = vprintf(fmt, ap);
    va_end(ap);
    fflush(stdout);
    if (g_log) { va_start(ap, fmt); vfprintf(g_log, fmt, ap); va_end(ap); fflush(g_log); }
    return r;
}
static int xfprintf(FILE *s, const char *fmt, ...) {
    va_list ap; va_start(ap, fmt);
    int r = vfprintf(s, fmt, ap);
    va_end(ap);
    if (g_log) { va_start(ap, fmt); vfprintf(g_log, fmt, ap); va_end(ap); fflush(g_log); }
    return r;
}
#define printf xprintf
#define fprintf xfprintf

static void log_open(void) {
    char path[1024] = "gilla-servers.log";
#ifdef _WIN32
    char mod[1024];
    if (GetModuleFileNameA(NULL, mod, sizeof mod)) {
        char *slash = strrchr(mod, '\\');
        if (slash) { *slash = 0; snprintf(path, sizeof path, "%s\\gilla-servers.log", mod); }
    }
#endif
    g_log = fopen(path, "ab");
    if (g_log) {
        time_t t = time(NULL);
        struct tm *tmv = localtime(&t);
        char stamp[128];
        int n = snprintf(stamp, sizeof stamp, "\n==== gilla-servers %04d-%02d-%02d %02d:%02d:%02d ====\n",
                         tmv->tm_year + 1900, tmv->tm_mon + 1, tmv->tm_mday,
                         tmv->tm_hour, tmv->tm_min, tmv->tm_sec);
        if (n > 0) fwrite(stamp, 1, (size_t)n, g_log);
        fflush(g_log);
    }
}

static uint64_t now_ms(void) {
#ifdef _WIN32
    return (uint64_t)GetTickCount64();
#else
    struct timeval tv; gettimeofday(&tv, NULL);
    return (uint64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
#endif
}

/* ------------------------------------------------------------------ */
/* byte buffer                                                         */
/* ------------------------------------------------------------------ */
typedef struct { unsigned char *p; int n, cap; } buf_t;
static void buf_put(buf_t *b, const void *p, int n) {
    if (b->n + n > b->cap) {
        while (b->cap < b->n + n) b->cap = b->cap ? b->cap * 2 : 256;
        b->p = (unsigned char *)realloc(b->p, b->cap);
        if (!b->p) { fprintf(stderr, "oom\n"); exit(2); }
    }
    memcpy(b->p + b->n, p, n); b->n += n;
}
static void buf_u8(buf_t *b, unsigned v) { unsigned char c = (unsigned char)v; buf_put(b, &c, 1); }
static void buf_free(buf_t *b) { free(b->p); b->p = NULL; b->n = b->cap = 0; }

/* little-endian put/get (GpBinaryV18 body ints are LE) */
static unsigned get_le16(const unsigned char *p) { return p[0] | ((unsigned)p[1] << 8); }
static uint32_t get_le32(const unsigned char *p) { return p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24); }
static void put_be16(unsigned char *p, unsigned v) { p[0] = (v >> 8) & 0xFF; p[1] = v & 0xFF; }
static void put_be32(unsigned char *p, uint32_t v) { p[0] = (v >> 24) & 0xFF; p[1] = (v >> 16) & 0xFF; p[2] = (v >> 8) & 0xFF; p[3] = v & 0xFF; }
static uint32_t get_be32(const unsigned char *p) { return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3]; }

/* ------------------------------------------------------------------ */
/* inflate (deflate raw/zlib) - tinf-style, bounded, fail closed       */
/* ------------------------------------------------------------------ */
typedef struct {
    const unsigned char *src; int srclen, pos;
    unsigned bitbuf; int bitcnt;
} inf_t;
static int inf_bits(inf_t *f, int n) {
    while (f->bitcnt < n) {
        if (f->pos >= f->srclen) return -1;
        f->bitbuf |= (unsigned)f->src[f->pos++] << f->bitcnt;
        f->bitcnt += 8;
    }
    int v = (int)(f->bitbuf & ((1u << n) - 1));
    f->bitbuf >>= n; f->bitcnt -= n;
    return v;
}
typedef struct { unsigned char *t; int n; } dist_t; /* flat code->symbol + lengths */
typedef struct { unsigned short counts[16]; unsigned short symbols[288]; } huf_t;
static int huf_build(huf_t *h, const unsigned char *lengths, int n) {
    unsigned short offs[16]; int i, max = 0;
    memset(h->counts, 0, sizeof h->counts);
    for (i = 0; i < n; i++) { h->counts[lengths[i]]++; if (lengths[i]) max = lengths[i] > max ? lengths[i] : max; }
    if (h->counts[0] == n) return 0;
    offs[1] = 0;
    for (i = 1; i < 15; i++) offs[i + 1] = offs[i] + h->counts[i];
    for (i = 0; i < n; i++) if (lengths[i]) h->symbols[offs[lengths[i]]++] = (unsigned short)i;
    return max;
}
static int huf_dec(inf_t *f, huf_t *h) {
    int code = 0, first = 0, index = 0, i;
    for (i = 1; i <= 15; i++) {
        int b = inf_bits(f, 1); if (b < 0) return -1;
        code |= b;
        int count = h->counts[i];
        if (code - first < count) return h->symbols[index + (code - first)];
        index += count; first = (first + count) << 1; code <<= 1;
    }
    return -1;
}
static const unsigned short LEN_BASE[29] = { 3,4,5,6,7,8,9,10,11,13,15,17,19,23,27,31,35,43,51,59,67,83,99,115,131,163,195,227,258 };
static const unsigned char LEN_EXTRA[29] = { 0,0,0,0,0,0,0,0,1,1,1,1,2,2,2,2,3,3,3,3,4,4,4,4,5,5,5,5,0 };
static const unsigned short DIST_BASE[30] = { 1,2,3,4,5,7,9,13,17,25,33,49,65,97,129,193,257,385,513,769,1025,1537,2049,3073,4097,6145,8193,12289,16385,24577 };
static const unsigned char DIST_EXTRA[30] = { 0,0,0,0,1,1,2,2,3,3,4,4,5,5,6,6,7,7,8,8,9,9,10,10,11,11,12,12,13,13 };
static int inflate_block(inf_t *f, buf_t *out, huf_t *lit, huf_t *dist) {
    for (;;) {
        int s = huf_dec(f, lit); if (s < 0) return -1;
        if (s < 256) { buf_u8(out, s); continue; }
        if (s == 256) return 0;
        s -= 257; if (s > 28) return -1;
        int len = LEN_BASE[s] + (LEN_EXTRA[s] ? inf_bits(f, LEN_EXTRA[s]) : 0);
        int d = huf_dec(f, dist); if (d < 0 || d > 29) return -1;
        int distv = DIST_BASE[d] + (DIST_EXTRA[d] ? inf_bits(f, DIST_EXTRA[d]) : 0);
        if (distv <= 0 || distv > out->n) return -1;
        while (len--) { unsigned char c = out->p[out->n - distv]; buf_put(out, &c, 1); }
    }
}
static int zinflate(const unsigned char *src, int srclen, buf_t *out) {
    inf_t f; memset(&f, 0, sizeof f); f.src = src; f.srclen = srclen;
    for (;;) {
        int final = inf_bits(&f, 1); if (final < 0) return -1;
        int type = inf_bits(&f, 2); if (type < 0) return -1;
        if (type == 0) {
            f.bitbuf = 0; f.bitcnt = 0;
            if (f.pos + 4 > f.srclen) return -1;
            unsigned len = get_le16(f.src + f.pos); f.pos += 4;
            if (f.pos + (int)len > f.srclen) return -1;
            buf_put(out, f.src + f.pos, len); f.pos += len;
        } else if (type == 1) {
            unsigned char lengths[320]; int i;
            for (i = 0; i < 144; i++) lengths[i] = 8;
            for (; i < 256; i++) lengths[i] = 9;
            for (; i < 280; i++) lengths[i] = 7;
            for (; i < 288; i++) lengths[i] = 8;
            for (i = 0; i < 32; i++) lengths[288 + i] = 5;
            huf_t lit, dist; huf_build(&lit, lengths, 288); huf_build(&dist, lengths + 288, 32);
            if (inflate_block(&f, out, &lit, &dist)) return -1;
        } else if (type == 2) {
            int hlit = inf_bits(&f, 5) + 257, hdist = inf_bits(&f, 5) + 1, hclen = inf_bits(&f, 4) + 4;
            static const unsigned ord[19] = { 16,17,18,0,8,7,9,6,10,5,11,4,12,3,13,2,14,1,15 };
            unsigned char clen[19], lengths[320];
            memset(clen, 0, sizeof clen);
            for (int i = 0; i < hclen; i++) { int v = inf_bits(&f, 3); if (v < 0) return -1; clen[ord[i]] = (unsigned char)v; }
            huf_t ch; huf_build(&ch, clen, 19);
            int i = 0;
            while (i < hlit + hdist) {
                int s = huf_dec(&f, &ch); if (s < 0) return -1;
                if (s < 16) lengths[i++] = (unsigned char)s;
                else {
                    int rep = 0, val = 0;
                    if (s == 16) { if (i == 0) return -1; val = lengths[i - 1]; rep = 3 + inf_bits(&f, 2); }
                    else if (s == 17) rep = 3 + inf_bits(&f, 3);
                    else rep = 11 + inf_bits(&f, 7);
                    if (i + rep > hlit + hdist) return -1;
                    while (rep--) lengths[i++] = (unsigned char)val;
                }
            }
            huf_t lit, dist; huf_build(&lit, lengths, hlit); huf_build(&dist, lengths + hlit, hdist);
            if (inflate_block(&f, out, &lit, &dist)) return -1;
        } else return -1;
        if (final) return 0;
    }
}

/* ------------------------------------------------------------------ */
/* zip reader - central directory walk (real APKs can hide sizes in     */
/* local headers behind data descriptors; the CD always tells the truth)*/
/* ------------------------------------------------------------------ */
typedef struct { const unsigned char *base; size_t size; } zip_t;

static int zip_cdir(zip_t *z, size_t *cd_off, unsigned *count) {
    if (z->size < 22) return -1;
    size_t lo = z->size > 66000 ? z->size - 66000 : 0;
    for (size_t i = z->size - 22; i >= lo; i--) {
        if (get_le32(z->base + i) == 0x06054b50u) {
            unsigned n = get_le16(z->base + i + 10);
            unsigned off = get_le32(z->base + i + 16);
            if (n == 0xFFFF || off == 0xFFFFFFFFu) {
                /* zip64: locator sits just before the eocd */
                if (i >= 20 && get_le32(z->base + i - 20) == 0x07064b50u) {
                    uint64_t o64 = (uint64_t)get_le32(z->base + i - 20 + 8) |
                                   ((uint64_t)get_le32(z->base + i - 20 + 12) << 32);
                    if (o64 + 56 <= z->size && get_le32(z->base + o64) == 0x06064b50u) {
                        uint64_t n64 = (uint64_t)get_le32(z->base + o64 + 32) |
                                       ((uint64_t)get_le32(z->base + o64 + 36) << 32);
                        uint64_t c64 = (uint64_t)get_le32(z->base + o64 + 48) |
                                       ((uint64_t)get_le32(z->base + o64 + 52) << 32);
                        *cd_off = (size_t)c64;
                        *count = (unsigned)(n64 > 0xFFFF ? 0xFFFF : n64);
                        return 0;
                    }
                }
                return -1;
            }
            *cd_off = off;
            *count = n;
            return 0;
        }
    }
    return -1;
}

/* cd entry i: outputs name + raw fields */
static int zip_cd_entry(zip_t *z, size_t cd_off, unsigned count, unsigned idx,
                        const char **name, unsigned *nlen, unsigned *flags,
                        unsigned *method, unsigned *csize, unsigned *usize, unsigned *local_off) {
    if (idx >= count) return -1;
    size_t o = cd_off;
    for (unsigned i = 0; i <= idx; i++) {
        if (o + 46 > z->size || get_le32(z->base + o) != 0x02014b50u) return -1;
        unsigned nl = get_le16(z->base + o + 28);
        unsigned el = get_le16(z->base + o + 30);
        unsigned cl = get_le16(z->base + o + 32);
        if (o + 46 + nl + el + cl > z->size) return -1;
        if (i == idx) {
            *name = (const char *)(z->base + o + 46);
            *nlen = nl;
            *flags = get_le16(z->base + o + 8);
            *method = get_le16(z->base + o + 10);
            *csize = get_le32(z->base + o + 20);
            *usize = get_le32(z->base + o + 24);
            *local_off = get_le32(z->base + o + 42);
            /* zip64 extra: 0x0001 with 8-byte replacements in field order */
            if (*csize == 0xFFFFFFFFu || *usize == 0xFFFFFFFFu || *local_off == 0xFFFFFFFFu) {
                size_t e = o + 46 + nl;
                size_t eend = e + el;
                while (e + 4 <= eend) {
                    unsigned id = get_le16(z->base + e), sz = get_le16(z->base + e + 2);
                    if (e + 4 + sz > eend) break;
                    if (id == 0x0001) {
                        size_t p = e + 4;
                        if (*usize == 0xFFFFFFFFu && p + 8 <= eend) {
                            *usize = (unsigned)get_le32(z->base + p); p += 8;
                        }
                        if (*csize == 0xFFFFFFFFu && p + 8 <= eend) {
                            *csize = (unsigned)get_le32(z->base + p); p += 8;
                        }
                        if (*local_off == 0xFFFFFFFFu && p + 8 <= eend) {
                            *local_off = (unsigned)get_le32(z->base + p); p += 8;
                        }
                    }
                    e += 4 + sz;
                }
            }
            return 0;
        }
        o += 46 + nl + el + cl;
    }
    return -1;
}

/* compressed bytes of entry i (via its local header for the data start) */
static int zip_cd_data(zip_t *z, size_t cd_off, unsigned count, unsigned idx,
                       const unsigned char **data, unsigned *csize, unsigned *method) {
    const char *name; unsigned nlen, flags, usize, loff;
    if (zip_cd_entry(z, cd_off, count, idx, &name, &nlen, &flags, method, csize, &usize, &loff)) return -1;
    (void)name; (void)nlen; (void)flags; (void)usize;
    if ((size_t)loff + 30 > z->size || get_le32(z->base + loff) != 0x04034b50u) return -1;
    unsigned lnl = get_le16(z->base + loff + 26), lel = get_le16(z->base + loff + 28);
    size_t d = (size_t)loff + 30 + lnl + lel;
    if (d + *csize > z->size) return -1;
    *data = z->base + d;
    return 0;
}

static int zip_find(zip_t *z, const char *name, const unsigned char **data, size_t *dlen, int *method) {
    size_t cd_off; unsigned count, nlen, flags, usize, loff, cs, m;
    const char *nm;
    if (zip_cdir(z, &cd_off, &count)) return -1;
    for (unsigned i = 0; i < count; i++) {
        if (zip_cd_entry(z, cd_off, count, i, &nm, &nlen, &flags, &m, &cs, &usize, &loff)) return -1;
        if ((unsigned)strlen(name) == nlen && memcmp(nm, name, nlen) == 0) {
            const unsigned char *p;
            if (zip_cd_data(z, cd_off, count, i, &p, &cs, &m)) return -1;
            *data = p; *dlen = cs; *method = (int)m;
            return 0;
        }
    }
    return -1;
}
static int zip_read_file(zip_t *z, const char *name, buf_t *out) {
    const unsigned char *p; size_t n; int meth;
    if (zip_find(z, name, &p, &n, &meth)) return -1;
    if (meth == 0) { buf_put(out, p, (int)n); return 0; }
    if (meth == 8) return zinflate(p, (int)n, out);
    return -1;
}

/* ------------------------------------------------------------------ */
/* guid scan over resources.assets                                     */
/* ------------------------------------------------------------------ */
static const char *find_bytes(const unsigned char *h, size_t hn, const char *n, size_t nn) {
    if (nn > hn) return NULL;
    for (size_t i = 0; i + nn <= hn; i++) if (!memcmp(h + i, n, nn)) return (const char *)h + i;
    return NULL;
}
#define memmem(h, hn, n, nn) find_bytes((const unsigned char *)(h), (hn), (n), (nn))

/* strings near playfab/settings anchors: the TitleId value sits right there.
   every found string is DUMPED to the log so the real id is visible even
   when probing cannot try it. skip meta-anchors in global-metadata blobs -
   those are class names, not settings. */
static int str_ok(int c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
           c == '-' || c == '_' || c == '.';
}
/* dump strings near gilla-specific anchors: SignInUrls/AzureUrl literals cluster there */
static void dump_near(const unsigned char *p, int n, const char *fname) {
    static const char *anchors[] = { "Gilla.Cloud", "SignInUrls", "AzureUrl", "playgilla", "gillavr", "AskSignIn", NULL };
    for (int a = 0; anchors[a]; a++) {
        const char *hay = (const char *)p;
        long base = 0;
        int hits = 0;
        for (;;) {
            const char *hit = find_bytes((const unsigned char *)hay + base, (size_t)(n - base), anchors[a], strlen(anchors[a]));
            if (!hit || hits > 4) break;
            long aoff = (long)(hit - (const char *)p);
            base = aoff + 1; hits++;
            long lo = aoff - 8192 > 0 ? aoff - 8192 : 0;
            long hi = aoff + 8192 < n ? aoff + 8192 : n;
            printf("cluster near %s @%ld in %s:\n", anchors[a], aoff, fname ? fname : "?");
            int shown = 0;
            for (long i = lo; i < hi && shown < 120; ) {
                long j = i;
                while (j < hi && p[j] >= 32 && p[j] < 127) j++;
                int len = (int)(j - i);
                if (len >= 6 && len <= 250) {
                    printf("  lit: %.*s\n", len, (const char *)p + i);
                    shown++;
                }
                i = j + 1;
            }
            if (shown >= 120) printf("  lit: ... (more not shown)\n");
        }
    }
}

static void scan_titles_near(const unsigned char *p, int n, const char *fname,
                             char out[][44], int *nout, int max) {
    static const char *anchors[] = { "playfabapi", "TitleId", "PlayFabSharedSettings", "PlayFabId", NULL };
    int is_meta = fname && strstr(fname, "global-metadata") != NULL;
    for (int a = 0; anchors[a]; a++) {
        if (is_meta && a > 0) continue;   /* class-name noise lives in metadata */
        const char *hay = (const char *)p;
        long base = 0;
        for (;;) {
            const char *hit = find_bytes((const unsigned char *)hay + base, (size_t)(n - base), anchors[a], strlen(anchors[a]));
            if (!hit) break;
            long aoff = (long)(hit - (const char *)p);
            base = aoff + 1;
            if (aoff < 0) break;
            long lo = aoff - 4096 > 0 ? aoff - 4096 : 0;
            long hi = aoff + 4096 < n ? aoff + 4096 : n;
            printf("str near %s @%ld in %s:\n", anchors[a], aoff, fname ? fname : "?");
            int shown = 0;
            for (long i = lo; i < hi && shown < 60; ) {
                long j = i;
                while (j < hi && str_ok(p[j])) j++;
                int len = (int)(j - i);
                if (len >= 4 && len <= 40) {
                    printf("  str: %.*s\n", len, (const char *)p + i);
                    shown++;
                    if (*nout < max) {
                        int dup = 0;
                        for (int k = 0; k < *nout; k++)
                            if ((int)strlen(out[k]) == len && !memcmp(out[k], p + i, (size_t)len)) dup = 1;
                        if (!dup && len < 44) {
                            memcpy(out[*nout], p + i, (size_t)len); out[*nout][len] = 0; (*nout)++;
                        }
                    }
                }
                i = j + 1;
            }
            if (shown >= 60) printf("  str: ... (more not shown)\n");
        }
    }
}


static void sleep_ms(int ms) {
#ifdef _WIN32
    Sleep((DWORD)ms);
#else
    struct timespec ts; ts.tv_sec = ms / 1000; ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    nanosleep(&ts, NULL);
#endif
}

/* alnum id-candidates near playfab hints (playfab title ids) */
static void scan_titles(const unsigned char *p, int n, char out[][40], int *nout, int max, int need_marker) {
    if (need_marker && !find_bytes(p, (size_t)n, "TitleId", 7) && !find_bytes(p, (size_t)n, "layFab", 6) &&
        !find_bytes(p, (size_t)n, "layfab", 6) && !find_bytes(p, (size_t)n, "layfabapi", 9)) return;
    for (int i = 0; i < n && *nout < max; i++) {
        int j = i;
        while (j < n && ((p[j] >= 'a' && p[j] <= 'z') || (p[j] >= 'A' && p[j] <= 'Z') || (p[j] >= '0' && p[j] <= '9'))) j++;
        int len = j - i;
        if (len >= 6 && len <= 32) {
            {
                int dup = 0;
                for (int k = 0; k < *nout; k++) if ((int)strlen(out[k]) == len && !memcmp(out[k], p + i, (size_t)len)) dup = 1;
                if (!dup) { memcpy(out[*nout], p + i, (size_t)len); out[*nout][len] = 0; (*nout)++; }
            }
        }
        i = j;
    }
}


static int is_hex(char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'); }
static int guid_shape(const char *s) {
    /* 8-4-4-4-12 hex with dashes */
    static const int lens[5] = { 8,4,4,4,12 };
    int i = 0, k;
    for (k = 0; k < 5; k++) {
        for (int j = 0; j < lens[k]; j++, i++) if (!is_hex(s[i])) return 0;
        if (k < 4) { if (s[i] != '-') return 0; i++; }
    }
    return i;
}
#define MAX_GUID 48
/* accumulates into out[*found_io], dedup against everything already there */
static void scan_guids(const unsigned char *p, int n, char out[][40], int max, int *found_io) {
    int found = *found_io;
    for (int i = 0; i + 36 <= n && found < max; i++) {
        if (is_hex((char)p[i]) && guid_shape((const char *)p + i) == 36) {
            int dup = 0;
            for (int k = 0; k < found; k++) if (!strncmp(out[k], (const char *)p + i, 36)) { dup = 1; break; }
            if (!dup) { memcpy(out[found], p + i, 36); out[found][36] = 0; found++; }
            i += 35;
        }
    }
    *found_io = found;
}

/* ------------------------------------------------------------------ */
/* GpBinaryV18 values                                                  */
/* ------------------------------------------------------------------ */
enum {
    T_NIL = 0, T_BOOL, T_BYTE, T_SHORT, T_FLOAT, T_DOUBLE, T_STR, T_NULL,
    T_INT, T_LONG, T_BYTES, T_TABLE, T_OBJARR, T_I32ARR, T_STRARR
};
typedef struct val val_t;
struct val {
    int t;
    int i32; long long i64; double f; int b;
    unsigned char *bytes; int bn;          /* T_STR (utf8) / T_BYTES */
    val_t *items; int n;                   /* T_TABLE (pairs flat k,v) / arrays */
};
static void val_free(val_t *v) {
    if (!v) return;
    free(v->bytes);
    for (int i = 0; i < v->n; i++) val_free(&v->items[i]);
    free(v->items);
    memset(v, 0, sizeof *v);
}
typedef struct { const unsigned char *p, *end; } rd_t;
static int rd_u8(rd_t *r, int *o) { if (r->p >= r->end) return -1; *o = *r->p++; return 0; }
static int rd_raw(rd_t *r, int n, const unsigned char **o) { if (r->end - r->p < n) return -1; *o = r->p; r->p += n; return 0; }
static uint32_t rd_cuint(rd_t *r) {
    uint32_t v = 0; int sh = 0, b;
    while (r->p < r->end) {
        b = *r->p++; v |= (uint32_t)(b & 0x7F) << sh;
        if (!(b & 0x80)) return v;
        sh += 7; if (sh > 28) break;
    }
    return 0xFFFFFFFFu; /* caller checks bounds separately via p<=end */
}
static long long unzig(unsigned long long z, int bits) { (void)bits; return (long long)(z >> 1) ^ -(long long)(z & 1); }

static int rd_value(rd_t *r, val_t *o);
static int rd_value_code(rd_t *r, int code, val_t *o);

static int rd_table(rd_t *r, val_t *o) {
    /* hashtable 21: count + (key value)* with own type codes; dictionary 20:
       key_code + value_code header + entries. both land in T_TABLE k,v flat. */
    o->t = T_TABLE; o->n = 0; o->items = NULL;
    uint32_t count = rd_cuint(r);
    if (count == 0xFFFFFFFFu || count > 4096) return -1;
    for (uint32_t i = 0; i < count; i++) {
        val_t *g = (val_t *)realloc(o->items, (o->n + 2) * sizeof(val_t));
        if (!g) return -1;
        o->items = g;
        memset(&o->items[o->n], 0, 2 * sizeof(val_t));
        if (rd_value(r, &o->items[o->n])) return -1;
        if (rd_value(r, &o->items[o->n + 1])) return -1;
        o->n += 2;
    }
    return 0;
}
static int rd_dict(rd_t *r, val_t *o) {
    int key_code, val_code;
    if (rd_u8(r, &key_code) || rd_u8(r, &val_code)) return -1;
    if (val_code == 20) { int a, b; if (rd_u8(r, &a) || rd_u8(r, &b)) return -1; }      /* nested dict header */
    else if (val_code == 23) { int c; do { if (rd_u8(r, &c)) return -1; } while (c == 23); if (c == 20) { int a, b; if (rd_u8(r, &a) || rd_u8(r, &b)) return -1; } }
    o->t = T_TABLE; o->n = 0; o->items = NULL;
    uint32_t count = rd_cuint(r);
    if (count == 0xFFFFFFFFu || count > 4096) return -1;
    for (uint32_t i = 0; i < count; i++) {
        val_t *g = (val_t *)realloc(o->items, (o->n + 2) * sizeof(val_t));
        if (!g) return -1;
        o->items = g;
        memset(&o->items[o->n], 0, 2 * sizeof(val_t));
        /* entries carry their own code only when the header declares
           Unknown(0)/Array(0x40); otherwise the declared code applies
           and the body follows bare (C++ SDK repeats arrays though -
           Array is in the re-read set, so that settles it). */
        if (key_code == 0 || key_code == 0x40) { if (rd_value(r, &o->items[o->n])) return -1; }
        else { if (rd_value_code(r, key_code, &o->items[o->n])) return -1; }
        if (val_code == 0 || val_code == 0x40) { if (rd_value(r, &o->items[o->n + 1])) return -1; }
        else { if (rd_value_code(r, val_code, &o->items[o->n + 1])) return -1; }
        o->n += 2;
    }
    return 0;
}
static int rd_value(rd_t *r, val_t *o) {
    int code;
    if (rd_u8(r, &code)) return -1;
    return rd_value_code(r, code, o);
}
static int rd_value_code(rd_t *r, int code, val_t *o) {
    memset(o, 0, sizeof *o);
    switch (code) {
    case 0: case 8: o->t = T_NIL; return 0;
    case 27: o->t = T_BOOL; o->b = 0; return 0;
    case 28: o->t = T_BOOL; o->b = 1; return 0;
    case 2: { int v; if (rd_u8(r, &v)) return -1; o->t = T_BOOL; o->b = v; return 0; }
    case 3: { int v; if (rd_u8(r, &v)) return -1; o->t = T_BYTE; o->i32 = v; return 0; }
    case 34: o->t = T_BYTE; o->i32 = 0; return 0;
    case 4: { const unsigned char *p; if (rd_raw(r, 2, &p)) return -1; o->t = T_SHORT; o->i32 = (int)(short)get_le16(p); return 0; }
    case 29: o->t = T_SHORT; o->i32 = 0; return 0;
    case 5: { const unsigned char *p; if (rd_raw(r, 4, &p)) return -1; o->t = T_FLOAT; memcpy(&o->f, p, 4); return 0; }
    case 32: o->t = T_FLOAT; o->f = 0; return 0;
    case 6: { const unsigned char *p; if (rd_raw(r, 8, &p)) return -1; o->t = T_DOUBLE; memcpy(&o->f, p, 8); return 0; }
    case 33: o->t = T_DOUBLE; o->f = 0; return 0;
    case 7: {
        uint32_t n = rd_cuint(r); const unsigned char *p;
        if (n == 0xFFFFFFFFu || rd_raw(r, (int)n, &p)) return -1;
        o->t = T_STR; o->bn = (int)n; o->bytes = (unsigned char *)malloc(n + 1);
        if (!o->bytes) return -1;
        memcpy(o->bytes, p, n); o->bytes[n] = 0; return 0;
    }
    case 9: { uint32_t z = rd_cuint(r); o->t = T_INT; o->i32 = (int)unzig(z, 32); return 0; }
    case 10: { uint32_t z = rd_cuint(r); o->t = T_LONG; o->i64 = unzig(z, 64); return 0; }
    case 11: { int v; if (rd_u8(r, &v)) return -1; o->t = T_INT; o->i32 = v; return 0; }
    case 12: { int v; if (rd_u8(r, &v)) return -1; o->t = T_INT; o->i32 = -v; return 0; }
    case 13: { const unsigned char *p; if (rd_raw(r, 2, &p)) return -1; o->t = T_INT; o->i32 = (int)get_le16(p); return 0; }
    case 14: { const unsigned char *p; if (rd_raw(r, 2, &p)) return -1; o->t = T_INT; o->i32 = -(int)get_le16(p); return 0; }
    case 15: { int v; if (rd_u8(r, &v)) return -1; o->t = T_LONG; o->i64 = v; return 0; }
    case 16: { int v; if (rd_u8(r, &v)) return -1; o->t = T_LONG; o->i64 = -v; return 0; }
    case 17: { const unsigned char *p; if (rd_raw(r, 2, &p)) return -1; o->t = T_LONG; o->i64 = get_le16(p); return 0; }
    case 18: { const unsigned char *p; if (rd_raw(r, 2, &p)) return -1; o->t = T_LONG; o->i64 = -(long long)get_le16(p); return 0; }
    case 30: o->t = T_INT; o->i32 = 0; return 0;
    case 31: o->t = T_LONG; o->i64 = 0; return 0;
    case 20: return rd_dict(r, o);
    case 21: return rd_table(r, o);
    case 23: {
        o->t = T_OBJARR; o->n = 0; o->items = NULL;
        uint32_t count = rd_cuint(r);
        if (count == 0xFFFFFFFFu || count > 4096) return -1;
        o->items = (val_t *)calloc(count, sizeof(val_t));
        if (!o->items) return -1;
        for (uint32_t i = 0; i < count; i++) { if (rd_value(r, &o->items[i])) return -1; o->n++; }
        return 0;
    }
    case 0x43: { /* byte array */
        uint32_t n = rd_cuint(r); const unsigned char *p;
        if (n == 0xFFFFFFFFu || rd_raw(r, (int)n, &p)) return -1;
        o->t = T_BYTES; o->bn = (int)n; o->bytes = (unsigned char *)malloc(n ? n : 1);
        if (!o->bytes) return -1;
        memcpy(o->bytes, p, n); return 0;
    }
    case 0x47: { /* string array */
        o->t = T_STRARR; o->n = 0; o->items = NULL;
        uint32_t count = rd_cuint(r);
        if (count == 0xFFFFFFFFu || count > 4096) return -1;
        o->items = (val_t *)calloc(count, sizeof(val_t));
        if (!o->items) return -1;
        for (uint32_t i = 0; i < count; i++) { if (rd_value(r, &o->items[i])) return -1; o->n++; }
        return 0;
    }
    case 0x49: { /* compressed int array */
        o->t = T_I32ARR; o->n = 0; o->items = NULL;
        uint32_t count = rd_cuint(r);
        if (count == 0xFFFFFFFFu || count > 4096) return -1;
        o->items = (val_t *)calloc(count, sizeof(val_t));
        if (!o->items) return -1;
        for (uint32_t i = 0; i < count; i++) {
            val_t *v = &o->items[i]; memset(v, 0, sizeof *v);
            uint32_t z = rd_cuint(r); v->t = T_INT; v->i32 = (int)unzig(z, 32); o->n++;
        }
        return 0;
    }
    default:
        if (code >= 0x80) { /* custom slim */
            uint32_t n = rd_cuint(r);
            if (n == 0xFFFFFFFFu || r->end - r->p < (int)n) return -1;
            r->p += n; o->t = T_BYTES; return 0;
        }
        if (code & 0x40) { /* other typed arrays: skip via per-element read */
            o->t = T_OBJARR; o->n = 0; o->items = NULL;
            uint32_t count = rd_cuint(r);
            if (count == 0xFFFFFFFFu || count > 4096) return -1;
            o->items = (val_t *)calloc(count, sizeof(val_t));
            if (!o->items) return -1;
            for (uint32_t i = 0; i < count; i++) { if (rd_value(r, &o->items[i])) return -1; o->n++; }
            return 0;
        }
        return -1; /* unknown code: fail closed */
    }
}

/* write side - only what the ops need */
enum { W_BYTE = 3, W_SHORT = 4, W_STR = 7, W_INT = 9, W_BOOLF = 27, W_BOOLT = 28, W_INT1 = 11, W_INT1N = 12, W_BYTEN = 34 };
static void wr_str(buf_t *b, const char *s) {
    int n = (int)strlen(s);
    buf_u8(b, W_STR);
    uint32_t v = (uint32_t)n; while (v >= 0x80) { buf_u8(b, (v & 0x7F) | 0x80); v >>= 7; } buf_u8(b, v);
    buf_put(b, s, n);
}
static void wr_byte(buf_t *b, int v) {
    if (v == 0) buf_u8(b, W_BYTEN);
    else { buf_u8(b, W_BYTE); buf_u8(b, v & 0xFF); }
}
static void wr_bool(buf_t *b, int v) { buf_u8(b, v ? W_BOOLT : W_BOOLF); }
/* raw value replay (token): [code][body...] copied verbatim */
static void wr_raw_value(buf_t *b, const unsigned char *p, int n) { buf_put(b, p, n); }

/* ------------------------------------------------------------------ */
/* message framing (stream): 0xFB len32 chan rel 0xF3 cmd payload      */
/* ------------------------------------------------------------------ */
#define CMD_INIT 0
#define CMD_INITRESP 1
#define CMD_OP 2
#define CMD_OPRESP 3
#define CMD_EVENT 4
#define CMD_DISC 5

static void msg_wrap(buf_t *out, int cmd, const buf_t *payload) {
    int total = 9 + payload->n;
    buf_u8(out, 0xFB);
    unsigned char h[8];
    put_be32(h, (uint32_t)total);
    h[4] = 0; h[5] = 1;       /* channel 0, reliable */
    h[6] = 0xF3; h[7] = (unsigned char)cmd;
    buf_put(out, h, 8);
    buf_put(out, payload->p, payload->n);
}

/* ------------------------------------------------------------------ */
/* realtime client                                                     */
/* ------------------------------------------------------------------ */
typedef struct {
    sock_t s;
    buf_t in;               /* raw stream bytes */
    int in_off;
    int init_done;
    uint64_t last_send;
} conn_t;

static void sk_noblock(sock_t s, int on) {
#ifdef _WIN32
    unsigned long v = on ? 1 : 0;
    ioctlsocket(s, FIONBIO, &v);
#else
    int fl = fcntl(s, F_GETFL, 0);
    if (on) fcntl(s, F_SETFL, fl | O_NONBLOCK);
    else fcntl(s, F_SETFL, fl & ~O_NONBLOCK);
#endif
}

static int conn_connect(conn_t *c, const char *host, const char *port) {
    struct addrinfo hints, *res = NULL, *a;
    memset(&hints, 0, sizeof hints);
    hints.ai_family = AF_UNSPEC; hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(host, port, &hints, &res)) return -1;
    c->s = SOCK_BAD;
    for (a = res; a; a = a->ai_next) {
        sock_t s = socket(a->ai_family, a->ai_socktype, a->ai_protocol);
        if (s == SOCK_BAD) continue;
        struct timeval tv; tv.tv_sec = 8; tv.tv_usec = 0;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&tv, sizeof tv);
        setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&tv, sizeof tv);
        /* non-blocking connect: a dead route must never cost more than 4s */
        sk_noblock(s, 1);
        int cr = connect(s, a->ai_addr, (int)a->ai_addrlen);
        if (cr) {
#ifdef _WIN32
            if (WSAGetLastError() != WSAEWOULDBLOCK) { sk_close(s); continue; }
#else
            if (errno != EINPROGRESS) { sk_close(s); continue; }
#endif
            fd_set w; FD_ZERO(&w); FD_SET(s, &w);
            struct timeval ctv; ctv.tv_sec = 4; ctv.tv_usec = 0;
            int sel = select((int)s + 1, NULL, &w, NULL, &ctv);
            if (sel <= 0) { sk_close(s); continue; }
            int err = 0;
#ifdef _WIN32
            int el = sizeof err;
#else
            socklen_t el = sizeof err;
#endif
            getsockopt(s, SOL_SOCKET, SO_ERROR, (char *)&err, &el);
            if (err) { sk_close(s); continue; }
        }
        sk_noblock(s, 0);
        c->s = s; break;
    }
    freeaddrinfo(res);
    if (c->s == SOCK_BAD) return -1;
    buf_free(&c->in); c->in_off = 0; c->init_done = 0;
    return 0;
}
static void conn_close(conn_t *c) { if (c->s != SOCK_BAD) sk_close(c->s); c->s = SOCK_BAD; buf_free(&c->in); }

static int conn_send_msg(conn_t *c, int cmd, const buf_t *payload) {
    buf_t w = { 0 };
    msg_wrap(&w, cmd, payload);
    int rc = sk_send_all(c->s, w.p, w.n);
    buf_free(&w);
    c->last_send = now_ms();
    return rc;
}
static void conn_keepalive(conn_t *c) {
    unsigned char k[5];
    k[0] = 0xF0;
    put_be32(k + 1, (uint32_t)(now_ms() & 0x7FFFFFFF));
    sk_send_all(c->s, k, 5);
    c->last_send = now_ms();
}

/* returns: 1 = got message (cmd, payload in *out), 0 = timeout, -1 = dead/protocol */
static int conn_next(conn_t *c, int timeout_ms, int *cmd, buf_t *out, uint64_t deadline) {
    for (;;) {
        /* try parse buffered bytes */
        int avail = c->in.n - c->in_off;
        if (avail >= 1) {
            const unsigned char *p = c->in.p + c->in_off;
            if (p[0] == 0xFB) {
                if (avail < 9) { /* need more */ }
                else {
                    uint32_t total = get_be32(p + 1);
                    if (total < 9 || total > 16u * 1024 * 1024u) return -1;
                    if (avail >= (int)total) {
                        if (p[7] != 0xF3) return -1;
                        *cmd = p[8];
                        buf_put(out, p + 9, (int)total - 9);
                        c->in_off += (int)total;
                        return 1;
                    }
                }
            } else if (p[0] == 0xF0) {
                if (avail >= 9) { c->in_off += 9; continue; }
                if (avail >= 5) { /* keepalive request form - consume what we can prove */
                    /* ambiguous 5 vs 9: only safe if the stream ends here; wait for more */
                }
            } else {
                /* lost sync: resync to next 0xFB */
                int i;
                for (i = 1; i < avail; i++) if (p[i] == 0xFB) break;
                c->in_off += i;
                continue;
            }
        }
        if (c->in_off > 0 && c->in_off == c->in.n) { c->in.n = c->in_off = 0; }
        if (deadline && now_ms() >= deadline) return 0;
        if (now_ms() - c->last_send > 2000) conn_keepalive(c);
        int slice = timeout_ms > 200 ? 200 : timeout_ms;
        if (slice <= 0) return 0;
        if (!sk_timed(c->s, slice)) { timeout_ms -= slice; continue; }
        unsigned char tmp[65536];
        int r = sk_recv_some(c->s, tmp, sizeof tmp);
        if (r <= 0) return -1;
        buf_put(&c->in, tmp, r);
    }
}

/* ------------------------------------------------------------------ */
/* ops                                                                 */
/* ------------------------------------------------------------------ */
enum {
    OP_GETGAMELIST = 0xD9, OP_GETREGIONS = 0xDC, OP_LOBBYSTATS = 0xDD,
    OP_JOINLOBBY = 0xE5, OP_LEAVELOBBY = 0xE4,
    OP_AUTH = 0xE6, OP_AUTHONCE = 0xE7
};
enum {
    PK_APPID = 0xE0, PK_APPVERSION = 0xDC, PK_REGION = 0xD2, PK_LOBBYNAME = 0xD5,
    PK_LOBBYTYPE = 0xD4, PK_LOBBYSTATS = 0xD3, PK_TOKEN = 0xDD, PK_ADDRESS = 0xE6,
    PK_CLIENTAUTHTYPE = 0xD9, PK_CLIENTAUTHPARAMS = 0xD8, PK_CLIENTAUTHDATA = 0xD6, PK_USERID = 0xE1,
    PK_PEERCOUNT = 0xE5, PK_GAMECOUNT = 0xE4, PK_GAMELIST = 0xDE,
    PK_MAXPLAYERS = 0xFF, PK_ISOPEN = 0xFD, PK_ISVISIBLE = 0xFE,
    PK_PLAYERCOUNT = 0xFC, PK_REMOVED = 0xFB
};

typedef struct {
    int code, ret;
    char debug[256];
    unsigned char *table; int table_n;   /* raw param table bytes for replay */
} opresp_t;

/* parse an op/event payload into code + raw table + response header */
static int parse_op_payload(const buf_t *pl, int is_resp, int *code, opresp_t *r) {
    rd_t rd = { pl->p, pl->p + pl->n };
    if (rd_u8(&rd, code)) return -1;
    if (is_resp) {
        if (rd.end - rd.p < 2) return -1;
        r->ret = (int)(short)get_le16(rd.p); rd.p += 2;
        val_t dbg;
        if (rd_value(&rd, &dbg)) return -1;
        r->debug[0] = 0;
        if (dbg.t == T_STR && dbg.bytes) { strncpy(r->debug, (char *)dbg.bytes, sizeof r->debug - 1); }
        val_free(&dbg);
    }
    r->table = (unsigned char *)rd.p;
    r->table_n = (int)(rd.end - rd.p);
    return 0;
}

static int table_get(const unsigned char *table, int n, int key, val_t *o) {
    rd_t rd = { table, table + n };
    int count;
    if (rd_u8(&rd, &count)) return -1;
    for (int i = 0; i < count; i++) {
        int k;
        if (rd_u8(&rd, &k)) return -1;
        const unsigned char *vstart = rd.p;
        val_t v;
        if (rd_value(&rd, &v)) return -1;
        if (k == key) {
            *o = v;
            (void)vstart;
            return 0;
        }
        val_free(&v);
    }
    return -1;
}
/* raw value bytes of a param (for token replay) */
static int table_get_raw(const unsigned char *table, int n, int key, unsigned char **out, int *outn) {
    rd_t rd = { table, table + n };
    int count;
    if (rd_u8(&rd, &count)) return -1;
    for (int i = 0; i < count; i++) {
        int k;
        if (rd_u8(&rd, &k)) return -1;
        const unsigned char *vstart = rd.p;
        val_t v;
        if (rd_value(&rd, &v)) return -1;
        val_free(&v);
        if (k == key) {
            *outn = (int)(rd.p - vstart);
            *out = (unsigned char *)malloc(*outn);
            if (!*out) return -1;
            memcpy(*out, vstart, *outn);
            return 0;
        }
    }
    return -1;
}

/* param tables are written with the count first; build then patch */
typedef struct { buf_t b; } tbl_t;
static void tbl_init(tbl_t *t) { t->b.p = NULL; t->b.n = t->b.cap = 0; buf_u8(&t->b, 0); }
static void tbl_add(tbl_t *t, int key) { buf_u8(&t->b, key); t->b.p[0]++; }
static void tbl_done(tbl_t *t, buf_t *op) { buf_put(op, t->b.p, t->b.n); buf_free(&t->b); }

/* ------------------------------------------------------------------ */
/* rooms + lobbies                                                     */
/* ------------------------------------------------------------------ */
typedef struct {
    char name[128];
    int players, maxplayers, is_open, is_visible, removed;
    int li;                 /* owning lobby index */
    char kind[32];
} room_t;
#define MAX_ROOMS 512
static room_t rooms[MAX_ROOMS];
static int nrooms;

static room_t *room_get(const char *name) {
    for (int i = 0; i < nrooms; i++) if (!strcmp(rooms[i].name, name)) return &rooms[i];
    if (nrooms >= MAX_ROOMS) return NULL;
    room_t *r = &rooms[nrooms++];
    memset(r, 0, sizeof *r);
    strncpy(r->name, name, sizeof r->name - 1);
    r->is_open = r->is_visible = 1;
    return r;
}

/* game list entries: hashtable roomname -> props */
static void on_game_list(const unsigned char *table, int n, int full, int li) {
    val_t gl;
    if (table_get(table, n, PK_GAMELIST, &gl)) return;
    if (full) {
        /* full list for one lobby: drop only that lobby's rooms */
        for (int i = 0; i < nrooms; i++) {
            while (i < nrooms && rooms[i].li == li) rooms[i] = rooms[--nrooms];
        }
    }
    if (gl.t == T_TABLE) {
        for (int i = 0; i + 1 < gl.n; i += 2) {
            val_t *k = &gl.items[i], *v = &gl.items[i + 1];
            if (k->t != T_STR || !k->bytes) continue;
            room_t *r = room_get((char *)k->bytes);
            if (!r) break;
            r->li = li;
            if (v->t == T_TABLE) {
                for (int j = 0; j + 1 < v->n; j += 2) {
                    val_t *pk = &v->items[j], *pv = &v->items[j + 1];
                    if (pk->t == T_BYTE || pk->t == T_SHORT || pk->t == T_INT) {
                        int key = pk->i32;
                        if (key == PK_MAXPLAYERS) r->maxplayers = pv->i32;
                        else if (key == PK_PLAYERCOUNT) r->players = pv->i32;
                        else if (key == PK_ISOPEN) r->is_open = pv->t == T_BOOL ? pv->b : 1;
                        else if (key == PK_ISVISIBLE) r->is_visible = pv->t == T_BOOL ? pv->b : 1;
                        else if (key == PK_REMOVED) r->removed = pv->t == T_BOOL ? pv->b : 0;
                    } else if (pk->t == T_STR && pk->bytes) {
                        if (!strcmp((char *)pk->bytes, "kind") && pv->t == T_STR && pv->bytes)
                            strncpy(r->kind, (char *)pv->bytes, sizeof r->kind - 1);
                    }
                }
            }
            if (r->removed) { /* drop */
                for (int j = 0; j < nrooms; j++) if (&rooms[j] == r) { rooms[j] = rooms[--nrooms]; break; }
            }
        }
    }
    val_free(&gl);
}

/* ------------------------------------------------------------------ */
/* high-level session: connect/auth/hop                               */
/* ------------------------------------------------------------------ */
static char g_appid[64];          /* with dashes */
static char g_version[32];        /* build code as decimal string */
static char g_region[16] = "usw";
static const char *g_ns_override = NULL;
static int  g_verbose = 0;

static int do_init(conn_t *c) {
    buf_t pl = { 0 };
    buf_u8(&pl, 1);        /* ip protocol: tcp */
    buf_u8(&pl, 8);        /* serialization: GpBinaryV18 */
    buf_u8(&pl, 17);       /* sdk id */
    buf_u8(&pl, 0x41);     /* sdk 4.1.x.y */
    buf_u8(&pl, 11);
    unsigned char b2[2]; put_be16(b2, 0); buf_put(&pl, b2, 2);
    char app32[40]; int j = 0;
    for (const char *p = g_appid; *p && j < 32; p++) if (*p != '-') app32[j++] = *p;
    app32[j] = 0;
    buf_put(&pl, app32, j);
    int rc = conn_send_msg(c, CMD_INIT, &pl);
    buf_free(&pl);
    return rc;
}

/* custom-auth extras (playfab token & friends); atype -1 = omit */
typedef struct {
    const char *token;
    int atype;
    const char *aparams;
    const char *adata;
    const char *userid;
} authx_t;


/* ------------------------------------------------------------------ */
/* playfab (login -> photon token). windows: winhttp (system tls).     */
/* linux build: plain http for tests (--playfab-base http://h:p).      */
/* ------------------------------------------------------------------ */
static char g_playfab_base[256];   /* override base url (test hook) */
static char g_titleid[64];
static char g_session[1024];       /* playfab session ticket */
static char g_userid[64];          /* playfab id */
static char g_ptoken[1024];        /* photon custom auth token */
static int  g_auth_variant = -1;   /* which auth param layout worked */
static int  g_variant_override = -1; /* --variant N: force auth layout (debug) */
static int  g_pf_429 = 0;          /* last playfab call hit the rate limit */

/* rebuild the working auth extras (params/data are caller scratch) */
static int mk_ax(authx_t *ax, char *params, int pcap, char *data, int dcap) {
    memset(ax, 0, sizeof *ax);
    ax->atype = -1;
    if (!g_ptoken[0]) return 0;
    int var = g_auth_variant >= 0 ? g_auth_variant : (g_variant_override >= 0 ? g_variant_override : 0);
    switch (var) {
    case 0: ax->atype = 0; ax->token = g_ptoken; break;
    case 1: ax->token = g_ptoken; break;
    case 2: ax->atype = 0; ax->token = g_ptoken; ax->userid = g_userid[0] ? g_userid : NULL; break;
    case 3: ax->atype = 0;
            snprintf(params, (size_t)pcap, "titleId=%s&ticket=%s", g_titleid, g_ptoken);
            ax->aparams = params; break;
    case 4: ax->atype = 0; ax->adata = g_ptoken; break;
    case 5: ax->atype = 0;
            snprintf(data, (size_t)dcap, "{\"ticket\":\"%s\"}", g_ptoken);
            ax->adata = data; break;
    default: return 0;
    }
    return 1;
}

static int json_get_str(const char *js, const char *key, char *out, int cap) {
    char pat[80];
    snprintf(pat, sizeof pat, "\"%s\"", key);
    const char *p = strstr(js, pat);
    if (!p) return -1;
    p += strlen(pat);
    while (*p == ' ' || *p == ':') p++;
    if (*p != '"') return -1;
    p++;
    int n = 0;
    while (p[n] && p[n] != '"' && n < cap - 1) { out[n] = p[n]; n++; }
    out[n] = 0;
    return 0;
}

#ifdef _WIN32
#include <winhttp.h>
static int http_post_json(const char *host, const char *host_hdr, int port, int tls, const char *path,
                          const char *body, const char *xauth, buf_t *out) {
    (void)host_hdr;
    wchar_t whost[300], wpath[300];
    MultiByteToWideChar(CP_UTF8, 0, host, -1, whost, 300);
    MultiByteToWideChar(CP_UTF8, 0, path, -1, wpath, 300);
    HINTERNET ses = WinHttpOpen(L"gilla-servers/1.0", WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY,
                                WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!ses) return -1;
    WinHttpSetTimeouts(ses, 5000, 5000, 6000, 6000);
    HINTERNET con = WinHttpConnect(ses, whost, (INTERNET_PORT)port, 0);
    if (!con) { WinHttpCloseHandle(ses); return -1; }
    HINTERNET req = WinHttpOpenRequest(con, L"POST", wpath, NULL, WINHTTP_NO_REFERER,
                                       WINHTTP_DEFAULT_ACCEPT_TYPES, tls ? WINHTTP_FLAG_SECURE : 0);
    if (!req) { WinHttpCloseHandle(con); WinHttpCloseHandle(ses); return -1; }
    char hdrs[1400];
    if (xauth) snprintf(hdrs, sizeof hdrs, "Content-Type: application/json\r\nX-Authorization: %s\r\n", xauth);
    else snprintf(hdrs, sizeof hdrs, "Content-Type: application/json\r\n");
    wchar_t whdrs[1500];
    MultiByteToWideChar(CP_UTF8, 0, hdrs, -1, whdrs, 1500);
    int blen = (int)strlen(body);
    int ok = WinHttpSendRequest(req, whdrs, (DWORD)-1L, (LPVOID)body, (DWORD)blen, (DWORD)blen, 0) &&
             WinHttpReceiveResponse(req, NULL);
    if (!ok) { WinHttpCloseHandle(req); WinHttpCloseHandle(con); WinHttpCloseHandle(ses); return -1; }
    for (;;) {
        unsigned char chunk[4096]; DWORD got = 0;
        if (!WinHttpReadData(req, chunk, sizeof chunk, &got)) break;
        if (got == 0) break;
        buf_put(out, chunk, (int)got);
    }
    buf_u8(out, 0);
    WinHttpCloseHandle(req); WinHttpCloseHandle(con); WinHttpCloseHandle(ses);
    return 0;
}
#else
static int http_post_json(const char *host, const char *host_hdr, int port, int tls, const char *path,
                          const char *body, const char *xauth, buf_t *out) {
    if (tls) return -1; /* linux build is a test build: plain http via --playfab-base */
    conn_t c; memset(&c, 0, sizeof c); c.s = SOCK_BAD;
    char portstr[16]; snprintf(portstr, sizeof portstr, "%d", port);
    if (conn_connect(&c, host, portstr)) return -1;
    char h2[3072];
    int hl;
    const char *hh = host_hdr ? host_hdr : host;
    if (xauth) hl = snprintf(h2, sizeof h2,
                      "POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\nX-Authorization: %s\r\nConnection: close\r\nContent-Length: %d\r\n\r\n",
                      path, hh, xauth, (int)strlen(body));
    else hl = snprintf(h2, sizeof h2,
                      "POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n",
                      path, hh, (int)strlen(body));
    if (sk_send_all(c.s, (unsigned char *)h2, hl) < 0 || sk_send_all(c.s, (unsigned char *)body, (int)strlen(body)) < 0) {
        sk_close(c.s); return -1;
    }
    buf_t raw = { 0 };
    for (;;) {
        unsigned char tmp[4096];
        int r = sk_recv_some(c.s, tmp, sizeof tmp);
        if (r <= 0) break;
        buf_put(&raw, tmp, r);
        if (raw.n > 4 * 1024 * 1024) break;
    }
    sk_close(c.s);
    const char *sep = raw.n >= 4 ? (const char *)find_bytes(raw.p, (size_t)raw.n, "\r\n\r\n", 4) : NULL;
    if (!sep) { buf_free(&raw); return -1; }
    int body_len = (int)(raw.n - ((sep + 4) - (const char *)raw.p));
    buf_put(out, (const unsigned char *)sep + 4, body_len);
    buf_u8(out, 0);
    buf_free(&raw);
    return 0;
}
#endif

static char g_signin_urls[8][256]; int g_nsignin = 0;
static char g_signin_ticket[1024];
static char g_signin_player[80];
static char g_metaid[80];
static char g_nonce[512];
static long g_signin_build = 487427;

/* POST JSON to a full URL (https on windows via winhttp) */
static int post_url(const char *url, const char *body, buf_t *out) {
    char host[300], path[512];
    int port = 443, tls = 1;
    const char *p = strstr(url, "://");
    const char *h = p ? p + 3 : url;
    if (!strncmp(url, "http://", 7)) { tls = 0; port = 80; }
    strncpy(host, h, sizeof host - 1); host[sizeof host - 1] = 0;
    char *slash = strchr(host, '/');
    if (slash) {
        strncpy(path, slash, sizeof path - 1); path[sizeof path - 1] = 0;
        *slash = 0;
    } else snprintf(path, sizeof path, "/");
    char *col = strchr(host, ':');
    if (col) { *col = 0; port = atoi(col + 1); }
    return http_post_json(host, host, port, tls, path, body, NULL, out);
}

/* POST /Client/<api> against the title (subdomain!); response json in out */
static int playfab_call(const char *title, const char *api, const char *body, const char *xauth, buf_t *out) {
    char host[300], dhost[320], path[160];
    int port = 443, tls = 1;
    snprintf(dhost, sizeof dhost, "%s.playfabapi.com", title);
    if (g_playfab_base[0]) {
        const char *p = strstr(g_playfab_base, "://");
        const char *h = p ? p + 3 : g_playfab_base;
        strncpy(host, h, sizeof host - 1); host[sizeof host - 1] = 0;
        tls = strstr(g_playfab_base, "https://") == g_playfab_base;
        char *col = strchr(host, ':');
        if (col) { *col = 0; port = atoi(col + 1); }
    } else {
        strncpy(host, dhost, sizeof host - 1); host[sizeof host - 1] = 0;
    }
    snprintf(path, sizeof path, "/Client/%s", api);
    return http_post_json(host, dhost, port, tls, path, body, xauth, out);
}

/* probe a title with a real login: GetTime is auth-only nowadays, login is open.
   on success the session/uid are filled in - the probe IS the login. */
static int playfab_try_login(const char *title, const char *custom_id) {
    char body[512];
    snprintf(body, sizeof body,
             "{\"CustomId\":\"%s\",\"CreateAccount\":true,\"InfoRequestParameters\":{\"GetUserAccountInfo\":false}}",
             custom_id);
    buf_t out = { 0 };
    int rc = -1, code = -1;
    for (int attempt = 0; attempt < 2; attempt++) {
        buf_free(&out); memset(&out, 0, sizeof out);
        rc = playfab_call(title, "LoginWithCustomID", body, NULL, &out);
        if (rc == 0 && out.n) {
            const char *cc = strstr((char *)out.p, "\"code\"");
            while (cc && (*cc < '0' || *cc > '9')) cc++;
            code = cc ? atoi(cc) : -1;
            if (code == 429) {
                fprintf(stderr, "  (rate limited, waiting 15s)\n");
                sleep_ms(4000);
                g_pf_429 = 1;
                continue;
            }
            g_pf_429 = 0;
            break;
        }
    }
    if (rc || !out.n) { fprintf(stderr, "  (transport fail)\n"); buf_free(&out); return 0; }
    if (code != 200) {
        /* one more try with TitleId inside the body */
        char body2[640];
        snprintf(body2, sizeof body2,
                 "{\"CustomId\":\"%s\",\"CreateAccount\":true,\"TitleId\":\"%s\",\"InfoRequestParameters\":{\"GetUserAccountInfo\":false}}",
                 custom_id, title);
        buf_free(&out); memset(&out, 0, sizeof out);
        if (playfab_call(title, "LoginWithCustomID", body2, NULL, &out) == 0 && out.n) {
            const char *cc = strstr((char *)out.p, "\"code\"");
            while (cc && (*cc < '0' || *cc > '9')) cc++;
            code = cc ? atoi(cc) : -1;
        }
    }
    if (code != 200) {
        char err[80] = "";
        json_get_str((char *)out.p, "error", err, sizeof err);
        fprintf(stderr, "  (playfab code %d %s) raw: %.240s\n", code, err, out.n ? (char *)out.p : "");
        buf_free(&out);
        return 0;
    }
    if (json_get_str((char *)out.p, "SessionTicket", g_session, sizeof g_session)) {
        fprintf(stderr, "  (login ok but no session ticket)\n");
        buf_free(&out); return 0;
    }
    if (json_get_str((char *)out.p, "PlayFabId", g_userid, sizeof g_userid)) g_userid[0] = 0;
    buf_free(&out);
    return 1;
}

static int playfab_login(const char *title, const char *custom_id) {
    return playfab_try_login(title, custom_id) ? 0 : -1;
}

static int playfab_photon_token(const char *appid, char *tok, int cap) {
    char body[320];
    snprintf(body, sizeof body, "{\"PhotonAppId\":\"%s\"}", appid);
    buf_t out = { 0 };
    if (playfab_call(g_titleid, "GetPhotonAuthenticationToken", body, g_session, &out)) { buf_free(&out); return -1; }
    int rc = json_get_str((char *)out.p, "PhotonCustomAuthenticationToken", tok, cap);
    buf_free(&out);
    return rc;
}


static int do_auth(conn_t *c, int on_nameserver, const unsigned char *token, int token_len,
                   const authx_t *ax) {
    buf_t op = { 0 };
    buf_u8(&op, OP_AUTH);
    tbl_t t; tbl_init(&t);
    fprintf(stderr, "  [dbg] do_auth ns=%d tok=%d tokn=%d ax=%d atype=%d axtok=%d variant=%d\n", on_nameserver, token!=NULL, token_len, ax!=NULL, ax?ax->atype:-9, (ax&&ax->token)?(int)strlen(ax->token):0, g_auth_variant);
    if (token && token_len > 0) {
        tbl_add(&t, PK_TOKEN);
        wr_raw_value(&t.b, token, token_len);
    } else {
        tbl_add(&t, PK_APPVERSION); wr_str(&t.b, g_version);
        tbl_add(&t, PK_APPID); wr_str(&t.b, g_appid);
        if (on_nameserver) { tbl_add(&t, PK_REGION); wr_str(&t.b, g_region); }
        tbl_add(&t, PK_LOBBYSTATS); wr_bool(&t.b, 1);
        if (ax) {
            if (ax->userid) { tbl_add(&t, PK_USERID); wr_str(&t.b, ax->userid); }
            if (ax->atype >= 0) { tbl_add(&t, PK_CLIENTAUTHTYPE); wr_byte(&t.b, (unsigned char)ax->atype); }
            if (ax->aparams) { tbl_add(&t, PK_CLIENTAUTHPARAMS); wr_str(&t.b, ax->aparams); }
            if (ax->adata) { tbl_add(&t, PK_CLIENTAUTHDATA); wr_str(&t.b, ax->adata); }
            if (ax->token) { tbl_add(&t, PK_TOKEN); wr_str(&t.b, ax->token); }
        }
    }
    tbl_done(&t, &op);
    int rc = conn_send_msg(c, CMD_OP, &op);
    buf_free(&op);
    return rc;
}

/* pump until an op response with matching code (or event), max wait_ms */
static int pump_op(conn_t *c, int want_op, opresp_t *r, int wait_ms, int *event_code, buf_t *event_table) {
    uint64_t deadline = now_ms() + wait_ms;
    for (;;) {
        int cmd; buf_t pl = { 0 };
        int rc = conn_next(c, 200, &cmd, &pl, deadline);
        if (rc == 0) { buf_free(&pl); if (now_ms() >= deadline) return 0; continue; }
        if (rc < 0) { buf_free(&pl); return -1; }
        if (cmd == CMD_INITRESP) { buf_free(&pl); c->init_done = 1; continue; }
        if (cmd == CMD_OPRESP || cmd == CMD_OP || cmd == CMD_EVENT) {
            int code = 0;
            opresp_t tmp; memset(&tmp, 0, sizeof tmp);
            int resp = (cmd == CMD_OPRESP);
            if (parse_op_payload(&pl, resp, &code, &tmp)) { buf_free(&pl); return -1; }
            tmp.code = code;
            if (cmd == CMD_EVENT) {
                if (event_code && event_table) {
                    *event_code = code;
                    buf_put(event_table, tmp.table, tmp.table_n);
                    buf_free(&pl);
                    return 2;
                }
                buf_free(&pl); continue;
            }
            if (resp && (want_op < 0 || code == want_op)) {
                /* copy the table out: pl dies at return */
                r->code = tmp.code; r->ret = tmp.ret;
                memcpy(r->debug, tmp.debug, sizeof r->debug);
                r->table = (unsigned char *)malloc(tmp.table_n ? (size_t)tmp.table_n : 1);
                if (!r->table) { buf_free(&pl); return -1; }
                memcpy(r->table, tmp.table, (size_t)tmp.table_n);
                r->table_n = tmp.table_n;
                buf_free(&pl); return 1;
            }
            buf_free(&pl);
            continue;
        }
        if (cmd == CMD_DISC) { buf_free(&pl); return -1; }
        buf_free(&pl);
    }
}

/* one full server round: init + auth; returns 0 ok, -1 fail (msg on stderr) */
static int server_round(conn_t *c, const char *host, const char *port,
                        const unsigned char *token, int token_len,
                        unsigned char **new_token, int *new_token_len,
                        char *master_addr, int master_len, const authx_t *ax) {
    if (conn_connect(c, host, port)) { fprintf(stderr, "connect failed: %s:%s\n", host, port); return -1; }
    if (do_init(c)) { fprintf(stderr, "init send failed\n"); return -1; }
    /* wait for init response (driven by pump) */
    if (do_auth(c, !token, token, token_len, ax)) { fprintf(stderr, "auth send failed\n"); return -1; }
    opresp_t r; memset(&r, 0, sizeof r);
    int got = pump_op(c, OP_AUTH, &r, 12000, NULL, NULL);
    if (got != 1) { fprintf(stderr, "no auth response from %s:%s\n", host, port); return -1; }
    if (r.ret != 0) { fprintf(stderr, "auth refused (%d) %s\n", r.ret, r.debug[0] ? r.debug : ""); return -1; }
    if (new_token) {
        *new_token = NULL; *new_token_len = 0;
        table_get_raw(r.table, r.table_n, PK_TOKEN, new_token, new_token_len);
    }
    if (master_addr) {
        val_t a;
        if (!table_get(r.table, r.table_n, PK_ADDRESS, &a) && a.t == T_STR && a.bytes) {
            strncpy(master_addr, (char *)a.bytes, master_len - 1);
            val_free(&a);
        } else {
            /* new cluster: auth answers with a refreshed PK_TOKEN only; the master is the same host */
            fprintf(stderr, "  auth ok, no PK_ADDRESS -> master is the same host %s:%s\n", host, port);
            strncpy(master_addr, host, master_len - 1);
            master_addr[master_len - 1] = 0;
        }
    }
    free(r.table);
    return 0;
}


static const char *ns_host(void) {
    static char h[256];
    if (g_ns_override) {
        strncpy(h, g_ns_override, sizeof h - 1); h[sizeof h - 1] = 0;
        char *c = strrchr(h, ':');
        if (c && strspn(c + 1, "0123456789") == strlen(c + 1)) *c = 0;
        return h;
    }
    return "ns.photonengine.io";
}
static const char *ns_port(void) {
    static char p[32];
    if (g_ns_override) {
        const char *c = strrchr(g_ns_override, ':');
        if (c && strspn(c + 1, "0123456789") == strlen(c + 1)) { strncpy(p, c + 1, sizeof p - 1); return p; }
    }
    return "4533";
}
static int ns_fallback(void) { return !g_ns_override; }

/* split "host:port" (port may be missing -> def) */
static void split_addr(const char *a, char *host, int hostlen, char *port, int portlen, const char *def) {
    const char *c = strrchr(a, ':');
    if (c && c != a && strspn(c + 1, "0123456789") == strlen(c + 1)) {
        int n = (int)(c - a); if (n >= hostlen) n = hostlen - 1;
        memcpy(host, a, n); host[n] = 0;
        strncpy(port, c + 1, portlen - 1);
    } else {
        strncpy(host, a, hostlen - 1); host[hostlen - 1] = 0;
        strncpy(port, def, portlen - 1);
    }
}

/* ------------------------------------------------------------------ */
/* cfg + apk scan                                                      */
/* ------------------------------------------------------------------ */
static int load_cfg(const char *path) {
    FILE *f = fopen(path, "rb");
    if (!f) return -1;
    char line[512];
    while (fgets(line, sizeof line, f)) {
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = 0;
        char *v = eq + 1;
        v[strcspn(v, "\r\n")] = 0;
        if (!strcmp(line, "appid") && !g_appid[0]) strncpy(g_appid, v, sizeof g_appid - 1);
        else if (!strcmp(line, "version") && !g_version[0]) strncpy(g_version, v, sizeof g_version - 1);
        else if (!strcmp(line, "region")) strncpy(g_region, v, sizeof g_region - 1);
        else if (!strcmp(line, "titleid")) strncpy(g_titleid, v, sizeof g_titleid - 1);
        else if (!strcmp(line, "variant")) g_auth_variant = atoi(v);
    }
    fclose(f);
    return 0;
}
static void save_cfg(const char *path) {
    FILE *f = fopen(path, "wb");
    if (!f) return;
    fprintf(f, "appid=%s\nversion=%s\nregion=%s\ntitleid=%s\nvariant=%d\n",
            g_appid, g_version, g_region, g_titleid, g_auth_variant);
    fclose(f);
}

static int apk_extract(zip_t *z, const char *name, buf_t *out) {
    return zip_read_file(z, name, out);
}

/* ------------------------------------------------------------------ */
/* main                                                                */
/* ------------------------------------------------------------------ */
/* playfab title ids look like 1E8B93: 6-8 chars, A-Z + digits, has a digit.
   this kills the class-name / shader / uuid noise from global-metadata. */
static int titleid_ok(const char *s) {
    int n = 0, dig = 0;
    for (; s[n]; n++) {
        char c = s[n];
        if (c >= 'A' && c <= 'Z') continue;
        if (c >= '0' && c <= '9') { dig = 1; continue; }
        return 0;
    }
    return n >= 6 && n <= 8 && dig;
}

static void usage(void) {
    printf(
        "gilla-servers - GILLA room list (players filter)\n"
        "\n"
        "  gilla-servers.exe [options] [path-to-apk]\n"
        "\n"
        "  --count N     show rooms with exactly N players (default 1)\n"
        "  --all         show every room regardless of player count\n"
        "  --watch       keep polling every 15s and reprint\n"
        "  --appid ID    photon app id (skips the apk scan)\n"
        "  --version V   app version = game build code (default from apk / 487427)\n"
        "  --region R    photon region (default usw)\n"
        "  --verbose     wire trace on stderr\n"
        "  --titleid X   playfab title id (else found in the apk)\n"
        "  --playfab-base URL  test hook: playfab base url\n"
        "  --metaid ID   meta user id for the gilla sign-in\n"
        "  --nonce P     one-time meta proof (nonce) for the sign-in\n"
        "  --build N     build code sent to the sign-in (default 487427)\n"
        "  --nopause     never wait for Enter at the end (for the relay)\n"
        "  --ticket T    use this sign-in ticket as the photon token (skips sign-in)\n"
        "  --scan-only   only scan the apk (stamps/ids/urls), no network\n"
        "\n"
        "the apk is only scanned for the photon app id + build stamp; results\n"
        "are cached in gilla-servers.cfg next to the exe.\n");
}

static int g_nopause = 0;
static int g_scan_only = 0;
#ifdef _WIN32
static void maybe_pause(void) {
    /* double-clicked from explorer: the console would vanish with the
       output; leave the window up. a shell/automation run never pauses. */
    if (g_nopause) return;
    DWORD list[4] = { 0 };
    if (GetConsoleProcessList(list, 4) == 1) {
        printf("\n(close the window or press Enter)\n");
        (void)getchar();
    }
}
#else
static void maybe_pause(void) {}
#endif

static int run_main(int argc, char **argv) {
    const char *apk = NULL;
    int want = 1, all = 0, watch = 0;
    log_open();
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--help") || !strcmp(argv[i], "-h")) { usage(); return 0; }
        else if (!strcmp(argv[i], "--count") && i + 1 < argc) want = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--all")) all = 1;
        else if (!strcmp(argv[i], "--watch")) watch = 1;
        else if (!strcmp(argv[i], "--verbose")) g_verbose = 1;
        else if (!strcmp(argv[i], "--titleid") && i + 1 < argc) strncpy(g_titleid, argv[++i], sizeof g_titleid - 1);
        else if (!strcmp(argv[i], "--playfab-base") && i + 1 < argc) strncpy(g_playfab_base, argv[++i], sizeof g_playfab_base - 1);
        else if (!strcmp(argv[i], "--appid") && i + 1 < argc) strncpy(g_appid, argv[++i], sizeof g_appid - 1);
        else if (!strcmp(argv[i], "--version") && i + 1 < argc) strncpy(g_version, argv[++i], sizeof g_version - 1);
        else if (!strcmp(argv[i], "--region") && i + 1 < argc) strncpy(g_region, argv[++i], sizeof g_region - 1);
        else if (!strcmp(argv[i], "--ns") && i + 1 < argc) g_ns_override = argv[++i];
        else if (!strcmp(argv[i], "--variant") && i + 1 < argc) g_variant_override = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--metaid") && i + 1 < argc) strncpy(g_metaid, argv[++i], sizeof g_metaid - 1);
        else if (!strcmp(argv[i], "--nonce") && i + 1 < argc) strncpy(g_nonce, argv[++i], sizeof g_nonce - 1);
        else if (!strcmp(argv[i], "--build") && i + 1 < argc) g_signin_build = atol(argv[++i]);
        else if (!strcmp(argv[i], "--nopause")) g_nopause = 1;
        else if (!strcmp(argv[i], "--scan-only")) g_scan_only = 1;
        else if (!strcmp(argv[i], "--ticket") && i + 1 < argc) {
            strncpy(g_signin_ticket, argv[++i], sizeof g_signin_ticket - 1);
            strncpy(g_session, g_signin_ticket, sizeof g_session - 1); /* it IS the playfab session */
            fprintf(stderr, "using --ticket (len %d)\n", (int)strlen(g_signin_ticket));
        }
        else if (argv[i][0] != '-') apk = argv[i];
        else { fprintf(stderr, "unknown option %s\n", argv[i]); return 2; }
    }
    net_init();

    /* cfg first (cheap), then apk scan for anything missing */
    char cfgpath[1024] = "gilla-servers.cfg";
#ifdef _WIN32
    {
        char mod[1024];
        if (GetModuleFileNameA(NULL, mod, sizeof mod)) {
            char *slash = strrchr(mod, '\\');
            if (slash) { *slash = 0; snprintf(cfgpath, sizeof cfgpath, "%s\\gilla-servers.cfg", mod); }
        }
    }
#endif
    load_cfg(cfgpath);

    if (!g_appid[0] || !g_version[0]) {
        if (!apk) {
            static const char *cands[] = { "gilla-mod.apk", "gilla-mod-updated.apk", NULL };
            for (int i = 0; cands[i]; i++) {
                FILE *f = fopen(cands[i], "rb");
                if (f) { fclose(f); apk = cands[i]; break; }
            }
        }
        if (!apk) {
            /* next to the exe, and the relay remembers its base apk path */
#ifdef _WIN32
            static const char *hints[] = { "gilla-mod.apk", "gilla-mod-updated.apk",
                                           "relay-apk-path.txt", NULL };
            char try_path[1200];
            char mod[1024]; mod[0] = 0;
            if (GetModuleFileNameA(NULL, mod, sizeof mod)) {
                char *slash = strrchr(mod, '\\');
                if (slash) *slash = 0; else mod[0] = 0;
            }
            if (mod[0]) {
                for (int i = 0; hints[i]; i++) {
                    snprintf(try_path, sizeof try_path, "%s\\%s", mod, hints[i]);
                    FILE *f = fopen(try_path, "rb");
                    if (!f) continue;
                    fclose(f);
                    if (!strcmp(hints[i], "relay-apk-path.txt")) {
                        FILE *g = fopen(try_path, "rb");
                        static char from_relay[1200];
                        if (g && fgets(from_relay, sizeof from_relay, g)) {
                            from_relay[strcspn(from_relay, "\r\n")] = 0;
                            FILE *h = fopen(from_relay, "rb");
                            if (h) { fclose(h); apk = from_relay; }
                        }
                        if (g) fclose(g);
                    } else {
                        static char beside[1200];
                        strncpy(beside, try_path, sizeof beside - 1);
                        apk = beside;
                    }
                    if (apk) break;
                }
            }
#endif
        }
        if (apk) {
            FILE *f = fopen(apk, "rb");
            if (!f) { fprintf(stderr, "cannot open apk %s\n", apk); return 2; }
            fseek(f, 0, SEEK_END);
            long long sz = (long long)ftell(f);
            fseek(f, 0, SEEK_SET);
            if (sz <= 0 || sz > (long long)2 * 1024 * 1024 * 1024) { fclose(f); fprintf(stderr, "apk size odd\n"); return 2; }
            unsigned char *base = (unsigned char *)malloc((size_t)sz);
            if (!base || fread(base, 1, (size_t)sz, f) != (size_t)sz) { fclose(f); fprintf(stderr, "apk read failed\n"); return 2; }
            fclose(f);
            zip_t z = { base, (size_t)sz };

            /* walk every assets/bin/Data blob: the build stamp is a TextAsset
               INSIDE resources.assets (no zip entry of its own) and the
               PhotonAppSettings strings live in the same kind of blob. */
            {
                size_t cd_off; unsigned count;
                char tryname[300];
                char guids[MAX_GUID][40];
                int ng = 0, examined = 0;
                char titles0[96][44]; int ntitles0 = 0;
                char titles[48][40]; int ntitles = 0;
                char titles2[24][40]; int ntitles2 = 0;
                char pair_guids[8][40]; int npair = 0;
                if (!zip_cdir(&z, &cd_off, &count)) {
                    for (unsigned e = 0; e < count && examined < 512; e++) {
                        const char *nm; unsigned nlen, flags, usize, loff, cs, m;
                        if (zip_cd_entry(&z, cd_off, count, e, &nm, &nlen, &flags, &m, &cs, &usize, &loff)) break;
                        (void)flags; (void)usize; (void)loff;
                        if (nlen < 16 || memcmp(nm, "assets/bin/Data/", 16) != 0) continue;
                        if (cs > 400u * 1024u * 1024u) { printf("data entry: %.*s (%u bytes) - too big, skipped\n", (int)nlen, nm, cs); continue; }
                        buf_t blob = { 0 };
                        if (apk_extract(&z, (snprintf(tryname, sizeof tryname, "%.*s", (int)nlen, nm), tryname), &blob)) {
                            printf("data entry: %.*s - could not extract\n", (int)nlen, nm);
                            buf_free(&blob);
                            continue;
                        }
                        examined++;

                        if (!g_version[0] && blob.n > 0) {
                            const char *id = (const char *)memmem(blob.p, (size_t)blob.n, "\"identifier\"", 12);
                            const char *code = id ? (const char *)memmem(id, (size_t)(blob.p + blob.n - (const unsigned char *)id), "\"code\"", 6) : NULL;
                            if (code) {
                                const char *p = code + 6;
                                while (p < (const char *)blob.p + blob.n && (*p == '"' || *p == ':' || *p == ' ')) p++;
                                int n = 0;
                                while (p + n < (const char *)blob.p + blob.n && p[n] >= '0' && p[n] <= '9') n++;
                                if (n > 0 && n < (int)sizeof g_version) {
                                    memcpy(g_version, p, (size_t)n); g_version[n] = 0;
                                    printf("build stamp %s found in %.*s\n", g_version, (int)nlen, nm);
                                }
                            }
                        }
                        if (!g_appid[0] && blob.n > 36) {
                            int before = ng;
                            scan_guids(blob.p, blob.n, guids, MAX_GUID, &ng);
                            if (ng > before) printf("%d id candidate(s) in %.*s\n", ng - before, (int)nlen, nm);
                            if (ng - before == 2 && npair + 2 <= 8) {
                                memcpy(pair_guids[npair], guids[before], 40);
                                memcpy(pair_guids[npair + 1], guids[before + 1], 40);
                                npair += 2;
                            }
                        }
                        char nbuf[128];
                        { int nl2 = (int)nlen < 127 ? (int)nlen : 127; memcpy(nbuf, nm, (size_t)nl2); nbuf[nl2] = 0; }
                        if (ntitles0 < 96) scan_titles_near(blob.p, blob.n, nbuf, titles0, &ntitles0, 96);
                        if (ntitles < 48) scan_titles(blob.p, blob.n, titles, &ntitles, 48, 1);
                        dump_near(blob.p, blob.n, nbuf);
                        /* collect full urls - gilla sign-in lives in the literal soup */
                        if (g_nsignin < 64) {
                            for (int u = 0; u + 8 < blob.n && g_nsignin < 64; u++) {
                                if (blob.p[u] != 'h' || memcmp(blob.p + u, "http", 4)) continue;
                                int j = u;
                                while (j < blob.n && blob.p[j] >= 33 && blob.p[j] <= 126 && blob.p[j] != '"' && blob.p[j] != '\'' && blob.p[j] != '<' && blob.p[j] != '>') j++;
                                int len = j - u;
                                if (len >= 12 && len < 250 && memchr(blob.p + u, '/', (size_t)len)) {
                                    char cand[256];
                                    memcpy(cand, blob.p + u, (size_t)len); cand[len] = 0;
                                    if (strstr(cand, "unity3d.com") || strstr(cand, "microsoft.com") ||
                                        strstr(cand, "newtonking") || strstr(cand, "w3.org") ||
                                        strstr(cand, "creativecommons") || strstr(cand, "adobe.com") ||
                                        strstr(cand, "apple.com") || strstr(cand, "google.com") ||
                                        strstr(cand, "khronos.org") || strstr(cand, "apache.org")) { u = j; continue; }
                                    int dup = 0;
                                    for (int k = 0; k < g_nsignin; k++) if (!strcmp(g_signin_urls[k], cand)) dup = 1;
                                    if (!dup) {
                                        printf("url found: %s\n", cand);
                                        strncpy(g_signin_urls[g_nsignin], cand, 255);
                                        g_signin_urls[g_nsignin][255] = 0;
                                        g_nsignin++;
                                    }
                                }
                                u = j;
                            }
                        }
                        if (blob.n < 65536 && ntitles2 < 24) scan_titles(blob.p, blob.n, titles2, &ntitles2, 24, 0);
                        buf_free(&blob);
                    }
                    printf("scanned %d data file(s) of %u entries\n", examined, count);
                } else {
                    printf("apk has no readable central directory\n");
                }

                if (!g_version[0]) {
                    strncpy(g_version, "487427", sizeof g_version - 1);
                    printf("note: no build stamp in apk, assuming app version %s\n", g_version);
                }

                if (ng == 0) {
                    fprintf(stderr, "no photon app id found in %s - pass --appid\n"
                                    "(the data entry list above is in gilla-servers.log)\n", apk);
                    free(base);
                    return 2;
                }
                fprintf(stderr, "apk scan: %d candidate id(s), %d+%d+%d title id candidate(s)\n", ng, ntitles0, ntitles, ntitles2);
                for (int t = 0; t < ntitles0; t++) fprintf(stderr, "  title cand (near settings): %s\n", titles0[t]);
                for (int t = 0; t < ntitles; t++) fprintf(stderr, "  title cand: %s\n", titles[t]);

                /* stable custom id for playfab guest login */
                char custom_id[64] = "";
                /* (filled from cfg or generated below in load_cfg call sites; here: fallback) */
                snprintf(custom_id, sizeof custom_id, "gs-%s", g_appid[0] ? g_appid : "guest");

                if (g_scan_only) {
                    fprintf(stderr, "scan-only: apk scan done, no network\n");
                    maybe_pause();
                    return 0;
                }

                /* gilla sign-in server (signin.gillavr.com/signin):
                   SignInBody{metaId,nonce,failed,attestation,attestError,build:int}.
                   the server validates metaId+nonce against meta and replies
                   {"ticket":...} or {"refused":...}. known refusals:
                     update     build too old (needs >= 487427)
                     bad-request empty/non-numeric metaId or empty nonce
                     meta-error meta rejected the pair (metaCode/metaMessage) */
                if (!g_signin_ticket[0]) {
                    /* canonical endpoint first, then anything the apk leaked */
                    char try_urls[68][256]; int ntry = 0;
                    strncpy(try_urls[ntry++], "https://signin.gillavr.com/signin", 255);
                    for (int u = 0; u < g_nsignin && ntry < 68; u++) {
                        const char *cu = g_signin_urls[u];
                        if (!strstr(cu, "gilla") && !strstr(cu, "azure") && !strstr(cu, "signin") &&
                            !strstr(cu, "api.") && !strstr(cu, "worker") && !strstr(cu, "pages") &&
                            !strstr(cu, "cloudapp") && !strstr(cu, "windows.net")) continue;
                        int dup = 0;
                        for (int k = 0; k < ntry; k++) if (!strcmp(try_urls[k], cu)) dup = 1;
                        if (!dup) strncpy(try_urls[ntry++], cu, 255);
                    }
                    char body[1280];
                    snprintf(body, sizeof body,
                             "{\"metaId\":\"%s\",\"nonce\":\"%s\",\"failed\":\"\",\"attestation\":\"\",\"attestError\":\"\",\"build\":%ld}",
                             g_metaid, g_nonce, g_signin_build);
                    fprintf(stderr, "sign-in body: build %ld, metaId %s, nonce %s\n",
                            g_signin_build, g_metaid[0] ? g_metaid : "(empty)",
                            g_nonce[0] ? "set" : "(empty)");
                    for (int u = 0; u < ntry && !g_signin_ticket[0]; u++) {
                        fprintf(stderr, "sign-in try: %s\n", try_urls[u]);
                        buf_t out = { 0 };
                        if (post_url(try_urls[u], body, &out) || !out.n) {
                            fprintf(stderr, "  (transport fail)\n");
                            buf_free(&out); continue;
                        }
                        fprintf(stderr, "  raw: %.400s\n", (char *)out.p);
                        if (json_get_str((char *)out.p, "ticket", g_signin_ticket, sizeof g_signin_ticket)) {
                            char refused[256] = "", mm[512] = "";
                            json_get_str((char *)out.p, "refused", refused, sizeof refused);
                            if (refused[0]) {
                                long mc = 0;
                                const char *p = strstr((char *)out.p, "\"metaCode\":");
                                if (p) mc = atol(p + 11);
                                json_get_str((char *)out.p, "metaMessage", mm, sizeof mm);
                                fprintf(stderr, "  refused: %s", refused);
                                if (mc) fprintf(stderr, " (metaCode %ld)", mc);
                                if (mm[0]) fprintf(stderr, " - %s", mm);
                                fprintf(stderr, "\n");
                                if (!strcmp(refused, "update"))
                                    fprintf(stderr, "  HINT: build too old, retry with --build >= 487427\n");
                                else if (!strcmp(refused, "bad-request"))
                                    fprintf(stderr, "  HINT: metaId must be the numeric meta user id, nonce non-empty\n");
                                else if (!strcmp(refused, "meta-error"))
                                    fprintf(stderr, "  HINT: metaId+nonce must be a REAL one-time meta proof from the headset\n");
                            }
                        } else {
                            json_get_str((char *)out.p, "player", g_signin_player, sizeof g_signin_player);
                            fprintf(stderr, "  -> SIGN-IN TICKET OK (player %s)\n", g_signin_player);
                        }
                        buf_free(&out);
                    }
                }
                if (g_signin_ticket[0]) {
                    /* the sign-in ticket is the PLAYFAB session ticket; the photon
                       token itself comes from GetPhotonAuthenticationToken below */
                    strncpy(g_session, g_signin_ticket, sizeof g_session - 1);
                    g_auth_variant = g_variant_override >= 0 ? g_variant_override : 0;
                }

                /* find the playfab title unless told */
                if (!g_titleid[0]) {
                    /* strings next to the PlayFabSharedSettings anchor first - that is
                       where the real TitleId lives - then the rest, throttled */
                    int streak429 = 0, tprobes = 0;
                    for (int pass2 = 0; pass2 < 3 && !g_titleid[0]; pass2++) {
                        int nt = pass2 == 0 ? ntitles0 : (pass2 == 1 ? ntitles : ntitles2);
                        for (int t = 0; t < nt && !g_titleid[0]; t++) {
                            const char *cand = pass2 == 0 ? titles0[t] : (pass2 == 1 ? titles[t] : titles2[t]);
                            if (!titleid_ok(cand)) continue;   /* class-name noise never */
                            if (tprobes >= 6) { pass2 = 3; break; }
                            tprobes++;
                            fprintf(stderr, "probing title %s ...\n", cand);
                            if (playfab_try_login(cand, "gs-guest")) {
                                strncpy(g_titleid, cand, sizeof g_titleid - 1);
                                fprintf(stderr, "  -> playfab title %s answers (player %s)\n", g_titleid,
                                        g_userid[0] ? g_userid : "?");
                                break;
                            }
                            if (g_pf_429) { streak429++; if (streak429 >= 3) { t = nt; pass2 = 3; } }
                            else streak429 = 0;
                            sleep_ms(1200);
                        }
                    }
                    if (!g_titleid[0] && streak429 >= 3)
                        fprintf(stderr, "giving up this run: playfab rate limit - run again later\n");
                }
                if (g_titleid[0] && !g_session[0]) {
                    if (playfab_login(g_titleid, custom_id)) {
                        fprintf(stderr, "playfab login failed (title %s) - full story in gilla-servers.log\n", g_titleid);
                    } else {
                        fprintf(stderr, "playfab login ok (player %s)\n", g_userid[0] ? g_userid : "?");
                    }
                }
                if (!g_titleid[0]) {
                    fprintf(stderr, "no playfab title found in the apk - pass --titleid\n"
                                    "(full story in gilla-servers.log)\n");
                }

                /* probe app id candidates: photonappsettings pair first, then the rest */
                char keep[64] = "";
                int gprobes = 0;
                for (int pass = 0; pass < 2 && !keep[0]; pass++) {
                    for (int gi = 0; gi < ng && !keep[0]; gi++) {
                        if (gprobes >= 6) { pass = 2; break; }
                        gprobes++;
                        if (pass == 0) {
                            if (gi >= npair) break;
                            strncpy(g_appid, pair_guids[gi], sizeof g_appid - 1);
                        } else {
                            int ispair = 0;
                            for (int k = 0; k < npair; k++) if (!strcmp(guids[gi], pair_guids[k])) ispair = 1;
                            if (ispair) continue;
                            strncpy(g_appid, guids[gi], sizeof g_appid - 1);
                        }
                        fprintf(stderr, "probing %s ...\n", g_appid);

                        /* a playfab token first (if we can get one for this app id) */
                        char ptoken[1024] = "";
                        if (g_session[0]) {
                            /* session ticket (from --ticket or playfab login) ->
                               exchange it for the real photon token */
                            if (playfab_photon_token(g_appid, ptoken, sizeof ptoken) == 0) {
                                fprintf(stderr, "  got photon token (len %d)\n", (int)strlen(ptoken));
                            }
                        }
                        if (!ptoken[0] && g_signin_ticket[0]) {
                            strncpy(ptoken, g_signin_ticket, sizeof ptoken - 1);
                            fprintf(stderr, "  using sign-in ticket directly as photon token (len %d)\n", (int)strlen(ptoken));
                        }
                        fprintf(stderr, "  photon token len %d\n", (int)strlen(ptoken));

                        char master[256] = "";
                        unsigned char *tok = NULL; int tokn = 0;
                        int done = 0;

                        if (ptoken[0]) {
                            /* cascade of auth layouts; real photon says which it wants */
                            for (int v = 0; v < 6 && !done; v++) {
                                authx_t ax; memset(&ax, 0, sizeof ax); ax.atype = -1;
                                char pbuf[760], dbuf[1200];
                                if (v == 0) { ax.atype = 0; ax.token = ptoken; }
                                else if (v == 1) { ax.token = ptoken; }
                                else if (v == 2) { ax.atype = 0; ax.token = ptoken; ax.userid = g_userid[0] ? g_userid : NULL; }
                                else if (v == 3) { ax.atype = 0; snprintf(pbuf, sizeof pbuf, "titleId=%s&ticket=%s", g_titleid, ptoken); ax.aparams = pbuf; }
                                else if (v == 4) { ax.atype = 0; ax.adata = ptoken; }
                                else { ax.atype = 0; snprintf(dbuf, sizeof dbuf, "{\"ticket\":\"%s\"}", ptoken); ax.adata = dbuf; }
                                fprintf(stderr, "  auth variant %d ...\n", v);
                                conn_t probe; memset(&probe, 0, sizeof probe); probe.s = SOCK_BAD;
                                if (!server_round(&probe, ns_host(), ns_port(), NULL, 0, &tok, &tokn, master, sizeof master, &ax) && master[0]) {
                                    strncpy(keep, g_appid, sizeof keep - 1);
                                    strncpy(g_ptoken, ptoken, sizeof g_ptoken - 1);
                                    g_auth_variant = v;
                                    fprintf(stderr, "  -> works, variant %d (%s)\n", v, master);
                                    done = 1;
                                }
                                free(tok); tok = NULL; tokn = 0;
                                conn_close(&probe);
                            }
                        }
                        if (!done) {
                            /* legacy plain auth (some apps allow it) */
                            conn_t probe; memset(&probe, 0, sizeof probe); probe.s = SOCK_BAD;
                            if (!server_round(&probe, ns_host(), ns_port(), NULL, 0, &tok, &tokn, master, sizeof master, NULL) && master[0]) {
                                strncpy(keep, g_appid, sizeof keep - 1);
                                g_auth_variant = -1;
                                fprintf(stderr, "  -> works (%s)\n", master);
                            }
                            free(tok);
                            conn_close(&probe);
                        }
                    }
                }
                if (!keep[0]) {
                    fprintf(stderr, "no candidate authenticated - is the network up? wrong region? try --region\n"
                                    "(full story in gilla-servers.log)\n");
                    free(base);
                    return 3;
                }
            }
            free(base);
        } else if (!g_appid[0]) {
            fprintf(stderr, "no apk given and no gilla-servers.cfg - cannot learn the app id\n"
                    "put gilla-mod.apk next to the exe or run: gilla-servers.exe C:\\path\\to\\gilla-mod.apk\n"
                    "(full story in gilla-servers.log)\n");
            return 2;
        }
        save_cfg(cfgpath);
        fprintf(stderr, "saved %s (appid=%s version=%s region=%s)\n", cfgpath, g_appid, g_version, g_region);
    }

    /* ---- session: nameserver -> master ---- */
    conn_t ns; memset(&ns, 0, sizeof ns); ns.s = SOCK_BAD;
    unsigned char *token = NULL; int token_len = 0;
    char master[256] = "";
    /* cached run: playfab token still needed (they expire) */
    if (g_titleid[0] && !g_ptoken[0]) {
        if (!g_session[0]) {
            char cid[64]; snprintf(cid, sizeof cid, "gs-%s", g_appid);
            if (playfab_login(g_titleid, cid) == 0) {
                fprintf(stderr, "playfab login ok (player %s)\n", g_userid[0] ? g_userid : "?");
            } else {
                fprintf(stderr, "playfab login failed (title %s)\n", g_titleid);
            }
        }
        if (g_session[0]) {
            if (playfab_photon_token(g_appid, g_ptoken, sizeof g_ptoken))
                fprintf(stderr, "photon token fetch failed - full story in gilla-servers.log\n");
            if (!g_ptoken[0] && g_signin_ticket[0]) {
                strncpy(g_ptoken, g_signin_ticket, sizeof g_ptoken - 1);
                fprintf(stderr, "using sign-in ticket directly (len %d)\n", (int)strlen(g_ptoken));
            }
        }
    }
    authx_t ax; char ax_p[760], ax_d[1200];
    int have_ax = mk_ax(&ax, ax_p, sizeof ax_p, ax_d, sizeof ax_d);
    if (server_round(&ns, ns_host(), ns_port(), NULL, 0, &token, &token_len, master, sizeof master, have_ax ? &ax : NULL)) {
        conn_close(&ns);
        memset(&ns, 0, sizeof ns); ns.s = SOCK_BAD;
        if (server_round(&ns, "ns.exitgames.com", "4533", NULL, 0, &token, &token_len, master, sizeof master, have_ax ? &ax : NULL)) {
            fprintf(stderr, "nameserver auth failed on both hosts\n");
            return 3;
        }
    }
    conn_close(&ns);
    if (!master[0]) { fprintf(stderr, "no master address in auth response\n"); return 3; }
    fprintf(stderr, "master: %s\n", master);

    char mhost[256], mport[32];
    split_addr(master, mhost, sizeof mhost, mport, sizeof mport, "4530");

    do {
        conn_t mc; memset(&mc, 0, sizeof mc); mc.s = SOCK_BAD;
        if (server_round(&mc, mhost, mport, token, token_len, NULL, NULL, NULL, 0, NULL)) {
            fprintf(stderr, "master auth failed\n");
            conn_close(&mc);
            return 3;
        }

        /* ---- lobby stats: discover live lobby names ---- */
        char lobbies[16][128];
        int nlobbies = 0;
        {
            buf_t op = { 0 };
            buf_u8(&op, OP_LOBBYSTATS);
            buf_u8(&op, 0); /* empty table: all lobbies */
            conn_send_msg(&mc, CMD_OP, &op);
            buf_free(&op);
            opresp_t r; memset(&r, 0, sizeof r);
            if (pump_op(&mc, OP_LOBBYSTATS, &r, 8000, NULL, NULL) == 1 && r.ret == 0) {
                val_t names;
                if (!table_get(r.table, r.table_n, PK_LOBBYNAME, &names)) {
                    int cnt = names.n;
                    for (int i = 0; i < cnt && nlobbies < 16; i++) {
                        if (names.items[i].t == T_STR && names.items[i].bytes) {
                            strncpy(lobbies[nlobbies], (char *)names.items[i].bytes, 127);
                            nlobbies++;
                        }
                    }
                    val_free(&names);
                }
                free(r.table);
            }
        }
        /* fallback names if stats came back empty: the game's naming scheme */
        if (nlobbies == 0) {
            static const char *guess[] = { "Gilla70lobby", "Gilla70MONSTER-lobby", "Gilla70SPLASH-lobby", "Gilla70SANDBOX-lobby", NULL };
            for (int i = 0; guess[i] && nlobbies < 16; i++) strncpy(lobbies[nlobbies++], guess[i], 127);
            fprintf(stderr, "lobby stats empty - trying known name shapes\n");
        }

        /* ---- join each lobby, collect rooms ---- */
        nrooms = 0;
        for (int li = 0; li < nlobbies; li++) {
            if (g_verbose) fprintf(stderr, "lobby %s\n", lobbies[li]);
            buf_t op = { 0 };
            buf_u8(&op, OP_JOINLOBBY);
            tbl_t t; tbl_init(&t);
            tbl_add(&t, PK_LOBBYNAME); wr_str(&t.b, lobbies[li]);
            tbl_add(&t, PK_LOBBYTYPE); wr_byte(&t.b, 0);
            tbl_done(&t, &op);
            if (conn_send_msg(&mc, CMD_OP, &op)) { buf_free(&op); break; }
            buf_free(&op);

            uint64_t until = now_ms() + 4000;
            int got_list = 0;
            while (now_ms() < until) {
                int cmd; buf_t pl = { 0 };
                int rc = conn_next(&mc, 250, &cmd, &pl, until);
                if (rc < 0) { buf_free(&pl); goto done_round; }
                if (rc == 0) { buf_free(&pl); continue; }
                if (cmd == CMD_EVENT) {
                    int code = 0; opresp_t er; memset(&er, 0, sizeof er);
                    if (!parse_op_payload(&pl, 0, &code, &er)) {
                        if (code == 230) { on_game_list(er.table, er.table_n, 1, li); got_list = 1; until = now_ms() + 1500; }
                        else if (code == 229) { on_game_list(er.table, er.table_n, 0, li); got_list = 1; }
                    }
                } else if (cmd == CMD_OPRESP) {
                    int code = 0; opresp_t rr; memset(&rr, 0, sizeof rr);
                    if (!parse_op_payload(&pl, 1, &code, &rr) && code == OP_JOINLOBBY && rr.ret != 0 && g_verbose)
                        fprintf(stderr, "  join refused: %d %s\n", rr.ret, rr.debug);
                }
                buf_free(&pl);
                if (got_list && now_ms() + 500 >= until) break;
            }
            /* leave lobby */
            buf_t lo = { 0 };
            buf_u8(&lo, OP_LEAVELOBBY); buf_u8(&lo, 0);
            conn_send_msg(&mc, CMD_OP, &lo);
            buf_free(&lo);
            /* drain the leave ack briefly */
            { uint64_t u2 = now_ms() + 400; int cmd; buf_t pl = { 0 };
              while (now_ms() < u2) { int rc = conn_next(&mc, 100, &cmd, &pl, u2); buf_free(&pl); if (rc <= 0) break; pl.n = 0; } }
        }
done_round:
        conn_close(&mc);

        /* ---- print ---- */
        printf("gilla rooms - region %s, build %s - %d room(s) listed\n", g_region, g_version, nrooms);
        int shown = 0;
        for (int i = 0; i < nrooms; i++) {
            room_t *r = &rooms[i];
            if (!all && r->players != want) continue;
            printf("  %-24s %2d/%-2d  %s%s%s%s\n", r->name, r->players, r->maxplayers,
                   r->kind[0] ? r->kind : "-", r->is_open ? "" : " closed", r->is_visible ? "" : " hidden", "");
            shown++;
        }
        if (!shown) {
            if (all) printf("  (no rooms)\n");
            else printf("  no rooms with exactly %d player(s) right now\n", want);
        }
        fflush(stdout);

        if (watch) {
            fprintf(stderr, "sleeping 15s...\n");
#ifdef _WIN32
            Sleep(15000);
#else
            usleep(15000 * 1000);
#endif
        }
    } while (watch);

    free(token);
    net_done();
    return 0;
}

int main(int argc, char **argv) {
    int rc = run_main(argc, argv);
    if (g_log) { fclose(g_log); g_log = NULL; }
    maybe_pause();
    return rc;
}
