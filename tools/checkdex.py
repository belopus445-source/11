#!/usr/bin/env python3
"""Strict structural checker for a dex file - mirrors the file-level
invariants ART enforces at DexFile::Open (androguard does NOT check these,
which is exactly how an invalid dex shipped once).

checks: magic / endian / checksum(Adler32) / signature(SHA-1),
        every id table's canonical sort order, class_defs ascending by
        class_idx (binary-searched by ART), map_list self-consistency and
        section offsets/sizes vs the header, 4-byte alignment of every
        aligned section. exit code 0 = clean, 1 = first violation found.
"""
import struct, sys, zlib, hashlib

MAP_NAMES = {0x0000: "header", 0x0001: "string_id", 0x0002: "type_id",
             0x0003: "proto_id", 0x0004: "field_id", 0x0005: "method_id",
             0x0006: "class_def", 0x1000: "map_list", 0x1001: "type_list",
             0x2000: "class_data", 0x2001: "code", 0x2002: "string_data"}


def main(path: str) -> int:
    d = open(path, "rb").read()
    bad = []

    def check(cond, msg):
        if not cond:
            bad.append(msg)

    check(d[:8] == b"dex\n035\x00", "magic")
    check(struct.unpack_from("<I", d, 40)[0] == 0x12345678, "endian tag")
    check(struct.unpack_from("<I", d, 8)[0] == zlib.adler32(d[12:]) & 0xFFFFFFFF,
          "adler32 checksum")
    check(d[12:32] == hashlib.sha1(d[32:]).digest(), "sha1 signature")
    (file_size, header_size) = struct.unpack_from("<II", d, 32)
    check(file_size == len(d) and header_size == 0x70, "header sizes")
    map_off = struct.unpack_from("<I", d, 52)[0]
    (ss, so, ts, to, ps, po, fs, fo, ms, mo, cs, co, ds, do) = struct.unpack_from(
        "<14I", d, 56)
    check(so % 4 == 0 and to % 4 == 0 and po % 4 == 0 and fo % 4 == 0
          and mo % 4 == 0 and co % 4 == 0 and do % 4 == 0 and map_off % 4 == 0,
          "section alignment")

    def ustr(uoff):
        p = uoff
        for _ in range(2):          # uleb utf16 len then... actually one uleb
            pass
        n = 0
        sh = 0
        while True:
            b = d[p]
            p += 1
            n |= (b & 0x7F) << sh
            if not (b & 0x80):
                break
            sh += 7
        end = d.index(b"\x00", p)
        return d[p:end]

    # string_ids sorted by mutf8 bytes, offsets inside data
    offs = [struct.unpack_from("<I", d, so + 4 * i)[0] for i in range(ss)]
    vals = [ustr(o) for o in offs]
    check(all(vals[i] < vals[i + 1] for i in range(ss - 1)), "string_ids sort")
    check(all(do <= o < file_size for o in offs), "string_data offsets")
    # type_ids sorted by string idx
    t = [struct.unpack_from("<I", d, to + 4 * i)[0] for i in range(ts)]
    check(all(t[i] < t[i + 1] for i in range(ts - 1)), "type_ids sort")
    check(all(x < ss for x in t), "type_ids string refs")
    # proto_ids sorted by (return type idx, param type idx list)
    def pkey(i):
        shorty, ret, params = struct.unpack_from("<III", d, po + 12 * i)
        pl = ()
        if params:
            n = struct.unpack_from("<I", d, params)[0]
            pl = struct.unpack_from("<%dH" % n, d, params + 4)
        return (ret, pl)
    check(all(pkey(i) < pkey(i + 1) for i in range(ps - 1)), "proto_ids sort")
    # field_ids sorted by (class, name)
    fkeys = []
    for i in range(fs):
        c, ty, nm = struct.unpack_from("<HHI", d, fo + 8 * i)
        fkeys.append((c, nm))
    check(all(fkeys[i] < fkeys[i + 1] for i in range(fs - 1)), "field_ids sort")
    # method_ids sorted by (class, name, proto)
    mkeys = []
    for i in range(ms):
        c, pr, nm = struct.unpack_from("<HHI", d, mo + 8 * i)
        mkeys.append((c, nm, pr))
    check(all(mkeys[i] < mkeys[i + 1] for i in range(ms - 1)), "method_ids sort")
    # class_defs ascending by class_idx (ART binary search), unique
    cidxs = [struct.unpack_from("<I", d, co + 32 * i)[0] for i in range(cs)]
    check(all(cidxs[i] < cidxs[i + 1] for i in range(cs - 1)), "class_defs sort")
    # map_list
    n = struct.unpack_from("<I", d, map_off)[0]
    check(map_off + 4 + 12 * n <= file_size, "map size")
    seen = {}
    prev_off = 0
    for i in range(n):
        ty, _u, sz, o = struct.unpack_from("<HHII", d, map_off + 4 + 12 * i)
        check(ty not in seen, "map duplicate type 0x%x" % ty)
        seen[ty] = (sz, o)
        check(o >= prev_off, "map entries not offset-ascending at 0x%x" % ty)
        prev_off = o
    for ty, (sz, o) in seen.items():
        check(ty in MAP_NAMES, "map unknown type 0x%x" % ty)
    check(seen.get(0x0000, (0, -1))[1] == 0, "map header entry")
    check(seen.get(0x1000, (0, -1)) == (1, map_off), "map self entry")
    check(seen.get(0x0001, (0, -1)) == (ss, so), "map string_id entry")
    check(seen.get(0x0002, (0, -1)) == (ts, to), "map type_id entry")
    check(seen.get(0x0003, (0, -1)) == (ps, po), "map proto_id entry")
    check(seen.get(0x0005, (0, -1)) == (ms, mo), "map method_id entry")
    check(seen.get(0x0006, (0, -1)) == (cs, co), "map class_def entry")
    for ty, label in ((0x2000, "class_data"), (0x2001, "code")):
        if ty in seen:
            sz, o = seen[ty]
            check(do <= o < file_size, "map %s offset in data" % label)
    # class_data: per-list method idx chains must stay in range and ascend
    # (encoded_method method_idx_diff resets at each list start: the first
    # element of every list is a plain idx, per dex-format + AOSP iterators)
    coded_methods = []
    def uleb(p):
        n = 0
        sh = 0
        while True:
            b = d[p]
            p += 1
            n |= (b & 0x7F) << sh
            if not (b & 0x80):
                return n, p
            sh += 7
    for ci in range(cs):
        cdo = struct.unpack_from("<I", d, co + 32 * ci + 24)[0]
        if not cdo:
            continue
        q = cdo
        for _ in range(2):                    # static + instance field counts
            _, q = uleb(q)
        nd, q = uleb(q)
        nv, q = uleb(q)
        for cnt in (nd, nv):
            prev = -1
            for _ in range(cnt):
                diff, q = uleb(q)
                acc, q = uleb(q)
                code, q = uleb(q)
                idx = diff if prev < 0 else prev + diff
                check(idx < ms, "class_data method idx %d out of range" % idx)
                check(idx > prev, "class_data method idx not ascending")
                if code:
                    check(code % 4 == 0, "code_off alignment 0x%x" % code)
                    check(do <= code < file_size, "code_off range 0x%x" % code)
                    coded_methods.append((idx, acc, code))
                prev = idx

    # ---- static code verifier ----
    # the ART checks that already bit us twice (register index out of range,
    # "Bad signature ... expected N args"): every instruction decoded against
    # the exact opcode widths we emit, every register inside regs_size, every
    # invoke's arg count matching its target prototype, ins vs prototype,
    # outs covering the widest call, stream ending exactly on a return.
    def proto_words(pi_):
        _sh, _ret, params = struct.unpack_from("<III", d, po + 12 * pi_)
        if not params:
            return 0
        cnt = struct.unpack_from("<I", d, params)[0]
        pl = struct.unpack_from("<%dH" % cnt, d, params + 4)
        w = 0
        for tix in pl:
            desc = vals[t[tix]]
            w += 2 if desc in (b"J", b"D") else 1
        return w

    W1 = {0x00, 0x0A, 0x0C, 0x0E, 0x0F, 0x12}    # 1 unit
    W2 = {0x13, 0x1A, 0x1F, 0x22}                # 2 units
    INV = {0x6E, 0x6F, 0x70, 0x71, 0x72}         # 3 units, 35c
    for midx_, acc_, code_ in coded_methods:
        regs, ins, outs, _tries = struct.unpack_from("<HHHH", d, code_)
        _dbg, insns_sz = struct.unpack_from("<II", d, code_ + 8)
        words = struct.unpack_from("<%dH" % insns_sz, d, code_ + 16)
        _c2, _n2, pr2 = mkeys[midx_]
        need = proto_words(pr2) + (0 if acc_ & 0x8 else 1)
        check(need == ins,
              "method %d: ins=%d, proto+%s needs %d"
              % (midx_, ins, "static" if acc_ & 0x8 else "this", need))
        pc = 0
        max_args = 0
        prev_invoke = False
        last_ret = False
        while pc < insns_sz:
            w0 = words[pc]
            op = w0 & 0xFF
            hi = (w0 >> 8) & 0xFF
            used = []
            last_ret = False
            if op in W1:
                width = 1
                if op == 0x12:
                    used = [(w0 >> 8) & 0xF]
                elif op in (0x0A, 0x0C, 0x0F):
                    used = [hi]
                if op == 0x0E:
                    last_ret = True
                if op in (0x0F, 0x10, 0x11):
                    last_ret = True
                if op in (0x0A, 0x0B, 0x0C, 0x0D):
                    check(prev_invoke, "method %d pc %d: move-result without invoke"
                          % (midx_, pc))
            elif op in W2:
                width = 2
                used = [hi]
            elif op in INV:
                width = 3
                check(pc + 3 <= insns_sz, "method %d: truncated invoke" % midx_)
                A = (w0 >> 12) & 0xF
                G = (w0 >> 8) & 0xF
                w2 = words[pc + 2] if pc + 3 <= insns_sz else 0
                used = ([w2 & 0xF, (w2 >> 4) & 0xF, (w2 >> 8) & 0xF,
                         (w2 >> 12) & 0xF, G])[:A]
                check(A <= 5, "method %d pc %d: invoke arg count %d > 5"
                      % (midx_, pc, A))
                mref = words[pc + 1]
                check(mref < ms, "method %d pc %d: method ref %d out of range"
                      % (midx_, pc, mref))
                if mref < ms:
                    _c3, _n3, pr3 = mkeys[mref]
                    exp = proto_words(pr3) + (0 if op == 0x71 else 1)
                    check(exp == A,
                          "method %d pc %d: invoke passes %d words, proto needs %d"
                          % (midx_, pc, A, exp))
                if A > max_args:
                    max_args = A
            else:
                check(False, "method %d pc %d: unknown opcode 0x%x"
                      % (midx_, pc, op))
                break
            for r in used:
                check(r < regs, "method %d pc %d: register v%d >= regs_size %d"
                      % (midx_, pc, r, regs))
            prev_invoke = op in INV
            pc += width
        check(pc == insns_sz, "method %d: stream ends at %d, insns_size %d"
              % (midx_, pc, insns_sz))
        check(last_ret, "method %d: does not end with a return" % midx_)
        check(outs >= max_args,
              "method %d: outs=%d but widest call passes %d" % (midx_, outs, max_args))

    if bad:
        for b in bad:
            print("FAIL:", b)
        return 1
    print("checkdex: %s CLEAN (%d strings %d types %d protos %d methods "
          "%d classes)" % (path, ss, ts, ps, ms, cs))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
