/* gilla-update: offline APK repack + APK Signature Scheme v2 re-sign.
 *
 * usage: gilla-update <base.apk> <new-libmodmenu.so> <out.apk>
 *
 * replaces lib/arm64-v8a/libmodmenu.so inside base.apk (every other entry
 * copied byte-exact, raw compressed) and writes a fresh v2 signing block.
 * port of tools/patch_apk.py rebuild_zip + sign_v2_unsigned + carry_foreign_pairs.
 * zero dependencies (C99). the linux build is proven by running python
 * verify_v2 over its output (tools/selftest.py chain).
 *
 * sign layout (apksig V2SchemeSigner, same as patch_apk.py):
 *   content digest = 1MiB chunks over [entries|central dir|EOCD..eof],
 *     chunk = SHA256(0xa5 | u32le len | bytes), final = SHA256(0x5a | u32le n | conc)
 *   pair = [u64 (4+len(value))][u32 0x7109871a][value], value = lp(lp(lp(signer)))
 *   signer = lp(signed) lp(sig-entry) lp(pubkey), sig-entry = [u32 8+siglen][u32 0x0103][u32 siglen][sig]
 *   RSA input = signed CONTENT, PKCS#1 v1.5 SHA-256.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "gilla-key.h"

#define APK_SIG_V2_ID 0x7109871a
static const unsigned char APK_SIG_MAGIC[16] = "APK Sig Block 42";
#define ALIGN_SO 0x4000
/* merged-build delta policy: the payload dir carries the two replacement
 * files (libmain.so = modmenu + stock loader merged, classes2.dex = loadLibrary
 * "main"), and the old unlisted library entry is deleted outright - the
 * integrity verdict flags any lib name the game does not ship, and W (the
 * unlisted-library warning) is the only flag the user is ever shown. */
#define REPLACED_SO   "lib/arm64-v8a/libmain.so"
#define REPLACED_DEX  "classes2.dex"
#define DELETED_NAME  "lib/arm64-v8a/libmodmenu.so"

/* ---------------- sha256 (FIPS 180-4) ---------------- */
typedef struct { unsigned int h[8]; unsigned long long len; unsigned char buf[64]; } sha256_ctx;
static const unsigned int SHA_K[64] = {
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2 };
#define ROR(x,n) (((x) >> (n)) | ((x) << (32-(n))))
static void sha256_block(sha256_ctx *c, const unsigned char *p) {
    unsigned int w[64], a, b, cc, d, e, f, g, h, t1, t2;
    for (int i = 0; i < 16; i++)
        w[i] = ((unsigned int)p[i*4] << 24) | ((unsigned int)p[i*4+1] << 16) | ((unsigned int)p[i*4+2] << 8) | p[i*4+3];
    for (int i = 16; i < 64; i++) {
        unsigned int s0 = ROR(w[i-15],7) ^ ROR(w[i-15],18) ^ (w[i-15] >> 3);
        unsigned int s1 = ROR(w[i-2],17) ^ ROR(w[i-2],19) ^ (w[i-2] >> 10);
        w[i] = w[i-16] + s0 + w[i-7] + s1;
    }
    a = c->h[0]; b = c->h[1]; cc = c->h[2]; d = c->h[3];
    e = c->h[4]; f = c->h[5]; g = c->h[6]; h = c->h[7];
    for (int i = 0; i < 64; i++) {
        t1 = h + (ROR(e,6) ^ ROR(e,11) ^ ROR(e,25)) + ((e & f) ^ (~e & g)) + SHA_K[i] + w[i];
        t2 = (ROR(a,2) ^ ROR(a,13) ^ ROR(a,22)) + ((a & b) ^ (a & cc) ^ (b & cc));
        h = g; g = f; f = e; e = d + t1; d = cc; cc = b; b = a; a = t1 + t2;
    }
    c->h[0] += a; c->h[1] += b; c->h[2] += cc; c->h[3] += d;
    c->h[4] += e; c->h[5] += f; c->h[6] += g; c->h[7] += h;
}
static void sha256_init(sha256_ctx *c) {
    c->h[0] = 0x6a09e667; c->h[1] = 0xbb67ae85; c->h[2] = 0x3c6ef372; c->h[3] = 0xa54ff53a;
    c->h[4] = 0x510e527f; c->h[5] = 0x9b05688c; c->h[6] = 0x1f83d9ab; c->h[7] = 0x5be0cd19;
    c->len = 0;
}
static void sha256_update(sha256_ctx *c, const unsigned char *p, unsigned long long n) {
    unsigned long long i = 0;
    if (c->len % 64) {
        unsigned long long want = 64 - (c->len % 64);
        if (want > n) want = n;
        memcpy(c->buf + (c->len % 64), p, (size_t)want);
        c->len += want; i = want;
        if (c->len % 64 == 0) sha256_block(c, c->buf);
    }
    for (; i + 64 <= n; i += 64) { sha256_block(c, p + i); c->len += 64; }
    if (i < n) memcpy(c->buf, p + i, (size_t)(n - i));
    c->len += n - i;
}
static void sha256_final(sha256_ctx *c, unsigned char out[32]) {
    unsigned long long bits = c->len * 8;
    unsigned char pad = 0x80, z = 0;
    sha256_update(c, &pad, 1);
    while (c->len % 64 != 56) sha256_update(c, &z, 1);
    unsigned char lenb[8];
    for (int i = 0; i < 8; i++) lenb[i] = (unsigned char)(bits >> (56 - i * 8));
    sha256_update(c, lenb, 8);
    for (int i = 0; i < 8; i++) {
        out[i*4] = (unsigned char)(c->h[i] >> 24); out[i*4+1] = (unsigned char)(c->h[i] >> 16);
        out[i*4+2] = (unsigned char)(c->h[i] >> 8); out[i*4+3] = (unsigned char)c->h[i];
    }
}

/* ---------------- crc32 ---------------- */
static unsigned int crc_tab[256], crc_ready;
static void crc_init(void) {
    for (unsigned int i = 0; i < 256; i++) {
        unsigned int c = i;
        for (int k = 0; k < 8; k++) c = (c & 1) ? 0xedb88320u ^ (c >> 1) : c >> 1;
        crc_tab[i] = c;
    }
    crc_ready = 1;
}
static unsigned int crc32_buf(const unsigned char *p, unsigned long long n) {
    if (!crc_ready) crc_init();
    unsigned int c = 0xffffffffu;
    for (unsigned long long i = 0; i < n; i++) c = crc_tab[(c ^ p[i]) & 0xff] ^ (c >> 8);
    return c ^ 0xffffffffu;
}

/* ---------------- 2048-bit RSA (square-and-multiply, no CRT) ---------------- */
typedef struct { unsigned int w[64]; } bn;
static int bn_cmp(const bn *a, const bn *b) {
    for (int i = 63; i >= 0; i--) if (a->w[i] != b->w[i]) return a->w[i] < b->w[i] ? -1 : 1;
    return 0;
}
static void bn_sub(bn *a, const bn *b) {
    unsigned int borrow = 0;
    for (int i = 0; i < 64; i++) {
        unsigned long long t = (unsigned long long)a->w[i] - b->w[i] - borrow;
        a->w[i] = (unsigned int)t;
        borrow = (t >> 32) ? 1u : 0u;
    }
}
/* acc = (acc * b) mod n  via double-and-add over 2048 bits of `a` */
static void bn_modmul(bn *r, const bn *a, const bn *b, const bn *n) {
    bn acc; memset(&acc, 0, sizeof(acc));
    for (int bit = 2047; bit >= 0; bit--) {
        unsigned int carry = 0;
        for (int i = 0; i < 64; i++) {
            unsigned int nc = acc.w[i] >> 31;
            acc.w[i] = (acc.w[i] << 1) | carry;
            carry = nc;
        }
        if (carry || bn_cmp(&acc, n) >= 0) bn_sub(&acc, n);
        if ((a->w[bit >> 5] >> (bit & 31)) & 1u) {
            unsigned int c2 = 0;
            for (int i = 0; i < 64; i++) {
                unsigned long long t = (unsigned long long)acc.w[i] + b->w[i] + c2;
                acc.w[i] = (unsigned int)t;
                c2 = (unsigned int)(t >> 32);
            }
            if (c2 || bn_cmp(&acc, n) >= 0) bn_sub(&acc, n);
        }
    }
    *r = acc;
}
static void bn_modexp(bn *out, const bn *base, const bn *e, const bn *n) {
    bn r, b, t;
    memset(&r, 0, sizeof(r));
    r.w[0] = 1;
    b = *base;
    if (bn_cmp(&b, n) >= 0) bn_sub(&b, n);
    for (int bit = 2047; bit >= 0; bit--) {
        bn_modmul(&t, &r, &r, n);
        r = t;
        if ((e->w[bit >> 5] >> (bit & 31)) & 1u) {
            bn_modmul(&t, &r, &b, n);
            r = t;
        }
    }
    *out = r;
}
static void bn_load(bn *a, const unsigned char *p, int len) {
    memset(a, 0, sizeof(*a));
    for (int i = 0; i < len && i < 256; i++)
        a->w[i >> 2] |= (unsigned int)p[len - 1 - i] << ((i & 3) * 8);
}
static void bn_store(const bn *a, unsigned char *p) {
    for (int i = 0; i < 256; i++)
        p[255 - i] = (unsigned char)(a->w[i >> 2] >> ((i & 3) * 8));
}

/* ---------------- content digest (1 MiB chunks, per section) ---------------- */
#define MAX_CHUNKS 8192
typedef struct {
    unsigned char win[1048576];
    unsigned long long win_len;
    unsigned char chunks[MAX_CHUNKS][32];
    unsigned int nchunks;
} chunker3;
static void c3_init(chunker3 *c) { c->win_len = 0; c->nchunks = 0; }
static void c3_push(chunker3 *c, const unsigned char *body, unsigned int blen) {
    unsigned char pre[5];
    pre[0] = 0xa5;
    pre[1] = (unsigned char)blen;
    pre[2] = (unsigned char)(blen >> 8);
    pre[3] = (unsigned char)(blen >> 16);
    pre[4] = (unsigned char)(blen >> 24);
    sha256_ctx h; sha256_init(&h);
    sha256_update(&h, pre, 5);
    sha256_update(&h, body, blen);
    sha256_final(&h, c->chunks[c->nchunks++]);
}
static void c3_roll(chunker3 *c, const unsigned char *p, unsigned long long n) {
    while (n) {
        unsigned long long want = 1048576 - c->win_len;
        if (want > n) want = n;
        memcpy(c->win + c->win_len, p, (size_t)want);
        c->win_len += want; p += want; n -= want;
        if (c->win_len == 1048576) {
            c3_push(c, c->win, 1048576);
            c->win_len = 0;
        }
    }
}
static void c3_end_section(chunker3 *c) {
    if (c->win_len) { c3_push(c, c->win, (unsigned int)c->win_len); c->win_len = 0; }
}
static void c3_finish(chunker3 *c, unsigned char out[32]) {
    c3_end_section(c);
    unsigned char head[5];
    head[0] = 0x5a;
    head[1] = (unsigned char)c->nchunks;
    head[2] = (unsigned char)(c->nchunks >> 8);
    head[3] = (unsigned char)(c->nchunks >> 16);
    head[4] = (unsigned char)(c->nchunks >> 24);
    sha256_ctx h; sha256_init(&h);
    sha256_update(&h, head, 5);
    for (unsigned int i = 0; i < c->nchunks; i++) sha256_update(&h, c->chunks[i], 32);
    sha256_final(&h, out);
}

/* ---------------- small io helpers ---------------- */
static void die(const char *m) { fprintf(stderr, "gilla-update: %s\n", m); exit(1); }
static unsigned int ru32(const unsigned char *p) {
    return (unsigned int)p[0] | ((unsigned int)p[1] << 8) | ((unsigned int)p[2] << 16) | ((unsigned int)p[3] << 24);
}
static unsigned long long ru64(const unsigned char *p) {
    return (unsigned long long)ru32(p) | ((unsigned long long)ru32(p + 4) << 32);
}
static void wu16(unsigned char *p, unsigned int v) { p[0] = (unsigned char)v; p[1] = (unsigned char)(v >> 8); }
static void wu32(unsigned char *p, unsigned int v) {
    p[0] = (unsigned char)v; p[1] = (unsigned char)(v >> 8);
    p[2] = (unsigned char)(v >> 16); p[3] = (unsigned char)(v >> 24);
}
static void wu64(unsigned char *p, unsigned long long v) {
    wu32(p, (unsigned int)v); wu32(p + 4, (unsigned int)(v >> 32));
}
static void copy_bytes(FILE *in, FILE *out, unsigned long long n) {
    static unsigned char buf[1 << 20];
    while (n) {
        unsigned long long want = n > sizeof(buf) ? sizeof(buf) : n;
        if (fread(buf, 1, (size_t)want, in) != want) die("short read");
        if (out && fwrite(buf, 1, (size_t)want, out) != want) die("short write");
        n -= want;
    }
}

static void c3_roll_file(chunker3 *c, FILE *f, unsigned long long n) {
    static unsigned char buf[1 << 20];
    while (n) {
        unsigned long long want = n > sizeof(buf) ? sizeof(buf) : n;
        if (fread(buf, 1, (size_t)want, f) != want) die("short read");
        c3_roll(c, buf, want);
        n -= want;
    }
}

/* ---------------- ELF heal: stale SHT_DYNAMIC vs PT_DYNAMIC ----------------
   older builders of this repo relocated .dynamic and re-pointed PT_DYNAMIC
   without syncing the section header; Android 14's linker validates both and
   refuses the lib ("section has invalid offset, expected to match PT_DYNAMIC").
   repair = mirror PT_DYNAMIC into the SHT_DYNAMIC header (and tidy p_memsz).
   in-place, size-preserving: only valid for STORED zip payloads. */

/* validate every string-valued dynamic ref (NEEDED/SONAME/RPATH/RUNPATH)
   against a candidate string table at [stroff, stroff+strsz). returns the
   file offset of the offending tag entry, or 0 when all refs resolve. */
static unsigned long long strtab_refs_bad(const unsigned char *b,
                                          unsigned long long len,
                                          unsigned long long stroff,
                                          unsigned long long strsz,
                                          unsigned long long dynoff,
                                          unsigned long long dynsz) {
    if (stroff + strsz > len) return dynoff + 1;
    for (unsigned long long off = dynoff; off + 16 <= dynoff + dynsz; off += 16) {
        unsigned long long t = ru64(b + off), v = ru64(b + off + 8);
        if (t == 0) break;
        if (t != 1 && t != 14 && t != 15 && t != 29) continue;
        if (v >= strsz) return off;
        unsigned long long k;
        for (k = v; k < strsz && b[stroff + k] != 0; k++) {}
        if (k >= strsz) return off;
    }
    return 0;
}

/* repair stale DT_STRTAB/DT_STRSZ/.dynstr after the old dynstr-clone inject:
   the v18-era builder cloned .dynstr (old strings + appended libmodmenu.so)
   near the end of the widest PT_LOAD but shipped the stale DT_STRTAB/DT_STRSZ,
   so bionic aborts ("get_string CHECK 'index < strtab_size_' failed").
   tier 1: find the clone (byte copy of the old table + appended name) and
   re-point DT_STRTAB/DT_STRSZ/SHT_DYNSTR at it. tier 2: point the broken ref
   at a standalone name blob and grow both size fields over it.
   returns 1 fixed, 0 nothing to do, -1 unfixable (caller dies). */
static int elf_fix_strtab(unsigned char *b, unsigned long long len) {
    unsigned long long e_phoff = ru64(b + 32);
    unsigned long long e_shoff = ru64(b + 40);
    unsigned int e_phentsize = ru32(b + 54) & 0xffff;
    unsigned int e_phnum = (ru32(b + 54) >> 16) & 0xffff;
    unsigned int e_shentsize = ru32(b + 58) & 0xffff;
    unsigned int e_shnum = (ru32(b + 58) >> 16) & 0xffff;
    unsigned long long dynoff = 0, dynsz = 0;
    int have_dyn = 0;
    for (unsigned int i = 0; i < e_phnum; i++) {
        const unsigned char *o = b + e_phoff + (unsigned long long)i * e_phentsize;
        if (ru32(o) != 2) continue;
        dynoff = ru64(o + 8); dynsz = ru64(o + 32);
        have_dyn = 1;
        break;
    }
    if (!have_dyn || !dynsz || dynoff + dynsz > len) return 0;
    unsigned long long strtab_va = 0, strsz = 0, st_entry = 0, sz_entry = 0;
    for (unsigned long long off = dynoff; off + 16 <= dynoff + dynsz; off += 16) {
        unsigned long long t = ru64(b + off), v = ru64(b + off + 8);
        if (t == 0) break;
        if (t == 5) { strtab_va = v; st_entry = off + 8; }
        else if (t == 10) { strsz = v; sz_entry = off + 8; }
    }
    if (!strtab_va || !strsz || !st_entry || !sz_entry) return 0;
    /* vaddr -> file offset via PT_LOAD */
    unsigned long long stroff = (unsigned long long)-1, lo_off = 0, lo_va = 0, lo_fsz = 0;
    for (unsigned int i = 0; i < e_phnum; i++) {
        const unsigned char *o = b + e_phoff + (unsigned long long)i * e_phentsize;
        if (ru32(o) != 1) continue;
        unsigned long long va = ru64(o + 16), off = ru64(o + 8), fsz = ru64(o + 32);
        if (va <= strtab_va && strtab_va < va + fsz) {
            stroff = strtab_va - va + off;
            lo_off = off; lo_va = va; lo_fsz = fsz;
        }
    }
    if (stroff == (unsigned long long)-1 || stroff + strsz > len) return 0;
    if (!strtab_refs_bad(b, len, stroff, strsz, dynoff, dynsz)) return 0;
    /* tier 1: dynstr clone = exact copy of the old table + appended name */
    unsigned long long new_stroff = 0, new_strsz = 0, new_va = 0;
    for (unsigned long long c = 0; c + strsz + 4 <= len; c++) {
        if (c == stroff || b[c] != b[stroff]) continue;
        if (memcmp(b + c, b + stroff, (size_t)strsz) != 0) continue;
        unsigned long long nl;
        for (nl = 0; nl < 128 && c + strsz + nl + 1 <= len; nl++) {
            unsigned char ch = b[c + strsz + nl];
            if (ch == 0) break;
            if (ch < 0x21 || ch > 0x7e) { nl = 128; break; }
        }
        if (nl < 3 || nl >= 128) continue;
        /* clone must live fully inside one PT_LOAD */
        for (unsigned int i = 0; i < e_phnum; i++) {
            const unsigned char *o = b + e_phoff + (unsigned long long)i * e_phentsize;
            if (ru32(o) != 1) continue;
            unsigned long long va = ru64(o + 16), off = ru64(o + 8), fsz = ru64(o + 32);
            if (off <= c && c + strsz + nl + 1 <= off + fsz) {
                new_stroff = c; new_strsz = strsz + nl + 1;
                new_va = va + (c - off);
                break;
            }
        }
        if (new_stroff) break;
    }
    if (new_stroff) {
        if (strtab_refs_bad(b, len, new_stroff, new_strsz, dynoff, dynsz)) return -1;
        wu64(b + st_entry, new_va);
        wu64(b + sz_entry, new_strsz);
        for (unsigned int i = 0; i < e_shnum; i++) {
            unsigned char *o = b + e_shoff + (unsigned long long)i * e_shentsize;
            if (ru32(o + 4) != 3) continue;              /* SHT_STRTAB */
            if (ru64(o + 24) != stroff) continue;        /* the old .dynstr */
            wu64(o + 16, new_va);
            wu64(o + 24, new_stroff);
            wu64(o + 32, new_strsz);
            break;
        }
        return 1;
    }
    /* tier 2: standalone name blob (old single-name inject) - point the
       broken ref at it and grow DT_STRSZ + SHT_DYNSTR over the span */
    const unsigned char *nm = (const unsigned char *)"libmodmenu.so";
    unsigned int nml = 13;
    for (unsigned long long f = 0; f + nml + 1 <= len; f++) {
        if (b[f] != 'l' || memcmp(b + f, nm, nml) != 0 || b[f + nml] != 0) continue;
        if (f >= stroff && f < stroff + strsz) continue;  /* already inside */
        unsigned long long need = f + nml + 1 - stroff;
        /* the whole span must sit in one PT_LOAD with the old strtab */
        int backed = 0;
        for (unsigned int i = 0; i < e_phnum; i++) {
            const unsigned char *o = b + e_phoff + (unsigned long long)i * e_phentsize;
            if (ru32(o) != 1) continue;
            unsigned long long off = ru64(o + 8), fsz = ru64(o + 32);
            if (off <= stroff && f + nml + 1 <= off + fsz) { backed = 1; break; }
        }
        if (!backed) continue;
        unsigned long long bad = strtab_refs_bad(b, len, stroff, strsz, dynoff, dynsz);
        while (bad) {
            unsigned long long t = ru64(b + bad), v = ru64(b + bad + 8);
            (void)v;
            if (t == 1 || t == 14 || t == 15 || t == 29)
                wu64(b + bad + 8, f - stroff);
            else
                return -1;
            bad = strtab_refs_bad(b, len, stroff, strsz, dynoff, dynsz);
        }
        wu64(b + sz_entry, need);
        for (unsigned int i = 0; i < e_shnum; i++) {
            unsigned char *o = b + e_shoff + (unsigned long long)i * e_shentsize;
            if (ru32(o + 4) == 3 && ru64(o + 24) == stroff) {
                wu64(o + 32, need);
                break;
            }
        }
        if (strtab_refs_bad(b, len, stroff, need, dynoff, dynsz)) return -1;
        return 1;
    }
    return -1;
}

static int elf_repair_dynamic(unsigned char *b, unsigned int len) {
    if (len < 64 || memcmp(b, "\x7f""ELF", 4) != 0) return 0;
    if (b[4] != 2 || b[5] != 1) return 0;              /* LE ELF64 only */
    unsigned long long e_phoff = ru64(b + 32);
    unsigned long long e_shoff = ru64(b + 40);
    unsigned int e_phentsize = ru32(b + 54) & 0xffff;
    unsigned int e_phnum = (ru32(b + 54) >> 16) & 0xffff;
    unsigned int e_shentsize = ru32(b + 58) & 0xffff;
    unsigned int e_shnum = (ru32(b + 58) >> 16) & 0xffff;
    if (!e_phnum || e_phentsize < 56) return 0;
    if (e_phoff + (unsigned long long)e_phnum * e_phentsize > len) return 0;
    unsigned long long p_off = 0, p_va = 0, p_fsz = 0, p_msz = 0;
    int have_dyn = 0;
    for (unsigned int i = 0; i < e_phnum; i++) {
        const unsigned char *o = b + e_phoff + (unsigned long long)i * e_phentsize;
        if (ru32(o) != 2) continue;                      /* PT_DYNAMIC */
        p_off = ru64(o + 8); p_va = ru64(o + 16);
        p_fsz = ru64(o + 32); p_msz = ru64(o + 40);
        have_dyn = 1;
        break;
    }
    if (!have_dyn || !p_fsz || p_off + p_fsz > len) return 0;
    int changed = 0;
    if (p_msz != p_fsz) {
        /* p_memsz drift is harmless to the walk but keep the file honest */
        for (unsigned int i = 0; i < e_phnum; i++) {
            unsigned char *o = b + e_phoff + (unsigned long long)i * e_phentsize;
            if (ru32(o) == 2) { wu64(o + 40, p_fsz); changed = 1; break; }
        }
    }
    if (!e_shnum || e_shentsize < 64) return changed;
    if (e_shoff + (unsigned long long)e_shnum * e_shentsize > len) return changed;
    for (unsigned int i = 0; i < e_shnum; i++) {
        unsigned char *o = b + e_shoff + (unsigned long long)i * e_shentsize;
        if (ru32(o + 4) != 6) continue;                  /* SHT_DYNAMIC */
        if (ru64(o + 16) == p_va && ru64(o + 24) == p_off && ru64(o + 32) == p_fsz)
            break;
        wu64(o + 16, p_va);
        wu64(o + 24, p_off);
        wu64(o + 32, p_fsz);
        changed = 1;
        break;
    }
    {
        int fs = elf_fix_strtab(b, len);
        if (fs < 0) die("libmain.so: DT_STRTAB/DT_STRSZ unfixable - refusing to ship");
        if (fs) changed = 1;
    }
    return changed;
}

/* ---------------- carry foreign signing pairs from base ---------------- */
static unsigned char *carry_pairs(const char *src_path, unsigned int *out_len) {
    unsigned char *empty = (unsigned char *)calloc(1, 1);
    FILE *f = fopen(src_path, "rb");
    if (!f) die("cannot open base apk");
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    if (sz < 22) { fclose(f); *out_len = 0; return empty; }
    long win = sz < 70000 ? sz : 70000;
    unsigned char *w = (unsigned char *)malloc((size_t)win);
    fseek(f, sz - win, SEEK_SET);
    if (fread(w, 1, (size_t)win, f) != (size_t)win) die("eocd short");
    long e = -1;
    for (long i = win - 22; i >= 0; i--)
        if (w[i] == 'P' && w[i+1] == 'K' && w[i+2] == 5 && w[i+3] == 6) { e = i; break; }
    if (e < 0) { fclose(f); free(w); *out_len = 0; return empty; }
    unsigned int cd_off = ru32(w + e + 16);
    free(w);
    if (cd_off < 40) { fclose(f); *out_len = 0; return empty; }
    unsigned char mg[16];
    fseek(f, (long)cd_off - 16, SEEK_SET);
    if (fread(mg, 1, 16, f) != 16 || memcmp(mg, APK_SIG_MAGIC, 16) != 0) {
        fclose(f); *out_len = 0; return empty;
    }
    unsigned char bs[8];
    fseek(f, (long)cd_off - 24, SEEK_SET);
    if (fread(bs, 1, 8, f) != 8) die("block size");
    unsigned long long bsize = ru64(bs);
    if (bsize < 24 || bsize > 128 * 1024 * 1024) { fclose(f); *out_len = 0; return empty; }
    unsigned long long plen = bsize - 24;
    unsigned char *pairs = (unsigned char *)malloc((size_t)plen + 1);
    fseek(f, (long)cd_off - 8 - (long)bsize + 8, SEEK_SET);
    if (fread(pairs, 1, (size_t)plen, f) != plen) die("pairs short");
    fclose(f);
    unsigned char *out = (unsigned char *)malloc((size_t)plen + 1);
    unsigned int o = 0;
    unsigned long long pos = 0;
    while (pos + 12 <= plen) {
        unsigned long long l = ru64(pairs + pos);
        if (l < 4 || pos + 8 + l > plen) break;
        unsigned int id = ru32(pairs + pos + 8);
        if (id != APK_SIG_V2_ID) {
            memcpy(out + o, pairs + pos, (size_t)(8 + l));
            o += (unsigned int)(8 + l);
        }
        pos += 8 + l;
    }
    free(pairs);
    *out_len = o;
    return out;
}

/* ---------------- main ---------------- */
int main(int argc, char **argv) {
    if (argc != 4) {
        fprintf(stderr, "usage: gilla-update <base.apk> <payload dir> <out.apk>\n");
        fprintf(stderr, "  payload dir must contain libmain.so and classes2.dex\n");
        return 2;
    }
    const char *src = argv[1], *pay_dir = argv[2], *out_path = argv[3];
    char pay_path[1200];
    unsigned char *so = 0, *dex = 0;
    unsigned int so_len = 0, dex_len = 0;
    {
        snprintf(pay_path, sizeof(pay_path), "%s/libmain.so", pay_dir);
        FILE *sf = fopen(pay_path, "rb");
        if (!sf) die("cannot open payload libmain.so");
        fseek(sf, 0, SEEK_END);
        long so_len_l = ftell(sf);
        fseek(sf, 0, SEEK_SET);
        if (so_len_l <= 0 || so_len_l > (16 << 20)) die("libmain.so size");
        so = (unsigned char *)malloc((size_t)so_len_l);
        if (fread(so, 1, (size_t)so_len_l, sf) != (size_t)so_len_l) die("so short");
        fclose(sf);
        so_len = (unsigned int)so_len_l;
        if (so_len < 64 || memcmp(so, "\x7f""ELF", 4) != 0) die("libmain.so not ELF");
    }
    {
        snprintf(pay_path, sizeof(pay_path), "%s/classes2.dex", pay_dir);
        FILE *sf = fopen(pay_path, "rb");
        if (!sf) die("cannot open payload classes2.dex");
        fseek(sf, 0, SEEK_END);
        long dex_len_l = ftell(sf);
        fseek(sf, 0, SEEK_SET);
        if (dex_len_l <= 0 || dex_len_l > (4 << 20)) die("classes2.dex size");
        dex = (unsigned char *)malloc((size_t)dex_len_l);
        if (fread(dex, 1, (size_t)dex_len_l, sf) != (size_t)dex_len_l) die("dex short");
        fclose(sf);
        dex_len = (unsigned int)dex_len_l;
        if (dex_len < 112 || memcmp(dex, "dex\n", 4) != 0) die("classes2.dex not dex");
    }

    FILE *in = fopen(src, "rb");
    if (!in) die("cannot open base apk");
    fseek(in, 0, SEEK_END);
    long fsize = ftell(in);
    fseek(in, 0, SEEK_SET);

    /* EOCD */
    unsigned char *tail = (unsigned char *)malloc(70000);
    long tw = fsize < 70000 ? fsize : 70000;
    fseek(in, fsize - tw, SEEK_SET);
    if (fread(tail, 1, (size_t)tw, in) != (size_t)tw) die("tail short");
    long eocd_rel = -1;
    for (long i = tw - 22; i >= 0; i--)
        if (tail[i] == 'P' && tail[i+1] == 'K' && tail[i+2] == 5 && tail[i+3] == 6) {
            eocd_rel = i; break;
        }
    if (eocd_rel < 0) die("no EOCD");
    unsigned int cd_off = ru32(tail + eocd_rel + 16);
    unsigned int cd_size = ru32(tail + eocd_rel + 12);
    unsigned int cd_count = (unsigned int)ru32(tail + eocd_rel + 10) & 0xffff;
    free(tail);

    char tmp_path[1024];
    snprintf(tmp_path, sizeof(tmp_path), "%s.tmp", out_path);
    FILE *tmp = fopen(tmp_path, "wb");
    if (!tmp) die("cannot write tmp");

    /* ---- read central directory ---- */
    unsigned char *cd = (unsigned char *)malloc(cd_size ? cd_size : 1);
    fseek(in, cd_off, SEEK_SET);
    if (fread(cd, 1, cd_size, in) != cd_size) die("cd short");

    typedef struct {
        unsigned int crc, csize, usize, off, ver, attr, method, nlen, time2;
    } ent;
    ent *ents = (ent *)calloc(cd_count + 4, sizeof(ent));
    char **names = (char **)calloc(cd_count + 4, sizeof(char *));
    unsigned int pos = 0;
    for (unsigned int i = 0; i < cd_count; i++) {
        if (pos + 46 > cd_size || memcmp(cd + pos, "PK\x01\x02", 4) != 0) die("bad cd entry");
        unsigned int nlen = ru32(cd + pos + 28) & 0xffff;
        unsigned int elen = ru32(cd + pos + 30) & 0xffff;
        ents[i].ver = ru32(cd + pos + 4) & 0xffff;
        ents[i].crc = ru32(cd + pos + 16);
        ents[i].csize = ru32(cd + pos + 20);
        ents[i].usize = ru32(cd + pos + 24);
        ents[i].attr = ru32(cd + pos + 38);
        ents[i].off = ru32(cd + pos + 42);
        ents[i].nlen = nlen;
        names[i] = (char *)malloc(nlen + 1);
        memcpy(names[i], cd + pos + 46, nlen);
        names[i][nlen] = 0;
        pos += 46 + nlen + elen;
    }
    free(cd);

    /* ---- rewrite entries (raw copies / replaced payloads / deleted) ---- */
    unsigned int kept = 0;
    for (unsigned int i = 0; i < cd_count; i++) {
        int is_so = strcmp(names[i], REPLACED_SO) == 0;
        int is_dex = strcmp(names[i], REPLACED_DEX) == 0;
        int is_del = strcmp(names[i], DELETED_NAME) == 0;
        if (is_del) {
            printf("gilla-update: deleted entry %s\n", names[i]);
            continue;
        }
        kept++;
        unsigned char lh[30];
        fseek(in, (long)ents[i].off, SEEK_SET);
        if (fread(lh, 1, 30, in) != 30 || memcmp(lh, "PK\x03\x04", 4) != 0) die("bad local hdr");
        unsigned int onlen = ru32(lh + 26) & 0xffff;
        unsigned int oelen = ru32(lh + 28) & 0xffff;
        unsigned int ver = ru32(lh + 4) & 0xffff;
        unsigned int time2 = ru32(lh + 10);           /* dostime|dosdate */
        unsigned long long hdr_start = (unsigned long long)ftell(tmp);

        unsigned int method, crc, csize, usize;
        unsigned char *alx = 0;
        unsigned char *fix = 0;
        unsigned int alen = 0;
        if (is_so) {
            method = 0;
            crc = crc32_buf(so, so_len);
            csize = usize = so_len;
        } else if (is_dex) {
            method = 0;
            crc = crc32_buf(dex, dex_len);
            csize = usize = dex_len;
        } else {
            method = ru32(lh + 8) & 0xffff;
            crc = ents[i].crc; csize = ents[i].csize; usize = ents[i].usize;
            /* heal stale ELF section headers on STORED .so payloads */
            if (method == 0 && usize == csize && usize >= 64 &&
                usize <= 16u * 1024 * 1024 &&
                ents[i].nlen >= 3 &&
                memcmp(names[i] + ents[i].nlen - 3, ".so", 3) == 0) {
                fix = (unsigned char *)malloc(usize);
                if (!fix) die("oom");
                fseek(in, (long)ents[i].off + 30 + onlen + oelen, SEEK_SET);
                if (fread(fix, 1, usize, in) != usize) die("payload short");
                if (elf_repair_dynamic(fix, usize)) {
                    crc = crc32_buf(fix, usize);
                    printf("gilla-update: healed ELF headers in %s\n", names[i]);
                } else {
                    free(fix); fix = 0;
                }
            }
        }

        /* stored payloads must stay aligned (zipalign contract): .so -> 16 KiB
           for direct lib loading, every other stored entry (resources.arsc!)
           -> 4 bytes or Android R+ refuses the install (-124). padding lives
           in a 0xd935 extra field exactly like patch_apk.py rebuild_zip. */
        if (method == 0) {
            int so_name = (ents[i].nlen >= 3 &&
                           memcmp(names[i] + ents[i].nlen - 3, ".so", 3) == 0);
            unsigned long long al = so_name ? ALIGN_SO : 4;
            unsigned long long data_off = hdr_start + 30 + ents[i].nlen;
            unsigned long long pad = (al - (data_off % al)) % al;
            if (pad) {
                if (pad < 4) pad += al;
                alen = (unsigned int)pad;
                alx = (unsigned char *)calloc(1, alen);
                if (!alx) die("oom");
                alx[0] = 0x35; alx[1] = 0xd9;
                alx[2] = (unsigned char)((pad - 4) & 0xff);
                alx[3] = (unsigned char)((pad - 4) >> 8);
            }
            if ((hdr_start + 30 + ents[i].nlen + alen) % al)
                die("stored entry misaligned after padding");
        }

        unsigned char nlh[30];
        memcpy(nlh, "PK\x03\x04", 4);
        wu16(nlh + 4, ver);                 /* patch_apk writes create_version here */
        wu16(nlh + 6, 0);                   /* flags */
        wu16(nlh + 8, method);
        wu32(nlh + 10, time2);
        wu32(nlh + 14, crc);
        wu32(nlh + 18, csize);
        wu32(nlh + 22, usize);
        wu16(nlh + 26, ents[i].nlen);
        wu16(nlh + 28, alen);
        if (fwrite(nlh, 1, 30, tmp) != 30) die("write");
        if (fwrite(names[i], 1, ents[i].nlen, tmp) != ents[i].nlen) die("write");
        if (alen && fwrite(alx, 1, alen, tmp) != alen) die("write");
        if (is_so) {
            if (fwrite(so, 1, so_len, tmp) != so_len) die("write");
        } else if (is_dex) {
            if (fwrite(dex, 1, dex_len, tmp) != dex_len) die("write");
        } else if (fix) {
            if (fwrite(fix, 1, usize, tmp) != usize) die("write");
        } else {
            fseek(in, (long)ents[i].off + 30 + onlen + oelen, SEEK_SET);
            copy_bytes(in, tmp, csize);
        }
        ents[i].crc = crc; ents[i].csize = csize; ents[i].usize = usize;
        ents[i].method = method;
        ents[i].time2 = time2;
        ents[i].off = (unsigned int)hdr_start;
        free(alx);
        free(fix);
    }

    /* ---- central directory (patch_apk layout: extras dropped) ---- */
    unsigned long long new_cd_off = (unsigned long long)ftell(tmp);
    for (unsigned int i = 0; i < cd_count; i++) {
        if (strcmp(names[i], DELETED_NAME) == 0) continue;
        unsigned char e[46];
        memcpy(e, "PK\x01\x02", 4);
        wu16(e + 4, ents[i].ver);
        wu16(e + 6, 20);
        wu16(e + 8, 0);
        wu16(e + 10, ents[i].method);
        wu16(e + 12, 0x21);
        wu16(e + 14, 0);
        wu32(e + 16, ents[i].crc);
        wu32(e + 20, ents[i].csize);
        wu32(e + 24, ents[i].usize);
        wu16(e + 28, ents[i].nlen);
        wu16(e + 30, 0);
        wu16(e + 32, 0);
        wu16(e + 34, 0);
        wu16(e + 36, 0);
        wu32(e + 38, ents[i].attr);
        wu32(e + 42, ents[i].off);
        if (fwrite(e, 1, 46, tmp) != 46) die("write");
        if (fwrite(names[i], 1, ents[i].nlen, tmp) != ents[i].nlen) die("write");
    }
    unsigned long long new_cd_size = (unsigned long long)ftell(tmp) - new_cd_off;

    /* EOCD (unsigned cd offset) */
    unsigned char ne[22];
    memcpy(ne, "PK\x05\x06", 4);
    wu32(ne + 4, 0); wu32(ne + 6, 0);
    wu32(ne + 8, kept); wu32(ne + 10, kept);
    wu32(ne + 12, (unsigned int)new_cd_size);
    wu32(ne + 16, (unsigned int)new_cd_off);
    wu32(ne + 20, 0);
    if (fwrite(ne, 1, 22, tmp) != 22) die("write");
    /* trailing bytes after EOCD in the original (zip comment) */
    long total = fsize;
    long src_eocd;
    {
        unsigned char t2[22];
        long lo = fsize - 70000 > 0 ? fsize - 70000 : 0;
        fseek(in, lo, SEEK_SET);
        unsigned char *w2 = (unsigned char *)malloc((size_t)(fsize - lo));
        if (fread(w2, 1, (size_t)(fsize - lo), in) != (size_t)(fsize - lo)) die("tail2");
        long er = -1;
        for (long i = (fsize - lo) - 22; i >= 0; i--)
            if (w2[i] == 'P' && w2[i+1] == 'K' && w2[i+2] == 5 && w2[i+3] == 6) { er = i; break; }
        if (er < 0) die("eocd2");
        src_eocd = lo + er;
        (void)t2;
        long comment = total - src_eocd - 22;
        if (comment > 0) {
            fseek(in, src_eocd + 22, SEEK_SET);
            copy_bytes(in, tmp, (unsigned long long)comment);
        }
        free(w2);
    }
    fclose(tmp);
    fclose(in);

    /* ---- content digest over the unsigned rebuild ---- */
    chunker3 ck;
    c3_init(&ck);
    FILE *uf = fopen(tmp_path, "rb");
    if (!uf) die("reopen tmp");
    /* sections chunk independently: [entries] [central dir] [EOCD..eof] */
    c3_roll_file(&ck, uf, (unsigned long long)new_cd_off);
    c3_end_section(&ck);
    c3_roll_file(&ck, uf, (unsigned long long)new_cd_size);
    c3_end_section(&ck);
    c3_roll_file(&ck, uf, (unsigned long long)(total - src_eocd));
    c3_end_section(&ck);
    fclose(uf);
    unsigned char digest[32];
    c3_finish(&ck, digest);

    /* ---- v2 signing block ---- */
    unsigned char dent[44];
    wu32(dent, 40); wu32(dent + 4, 0x0103); wu32(dent + 8, 32);
    memcpy(dent + 12, digest, 32);
    unsigned char *signed_buf = (unsigned char *)malloc(4096);
    unsigned int sp = 0;
    wu32(signed_buf + sp, 44); sp += 4;             /* digests lp len */
    memcpy(signed_buf + sp, dent, 44); sp += 44;
    wu32(signed_buf + sp, 4 + (unsigned int)sizeof(CERT_DER)); sp += 4;
    wu32(signed_buf + sp, (unsigned int)sizeof(CERT_DER)); sp += 4;
    memcpy(signed_buf + sp, CERT_DER, sizeof(CERT_DER)); sp += (unsigned int)sizeof(CERT_DER);
    wu32(signed_buf + sp, 0); sp += 4;
    wu32(signed_buf + sp, 0); sp += 4;
    unsigned int signed_len = sp;

    sha256_ctx h;
    sha256_init(&h);
    sha256_update(&h, signed_buf, signed_len);
    unsigned char sdig[32];
    sha256_final(&h, sdig);
    unsigned char em[256];
    memset(em, 0, 256);
    em[1] = 0x01;
    memset(em + 2, 0xff, 202);
    em[204] = 0x00;
    static const unsigned char DIGESTINFO[19] =
        { 0x30,0x31,0x30,0x0d,0x06,0x09,0x60,0x86,0x48,0x01,0x65,0x03,0x04,0x02,0x01,0x05,0x00,0x04,0x20 };
    memcpy(em + 205, DIGESTINFO, 19);
    memcpy(em + 224, sdig, 32);
    bn n, d, m, s;
    bn_load(&n, KEY_N, 256);
    bn_load(&d, KEY_D, 256);
    bn_load(&m, em, 256);
    bn_modexp(&s, &m, &d, &n);
    unsigned char sig[256];
    bn_store(&s, sig);

    unsigned int sent_inner = 8 + 256;      /* value of the length field inside */
    unsigned int sent_total = 12 + 256;     /* whole record incl. that field */
    unsigned char sent[12 + 256];
    wu32(sent, sent_inner); wu32(sent + 4, 0x0103); wu32(sent + 8, 256);
    memcpy(sent + 12, sig, 256);

    unsigned int sc_len = (4 + signed_len) + (4 + sent_total) + (4 + (unsigned int)sizeof(SPKI_DER));
    unsigned char *sc = (unsigned char *)malloc(sc_len + 16);
    unsigned int q = 0;
    wu32(sc + q, signed_len); q += 4;
    memcpy(sc + q, signed_buf, signed_len); q += signed_len;
    wu32(sc + q, sent_total); q += 4;
    memcpy(sc + q, sent, sent_total); q += sent_total;
    wu32(sc + q, (unsigned int)sizeof(SPKI_DER)); q += 4;
    memcpy(sc + q, SPKI_DER, sizeof(SPKI_DER)); q += (unsigned int)sizeof(SPKI_DER);

    unsigned int carry_len = 0;
    unsigned char *carry = carry_pairs(src, &carry_len);

    unsigned int rec_len = 4 + sc_len;
    unsigned int value_len = 4 + rec_len;
    unsigned int pair_len = 4 + value_len;
    unsigned int pairs_len = 8 + pair_len + carry_len;
    unsigned long long block_size = pairs_len + 8 + 16;

    /* ---- splice block before CD + fix EOCD ---- */
    FILE *fin = fopen(tmp_path, "rb");
    char final_tmp[1048];
    snprintf(final_tmp, sizeof(final_tmp), "%s.fin", out_path);
    FILE *fout = fopen(final_tmp, "wb");
    if (!fin || !fout) die("splice io");
    /* entries first, then the block, then cd+eocd */
    copy_bytes(fin, fout, (unsigned long long)new_cd_off);
    unsigned char b[8];
    wu64(b, block_size); fwrite(b, 1, 8, fout);
    wu64(b, pair_len); fwrite(b, 1, 8, fout);
    wu32(b, APK_SIG_V2_ID); fwrite(b, 1, 4, fout);
    wu32(b, rec_len); fwrite(b, 1, 4, fout);
    wu32(b, sc_len); fwrite(b, 1, 4, fout);
    fwrite(sc, 1, sc_len, fout);
    if (carry_len) fwrite(carry, 1, carry_len, fout);
    wu64(b, block_size); fwrite(b, 1, 8, fout);
    fwrite(APK_SIG_MAGIC, 1, 16, fout);
    /* cd + eocd(+comment) with patched cd_off */
    {
        unsigned long long rest = (unsigned long long)(total - src_eocd);
        copy_bytes(fin, fout, (unsigned long long)new_cd_size);
        unsigned char e2[22];
        if (fread(e2, 1, 22, fin) != 22) die("eocd reread");
        wu32(e2 + 16, (unsigned int)(new_cd_off + block_size + 8));
        fwrite(e2, 1, 22, fout);
        unsigned long long comment = rest - 22;
        if (comment) copy_bytes(fin, fout, comment);
    }
    fclose(fin);
    fclose(fout);
    remove(out_path);
    if (rename(final_tmp, out_path) != 0) die("rename");
    remove(tmp_path);
    printf("gilla-update: ok  digest=");
    for (int i = 0; i < 8; i++) printf("%02x", digest[i]);
    printf("..  (v2 block %llu bytes)\n", block_size);
    return 0;
}
