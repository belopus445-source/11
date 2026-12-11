#!/usr/bin/env python3
"""Ship gate for freestanding Android .so files (link hygiene + JNI surface).

inputs:  path to an ELF64 aarch64 .so (e.g. modmenu/libmodmenu.so)
outputs: human report; exit 0 = shippable, 1 = rejected (fail closed)

checks (each one has already bitten us on-device at least once):
  1. ELF64 little-endian aarch64, ET_DYN
  2. DT_NEEDED present for libc.so, libdl.so, liblog.so - without them
     Android's dlopen resolves undefined symbols through an EMPTY dependency
     chain and dies with "cannot locate symbol vsnprintf referenced by ..."
  3. DT_NEEDED names parse cleanly BOTH via PT_DYNAMIC (runtime view) and
     via section headers (tooling view) - a stale .dynamic/.dynstr section
     header hid injected entries from audits once already
  4. every STRONG undefined symbol is in the known bionic API-29 export set
     (new name -> verify against NDK stubs, then add here)
  5. the JNI entry(s) the dex expects are exported as GLOBAL FUNC
"""
import struct
import sys

KNOWN_BIONIC = {
    "__errno", "accept", "bind", "close", "closedir", "dlclose", "dlerror", "dlopen", "dlsym", "listen",
    "free", "getaddrinfo", "malloc", "memcpy", "mincore", "mkdir", "mprotect", "open", "opendir", "pthread_create", "pthread_mutex_lock",
    "pthread_mutex_unlock", "read", "readdir", "recv", "send", "setsockopt", "snprintf",
    "socket", "strcmp", "strlen", "strncmp", "usleep", "vsnprintf", "write",
    "__android_log_print",  # weak ok too
}
WEAK_OK = {"__android_log_print"}
REQUIRED_NEEDED = {"libc.so", "libdl.so", "liblog.so"}
REQUIRED_EXPORTS = {"Java_com_modmenu_Natives_preload"}


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    raw = open(sys.argv[1], "rb").read()
    bad = []

    # 1. header sanity
    if raw[:4] != b"\x7fELF" or raw[4] != 2 or raw[5] != 1:
        bad.append("not ELF64 little-endian")
    e_type, = struct.unpack_from("<H", raw, 16)
    e_machine, = struct.unpack_from("<H", raw, 18)
    if e_type != 3:
        bad.append("not ET_DYN")
    if e_machine != 183:
        bad.append("not aarch64")

    e_phoff, = struct.unpack_from("<Q", raw, 32)
    e_shoff, = struct.unpack_from("<Q", raw, 40)
    e_phentsize, e_phnum = struct.unpack_from("<HH", raw, 54)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", raw, 58)

    loads, dynseg = [], None
    for i in range(e_phnum):
        o = e_phoff + i * e_phentsize
        t, = struct.unpack_from("<I", raw, o)
        off, va, _, fsz, msz, _ = struct.unpack_from("<QQQQQQ", raw, o + 8)
        if t == 1:
            loads.append((va, off, fsz))
        elif t == 2:
            dynseg = (off, fsz)
    if dynseg is None:
        bad.append("no PT_DYNAMIC")
        return report(bad)

    def v2o(v: int) -> int:
        for va, off, sz in loads:
            if va <= v < va + sz:
                return v - va + off
        bad.append("vaddr %#x outside PT_LOAD" % v)
        return 0

    # 2/3. PT_DYNAMIC walk (runtime view)
    tags = []
    for off in range(dynseg[0], dynseg[0] + dynseg[1], 16):
        t, v = struct.unpack_from("<QQ", raw, off)
        tags.append((t, v))
        if t == 0:
            break
    strtab_va = next((v for t, v in tags if t == 5), None)
    strsz = next((v for t, v in tags if t == 10), 0)
    if strtab_va is None:
        bad.append("no DT_STRTAB")
        return report(bad)
    stroff = v2o(strtab_va)

    def sname(rel: int) -> str:
        end = raw.index(b"\x00", stroff + rel)
        return raw[stroff + rel:end].decode("ascii", "replace")

    # linker invariant: every dynamic string ref must lie INSIDE DT_STRSZ -
    # bionic ElfReader::get_string CHECKs 'index < strtab_size_' and aborts
    # the whole process at dlopen otherwise (already bit us once: a stale
    # DT_STRSZ left a NEEDED name at offset == strsz)
    STR_TAGS = {1: "NEEDED", 14: "SONAME", 15: "RPATH", 29: "RUNPATH"}
    for t, v in tags:
        if t in STR_TAGS:
            if v >= strsz:
                bad.append("%s string offset %d >= DT_STRSZ %d "
                           "(bionic get_string abort at dlopen)"
                           % (STR_TAGS[t], v, strsz))
            elif b"\x00" not in raw[stroff + v:stroff + strsz]:
                bad.append("%s string at offset %d runs past DT_STRSZ"
                           % (STR_TAGS[t], v))

    needed = []
    for t, v in tags:
        if t == 1:
            nm = sname(v)
            if not (nm.endswith(".so") and nm.isascii() and " " not in nm and nm):
                bad.append("garbage DT_NEEDED name %r" % nm)
            needed.append(nm)
    missing = REQUIRED_NEEDED - set(needed)
    if missing:
        bad.append("DT_NEEDED missing %s" % sorted(missing))

    # section view: SHT_DYNAMIC + its strtab must agree with the runtime view
    shstr_off, = struct.unpack_from("<Q", raw, e_shoff + e_shstrndx * e_shentsize + 24)
    dyn_sh = str_sh = None
    for i in range(e_shnum):
        o = e_shoff + i * e_shentsize
        sh_name, sh_type = struct.unpack_from("<II", raw, o)
        sh_offset, sh_size = struct.unpack_from("<QQ", raw, o + 24)
        if sh_type == 6:
            dyn_sh = (sh_offset, sh_size)
        if sh_type == 3 and sh_offset == stroff:
            str_sh = (sh_offset, sh_size)
    if dyn_sh is None:
        bad.append("no SHT_DYNAMIC section header")
    else:
        sec_needed = []
        for off in range(dyn_sh[0], dyn_sh[0] + dyn_sh[1], 16):
            t, v = struct.unpack_from("<QQ", raw, off)
            if t == 0:
                break
            if t == 1:
                nm = sname(v)
                sec_needed.append(nm)
                if not (nm.endswith(".so") and nm.isascii() and " " not in nm and nm):
                    bad.append("section view: garbage DT_NEEDED %r" % nm)
        if sec_needed != needed:
            bad.append("section view %s != runtime view %s (stale section header)"
                       % (sec_needed, needed))
    if str_sh is not None and str_sh[1] < strsz:
        bad.append("SHT_STRTAB size %d < DT_STRSZ %d" % (str_sh[1], strsz))

    # 4. undefined symbols
    # (parse .dynsym via section headers: SHT_DYNSYM=11, its SHT_STRTAB link)
    dynsym = symstr = None
    for i in range(e_shnum):
        o = e_shoff + i * e_shentsize
        sh_type, = struct.unpack_from("<I", raw, o + 4)
        sh_link, = struct.unpack_from("<I", raw, o + 40)
        sh_offset, sh_size = struct.unpack_from("<QQ", raw, o + 24)
        sh_entsize, = struct.unpack_from("<Q", raw, o + 56)
        if sh_type == 11:
            dynsym = (sh_offset, sh_size, sh_entsize or 24)
            lo = e_shoff + sh_link * e_shentsize
            symstr = struct.unpack_from("<Q", raw, lo + 24)[0]
    strong, weak, exports = [], [], []
    if dynsym:
        for off in range(dynsym[0], dynsym[0] + dynsym[1], dynsym[2]):
            st_name, = struct.unpack_from("<I", raw, off)
            st_info = raw[off + 4]
            st_shndx, = struct.unpack_from("<H", raw, off + 6)
            if st_name == 0:
                continue
            nm = raw[symstr + st_name:raw.index(b"\x00", symstr + st_name)].decode()
            bind = st_info >> 4          # STB_LOCAL=0 STB_GLOBAL=1 STB_WEAK=2
            if st_shndx == 0:
                (weak if bind == 2 else strong).append(nm)
            elif bind == 1 and (st_info & 0xF) == 2:  # STB_GLOBAL STT_FUNC
                exports.append(nm)
    for nm in strong:
        if nm not in KNOWN_BIONIC:
            bad.append("strong UND %r not in known bionic API-29 exports "
                       "(verify vs NDK stubs, then extend KNOWN_BIONIC)" % nm)
    for nm in weak:
        if nm not in KNOWN_BIONIC and nm not in WEAK_OK:
            bad.append("weak UND %r unexpected" % nm)
    for nm in REQUIRED_EXPORTS:
        if nm not in exports:
            bad.append("JNI export %s missing" % nm)

    # 6. SHT_NOBITS (.bss) must read as zeros through the file mapping:
    #    leftover section bytes once pre-filled static pointers (p_log,
    #    o_*) with GPU constants and the first call through one crashed
    for i in range(e_shnum):
        o = e_shoff + i * e_shentsize
        sh_type, = struct.unpack_from("<I", raw, o + 4)
        if sh_type != 8:
            continue
        sh_addr, = struct.unpack_from("<Q", raw, o + 16)
        sh_size, = struct.unpack_from("<Q", raw, o + 32)
        for j in range(e_phnum):
            po = e_phoff + j * e_phentsize
            t, = struct.unpack_from("<I", raw, po)
            if t != 1:
                continue
            off, va, _, fsz, msz, _ = struct.unpack_from("<QQQQQQ", raw, po + 8)
            if va <= sh_addr < va + fsz:
                foff = off + (sh_addr - va)
                n = min(sh_size, off + fsz - foff)
                if n > 0 and raw[foff:foff + n] != b"\x00" * n:
                    bad.append(".bss file bytes 0x%x..0x%x not zero "
                               "(static init garbage)" % (foff, foff + n))
                break

    print("socheck: %s" % sys.argv[1])
    print("  DT_NEEDED  : %s" % needed)
    print("  strong UND : %d (%s)" % (len(strong), " ".join(sorted(strong))))
    print("  weak UND   : %s" % sorted(weak))
    print("  exports    : %s" % exports)
    return report(bad)


def report(bad: list) -> int:
    if bad:
        print("socheck: REJECTED")
        for b in bad:
            print("  - " + b)
        return 1
    print("socheck: CLEAN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
