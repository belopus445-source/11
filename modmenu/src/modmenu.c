/* Gilla mod menu - freestanding aarch64, no system headers.
 *
 * Inventory:
 *   inputs:  JNI touch/key events (com.modmenu.Overlay via classes2.dex),
 *            UDP line commands on 127.0.0.1:27015,
 *            config JSON at <extfiles>/modmenu.json
 *   outputs: software-rendered drawer menu on an ANativeWindow surface,
 *            feature calls into libil2cpp via wiring.h RVAs, config save
 *   side effects: calls game code (fail-closed on unresolved targets),
 *            writes config file, binds one TCP port on loopback
 *   error modes: missing libil2cpp / surface / wiring -> feature shows
 *            UNRESOLVED and stays inert; every path degrades to log-only
 *   perf: render 20 fps cap (50 ms sleep), ~350 KB BSS framebuffers,
 *            one-time 12 MB .data.rel.ro scan at startup (~40 ms)
 *
 * All libc/libdl/liblog symbols are intentionally undefined: the Android
 * dynamic linker resolves them from the global scope (libc/libdl/liblog are
 * loaded in every process). ANativeWindow_* comes from dlopen("libandroid.so").
 */
#include "jni_min.h"
#include "font8x8.inc"
#include "wiring.h"

/* freestanding fixed-width types */
typedef int int32_t;
typedef unsigned int uint32_t;
typedef long long int64_t;
typedef unsigned long long uint64_t;
typedef unsigned long size_t_x;

/* ---- externs resolved at load by bionic's global scope ---- */
extern void *dlopen(const char *, int);
extern void *dlsym(void *, const char *);
extern int   dlclose(void *);
extern const char *dlerror(void);
extern int   __android_log_print(int, const char *, const char *, ...);
extern int   vsnprintf(char *, unsigned long, const char *, __builtin_va_list);
extern void *memcpy(void *, const void *, unsigned long);
extern void *memset(void *, int, unsigned long);
extern int   strcmp(const char *, const char *);
extern int   strncmp(const char *, const char *, unsigned long);
extern unsigned long strlen(const char *);
extern int   snprintf(char *, unsigned long, const char *, ...);
extern int   open(const char *, int, int);
extern long  read(int, void *, unsigned long);
extern long  write(int, const void *, unsigned long);
extern int   close(int);
extern void *mmap(void *, unsigned long, int, int, int, long);
extern int   munmap(void *, unsigned long);
extern int   mprotect(void *, unsigned long, int);
extern int   pthread_create(void *, void *, void *, void *);
extern int   pthread_mutex_lock(void *);
extern int   pthread_mutex_unlock(void *);
extern int   usleep(unsigned int);
extern int   socket(int, int, int);
extern int   bind(int, void *, int);
extern int   listen(int, int);
extern int   accept(int, void *, void *);
extern long  recv(int, void *, unsigned long, int);
extern long  send(int, const void *, unsigned long, int);
extern int   setsockopt(int, int, int, const void *, int);
extern int   close(int);
extern void  free(void *);
extern void *malloc(unsigned long);
extern int   mkdir(const char *, unsigned int);
extern int   getaddrinfo(const char *, const char *, const void *, void **);
extern int   mincore(void *, unsigned long, unsigned char *);
extern void *opendir(const char *);
extern int   closedir(void *);
struct oll_dirent {
    unsigned long d_ino;
    unsigned long d_off;
    unsigned short d_reclen;
    unsigned char  d_type;
    char d_name[256];
};
extern struct oll_dirent *readdir(void *);

/* log: bound via dlopen/dlsym handle (dlsym(0,...) semantics are shaky in
   this freestanding build), AND always appended to a file trail - a weak
   undef once silently ate every line to stderr (nowhere on Android) */
static int (*p_log)(int, const char *, const char *, ...) = 0;
static void *log_h;
static int log_lines;
static int log_dirs;
/* non-static: libmain_stub.c links the same .so and logs through this */
void xlog(int prio, const char *tag, const char *fmt, ...) {
    char buf[512];
    __builtin_va_list ap;
    __builtin_va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    __builtin_va_end(ap);
    if (!p_log && !log_h) {
        log_h = dlopen("liblog.so", 2 /* RTLD_NOW */);
        if (log_h) p_log = (void *)dlsym(log_h, "__android_log_print");
    }
    if (p_log) p_log(prio, tag, "%s", buf);
    /* file trail survives any logcat weirdness; bounded */
    if (log_lines < 400) {
        log_lines++;
        if (!log_dirs) {
            /* android creates the external files dir LATE - preload lines
               were lost until it existed. make the path ourselves. */
            mkdir("/sdcard/Android/data/com.playgilla.gilla", 0771);
            mkdir("/sdcard/Android/data/com.playgilla.gilla/files", 0771);
            log_dirs = 1;
        }
        int fd = open("/sdcard/Android/data/com.playgilla.gilla/files/modmenu.log",
                      0x441 /* O_WRONLY|O_CREAT|O_APPEND */, 0666);
        if (fd >= 0) {
            write(fd, buf, strlen(buf));
            write(fd, "\n", 1);
            close(fd);
        }
    }
}
#define LOGI(...) xlog(4, "ollie", __VA_ARGS__)
#define LOGE(...) xlog(6, "ollie", __VA_ARGS__)

/* ---- tiny libc drops ---- */
static void xmemcpy(void *d, const void *s, unsigned long n) { memcpy(d, s, n); }
static void xmemset(void *d, int c, unsigned long n) { memset(d, c, n); }
static int  xstrcmp(const char *a, const char *b) { return strcmp(a, b); }
static unsigned long xstrlen(const char *s) { return strlen(s); }
static void xsleep_ms(unsigned int ms) { usleep(ms * 1000); }

/* ---- ANativeWindow (libandroid.so, resolved at runtime) ---- */
typedef struct ANativeWindow ANativeWindow;
typedef struct ANativeWindow_Buffer {
    int32_t width, height, stride, format;
    void *bits;
    uint32_t reserved[6];
} ANativeWindow_Buffer;
static ANativeWindow *(*pANativeWindow_fromSurface)(JNIEnv *, jobject);
static int (*pANativeWindow_setBuffersGeometry)(ANativeWindow *, int32_t, int32_t, int32_t);
static int (*pANativeWindow_lock)(ANativeWindow *, ANativeWindow_Buffer *, void *);
static int (*pANativeWindow_unlockAndPost)(ANativeWindow *);

/* ---- state ---- */
#define MENU_W 520
#define MENU_H 760
#define MAX_ITEMS 48
#define UDP_PORT 27015

enum { IT_TOGGLE = 0, IT_SLIDER = 1, IT_BUTTON = 2, IT_SUBMENU = 3, IT_INFO = 4 };

typedef struct {
    int type;
    const char *label;
    int *ibool;          /* toggle target */
    float *fval, fmin, fmax; /* slider target */
    int wire;            /* index into wire_targets, -1 = none */
    int state;           /* toggle mirror when ibool == 0 */
    float sval;          /* slider mirror when fval == 0 */
} MenuItem;

typedef struct {
    /* display */
    ANativeWindow *win;
    int surf_w, surf_h;
    int draw_log;
    int visible;
    /* launcher ("mini location"): shown at start until a mode is picked */
    int launcher;        /* 1 = lobby screen active */
    int mode_sel;        /* preselected button 0 online 1 offline (config) */
    int mode_offline;    /* ARMED offline: non-loopback sockets blocked */
    int tab;             /* 0 features 1 config 2 about */
    int cursor;
    int scroll;
    /* feature values (config-backed) */
    float timescale;
    int   menu_on;
    /* wiring */
    unsigned long il2cpp_base;
    int wire_ok;
    /* input */
    int last_touch_x, last_touch_y;
    int touch_down;
    /* config path */
    char cfg_path[512];
    /* udp */
    int udp_fd;
} MenuState;

static MenuState g;
static char g_lockpad[64];   /* bionic pthread_mutex_t slot (zero-init = initializer) */

static void lock(void)   { pthread_mutex_lock(g_lockpad); }
static void unlock(void) { pthread_mutex_unlock(g_lockpad); }

static MenuItem g_items[MAX_ITEMS];
static int g_nitem;

static void add_item(int type, const char *label, int *ibool, float *fval,
                     float fmin, float fmax, int wire) {
    if (g_nitem >= MAX_ITEMS) return;
    MenuItem *it = &g_items[g_nitem++];
    it->type = type;
    it->label = label;
    it->ibool = ibool;
    it->fval = fval;
    it->fmin = fmin;
    it->fmax = fmax;
    it->wire = wire;
    it->state = ibool ? *ibool : 0;
    it->sval = fval ? *fval : 0.0f;
}

/* ---- il2cpp discovery ---- */
/* /proc/self/maps easily exceeds 100KB in a Unity process - read it whole
   into a HEAP buffer (bounded). the old 8-16KB stack buffers were not just
   truncated: init_thread runs on a 4096-byte stack, so those buffers
   overflowed into heap and the walk saw garbage (patched=0, il2cpp=0x0). */
static long read_maps(char *buf, long cap) {
    int fd = open("/proc/self/maps", 0, 0);
    if (fd < 0) return -1;
    long n = 0;
    for (;;) {
        long r = read(fd, buf + n, cap - 1 - n);
        if (r <= 0) break;
        n += r;
        if (n >= cap - 1) break;
    }
    close(fd);
    buf[n] = 0;
    return n;
}

static unsigned long find_il2cpp_base(void) {
    char *buf = (char *)malloc(262144);
    if (!buf) return 0;
    long n = read_maps(buf, 262144);
    if (n <= 0) { free(buf); return 0; }
    /* first line mentioning libil2cpp.so */
    for (long i = 0; i < n - 13; i++) {
        if (buf[i] == 'l' && !strncmp(buf + i, "libil2cpp.so", 12)) {
            /* walk back to line start, parse hex */
            long s = i;
            while (s > 0 && buf[s - 1] != '\n') s--;
            unsigned long base = 0;
            for (long k = s; k < i && buf[k] != '-'; k++) {
                char c = buf[k];
                base <<= 4;
                if (c >= '0' && c <= '9') base |= (unsigned long)(c - '0');
                else if (c >= 'a' && c <= 'f') base |= (unsigned long)(c - 'a' + 10);
            }
            free(buf);
            return base;
        }
    }
    free(buf);
    return 0;
}

/* ---- offline mode: non-loopback socket block via per-module GOT ----
   inventory: inputs  - connect/sendto/sendmsg GOT slots of every loaded ELF
              outputs - hooked calls pass loopback + AF_UNIX, refuse the rest
              errors  - ECONNREFUSED/EPERM set via __errno, return -1 fail
                        closed; hooks inert unless mode_offline is armed        */
extern int *__errno(void);
static int (*o_connect)(int, const void *, unsigned int);
static long (*o_send)(int, const void *, unsigned long, int);
static long (*o_sendto)(int, const void *, unsigned long, int, const void *, unsigned int);
static long (*o_sendmsg)(int, const void *, int);
static int (*o_getaddrinfo)(const char *, const char *, const void *, void **);

/* ---- ticket dumper: file output + photon auth-frame sniffer ---- */
extern int  open(const char *, int, int);
extern long write(int, const void *, unsigned long);
extern int  close(int);

static void dump_str(const char *path, const char *s) {
    int fd = open(path, 1 | 64 | 1024 /* O_WRONLY|O_CREAT|O_APPEND */, 0660);
    if (fd < 0) return;
    write(fd, s, xstrlen(s));
    close(fd);
}
#define DUMP_PATH "/sdcard/Android/data/com.playgilla.gilla/files/gs-dump.txt"
#define NET_PATH  "/sdcard/Android/data/com.playgilla.gilla/files/gs-net.bin"

static int g_netdumps;
/* photon tcp frame: [0xFB][u32BE len][chan][rel][0xF3][cmd][payload].
   cmd 0xE6 = Auth (op 230) - its payload carries the session token (param
   221). capture those frames as raw bytes; the exe parses them offline. */
static void net_payload_dump(const unsigned char *p, long n) {
    long i;
    if (!p || n < 12 || g_netdumps >= 16) return;
    for (i = 0; i + 9 < n && i < 8192; i++) {
        if (p[i] == 0xFB && p[i + 7] == 0xF3 && p[i + 8] == 0xE6) {
            int fd = open(NET_PATH, 1 | 64 | 1024, 0660);
            if (fd < 0) return;
            char hdr[64];
            int hl = snprintf(hdr, sizeof hdr, "--AUTH n=%ld--\n", n);
            write(fd, hdr, (unsigned long)hl);
            write(fd, p, n > 8192 ? 8192 : n);
            close(fd);
            g_netdumps++;
            LOGI("dump: photon AUTH frame captured (%ld bytes)", n);
            return;
        }
    }
}

static int net_blocked(const void *sa) {
    unsigned short fam;
    const unsigned char *p;
    if (!sa || !g.mode_offline) return 0;
    xmemcpy(&fam, sa, 2);
    p = (const unsigned char *)sa;
    if (fam == 2)                      /* AF_INET: 127/8 has first addr byte 0x7f */
        return p[4] != 0x7f;
    if (fam == 10) {                   /* AF_INET6: ::1 and ::ffff:127/8 pass */
        int i, loop = 1;
        for (i = 0; i < 15; i++) if (p[8 + i] != 0) { loop = 0; break; }
        if (loop && p[8 + 15] == 1) return 0;
        if (p[8] == 0 && p[9] == 0 && p[10] == 0xff && p[11] == 0xff
            && p[12] == 0x7f) return 0;
        return 1;
    }
    return 0;                          /* AF_UNIX / netlink = local, allowed */
}

static int net_logn;
/* bounded trail of real targets - shows what the game reaches for */
static void net_log(const char *kind, const void *sa, unsigned int len,
                    long r, int saved_errno) {
    if (!sa || net_logn >= 24) return;
    unsigned short fam; xmemcpy(&fam, sa, 2);
    if (fam != 2) return;                              /* AF_INET only */
    unsigned char ip[4]; unsigned short po;
    xmemcpy(ip, (const char *)sa + 4, 4);
    xmemcpy(&po, (const char *)sa + 2, 2);
    net_logn++;
    LOGI("net: %s %u.%u.%u.%u:%u -> %ld/%d", kind,
         ip[0], ip[1], ip[2], ip[3],
         (unsigned)((po >> 8) | ((po & 0xff) << 8)), r, saved_errno);
    (void)len;
}
static int h_connect(int fd, const void *sa, unsigned int len) {
    if (net_blocked(sa)) { *__errno() = 111; return -1; }   /* ECONNREFUSED */
    int r = o_connect ? o_connect(fd, sa, len) : -1;
    net_log("connect tcp", sa, len, r, r < 0 ? *__errno() : 0);
    return r;
}
static long h_send(int fd, const void *buf, unsigned long n, int fl) {
    net_payload_dump((const unsigned char *)buf, (long)n);
    return o_send ? o_send(fd, buf, n, fl) : -1;
}
static long h_sendto(int fd, const void *buf, unsigned long n, int fl,
                     const void *sa, unsigned int len) {
    net_payload_dump((const unsigned char *)buf, (long)n);
    if (net_blocked(sa)) { *__errno() = 1; return -1; }     /* EPERM */
    long r = o_sendto ? o_sendto(fd, buf, n, fl, sa, len) : -1;
    net_log("sendto udp", sa, len, r, r < 0 ? *__errno() : 0);
    return r;
}
static long h_sendmsg(int fd, const void *mh, int fl) {
    const void *name = 0; unsigned int nlen = 0;
    if (mh) {
        xmemcpy(&name, mh, 8);
        xmemcpy(&nlen, (const char *)mh + 8, 4);
        void *iov_base = 0; unsigned long iov_len = 0;
        xmemcpy(&iov_base, (const char *)mh + 16, 8);
        xmemcpy(&iov_len, (const char *)mh + 24, 8);
        if (iov_base && iov_len) net_payload_dump((const unsigned char *)iov_base, (long)iov_len);
        if (name && nlen >= 2 && net_blocked(name)) { *__errno() = 1; return -1; }
    }
    long r = o_sendmsg ? o_sendmsg(fd, mh, fl) : -1;
    net_log("sendmsg", name, nlen, r, r < 0 ? *__errno() : 0);
    return r;
}
static int h_getaddrinfo(const char *node, const char *svc,
                         const void *hints, void **res) {
    int r = o_getaddrinfo ? o_getaddrinfo(node, svc, hints, res) : -2; /* EAI_NONAME */
    if (net_logn < 24) {
        net_logn++;
        LOGI("net: getaddrinfo %s:%s -> %d",
             node ? node : "?", svc ? svc : "?", r);
    }
    return r;
}

/* ---- time hook (speedhack): libc clock entrypoints via per-module GOT ---- */
typedef struct { long long sec; long long nsec; } TS;
typedef struct { long long sec; long long usec; } TV;
static int (*o_clock_gettime)(int, TS *);
static int (*o_gettimeofday)(TV *, void *);
static long (*o_time)(long *);
static double g_speed = 1.0;
static long long g_vns, g_rns;   /* virtual/real anchors (ns) */

static long long ts2ns(const TS *t) { return t->sec * 1000000000LL + t->nsec; }

static int h_clock_gettime(int clk, TS *ts) {
    int r = o_clock_gettime(clk, ts);
    if (r == 0 && g_speed != 1.0) {
        long long virt = g_vns + (long long)((ts2ns(ts) - g_rns) * g_speed);
        ts->sec = virt / 1000000000LL;
        ts->nsec = virt - ts->sec * 1000000000LL;
    }
    return r;
}
static int h_gettimeofday(TV *tv, void *tz) {
    int r = o_gettimeofday(tv, tz);
    if (r == 0 && g_speed != 1.0 && tv) {
        long long now = tv->sec * 1000000000LL + tv->usec * 1000LL;
        long long virt = g_vns + (long long)((now - g_rns) * g_speed);
        tv->sec = virt / 1000000000LL;
        tv->usec = (virt - tv->sec * 1000000000LL) / 1000LL;
    }
    return r;
}
static long h_time(long *out) {
    TS ts;
    o_clock_gettime(1 /* CLOCK_MONOTONIC */, &ts);   /* anchor-safe */
    TS rt;
    o_clock_gettime(0 /* CLOCK_REALTIME */, &rt);
    long long virt = g_speed == 1.0 ? ts2ns(&rt)
        : g_vns + (long long)((ts2ns(&rt) - g_rns) * g_speed);
    long sec = (long)(virt / 1000000000LL);
    if (out) *out = sec;
    return sec;
}

static void speed_set(float f) {
    TS now;
    if (o_clock_gettime) {
        o_clock_gettime(1, &now);
        if (g_speed != 1.0)
            g_vns = g_vns + (long long)((ts2ns(&now) - g_rns) * g_speed);
        else
            g_vns = ts2ns(&now);
        g_rns = ts2ns(&now);
    }
    if (f < 0.1f) f = 0.1f;
    if (f > 3.0f) f = 3.0f;
    g_speed = f;
    LOGI("speed = %.2f", f);
}

/* patch one module's GOT slots for symbol `sym` to `hook`. orig pointers come
   from dlsym, NEVER from slot contents: a slot can hold an unresolved PLT stub
   (calling it loops back into the hook) or plain unrelated data (we once
   branched straight into 0x26c00000000 - a GPU constant in some module's
   data). fail closed: the slot must live in this module's PLTGOT range and
   hold either a PLT stub from the module itself or resolved lib code. */
/* probe_ok: every page of [p, p+len) must sit in a live VMA. mincore's
   RESULT (not the resident bit) is the check - it returns ENOMEM for
   address holes and 0 for any valid mapping. Crash #10 taught the maps
   scan this lesson; got_patch_module learned it again in v36 when the
   engine libs (stitched micro-PT_LOAD layouts, memsz > mapped) turned
   mod_end arithmetic into a wild read (SIGSEGV at 0x70cd46f0e0). Bounded:
   at most 128 pages per probe. */
static int probe_ok(const void *p, unsigned long len) {
    unsigned long a = (unsigned long)p & ~0xfffUL;
    unsigned long e = ((unsigned long)p + len + 0xfff) & ~0xfffUL;
    unsigned char vec[1];
    if (e < a || e - a > 128UL * 0x1000UL) return 0;
    for (unsigned long q = a; q < e; q += 0x1000UL)
        if (mincore((void *)q, 0x1000UL, vec) != 0) return 0;
    return 1;
}

/* read_ok: the range must sit inside ONE mapped VMA whose perms allow the
   access ('r', plus 'x' for call targets). mincore only proves a live VMA -
   v40 died SEGV_ACCERR on a mapped-but-unreadable wire slot (the page is
   there, the perms aren't) 0.75 s after boot. Parse /proc/self/maps; fail
   closed on holes, short parses and perm gaps. */
static int read_ok(const void *p, unsigned long len, int need_x) {
    unsigned long a = (unsigned long)p, e = a + len;
    if (!len || e < a) return 0;
    char *buf = (char *)malloc(262144);
    if (!buf) return 0;
    long n = read_maps(buf, 262144);
    long i = 0;
    int ok = 0;
    while (i < n) {
        unsigned long vs = 0, ve = 0;
        int pass;
        for (pass = 0; pass < 2; pass++) {
            unsigned long v = 0;
            int any = 0;
            while (i < n) {
                char c = buf[i];
                int d;
                if (c >= '0' && c <= '9') d = c - '0';
                else if (c >= 'a' && c <= 'f') d = c - 'a' + 10;
                else break;
                v = (v << 4) | (unsigned long)d;
                any = 1;
                i++;
            }
            if (!any) break;
            if (pass == 0) {
                if (i >= n || buf[i] != '-') break;
                i++;
                vs = v;
            } else ve = v;
        }
        if (pass == 2 && i < n && buf[i] == ' ') {
            i++;
            char pr = (i < n) ? buf[i] : 0;
            char px = (i + 2 < n) ? buf[i + 2] : 0;
            if (vs <= a && ve >= e) {
                ok = (pr == 'r' && (!need_x || px == 'x'));
                break;
            }
        }
        while (i < n && buf[i] != '\n') i++;
        if (i < n) i++;
    }
    free(buf);
    return ok;
}

/* ---- forensics: the integrity verdict reads a version file we have
   never seen. Walk the app's own data dirs late in boot and sniff every
   file head into logcat. Bounded: depth 3, 48 entries/dir, 384-byte sniff. ---- */

static void fr_sniff(const char *path) {
    int fd = open(path, 0, 0);
    if (fd < 0) return;
    char b[384];
    long n = read(fd, b, 383);
    close(fd);
    if (n <= 0) return;
    for (long i = 0; i < n; i++) {
        char c = b[i];
        if (c != '\t' && (c < 0x20 || c > 0x7e)) b[i] = '.';
    }
    b[n] = 0;
    LOGI("FR sniff %s: %s", path, b);
}

static void fr_walk(const char *dir, int depth) {
    if (depth > 3) return;
    void *d = opendir(dir);
    if (!d) return;
    LOGI("FR dir %s", dir);
    char path[512];
    int count = 0;
    for (;;) {
        struct oll_dirent *de = readdir(d);
        if (!de || ++count > 48) break;
        const char *n = de->d_name;
        if (n[0] == '.' && (!n[1] || (n[1] == '.' && !n[2]))) continue;
        long dl = 0, nl = 0;
        while (dir[dl]) dl++;
        while (n[nl]) nl++;
        if (dl + nl + 2 >= (long)sizeof(path)) continue;
        for (long k = 0; k < dl; k++) path[k] = dir[k];
        path[dl] = '/';
        for (long k = 0; k <= nl; k++) path[dl + 1 + k] = n[k];
        if (de->d_type == 4) fr_walk(path, depth + 1);
        else if (de->d_type == 8 || de->d_type == 0) {
            /* list EVERY file (names are the map) and sniff every one -
               384 bytes each is cheap and the version file may be named
               anything (shared_prefs xml, db, webview cache, v.dat...) */
            LOGI("FR file %s", path);
            fr_sniff(path);
        }
    }
    closedir(d);
}

static void fr_all(void) {
    /* the app ROOT first: shared_prefs/, databases/, app_webview/ live
       NEXT TO files/, not inside it - the earlier walk missed them */
    fr_walk("/data/user/0/com.playgilla.gilla", 1);
    fr_walk("/data/user/0/com.playgilla.gilla/files", 1);
    fr_walk("/data/user/0/com.playgilla.gilla/cache", 1);
    fr_walk("/data/user/0/com.playgilla.gilla/no_backup", 1);
    fr_walk("/storage/emulated/0/Android/data/com.playgilla.gilla/files", 1);
    fr_walk("/storage/emulated/0/Android/data/com.playgilla.gilla/cache", 1);
}

static int got_patch_module(unsigned long base, const char *sym, void *hook) {
    unsigned char *eh = (unsigned char *)base;
    if (eh[0] != 0x7f || eh[1] != 'E') return 0;
    unsigned long phoff; unsigned short phentsize, phnum;
    xmemcpy(&phoff, eh + 32, 8);
    xmemcpy(&phentsize, eh + 54, 2);
    xmemcpy(&phnum, eh + 56, 2);
    if (phentsize < 56 || phnum == 0 || phnum > 128) return 0;
    unsigned long dyn_vaddr = 0, dyn_sz = 0, load_bias = 0, first = 0;
    unsigned long mod_end = base + 0x1000;
    for (int i = 0; i < phnum; i++) {
        unsigned char *ph = eh + phoff + (unsigned long)i * phentsize;
        if (!probe_ok(ph, phentsize)) return 0;
        unsigned int ptype; xmemcpy(&ptype, ph, 4);
        unsigned long pv, psz;
        xmemcpy(&pv, ph + 16, 8);
        xmemcpy(&psz, ph + 40, 8);
        if (ptype == 1) {
            if (!first) { first = pv; load_bias = base - pv; }
            unsigned long e = load_bias + pv + psz;
            if (e > mod_end) mod_end = e;
        }
        if (ptype == 2) { dyn_vaddr = pv; dyn_sz = psz; }
    }
    if (!dyn_sz) return 0;
    /* never patch our own module */
    if (base <= (unsigned long)got_patch_module &&
        (unsigned long)got_patch_module < mod_end) return 0;
    /* PT_DYNAMIC lives at its p_VADDR (p_offset is a FILE offset - using it
       misparsed the table and once made us call a garbage "orig" pointer) */
    unsigned char *dyn = (unsigned char *)(load_bias + dyn_vaddr);
    if ((unsigned long)dyn < base || (unsigned long)dyn + dyn_sz > mod_end) return 0;
    if (!probe_ok(dyn, dyn_sz)) return 0;
    unsigned long jmprel = 0, pltrelsz = 0, strtab = 0, symtab = 0, pltgot = 0;
    for (unsigned long o = 0; o + 16 <= dyn_sz; o += 16) {
        unsigned long tag, val;
        xmemcpy(&tag, dyn + o, 8); xmemcpy(&val, dyn + o + 8, 8);
        if (tag == 23) jmprel = val;
        else if (tag == 2) pltrelsz = val;
        else if (tag == 5) strtab = val;
        else if (tag == 6) symtab = val;
        else if (tag == 3) pltgot = val;
        else if (tag == 0) break;
    }
    if (!jmprel || !strtab || !symtab || !pltrelsz || !pltgot) return 0;
    if (pltrelsz > 0x4000000UL) return 0;
    unsigned long rel = load_bias + jmprel;
    unsigned long str = load_bias + strtab;
    if (rel < base || rel + pltrelsz > mod_end) return 0;
    if (str < base || str >= mod_end) return 0;
    if (!probe_ok((void *)rel, pltrelsz)) return 0;
    if (!probe_ok((void *)str, 1)) return 0;
    int patched = 0;
    for (unsigned long o = 0; o + 24 <= pltrelsz; o += 24) {
        unsigned long roff, rinfo, radd;
        xmemcpy(&roff, (void *)(rel + o), 8); xmemcpy(&rinfo, (void *)(rel + o + 8), 8);
        xmemcpy(&radd, (void *)(rel + o + 16), 8);
        unsigned long si = rinfo >> 32;
        unsigned long sy = load_bias + symtab + si * 24;
        if (sy < base || sy + 24 > mod_end) continue;
        if (!probe_ok((void *)sy, 24)) continue;
        unsigned long nameoff;
        xmemcpy(&nameoff, (void *)sy, 4);
        if (nameoff >= mod_end - str) continue;
        const char *nm = (const char *)(str + nameoff);
        if (!probe_ok(nm, 64)) continue;
        /* bounded compare: the name must terminate inside the module */
        int k = 0, match = 0;
        for (; k < 64 && sym[k]; k++)
            if (nm + k >= (const char *)mod_end || nm[k] != sym[k]) break;
        if (sym[k] == 0 && nm + k < (const char *)mod_end && nm[k] == 0) match = 1;
        if (!match) continue;
        /* JUMP_SLOT roffs live in .got.plt, which starts at DT_PLTGOT */
        unsigned long slot_va = load_bias + roff;
        if (slot_va < load_bias + pltgot || slot_va + 8 > load_bias + pltgot + 0x10000UL
            || slot_va + 8 > mod_end) {
            LOGE("hook %s: bogus match base=%p slot=%p - skipped",
                 sym, (void *)base, (void *)slot_va);
            continue;
        }
        void **slot = (void **)slot_va;
        if (!probe_ok(slot, 8)) {
            LOGE("hook %s: slot=%p not in a live mapping - skipped",
                 sym, (void *)slot_va);
            continue;
        }
        unsigned long v = (unsigned long)*slot;
        if (v == (unsigned long)hook) continue;      /* already ours (rescan) */
        /* slot content must be a PLT stub from this module or resolved lib
           code (arm64 userspace lib space) - anything else is data we must
           not read as a function pointer */
        if (!((v >= base && v < mod_end) ||
              (v >= 0x700000000000UL && v <= 0x7fffffffffffUL))) {
            LOGE("hook %s: slot=%p holds %p - skipped",
                 sym, (void *)slot_va, (void *)v);
            continue;
        }
        /* mprotect ONLY the pages holding the 8-byte slot (never a fixed
           0x3000 span: that froze neighboring .data to read-only and
           SIGSEGV'd the game at startup). Restore RW, not R: an RW GOT
           page is harmless, a frozen .data page is fatal. */
        unsigned long p1 = slot_va & ~0xfffUL;
        unsigned long p2 = (slot_va + 7) & ~0xfffUL;
        unsigned long span = p2 - p1 + 0x1000;
        if (mprotect((void *)p1, span, 3 /* RW */) != 0) continue;
        *slot = hook;
        patched++;
        LOGI("hook %s -> %p (slot %p in %p was %p)",
             sym, hook, (void *)slot_va, (void *)base, (void *)v);
    }
    return patched;
}

static void scan_patch_modules(void);
static void install_time_hooks(void) {
    /* real libc originals via a libc dlopen handle, unconditional. FAIL
       CLOSED: no orig -> NO GOT patching at all (a hooked call with a null
       orig returns -1 and would silently kill the game's networking) */
    void *libc_h = dlopen("libc.so", 2 /* RTLD_NOW */);
    if (!libc_h) { LOGE("hooks: no libc handle - not patching"); return; }
    o_clock_gettime = (void *)dlsym(libc_h, "clock_gettime");
    o_gettimeofday = (void *)dlsym(libc_h, "gettimeofday");
    o_time = (void *)dlsym(libc_h, "time");
    o_connect = (void *)dlsym(libc_h, "connect");
    o_sendto = (void *)dlsym(libc_h, "sendto");
    o_sendmsg = (void *)dlsym(libc_h, "sendmsg");
    o_getaddrinfo = (void *)dlsym(libc_h, "getaddrinfo");
    if (!(o_clock_gettime && o_gettimeofday && o_time && o_connect
          && o_sendto && o_sendmsg && o_getaddrinfo)) {
        LOGE("hooks: orig resolve incomplete - not patching (fail closed)");
        return;
    }
    scan_patch_modules();
}

/* idempotent: safe to call again later for modules loaded after boot
   (libil2cpp.so is NOT loaded yet when the constructor runs) */
static void scan_patch_modules(void) {
    static int anchor_set;
    char *buf = (char *)malloc(262144);
    if (!buf) return;
    long n = read_maps(buf, 262144);
    if (n <= 0) { free(buf); return; }
    int patched = 0;
    long i = 0;
    int mods = 0;
    /* one maps line: "start-end perms offset dev inode path". only a
       READABLE mapping at FILE OFFSET 0 with a .so path is a module base -
       probing random line starts SIGSEGV'd on guard pages (v17 crash #10:
       fault addr == the parsed maps start). mincore closes the unmap race. */
    while (i < n && mods < 64) {
        unsigned long start = 0, end = 0, off = 0;
        int ok = 1;
        for (int pass = 0; pass < 2 && ok; pass++) {
            unsigned long v = 0;
            int any = 0;
            while (i < n) {
                char c = buf[i];
                int d;
                if (c >= '0' && c <= '9') d = c - '0';
                else if (c >= 'a' && c <= 'f') d = c - 'a' + 10;
                else break;
                v = (v << 4) | (unsigned long)d;
                any = 1;
                i++;
            }
            if (!any) { ok = 0; break; }
            if (pass == 0) {
                start = v;
                if (i >= n || buf[i] != '-') { ok = 0; break; }
                i++;
            } else end = v;
        }
        if (!ok) { while (i < n && buf[i] != '\n') i++; if (i < n) i++; continue; }
        (void)end;
        if (i >= n || buf[i] != ' ') { while (i < n && buf[i] != '\n') i++; if (i < n) i++; continue; }
        i++;
        char p0 = (i < n) ? buf[i] : 0;                 /* perms[0] = r? */
        i += 4;                                          /* perms word */
        if (i >= n || buf[i] != ' ') { while (i < n && buf[i] != '\n') i++; if (i < n) i++; continue; }
        i++;
        {
            int any = 0;
            while (i < n) {
                char c = buf[i];
                int d;
                if (c >= '0' && c <= '9') d = c - '0';
                else if (c >= 'a' && c <= 'f') d = c - 'a' + 10;
                else break;
                off = (off << 4) | (unsigned long)d;
                any = 1;
                i++;
            }
            if (!any) { while (i < n && buf[i] != '\n') i++; if (i < n) i++; continue; }
        }
        /* skip dev + inode, capture path span */
        while (i < n && buf[i] == ' ') i++;
        while (i < n && buf[i] != ' ' && buf[i] != '\n') i++;
        while (i < n && buf[i] == ' ') i++;
        while (i < n && buf[i] != ' ' && buf[i] != '\n') i++;
        while (i < n && buf[i] == ' ') i++;
        long ps = i;
        while (i < n && buf[i] != '\n') i++;
        long pe = i;
        if (i < n) i++;
        if (p0 != 'r' || off != 0 || pe - ps < 4) continue;
        if (!(buf[pe - 1] == 'o' && buf[pe - 2] == 's' && buf[pe - 3] == '.')) continue;
        if (start <= 0x1000) continue;
        unsigned char vec[1];
        if (mincore((void *)start, 4096, vec) != 0) continue;
        {
            unsigned char *p = (unsigned char *)start;
            if (p[0] == 0x7f && p[1] == 'E' && p[2] == 'L' && p[3] == 'F') {
                mods++;
                patched += got_patch_module(start, "clock_gettime", (void *)h_clock_gettime) != 0;
                patched += got_patch_module(start, "gettimeofday", (void *)h_gettimeofday) != 0;
                patched += got_patch_module(start, "time", (void *)h_time) != 0;
                patched += got_patch_module(start, "connect", (void *)h_connect) != 0;
                patched += got_patch_module(start, "send", (void *)h_send) != 0;
                patched += got_patch_module(start, "sendto", (void *)h_sendto) != 0;
                patched += got_patch_module(start, "sendmsg", (void *)h_sendmsg) != 0;
                patched += got_patch_module(start, "getaddrinfo", (void *)h_getaddrinfo) != 0;
            }
        }
    }
    LOGI("hooks: patched=%d mods=%d orig clock=%s gettimeofday=%s time=%s connect=%s sendto=%s sendmsg=%s gai=%s",
         patched, mods, o_clock_gettime ? "OK" : "-", o_gettimeofday ? "OK" : "-",
         o_time ? "OK" : "-", o_connect ? "OK" : "-",
         o_sendto ? "OK" : "-", o_sendmsg ? "OK" : "-",
         o_getaddrinfo ? "OK" : "-");
    if (o_clock_gettime && !anchor_set) {
        TS now;
        o_clock_gettime(1, &now);
        g_rns = g_vns = ts2ns(&now);
        anchor_set = 1;
    }
    free(buf);
}

/* ---- feature calls (fail closed; ptr resolved lazily from the runtime
   method table at WIRE_ARRAY_VA, filled by the game's metadata init) ---- */
static unsigned long wire_resolved[64];

static void *wire_fn(int wire) {
    const WireTarget *t;
    unsigned long expected;
    if (wire < 0 || wire >= (int)(sizeof(wire_targets) / sizeof(wire_targets[0]))) return 0;
    t = &wire_targets[wire];
    /* A generated row carries the exact method-pointer RVA from the same APK
       dump. Without it, an index alone is stale data and stays inert. */
    if (!g.il2cpp_base || !t->rva) return 0;
    expected = g.il2cpp_base + t->rva;
    if (wire_resolved[wire]) {
        unsigned long cv = wire_resolved[wire];
        if (cv == expected) return (void *)cv;
        wire_resolved[wire] = 0;
    }
    unsigned long *slot = (unsigned long *)(g.il2cpp_base + WIRE_ARRAY_VA
                                           + (unsigned long)t->idx * 8);
    /* the method-pointer table page is not guaranteed readable: v37 died
       SEGV_ACCERR on *slot at base+0x65f3430 the first time base != 0.
       Probe the page first - fail closed to UNRESOLVED. */
    if (!read_ok(slot, 8, 0)) {
        /* throttle: the render loop retries ~18/s and the spam alone was
           rotating our log stream. first miss + every 64th per wire. */
        static unsigned char wire_fail_logged[64];
        if (wire < 64 && (wire_fail_logged[wire] == 0 ||
                          (wire_fail_logged[wire] & 63) == 0))
            LOGE("wire %s: slot %p not readable - UNRESOLVED", t->name, (void *)slot);
        if (wire < 64) wire_fail_logged[wire]++;
        return 0;
    }
    unsigned long v = *slot;
    /* Exact match prevents a stale row from turning into an arbitrary call.
       call_void/call_f32 still verify that the target page is executable. */
    if (v == expected) {
        wire_resolved[wire] = v;
        return (void *)v;
    }
    LOGE("wire %s: idx=%d expected=%p got=%p - UNRESOLVED",
         t->name, t->idx, (void *)expected, (void *)v);
    return 0;
}

static void call_void(int wire) {
    const WireTarget *t = &wire_targets[wire];
    void *fn = wire_fn(wire);
    if (!fn) {
        LOGE("call %s: UNRESOLVED (idx=%d)", t->name, t->idx);
        return;
    }
    if (t->kind != WIRE_VOID) {
        LOGE("call %s: kind mismatch", t->name);
        return;
    }
    if (!read_ok(fn, 4, 1)) {
        LOGE("call %s: target %p not in a live mapping", t->name, fn);
        return;
    }
    LOGI("call %s @ %p", t->name, fn);
    ((void (*)(void))fn)();
}

static void call_f32(int wire, float v) {
    const WireTarget *t = &wire_targets[wire];
    void *fn = wire_fn(wire);
    if (!fn) {
        LOGE("call %s: UNRESOLVED (idx=%d)", t->name, t->idx);
        return;
    }
    if (t->kind != WIRE_F32) {
        LOGE("call %s: kind mismatch", t->name);
        return;
    }
    if (!read_ok(fn, 4, 1)) {
        LOGE("call %s: target %p not in a live mapping", t->name, fn);
        return;
    }
    LOGI("call %s(%.2f) @ %p", t->name, v, fn);
    ((void (*)(float))fn)(v);
}

static void apply_timescale(void) {
    speed_set(g.timescale);
}

static void mode_choose(int online) {
    g.mode_offline = online ? 0 : 1;
    g.mode_sel = online ? 0 : 1;
    g.launcher = 0;
    g.visible = 0;
    if (!online) install_time_hooks();   /* catch late-loaded libs */
    LOGI("mode: %s", online ? "ONLINE" : "OFFLINE (non-loopback net blocked)");
}

/* ---- config JSON (flat, our own format) ---- */
static void cfg_write(void) {
    int fd = open(g.cfg_path, 0x241 /* O_WRONLY|O_CREAT|O_TRUNC */, 0644);
    if (fd < 0) { LOGE("cfg save: open failed"); return; }
    char b[2048];
    int n = snprintf(b, sizeof(b),
        "{\n  \"menu_on\": %s,\n  \"timescale\": %.3f,\n  \"features\": {\n",
        g.menu_on ? "true" : "false", g.timescale);
    write(fd, b, (unsigned long)n);
    for (int i = 0; i < g_nitem; i++) {
        MenuItem *it = &g_items[i];
        if (it->wire < 0) continue;
        const WireTarget *t = &wire_targets[it->wire];
        n = snprintf(b, sizeof(b), "%s    \"%s\": %s",
                     (i > 0 && g_items[i - 1].wire >= 0) ? ",\n" : "",
                     t->name, it->state ? "true" : "false");
        write(fd, b, (unsigned long)n);
    }
    n = snprintf(b, sizeof(b), "\n  }\n}\n");
    write(fd, b, (unsigned long)n);
    close(fd);
    LOGI("cfg saved: %s", g.cfg_path);
}

static void cfg_read(void) {
    int fd = open(g.cfg_path, 0, 0);
    if (fd < 0) return;
    char b[8192];
    long n = read(fd, b, sizeof(b) - 1);
    close(fd);
    if (n <= 0) return;
    b[n] = 0;
    /* "mode": "online"/"offline" -> preselect only; launcher arms on pick */
    for (long i = 0; i < n - 8; i++) {
        if (!strncmp(b + i, "\"mode\"", 6)) {
            long j = i + 6;
            while (j < n && b[j] != '"') j++;
            if (!strncmp(b + j, "\"offline\"", 9)) g.mode_sel = 1;
            else if (!strncmp(b + j, "\"online\"", 8)) g.mode_sel = 0;
            break;
        }
    }
    /* scan for "timescale": <num> */
    for (long i = 0; i < n - 12; i++) {
        if (!strncmp(b + i, "\"timescale\"", 11)) {
            long j = i + 11;
            while (j < n && (b[j] == ' ' || b[j] == ':')) j++;
            float v = 0.0f, sign = 1.0f, scale = 0.1f;
            int seen = 0;
            if (b[j] == '-') { sign = -1.0f; j++; }
            for (; j < n; j++) {
                if (b[j] >= '0' && b[j] <= '9') {
                    v = seen ? v + (float)(b[j] - '0') * scale : v * 10.0f + (float)(b[j] - '0');
                    if (seen) scale *= 0.1f;
                    seen = 1;
                } else if (b[j] == '.' && !seen) { seen = 1; }
                else break;
            }
            if (v > 0.01f) g.timescale = sign * v;
        }
    }
    /* feature flags: "name": true/false inside features */
    for (int k = 0; k < g_nitem; k++) {
        MenuItem *it = &g_items[k];
        if (it->wire < 0) continue;
        const char *nm = wire_targets[it->wire].name;
        for (long i = 0; i < n - xstrlen(nm) - 4; i++) {
            if (b[i] == '"' && !strncmp(b + i + 1, nm, xstrlen(nm)) && b[i + 1 + xstrlen(nm)] == '"') {
                long j = i + 2 + xstrlen(nm);
                while (j < n && (b[j] == ' ' || b[j] == ':')) j++;
                if (!strncmp(b + j, "true", 4)) { it->state = 1; if (it->ibool) *it->ibool = 1; }
                if (!strncmp(b + j, "false", 5)) { it->state = 0; if (it->ibool) *it->ibool = 0; }
                break;
            }
        }
    }
    LOGI("cfg loaded: %s", g.cfg_path);
}

/* ---- software render ---- */
static void draw_px(ANativeWindow_Buffer *fb, int x, int y, unsigned c) {
    if (x < 0 || y < 0 || x >= fb->width || y >= fb->height) return;
    ((unsigned *)fb->bits)[(unsigned long)y * (unsigned long)fb->stride + (unsigned long)x] = c;
}
static void fill_rect(ANativeWindow_Buffer *fb, int x, int y, int w, int h, unsigned c) {
    for (int j = y; j < y + h; j++)
        for (int i = x; i < x + w; i++)
            draw_px(fb, i, j, c);
}
static void draw_char(ANativeWindow_Buffer *fb, int x, int y, char ch, unsigned c) {
    if (ch < 32 || ch > 127) ch = '?';
    const unsigned char *gl = &font8x8[(ch - 32) * 8];
    for (int r = 0; r < 8; r++)
        for (int b = 0; b < 8; b++)
            if (gl[r] & (1u << b))
                draw_px(fb, x + b, y + r, c);
}
static void draw_str(ANativeWindow_Buffer *fb, int x, int y, const char *s, unsigned c) {
    for (; *s; s++, x += 8) draw_char(fb, x, y, *s, c);
}

#define C_BG     0xFF141618u
#define C_PANEL  0xFF202428u
#define C_ACCENT 0xFFFF6A00u
#define C_TEXT   0xFFE8E8E8u
#define C_DIM    0xFF9A9A9Au
#define C_ON     0xFF3DDC84u
#define C_OFF    0xFFB04040u

/* launcher "mini location": sky gradient + perspective grid + two podium
   buttons. Rects shared with touch hit-testing via launcher_btn_rects. */
static void launcher_btn_rects(int w, int h, int *rx, int *ry1, int *ry2,
                               int *rw, int *rh) {
    int horizon = h * 55 / 100;
    *rw = w * 2 / 3;
    *rh = 72;
    *rx = (w - *rw) / 2;
    *ry1 = horizon + (h - horizon) / 4;
    *ry2 = *ry1 + *rh + 28;
}

static void render_launcher(ANativeWindow_Buffer *fb) {
    int w = fb->width, h = fb->height;
    int horizon = h * 55 / 100;
    int x, y;
    /* sky gradient */
    for (y = 0; y < horizon; y++) {
        unsigned r = 0x14 + (unsigned)(y * 0x28 / horizon);
        unsigned gc = 0x22 + (unsigned)(y * 0x44 / horizon);
        unsigned b = 0x44 + (unsigned)(y * 0x58 / horizon);
        fill_rect(fb, 0, y, w, 1, 0xFF000000u | (r << 16) | (gc << 8) | b);
    }
    /* sun */
    for (y = -28; y <= 28; y++)
        for (x = -28; x <= 28; x++)
            if (x * x + y * y <= 28 * 28)
                draw_px(fb, w * 72 / 100 + x, h * 16 / 100 + y, 0xFFFFD27Fu);
    /* ground */
    fill_rect(fb, 0, horizon, w, h - horizon, 0xFF131E18u);
    for (y = 1; y <= 7; y++) {                     /* horizon-crowded lines */
        int ly = horizon + (y * y) * (h - horizon) / 64;
        fill_rect(fb, 0, ly, w, 1, 0xFF24382Eu);
    }
    for (x = 0; x <= 8; x++) {                     /* converging lines */
        int x0 = x * w / 8, steps = h - horizon;
        for (int st = 0; st <= steps; st++) {
            int px = x0 + (w / 2 - x0) * st / steps;
            int py = h - (h - horizon) * st / steps;
            draw_px(fb, px, py, 0xFF24382Eu);
        }
    }
    /* title */
    fill_rect(fb, 0, 0, w, 36, C_ACCENT);
    draw_str(fb, 8, 12, "GILLA - SELECT MODE", 0xFF101010u);
    draw_str(fb, 8, 48, "MINI LOBBY // olliE", C_TEXT);
    /* buttons */
    int rx, ry1, ry2, rw, rh;
    launcher_btn_rects(w, h, &rx, &ry1, &ry2, &rw, &rh);
    const int ys[2] = { ry1, ry2 };
    const char *labels[2] = { "1  ONLINE MODE", "2  OFFLINE MODE" };
    const char *subs[2] = { "normal play, net open", "net blocked, safe mods" };
    for (int b = 0; b < 2; b++) {
        int by = ys[b];
        fill_rect(fb, rx + 6, by + 6, rw, rh, 0xFF0C1210u);          /* shadow */
        fill_rect(fb, rx, by, rw, rh, 0xFF20282Cu);
        unsigned bord = (g.mode_sel == b) ? C_ACCENT : 0xFF4A5A66u;
        fill_rect(fb, rx, by, rw, 3, bord);
        fill_rect(fb, rx, by + rh - 3, rw, 3, bord);
        fill_rect(fb, rx, by, 3, rh, bord);
        fill_rect(fb, rx + rw - 3, by, 3, rh, bord);
        draw_str(fb, rx + 16, by + 18, labels[b], C_TEXT);
        draw_str(fb, rx + 16, by + 40, subs[b], C_DIM);
    }
    draw_str(fb, 8, h - 44, "TAP BUTTON OR PRESS A/B", C_DIM);
    draw_str(fb, 8, h - 30, "X OPENS THE MENU", C_DIM);
    draw_str(fb, 8, h - 14, "@oll.fx cooked something dangerous https://discord.gg/ojailbreaks", C_DIM);
}

static void render_menu(ANativeWindow_Buffer *fb) {
    fill_rect(fb, 0, 0, fb->width, fb->height, 0xE0101214u);
    fill_rect(fb, 0, 0, fb->width, 36, C_ACCENT);
    draw_str(fb, 8, 12, "olliE MENU - Gilla v18", 0xFF101010u);
    /* tabs */
    const char *tabs[3] = { "FEATURES", "CONFIG", "ABOUT" };
    for (int t = 0; t < 3; t++) {
        int x = 8 + t * 130;
        fill_rect(fb, x, 44, 120, 28, t == g.tab ? C_ACCENT : C_PANEL);
        draw_str(fb, x + 8, 54, tabs[t], t == g.tab ? 0xFF101010u : C_TEXT);
    }
    /* items */
    int y = 84;
    int row_h = 30;
    for (int i = g.scroll; i < g_nitem && y + row_h < fb->height - 40; i++) {
        MenuItem *it = &g_items[i];
        unsigned bg = (i == g.cursor) ? 0xFF30363Cu : C_PANEL;
        fill_rect(fb, 8, y, fb->width - 16, row_h - 4, bg);
        draw_str(fb, 16, y + 8, it->label, C_TEXT);
        int rx = fb->width - 150;
        if (it->type == IT_TOGGLE) {
            fill_rect(fb, rx, y + 6, 60, 18, it->state ? C_ON : C_OFF);
            draw_str(fb, rx + 8, y + 10, it->state ? "ON" : "OFF", 0xFF101010u);
        } else if (it->type == IT_SLIDER) {
            float v = it->fval ? *it->fval : it->sval;
            int w = (int)(120.0f * (v - it->fmin) / (it->fmax - it->fmin + 1e-6f));
            fill_rect(fb, rx, y + 10, 120, 10, 0xFF404040u);
            fill_rect(fb, rx, y + 10, w, 10, C_ACCENT);
            char nb[24];
            snprintf(nb, sizeof(nb), "%.2f", v);
            draw_str(fb, rx + 128, y + 8, nb, C_TEXT);
        } else if (it->type == IT_BUTTON) {
            fill_rect(fb, rx, y + 6, 80, 18, 0xFF0055A5u);
            draw_str(fb, rx + 10, y + 10, "CALL", C_TEXT);
        }
        y += row_h;
    }
    /* footer */
    fill_rect(fb, 0, fb->height - 34, fb->width, 34, C_PANEL);
    char foot[128];
    snprintf(foot, sizeof(foot), "il2cpp %s | wire %s | MODE %s",
             g.il2cpp_base ? "OK" : "MISSING",
             wire_fn(0) ? "OK" : "PENDING",
             g.launcher ? "PICK" : (g.mode_offline ? "OFFLINE" : "ONLINE"));
    draw_str(fb, 8, fb->height - 28, foot, C_DIM);
    draw_str(fb, 8, fb->height - 14, "@oll.fx cooked something dangerous https://discord.gg/ojailbreaks", C_DIM);
}

/* ---- input ---- */
static void item_dec(int d) {
    if (!g_nitem) return;
    g.cursor += d;
    if (g.cursor < 0) g.cursor = g_nitem - 1;
    if (g.cursor >= g_nitem) g.cursor = 0;
    if (g.cursor < g.scroll) g.scroll = g.cursor;
    if (g.cursor > g.scroll + 18) g.scroll = g.cursor - 18;
}
static void item_activate(int inc) {
    if (!g_nitem) return;
    MenuItem *it = &g_items[g.cursor];
    if (it->type == IT_TOGGLE) {
        it->state = !it->state;
        if (it->ibool) *it->ibool = it->state;
        if (it->wire >= 0 && it->state) call_void(it->wire);
    } else if (it->type == IT_SLIDER) {
        float *v = it->fval ? it->fval : &it->sval;
        float step = (it->fmax - it->fmin) * 0.05f * (float)inc;
        *v += step;
        if (*v < it->fmin) *v = it->fmin;
        if (*v > it->fmax) *v = it->fmax;
        if (it->fval == &g.timescale) apply_timescale();
        else if (it->wire >= 0 && wire_targets[it->wire].kind == WIRE_F32)
            call_f32(it->wire, *v);
    } else if (it->type == IT_BUTTON) {
        if (it->wire >= 0) call_void(it->wire);
        else if (!xstrcmp(it->label, "Save config")) cfg_write();
        else if (!xstrcmp(it->label, "Load config")) cfg_read();
    }
}

static void on_touch_jni(float x, float y, int action) {
    /* action: 0 down, 1 up, 2 move; coords arrive in surface space and are
       scaled into the MENU_W x MENU_H render buffer */
    int bx, by;
    lock();
    if (g.surf_w > 0 && g.surf_h > 0) {
        bx = (int)(x * (float)MENU_W / (float)g.surf_w);
        by = (int)(y * (float)MENU_H / (float)g.surf_h);
    } else {
        bx = (int)x;
        by = (int)y;
    }
    if (action == 0) {
        g.last_touch_x = bx;
        g.last_touch_y = by;
        g.touch_down = 1;
    } else if (action == 1 && g.touch_down) {
        g.touch_down = 0;
        int dy = by - g.last_touch_y;
        int dx = bx - g.last_touch_x;
        if (g.launcher && !g.visible) {
            int rx, ry1, ry2, rw, rh;
            launcher_btn_rects(MENU_W, MENU_H, &rx, &ry1, &ry2, &rw, &rh);
            if (bx >= rx && bx <= rx + rw && by >= ry1 && by <= ry1 + rh) {
                mode_choose(1);
            } else if (bx >= rx && bx <= rx + rw && by >= ry2 && by <= ry2 + rh) {
                mode_choose(0);
            } else if (by < MENU_H * 55 / 100) {
                g.mode_sel = 1 - g.mode_sel;   /* sky tap flips selection */
            }
        } else if (dy > 60) item_dec(3);
        else if (dy < -60) item_dec(-3);
        else {
            /* row pick */
            int row = (by - 84) / 30 + g.scroll;
            if (row >= 0 && row < g_nitem) {
                g.cursor = row;
                if (dx > 80) item_activate(1);
                else if (dx < -80) item_activate(-1);
                else item_activate(1);
            }
        }
    }
    unlock();
}

static void on_key_jni(int code, int action) {
    /* action: 0 down, 1 up; only act on down */
    if (action != 0) return;
    lock();
    if (code == 98) { g.visible = !g.visible; } /* BUTTON_X -> open/close menu */
    else if (g.launcher && !g.visible && (code == 96 || code == 8))
        mode_choose(1);                     /* A or 1 -> ONLINE  */
    else if (g.launcher && !g.visible && (code == 97 || code == 9))
        mode_choose(0);                     /* B or 2 -> OFFLINE */
    else if (code == 24) item_dec(1);            /* VOLUMEUP   -> next */
    else if (code == 25) item_activate(1);  /* VOLUMEDOWN -> act  */
    else if (code == 96) item_activate(1);  /* BUTTON_A   -> act  */
    else if (code == 97) item_dec(-1);      /* BUTTON_B   -> prev */
    else if (code == 99) { g.tab = (g.tab + 1) % 3; } /* BUTTON_Y */
    unlock();
}

/* ---- UDP control (hotkey/scripting bridge) ---- */
static void udp_cmd(const char *line) {
    /* commands: TOGGLE <n> | ACT <n> | SET timescale <f> | SHOW | HIDE |
       SAVE | LOAD | TAB <n> | CUR <n> */
    lock();
    if (!strncmp(line, "TOGGLE ", 7)) {
        int i = 0;
        const char *p = line + 7;
        while (*p >= '0' && *p <= '9') { i = i * 10 + (*p - '0'); p++; }
        if (i >= 0 && i < g_nitem) { g.cursor = i; item_activate(1); }
    } else if (!strncmp(line, "ACT ", 4)) {
        int i = 0;
        const char *p = line + 4;
        while (*p >= '0' && *p <= '9') { i = i * 10 + (*p - '0'); p++; }
        if (i >= 0 && i < g_nitem) { g.cursor = i; item_activate(1); }
    } else if (!strncmp(line, "SET timescale ", 14)) {
        float v = 0.0f, scale = 0.1f;
        int seen = 0;
        const char *p = line + 14;
        if (*p == '-') { p++; scale = -0.1f; }
        for (; *p; p++) {
            if (*p >= '0' && *p <= '9') {
                v = seen ? v + (float)(*p - '0') * (scale < 0 ? -scale : scale)
                         : v * 10.0f + (float)(*p - '0');
                if (seen) scale *= 0.1f;
                seen = 1;
            } else if (*p == '.' && !seen) { seen = 1; }
            else break;
        }
        if (v > 0.0f) { g.timescale = v; apply_timescale(); }
    } else if (!strncmp(line, "MODE online", 11)) mode_choose(1);
    else if (!strncmp(line, "MODE offline", 12)) mode_choose(0);
    else if (!strncmp(line, "LAUNCHER", 8)) { g.launcher = 1; g.visible = 0; }
    else if (!strncmp(line, "SHOW", 4)) g.visible = 1;
    else if (!strncmp(line, "HIDE", 4)) g.visible = 0;
    else if (!strncmp(line, "SAVE", 4)) cfg_write();
    else if (!strncmp(line, "LOAD", 4)) cfg_read();
    else if (!strncmp(line, "TAB ", 4)) g.tab = (line[4] - '0') % 3;
    else if (!strncmp(line, "CUR ", 4)) {
        int i = 0;
        const char *p = line + 4;
        while (*p >= '0' && *p <= '9') { i = i * 10 + (*p - '0'); p++; }
        if (i >= 0 && i < g_nitem) g.cursor = i;
    }
    unlock();
}

static void *udp_thread(void *arg) {
    (void)arg;
    int fd = socket(2 /* AF_INET */, 1 /* SOCK_STREAM */, 0);
    if (fd < 0) { LOGE("udp: socket failed"); return 0; }
    int one = 1;
    setsockopt(fd, 1 /* SOL_SOCKET */, 2 /* SO_REUSEADDR */, &one, 4);
    struct { unsigned short fam; unsigned short port; unsigned int addr; unsigned char z[8]; } sa;
    xmemset(&sa, 0, sizeof(sa));
    sa.fam = 2;
    sa.port = (unsigned short)((UDP_PORT >> 8) | ((UDP_PORT & 0xff) << 8)); /* htons */
    sa.addr = 0x0100007f; /* 127.0.0.1 little-endian */
    if (bind(fd, (void *)&sa, 16) < 0) { LOGE("udp: bind failed"); close(fd); return 0; }
    listen(fd, 2);
    g.udp_fd = fd;
    LOGI("udp control on 127.0.0.1:%d", UDP_PORT);
    for (;;) {
        int c = accept(fd, 0, 0);
        if (c < 0) { xsleep_ms(200); continue; }
        char buf[512];
        long n = recv(c, buf, sizeof(buf) - 1, 0);
        if (n > 0) {
            buf[n] = 0;
            /* one command per line */
            char *nl = buf;
            for (long i = 0; i < n; i++) {
                if (buf[i] == '\n' || buf[i] == '\0') {
                    buf[i] = 0;
                    if (buf[0]) udp_cmd(buf);
                }
            }
            (void)nl;
        }
        send(c, "OK\n", 3, 0);
        close(c);
    }
    return 0;
}

/* ---- render thread ---- */
static void *render_thread(void *arg) {
    (void)arg;
    int tick = 0, rescans = 0;
    for (;;) {
        xsleep_ms(50);
        /* late modules (libil2cpp!) and the il2cpp base itself arrive after
           boot - rescan for up to ~10 min, bounded */
        if (++tick >= 200 && rescans < 60) {
            tick = 0;
            rescans++;
            scan_patch_modules();
            if (rescans == 2 || rescans == 5) fr_all();
            if (!g.wire_ok) {
                g.il2cpp_base = find_il2cpp_base();
                if (g.il2cpp_base) {
                    g.wire_ok = 1;
                    LOGI("il2cpp base = 0x%lx (late)", g.il2cpp_base);
                }
            }
        }
        lock();
        ANativeWindow *w = g.win;
        int vis = g.visible;
        int lch = g.launcher;
        unlock();
        if (!w || (!vis && !lch)) continue;
        if (pANativeWindow_setBuffersGeometry)
            pANativeWindow_setBuffersGeometry(w, MENU_W, MENU_H, 1 /* RGBA_8888 */);
        ANativeWindow_Buffer fb;
        xmemset(&fb, 0, sizeof(fb));
        if (pANativeWindow_lock(w, &fb, 0) != 0) continue;
        /* fail closed on bogus buffers: v38's fill wandered into il2cpp
           (stride/bits garbage) and died SEGV_ACCERR at base+0x65f3430. */
        if (!fb.bits || fb.width <= 0 || fb.width > 8192 || fb.height <= 0 ||
            fb.height > 8192 || fb.stride < fb.width || fb.stride > 8192 ||
            !read_ok(fb.bits, 4, 0)) {
            LOGE("render: bogus buffer bits=%p %dx%d stride=%d - skip",
                 fb.bits, fb.width, fb.height, fb.stride);
            pANativeWindow_unlockAndPost(w);
            continue;
        }
        if (g.draw_log < 3) {
            g.draw_log++;
            LOGI("render: buffer bits=%p %dx%d stride=%d",
                 fb.bits, fb.width, fb.height, fb.stride);
        }
        lock();
        if (lch) render_launcher(&fb);
        if (vis) render_menu(&fb);
        unlock();
        pANativeWindow_unlockAndPost(w);
    }
    return 0;
}

/* ---- JNI glue (called by com.modmenu.Natives from classes2.dex) ---- */
static jboolean n_onTouch(JNIEnv *env, jclass cls, jfloat x, jfloat y, jint action) {
    (void)env; (void)cls;
    on_touch_jni(x, y, action);
    return 1; /* menu region consumed */
}
static void n_onKey(JNIEnv *env, jclass cls, jint code, jint action) {
    (void)env; (void)cls;
    on_key_jni(code, action);
}
static void n_onSurface(JNIEnv *env, jclass cls, jobject surface, jint w, jint h) {
    (void)cls;
    if (!pANativeWindow_fromSurface || !surface) return;
    ANativeWindow *win = pANativeWindow_fromSurface(env, surface);
    lock();
    g.win = win;
    g.surf_w = w;
    g.surf_h = h;
    g.visible = 1;
    unlock();
    LOGI("surface %dx%d win=%p", w, h, (void *)win);
}
static void n_onSurfaceGone(JNIEnv *env, jclass cls) {
    (void)env; (void)cls;
    lock();
    g.win = 0;
    unlock();
}
static const JNINativeMethod g_methods[] = {
    { "onTouch", "(FFI)Z", (void *)n_onTouch },
    { "onKey", "(II)V", (void *)n_onKey },
    { "onSurface", "(Landroid/view/Surface;II)V", (void *)n_onSurface },
    { "onSurfaceGone", "()V", (void *)n_onSurfaceGone },
};

/* ---- engine boot: fix for UnsatisfiedLinkError UnityPlayer.initJni ----
 * The stock Unity GameActivity stub (libmain.so) is supposed to load
 * libunity.so/libil2cpp.so via NativeLoader.load(dir) during
 * UnityPlayer.loadNative. On this headset that chain returns success on the
 * stub's SILENT path (dlopen ok + dlsym("JNI_OnLoad") == NULL -> handle
 * stored, no log), so libunity's RegisterNatives never runs, initJni stays
 * unregistered and UnityPlayer.initialize(SourceFile:241) dies with
 * UnsatisfiedLinkError. We run the same load EARLIER - in ModActivity.
 * onCreate, before super.onCreate reaches initialize - with full telemetry:
 * dlopen + dlsym JNI_OnLoad + call it, whose RegisterNatives binds initJni
 * for real. Fail closed: every step logged, a failure never throws into the
 * game. Risk: Unity's JNI_OnLoad runs twice (ours + the stub's later);
 * its body is a 204-byte RegisterNatives stub, re-registration is benign. */
static void engine_boot(JNIEnv *env, jobject activity) {
    void *vm = 0;
    if (!env || (*env)->GetJavaVM(env, &vm) != 0 || !vm) {
        LOGI("engine: GetJavaVM fail - engine boot skipped");
        return;
    }
    static const char *kLibs[2] = { "libunity.so", "libil2cpp.so" };
    for (int i = 0; i < 2; i++) {
        const char *lib = kLibs[i];
        void *h = dlopen(lib, 2 /* RTLD_NOW */);
        char abspath[256];
        if (!h) LOGI("engine: dlopen(%s) bare fail: %s", lib, dlerror() ? dlerror() : "?");
        if (!h && activity) {
            /* namespace lookup can miss unextracted libs - try the real dir */
            jclass cls = (*env)->GetObjectClass(env, activity);
            jmethodID getApp = cls ? (*env)->GetMethodID(env, cls,
                "getApplicationInfo", "()Landroid/content/pm/ApplicationInfo;") : 0;
            jobject app = (cls && getApp) ? (*env)->CallObjectMethod(env, activity, getApp) : 0;
            jclass appCls = app ? (*env)->GetObjectClass(env, app) : 0;
            jfieldID dirF = appCls ? (*env)->GetFieldID(env, appCls,
                "nativeLibraryDir", "Ljava/lang/String;") : 0;
            jstring dir = (app && dirF) ? (jstring)(*env)->GetObjectField(env, app, dirF) : 0;
            const char *dirU = dir ? (*env)->GetStringUTFChars(env, dir, 0) : 0;
            if (dirU) {
                snprintf(abspath, sizeof(abspath), "%s/%s", dirU, lib);
                h = dlopen(abspath, 2);
                if (!h) LOGI("engine: dlopen(%s) fail: %s", abspath, dlerror() ? dlerror() : "?");
                (*env)->ReleaseStringUTFChars(env, dir, dirU);
            }
            if ((*env)->ExceptionOccurred(env)) (*env)->ExceptionClear(env);
        }
        if (!h) {
            LOGI("engine: %s NOT loaded - initJni will fail", lib);
            continue;
        }
        void *fn = dlsym(h, "JNI_OnLoad");
        LOGI("engine: %s handle=%p JNI_OnLoad=%p", lib, h, fn);
        if (!fn) {
            LOGI("engine: %s has no JNI_OnLoad export", lib);
            continue;
        }
        jint (*onload)(void *, void *) = (jint (*)(void *, void *))fn;
        jint r = onload(vm, 0);
        LOGI("engine: %s JNI_OnLoad ret=0x%x", lib, (unsigned)r);
    }
}

static int g_registered;
/* resolved by JNI name mangling (no RegisterNatives needed for entry) */
__attribute__((visibility("default")))
void Java_com_modmenu_Natives_preload(JNIEnv *env, jclass cls, jobject activity) {
    (void)cls;
    /* engine first: bind UnityPlayer.initJni before UnityPlayer.initialize
       reaches it (super.onCreate runs right after this returns) */
    engine_boot(env, activity);
    /* called from ModActivity.onCreate (Java context -> FindClass sees our
       dex): register natives first, then attach the overlay drawer */
    if (!g_registered && activity) {
        jclass natives = (*env)->FindClass(env, "com/modmenu/Natives");
        if (natives) {
            if ((*env)->RegisterNatives(env, natives, g_methods, 4) == 0) {
                g_registered = 1;
                LOGI("natives registered");
            }
        } else {
            (*env)->ExceptionClear(env);
            LOGE("com/modmenu/Natives missing (classes2.dex not loaded?)");
        }
    }
    if (activity) {
        jclass overlay = (*env)->FindClass(env, "com/modmenu/Overlay");
        if (overlay) {
            jmethodID mid = (*env)->GetStaticMethodID(env, overlay, "attach",
                "(Landroid/app/Activity;)V");
            if (mid) {
                (*env)->CallStaticVoidMethod(env, overlay, mid, activity);
                /* menu is optional, the game is not: never let an attach
                   exception propagate into ModActivity.onCreate */
                if ((*env)->ExceptionOccurred(env)) {
                    (*env)->ExceptionClear(env);
                    LOGE("overlay attach threw - menu disabled, game continues");
                }
            } else (*env)->ExceptionClear(env);
        } else {
            (*env)->ExceptionClear(env);
        }
    }
    LOGI("preload: overlay attach requested");
}


/* ---- boot ---- */
static int resolve_wiring(void) {
    g.il2cpp_base = find_il2cpp_base();
    LOGI("il2cpp base = 0x%lx", g.il2cpp_base);
    g.wire_ok = g.il2cpp_base ? 1 : 0;
    return g.wire_ok;
}

static void build_items(void) {
    g_nitem = 0;
    add_item(IT_SLIDER, "Time scale (speed)", 0, &g.timescale, 0.1f, 3.0f, -1);
    for (unsigned i = 0; i < sizeof(wire_targets) / sizeof(wire_targets[0]); i++) {
        if (!wire_targets[i].name) continue;   /* disabled entries */
        if (wire_targets[i].kind == WIRE_F32)
            add_item(IT_SLIDER, wire_targets[i].name, 0, 0, 0.0f, 30.0f, (int)i);
        else
            add_item(IT_BUTTON, wire_targets[i].name, 0, 0, 0, 0, (int)i);
    }
    add_item(IT_BUTTON, "Save config", 0, 0, 0, 0, -1);
    add_item(IT_BUTTON, "Load config", 0, 0, 0, 0, -1);
}

/* ---- il2cpp state dumper: version-safe field reads via the runtime API ----
   polls GillaCloud statics + instance fields and appends them to DUMP_PATH
   whenever anything changes (plus a slow heartbeat). no hardcoded offsets:
   everything goes through il2cpp_* exports resolved by name. */
typedef void *(*fn_vv)(void);
typedef void **(*fn_vpvul)(void *, unsigned long *);
typedef void *(*fn_pv)(void *);
typedef const char *(*fn_pcv)(void *);
typedef void *(*fn_cls)(void *, const char *, const char *);
typedef void *(*fn_fld)(void *, const char *);
typedef void (*fn_fget)(void *, void *);
typedef void (*fn_fget3)(void *, void *, void *);
typedef int (*fn_slen)(void *);
typedef unsigned short *(*fn_schars)(void *);

static int u16_to_a(const unsigned short *s, int n, char *out, int cap) {
    int i, m = n < cap - 1 ? n : cap - 1;
    for (i = 0; i < m; i++) out[i] = (char)(s[i] < 128 ? s[i] : '?');
    out[m] = 0;
    return m;
}

static int il2_str(void *str, char *out, int cap) {
    /* Il2CppString: { void *klass; void *monitor; int len; uint16 chars[] } */
    if (!str) { out[0] = 0; return 0; }
    int n;
    xmemcpy(&n, (const char *)str + 16, 4);
    if (n < 0 || n > 4096) { out[0] = 0; return 0; }
    return u16_to_a((const unsigned short *)((const char *)str + 20), n, out, cap);
}

static void *dump_thread(void *arg) {
    (void)arg;
    fn_cls p_cls = 0; fn_fld p_fld = 0; fn_fget p_fget = 0; fn_fget3 p_iget = 0;
    fn_vv p_dom = 0; fn_vpvul p_asms = 0; fn_pv p_aimg = 0; fn_pcv p_iname = 0;
    char last[1400]; last[0] = 0;
    int beat = 0;
    LOGI("dumper: thread up");
    for (;;) {
        xsleep_ms(2000);
        if (!p_cls) {
            void *h = dlopen("libil2cpp.so", 2 /* RTLD_NOW */);
            if (!h) continue;
            p_dom  = (fn_vv)dlsym(h, "il2cpp_domain_get");
            p_asms = (fn_vpvul)dlsym(h, "il2cpp_domain_get_assemblies");
            p_aimg = (fn_pv)dlsym(h, "il2cpp_assembly_get_image");
            p_iname = (fn_pcv)dlsym(h, "il2cpp_image_get_name");
            p_cls  = (fn_cls)dlsym(h, "il2cpp_class_from_name");
            p_fld  = (fn_fld)dlsym(h, "il2cpp_class_get_field_from_name");
            p_fget = (fn_fget)dlsym(h, "il2cpp_field_static_get_value");
            p_iget = (fn_fget3)dlsym(h, "il2cpp_field_get_value");
            if (!p_cls || !p_fld || !p_fget || !p_dom || !p_asms) continue;
            LOGI("dumper: il2cpp api ready");
            dump_str(DUMP_PATH, "dumper: il2cpp api ready\n");
        }
        /* find Assembly-CSharp image */
        unsigned long nasm = 0;
        void **asms = p_asms(p_dom(), &nasm);
        void *img = 0;
        unsigned long i;
        for (i = 0; i < nasm && asms; i++) {
            void *im = p_aimg ? p_aimg(asms[i]) : 0;
            const char *nm = im && p_iname ? p_iname(im) : 0;
            if (nm && xstrlen(nm) >= 15 && !xstrcmp(nm, "Assembly-CSharp.dll")) { img = im; break; }
            if (nm && !xstrcmp(nm, "Assembly-CSharp")) { img = im; break; }
        }
        if (!img) continue;
        void *cls = p_cls(img, "", "GillaCloud");
        if (!cls) cls = p_cls(img, "", "GillaCloud");
        if (!cls) continue;

        char pb[300] = "", pbi[300] = "", via[80] = "", prob[200] = "", mid[80] = "";
        unsigned char signed_in = 0, banned = 0;
        void *fld, *obj = 0;

        fld = p_fld(cls, "SignedIn");
        if (fld) p_fget(fld, &signed_in);
        fld = p_fld(cls, "Banned");
        if (fld) p_fget(fld, &banned);
        fld = p_fld(cls, "photonBound");
        if (fld) { void *s = 0; p_fget(fld, &s); il2_str(s, pb, sizeof pb); }
        fld = p_fld(cls, "photonBinding");
        if (fld) { void *s = 0; p_fget(fld, &s); il2_str(s, pbi, sizeof pbi); }
        fld = p_fld(cls, "SignInVia");
        if (fld) { void *s = 0; p_fget(fld, &s); il2_str(s, via, sizeof via); }
        fld = p_fld(cls, "Problem");
        if (fld) { void *s = 0; p_fget(fld, &s); il2_str(s, prob, sizeof prob); }
        fld = p_fld(cls, "instance");
        if (fld) p_fget(fld, &obj);
        if (obj && p_iget) {
            void *mf = p_fld(cls, "metaId");
            if (mf) { void *s = 0; p_iget(obj, mf, &s); il2_str(s, mid, sizeof mid); }
        }

        char line[1300];
        int n = snprintf(line, sizeof line,
            "state: signedIn=%d banned=%d via=%s metaId=%s problem=%s bound=%s binding=%s\n",
            signed_in, banned, via, mid, prob, pb, pbi);
        if (n > 0 && xstrcmp(line, last)) {
            xmemcpy(last, line, (unsigned long)n + 1);
            dump_str(DUMP_PATH, line);
            beat = 0;
        } else if (++beat >= 15) {   /* heartbeat ~30s so the file always moves */
            beat = 0;
            dump_str(DUMP_PATH, line);
        }
    }
    return 0;
}

static void *init_thread(void *arg) {
    (void)arg;
    /* libandroid */
    void *la = dlopen("libandroid.so", 0);
    if (la) {
        pANativeWindow_fromSurface = (void *)dlsym(la, "ANativeWindow_fromSurface");
        pANativeWindow_setBuffersGeometry = (void *)dlsym(la, "ANativeWindow_setBuffersGeometry");
        pANativeWindow_lock = (void *)dlsym(la, "ANativeWindow_lock");
        pANativeWindow_unlockAndPost = (void *)dlsym(la, "ANativeWindow_unlockAndPost");
    }
    LOGI("modmenu: android window api %s", pANativeWindow_lock ? "OK" : "MISSING");

    resolve_wiring();
    install_time_hooks();
    build_items();

    g.menu_on = 1;
    g.visible = 0;       /* drawer opens on X */
    g.launcher = 1;      /* mini-lobby first, pick online/offline */
    g.timescale = 1.0f;

    /* app files dir (no permission needed for own external files dir) */
    snprintf(g.cfg_path, sizeof(g.cfg_path),
             "/sdcard/Android/data/com.playgilla.gilla/files/modmenu.json");
    cfg_read();
    LOGI("modmenu: core up, waiting for ModActivity preload");

    /* threads */
    void *t1 = malloc(65536), *t2 = malloc(65536), *t3 = malloc(65536);
    pthread_create(t1, 0, render_thread, 0);
    pthread_create(t2, 0, udp_thread, 0);
    pthread_create(t3, 0, dump_thread, 0);
    LOGI("modmenu up (ticket dumper armed)");
    return 0;
}

static void boot_thread(void) {
    /* constructor entry: detach ourselves into a plain thread */
    pthread_create(malloc(65536), 0, init_thread, 0);
}

__attribute__((constructor)) static void modmenu_ctor(void) {
    boot_thread();
}
