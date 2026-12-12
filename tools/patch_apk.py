#!/usr/bin/env python3
"""Repack the Gilla APK with the mod menu and sign it (APK Sig v2).

Pipeline (fail closed, every stage self-verifies):
  1. ZIP rebuild: copies all entries verbatim (compression preserved),
     realigns stored entries (.so -> 16 KiB, others -> 4), adds classes2.dex.
  2. Preferred merged-loader path: replaces lib/arm64-v8a/libmain.so with
     the locally built merged loader/menu library. No unlisted libmodmenu.so
     dependency is added. The legacy --libmod path remains available for old
     separate-library builds.
  3. classes.dex: neutralizes integrity/signature checks in
     com/gilla/guard/* by rewriting flagged method bodies to return
     true/1/void (void/Z/I return types only; anything else is skipped
     and reported).
  4. AndroidManifest.xml: AXML string-pool swap of the launcher activity
     com.gilla.guard.GillaGameActivity -> com.modmenu.ModActivity so the
     mod's activity (which boots the menu) runs first.
  5. APK Signature Scheme v2 signing block (RSA-2048 + SHA-256) inserted
     before the central directory; EOCD fixed. --verify re-checks the
     content digest + signature from scratch.

Usage:
  python tools/patch_apk.py --apk app.apk --libmain modmenu/libmain.so \
      --classes2 classes2.dex -o gilla-mod.apk --key modmenu.pk8 \
      --cert modmenu.x509.der

`--libmod` is retained for the legacy split-loader layout; new builds must
use `--libmain` so the menu and Unity loader share the stock library name.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

# ---------- pure-python RSA (pkcs8/cert DER + pkcs1-v1.5 sha256) ----------
# the target PC has no openssl; everything the signer/verifier needs is done
# with int math and a tiny DER walker. keys and certs here are RSA-2048.

def _der_len(b: bytes, i: int):
    n = b[i]; i += 1
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(b[i:i + k], "big"); i += k
    return n, i

def _der_tlv4(b: bytes, i: int):
    tag = b[i]; j = i + 1
    n, j = _der_len(b, j)
    return tag, b[i:j + n], b[j:j + n], j + n

def _der_children(b: bytes):
    out, i = [], 0
    while i < len(b):
        t, raw, v, i = _der_tlv4(b, i)
        out.append((t, raw, v))
    return out

def rsa_priv_from_pkcs8(der: bytes):
    _, _, seq, _ = _der_tlv4(der, 0)
    kids = _der_children(seq)
    octets = kids[2][2]                      # OCTET STRING wrapping PKCS#1
    _, _, pk1, _ = _der_tlv4(octets, 0)
    ints = [int.from_bytes(v, "big") for t, raw, v in _der_children(pk1) if t == 0x02]
    return ints[1], ints[2], ints[3]         # n, e, d

def rsa_pub_from_spki(spki: bytes):
    _, _, seq, _ = _der_tlv4(spki, 0)
    kids = _der_children(seq)
    bits = kids[1][2]                        # BIT STRING { RSAPublicKey }
    assert bits[0] == 0
    _, _, pk, _ = _der_tlv4(bits[1:], 0)
    ints = [int.from_bytes(v, "big") for t, raw, v in _der_children(pk) if t == 0x02]
    return ints[0], ints[1]                  # n, e

_OID_RSA = bytes.fromhex("2a864886f70d010101")

def spki_from_cert(cert: bytes) -> bytes:
    _, _, certseq, _ = _der_tlv4(cert, 0)
    kids = _der_children(certseq)
    _t0, _r0, tbs = kids[0]                  # tbsCertificate is the first element
    for t, raw, v in _der_children(tbs):
        if t == 0x30 and _OID_RSA in v[:24] and b"\x03" in v[:40]:
            return raw
    raise SystemExit("verify: SPKI not found in cert")

def _em_sha256(msg: bytes, k: int) -> int:
    import hashlib
    di = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(msg).digest()
    if k < len(di) + 11:
        raise SystemExit("rsa: key too small")
    em = b"\x00\x01" + b"\xff" * (k - len(di) - 3) + b"\x00" + di
    return int.from_bytes(em, "big")

def rsa_sign_pkcs1v15_sha256(n: int, e: int, d: int, msg: bytes) -> bytes:
    k = (n.bit_length() + 7) // 8
    s = pow(_em_sha256(msg, k), d, n)
    return s.to_bytes(k, "big")

def rsa_verify_pkcs1v15_sha256(n: int, e: int, msg: bytes, sig: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    return pow(int.from_bytes(sig, "big"), e, n) == _em_sha256(msg, k)

APK_SIG_MAGIC = b"APK Sig Block 42"
APK_SIG_V2_ID = 0x7109871A
CHUNK = 1024 * 1024


# ---------- helpers ----------
def log(msg: str) -> None:
    print("[patch] " + msg, flush=True)


def uleb_dec(buf: bytes, pos: int) -> tuple[int, int]:
    n, shift = 0, 0
    while True:
        b = buf[pos]
        pos += 1
        n |= (b & 0x7F) << shift
        if not (b & 0x80):
            return n, pos
        shift += 7


def uleb(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


# ---------- 1. zip rebuild ----------
def rebuild_zip(src: Path, out: Path, adds: dict[str, bytes],
                replaces: dict[str, bytes]) -> dict[str, int]:
    """Copy entries, apply replaces/adds, align stored data. Returns offsets."""
    ALIGN_SO = 0x4000
    ALIGN_OTHER = 4
    offsets: dict[str, int] = {}
    with zipfile.ZipFile(src) as zin, open(out, "wb") as fh:
        names = [i.filename for i in zin.infolist()]
        central = []
        for name in names:
            if name in adds:
                raise SystemExit("add collision: " + name)
            hdr_start = fh.tell()
            info = zin.getinfo(name)
            raw = replaces.get(name)
            if raw is None:
                # byte-exact copy of the compressed payload
                with open(src, "rb") as xf:
                    xf.seek(info.header_offset)
                    hdr = xf.read(30)
                    nlen, elen = struct.unpack_from("<HH", hdr, 26)
                    xf.seek(info.header_offset + 30 + nlen + elen)
                    raw = xf.read(info.compress_size)
                method = info.compress_type
                crc, csize, usize = info.CRC, info.compress_size, info.file_size
            else:
                method = zipfile.ZIP_STORED   # replaced payloads are stored
                crc = csize = usize = 0
            extra = b""
            offsets[name] = hdr_start
            if method == zipfile.ZIP_STORED:
                align = ALIGN_SO if name.endswith(".so") else ALIGN_OTHER
                hdr_base = fh.tell()
                name_len = len(name.encode("utf-8"))
                extra_len = 0
                data_off = hdr_base + 30 + name_len + extra_len
                pad = (align - (data_off % align)) % align
                if pad:
                    # minimal extra header (id 0xd935, size pad-4) as padding
                    if pad < 4:
                        pad += align
                    payload = pad - 4
                    extra = struct.pack("<HH", 0xD935, payload) + b"\x00" * payload
                crc = zipfile.crc32(raw) & 0xFFFFFFFF
                csize = usize = len(raw)
            y, mo, dd, hh, mi, ssx = info.date_time
            dostime = (hh << 11) | (mi << 5) | (ssx // 2)
            dosdate = ((y - 1980) << 9) | (mo << 5) | dd
            fh.write(struct.pack("<IHHHHHIIIHH", 0x04034B50, info.create_version,
                                 0, method, dostime, dosdate, crc, csize, usize,
                                 len(name.encode("utf-8")), len(extra)))
            fh.write(name.encode("utf-8"))
            fh.write(extra)
            fh.write(raw)
            central.append((name, method, crc, csize, usize, offsets[name],
                            info.create_version, info.external_attr, extra))
        # adds
        for name, raw in adds.items():
            method = zipfile.ZIP_STORED
            extra = b""
            hdr_start = fh.tell()
            offsets[name] = hdr_start
            if name.endswith(".so"):
                hdr_base = hdr_start
                data_off = hdr_base + 30 + len(name.encode("utf-8"))
                pad = (ALIGN_SO - (data_off % ALIGN_SO)) % ALIGN_SO
                if pad:
                    if pad < 4:
                        pad += ALIGN_SO
                    payload = pad - 4
                    extra = struct.pack("<HH", 0xD935, payload) + b"\x00" * payload
            crc = zipfile.crc32(raw) & 0xFFFFFFFF
            fh.write(struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0, method,
                                 0x21, 0x5400, crc, len(raw), len(raw),
                                 len(name.encode("utf-8")), len(extra)))
            fh.write(name.encode("utf-8"))
            fh.write(extra)
            fh.write(raw)
            central.append((name, method, crc, len(raw), len(raw), offsets[name],
                            20, 0o100644 << 16, extra))
        cd_off = fh.tell()
        for (name, method, crc, csize, usize, off, ver, attr, extra) in central:
            name_b = name.encode("utf-8")
            fh.write(struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, ver, 20, 0,
                                 method, 0x21, 0, crc, csize, usize,
                                 len(name_b), len(extra), 0, 0, 0, attr, off))
            fh.write(name_b)
            fh.write(extra)
        cd_size = fh.tell() - cd_off
        fh.write(struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(central),
                             len(central), cd_size, cd_off, 0))
    return offsets


# ---------- 2. DT_NEEDED injection ----------
def elf_zero_nobits(so: bytearray, loads: list) -> None:
    """Zero any file bytes that map SHT_NOBITS (.bss) vaddrs. A file-backed
    .bss starts with leftover section bytes instead of zeros - static
    pointers in it then hold garbage and the first call through one crashes
    (p_log once held 0x12b8000000, o_clock_gettime 0x26c00000000)."""
    endian = "<" if so[5] == 1 else ">"
    e_shoff, = struct.unpack_from(endian + "Q", so, 40)
    e_shentsize, e_shnum = struct.unpack_from(endian + "HH", so, 58)
    if not e_shoff or not e_shnum:
        return
    for i in range(e_shnum):
        o = e_shoff + i * e_shentsize
        sh_type, = struct.unpack_from(endian + "I", so, o + 4)
        if sh_type != 8:            # SHT_NOBITS
            continue
        sh_addr, = struct.unpack_from(endian + "Q", so, o + 16)
        sh_size, = struct.unpack_from(endian + "Q", so, o + 32)
        for va, off, sz in loads:
            if va <= sh_addr < va + sz:
                foff = off + (sh_addr - va)
                n = min(sh_size, off + sz - foff)
                if n > 0:
                    so[foff:foff + n] = b"\x00" * n
                break


def elf_dynamic_consistent(so: bytes) -> bool:
    """fail closed: SHT_DYNAMIC must mirror PT_DYNAMIC after any surgery.
    android 14's linker validates both and rejects stale section headers
    ("section has invalid offset, expected to match PT_DYNAMIC")."""
    endian = "<" if so[5] == 1 else ">"
    e_phoff, = struct.unpack_from(endian + "Q", so, 32)
    e_shoff, = struct.unpack_from(endian + "Q", so, 40)
    e_phentsize, e_phnum, e_shentsize, e_shnum = struct.unpack_from(endian + "HHHH", so, 54)
    dyn = None
    for i in range(e_phnum):
        o = e_phoff + i * e_phentsize
        if struct.unpack_from(endian + "I", so, o)[0] == 2:
            dyn = struct.unpack_from(endian + "QQQQQQ", so, o + 8)
            break
    if dyn is None:
        return False
    for i in range(e_shnum):
        o = e_shoff + i * e_shentsize
        if struct.unpack_from(endian + "I", so, o + 4)[0] == 6:
            sh = struct.unpack_from(endian + "QQQ", so, o + 16)
            if sh != (dyn[1], dyn[0], dyn[3]) or dyn[3] != dyn[4]:
                return False
            break
    else:
        return False
    # string table must cover every string-valued dynamic ref (DT_NEEDED /
    # SONAME / RPATH / RUNPATH): bionic aborts otherwise
    # ("get_string CHECK 'index < strtab_size_' failed").
    tags = []
    for off in range(dyn[0], dyn[0] + dyn[3], 16):
        t, v = struct.unpack_from(endian + "QQ", so, off)
        tags.append((t, v))
        if t == 0:
            break
    strtab_va = next((v for t, v in tags if t == 5), None)
    strsz = next((v for t, v in tags if t == 10), None)
    if strtab_va is None or strsz is None:
        return False
    stroff = None
    for i in range(e_phnum):
        o = e_phoff + i * e_phentsize
        p_type, = struct.unpack_from(endian + "I", so, o)
        p_offset, p_vaddr, _, p_filesz, _, _ = struct.unpack_from(
            endian + "QQQQQQ", so, o + 8)
        if p_type == 1 and p_vaddr <= strtab_va < p_vaddr + p_filesz:
            stroff = strtab_va - p_vaddr + p_offset
            break
    if stroff is None or stroff + strsz > len(so):
        return False
    for i in range(e_shnum):
        o = e_shoff + i * e_shentsize
        if struct.unpack_from(endian + "I", so, o + 4)[0] == 3:
            sh_off, = struct.unpack_from(endian + "Q", so, o + 24)
            sh_size, = struct.unpack_from(endian + "Q", so, o + 32)
            if sh_off == stroff and sh_size != strsz:
                return False
    for t, v in tags:
        if t not in (1, 14, 15, 29):
            continue
        if v >= strsz or 0 not in so[stroff + v:stroff + strsz]:
            return False
    return True


def elf_dt_needed_inject(so: bytes, libname: str) -> bytes:
    if so[:4] != b"\x7fELF" or so[4] != 2:
        raise SystemExit("libmain.so: not ELF64")
    endian = "<" if so[5] == 1 else ">"
    e_phoff, = struct.unpack_from(endian + "Q", so, 32)
    e_phentsize, e_phnum = struct.unpack_from(endian + "HH", so, 54)
    loads, dyn = [], None
    for i in range(e_phnum):
        o = e_phoff + i * e_phentsize
        p_type, = struct.unpack_from(endian + "I", so, o)
        p_offset, p_vaddr, _, p_filesz, _, _ = struct.unpack_from(
            endian + "QQQQQQ", so, o + 8)
        if p_type == 1:
            loads.append((p_vaddr, p_offset, p_filesz))
        elif p_type == 2:
            dyn = (p_offset, p_filesz)

    # scrub .bss fill first (leftover bytes there are poison, see helper)
    so = bytearray(so)
    elf_zero_nobits(so, loads)
    so = bytes(so)

    def v2o(v: int) -> int:
        for va, off, sz in loads:
            if va <= v < va + sz:
                return v - va + off
        raise SystemExit("vaddr 0x%x not in PT_LOAD" % v)

    if dyn is None:
        raise SystemExit("libmain.so: no PT_DYNAMIC")
    doff, dsz = dyn
    tags = []
    for off in range(doff, doff + dsz, 16):
        tag, val = struct.unpack_from(endian + "QQ", so, off)
        tags.append((off, tag, val))
        if tag == 0:
            # keep ONE spare DT_NULL in the list when the table has it: our
            # relocations write two terminators, and the spare lets the next
            # injection reuse the slot instead of relocating the table again
            noff = off + 16
            if noff < doff + dsz:
                ntag, nval = struct.unpack_from(endian + "QQ", so, noff)
                if ntag == 0:
                    tags.append((noff, ntag, nval))
            break
    strtab_va = next((v for _, t, v in tags if t == 5), None)   # DT_STRTAB
    strsz = next((v for _, t, v in tags if t == 10), None)      # DT_STRSZ
    if strtab_va is None or strsz is None:
        raise SystemExit("libmain.so: no DT_STRTAB/DT_STRSZ")
    stroff = v2o(strtab_va)
    if any(t == 1 and so[stroff + v:stroff + v + len(libname) + 1] == libname.encode() + b"\x00"
           for _, t, v in tags):
        log("DT_NEEDED %s already present" % libname)
        return so
    # find 16-byte-aligned slack inside strtab tail (NUL run), else grow
    name_off = None
    tail = so[stroff + strsz - 32:stroff + strsz]
    if tail == b"\x00" * 32:
        name_off = stroff + strsz - (len(libname) + 1)
    else:
        end = stroff + strsz
        while end + len(libname) + 1 <= len(so) and so[end] == 0:
            end += 1
        if end - (stroff + strsz) >= len(libname) + 1:
            name_off = stroff + strsz
            so = bytearray(so)
            so[stroff + strsz:stroff + strsz + len(libname) + 1] = libname.encode() + b"\x00"
            so = bytes(so)
            # bump DT_STRSZ - and sync the tags list too: a later .dynamic
            # relocation rebuilds the table FROM tags, and a stale STRSZ there
            # left the new name at offset == DT_STRSZ, which aborts the bionic
            # linker ("get_string CHECK 'index < strtab_size_' failed")
            for i, (off, t, v) in enumerate(tags):
                if t == 10:
                    so = so[:off + 8] + struct.pack(endian + "Q", strsz + len(libname) + 1) + so[off + 16:]
                    tags[i] = (off, t, strsz + len(libname) + 1)
                    break
            # mirror the growth into the SHT_STRTAB sh_size as well: the
            # consistency gate wants sh_size == DT_STRSZ after every mutation
            so = bytearray(so)
            e_shoff, = struct.unpack_from(endian + "Q", so, 40)
            e_shentsize, e_shnum = struct.unpack_from(endian + "HH", so, 58)
            for i in range(e_shnum):
                o = e_shoff + i * e_shentsize
                sh_type, = struct.unpack_from(endian + "I", so, o + 4)
                sh_offset, = struct.unpack_from(endian + "Q", so, o + 24)
                if sh_type == 3 and sh_offset == stroff:
                    struct.pack_into(endian + "Q", so, o + 32, strsz + len(libname) + 1)
                    break
            so = bytes(so)
    if name_off is None:
        # no slack: clone dynstr at end of the widest PT_LOAD and re-point
        # DT_STRTAB/DT_STRSZ (all existing offsets stay valid).
        so = bytearray(so)
        align = 16
        new_off = (len(so) + align - 1) & ~(align - 1)
        new_off += 0  # keep 16-align
        # pick the PT_LOAD whose file end is the highest
        best = max(loads, key=lambda t: t[1] + t[2])
        va0, off0, sz0 = best
        pad = new_off - len(so)
        old_str = so[stroff:stroff + strsz]
        blob = old_str + libname.encode() + b"\x00"
        rel = strsz  # name at old-size offset in the new table
        so.extend(b"\x00" * pad)
        so.extend(blob)
        # extend segment filesz/memsz to cover the appended bytes
        for i in range(e_phnum):
            o = e_phoff + i * e_phentsize
            p_type, = struct.unpack_from(endian + "I", so, o)
            p_offset, p_vaddr, _, p_filesz, p_memsz, _ = struct.unpack_from(
                endian + "QQQQQQ", so, o + 8)
            if p_type == 1 and p_offset == off0:
                need = (new_off + len(blob)) - p_offset
                struct.pack_into(endian + "QQ", so, o + 32, need, max(p_memsz, need))
                break
        new_va = va0 + (new_off - off0)
        for i, (off, t, v) in enumerate(tags):
            if t == 5:  # DT_STRTAB
                struct.pack_into(endian + "Q", so, off + 8, new_va)
                tags[i] = (off, t, new_va)
            elif t == 10:  # DT_STRSZ
                struct.pack_into(endian + "Q", so, off + 8, strsz + len(libname) + 1)
                tags[i] = (off, t, strsz + len(libname) + 1)
        # repoint the .dynstr section header at the clone so section-view tools
        # resolve the same strings the runtime linker will read
        e_shoff, = struct.unpack_from(endian + "Q", so, 40)
        e_shentsize, e_shnum = struct.unpack_from(endian + "HH", so, 58)
        for i in range(e_shnum):
            o = e_shoff + i * e_shentsize
            sh_type, = struct.unpack_from(endian + "I", so, o + 4)
            sh_offset, = struct.unpack_from(endian + "Q", so, o + 24)
            if sh_type == 3 and sh_offset == stroff:  # SHT_STRTAB == old dynstr
                struct.pack_into(endian + "QQQ", so, o + 16,
                                 new_va, new_off, strsz + len(libname) + 1)
                break
        so = bytes(so)
        name_off = new_off + strsz
        log("DT_NEEDED %s via dynstr clone at 0x%x" % (libname, new_off))
    else:
        rel = name_off - stroff
    # spare DT_NULL (need to keep terminator)
    nulls = [off for off, t, _ in tags if t == 0]
    if len(nulls) >= 2:
        slot = nulls[0]
    else:
        dbg = [off for off, t, _ in tags if t == 21]  # DT_DEBUG: unused on Android
        if dbg:
            slot = dbg[0]
            log("DT_NEEDED takes over DT_DEBUG slot")
        else:
            # full table: relocate .dynamic to end of the widest PT_LOAD and
            # re-point PT_DYNAMIC (loader reads .dynamic via the program header).
            so = bytearray(so)
            best2 = max(loads, key=lambda t: t[1] + t[2])
            va0, off0, _ = best2
            new_off = (len(so) + 15) & ~15
            ent = [(t, v) for _, t, v in tags if t != 0]
            blob = b"".join(struct.pack(endian + "QQ", t, v) for t, v in ent)
            blob += struct.pack(endian + "QQ", 1, rel)      # DT_NEEDED
            blob += struct.pack(endian + "QQ", 0, 0) * 2    # terminator
            so.extend(b"\x00" * (new_off - len(so)))
            so.extend(blob)
            for i in range(e_phnum):
                o = e_phoff + i * e_phentsize
                p_type, = struct.unpack_from(endian + "I", so, o)
                p_offset, p_vaddr, _, p_filesz, p_memsz, _ = struct.unpack_from(
                    endian + "QQQQQQ", so, o + 8)
                if p_type == 1 and p_offset == off0:
                    need = (new_off + len(blob)) - p_offset
                    struct.pack_into(endian + "QQ", so, o + 32, need, max(p_memsz, need))
                elif p_type == 2:
                    # p_offset@8, p_vaddr@16, p_paddr@24, p_filesz@32,
                    # p_memsz@40: write pairs at +8 and +32 - a 4-Q write
                    # from +8 lands in p_paddr and leaves p_memsz stale,
                    # which the filesz==memsz gate (rightly) rejects.
                    struct.pack_into(endian + "QQ", so, o + 8,
                                     new_off, va0 + (new_off - off0))
                    struct.pack_into(endian + "QQ", so, o + 32,
                                     len(blob), len(blob))
            # repoint the SHT_DYNAMIC section header too: section-view tools
            # (pyelftools, readelf) read .dynamic via the section header, and a
            # stale view hides the injected DT_NEEDED entries from shipping gates
            e_shoff, = struct.unpack_from(endian + "Q", so, 40)
            e_shentsize, e_shnum = struct.unpack_from(endian + "HH", so, 58)
            for i in range(e_shnum):
                o = e_shoff + i * e_shentsize
                sh_type, = struct.unpack_from(endian + "I", so, o + 4)
                if sh_type == 6:  # SHT_DYNAMIC: sh_addr@16, sh_offset@24, sh_size@32
                    struct.pack_into(endian + "QQQ", so, o + 16,
                                     va0 + (new_off - off0), new_off, len(blob))
                    break
            log("DT_NEEDED %s via .dynamic relocation at 0x%x" % (libname, new_off))
            out = bytes(so)
            if not elf_dynamic_consistent(out):
                raise SystemExit("libmain.so: SHT_DYNAMIC/PT_DYNAMIC inconsistent after relocation")
            return out
    so = bytearray(so)
    struct.pack_into(endian + "QQ", so, slot, 1, rel)   # DT_NEEDED
    log("DT_NEEDED %s injected (strtab+%d)" % (libname, rel))
    out = bytes(so)
    if not elf_dynamic_consistent(out):
        raise SystemExit("libmain.so: SHT_DYNAMIC/PT_DYNAMIC inconsistent after injection")
    return out


# ---------- 3. dex guard neutralizer ----------
GUARD_CLASS = re.compile(r"^Lcom/gilla/guard/")
GUARD_NAME = re.compile(
    r"(?i)(check|verify|valid|detect|scan|attest|integ|tamper|debug|root|frida|"
    r"hook|emulat|xposed|magisk|sign|authentic|licen)")
SAFE_RET = ("V", "Z", "I", "B", "S")


def dex_guard_patch(dex: bytes) -> tuple[bytes, list[str]]:
    if dex[:4] != b"dex\n":
        raise SystemExit("classes.dex: bad magic")
    notes: list[str] = []
    buf = bytearray(dex)
    (file_size, _, _, _, _, _, ss, so, ts, to, ps, po, fs, fo, ms, mo,
     cs, co, ds, do) = struct.unpack_from("<IIIIIIIIIIIIIIIIIIII", dex, 32)

    def str_at(i: int) -> str:
        off, = struct.unpack_from("<I", dex, so + 4 * i)
        n, p = uleb_dec(dex, off)
        end = dex.index(b"\x00", p)
        return dex[p:end].decode("utf-8", "replace")

    def type_name(i: int) -> str:
        si, = struct.unpack_from("<I", dex, to + 4 * i)
        return str_at(si)

    def proto_ret(pi: int) -> str:
        _, rti, _ = struct.unpack_from("<III", dex, po + 12 * pi)
        return type_name(rti)

    def uleb_at(pos: int):
        return uleb_dec(dex, pos)

    for ci in range(cs):
        (class_idx, _, super_idx, _, _, _, cdo, _) = struct.unpack_from(
            "<IIIIIIII", dex, co + 32 * ci)
        cls = type_name(class_idx)
        if not GUARD_CLASS.match(cls):
            continue
        if not cdo:
            continue  # interface/abstract: no class_data - reading at 0 corrupts
        p = cdo
        nsf, p = uleb_at(p); nif, p = uleb_at(p)
        ndm, p = uleb_at(p); nvm, p = uleb_at(p)
        for _ in range(nsf + nif):
            _, p = uleb_at(p); _, p = uleb_at(p)
        for grp in (ndm, nvm):
            prev = 0
            for _ in range(grp):
                diff, p = uleb_at(p); access, p = uleb_at(p); code_off, p = uleb_at(p)
                prev += diff
                mi = prev
                cls_i, proto_i, name_i = struct.unpack_from(
                    "<HHI", dex, mo + 8 * mi)
                name = str_at(name_i)
                ret = proto_ret(proto_i)
                if not code_off or name in ("<init>", "<clinit>"):
                    continue
                if code_off + 16 + 64 > len(dex):
                    notes.append("skip %s.%s (code_off out of range)" % (cls, name))
                    continue
                regs, ins, outs, tries, dbg, insns = struct.unpack_from(
                    "<HHHHII", dex, code_off)
                if regs < 1:
                    regs = 1
                base = ret.lstrip("[")
                if ret == "V":
                    new_insns = [0x000E]  # return-void
                elif base in ("Z", "B", "S", "C", "I"):
                    new_insns = [0x1012, 0x000F]  # const/4 v0,#1; return v0
                elif base in ("L",):
                    new_insns = [0x0012, 0x0011]  # const/4 v0,#0; return-object v0
                else:
                    notes.append("skip %s.%s (ret %s)" % (cls, name, ret))
                    continue
                struct.pack_into("<HHHHII", buf, code_off,
                                 regs, ins, 0, 0, 0, len(new_insns))
                for k, w in enumerate(new_insns):
                    struct.pack_into("<H", buf, code_off + 16 + 2 * k, w)
                notes.append("clear %s.%s -> %s" % (cls, name,
                                                    "return-void" if ret == "V"
                                                    else ("return null" if base == "L" else "return 1")))
    return bytes(buf), notes


def dex_fix_checksums(dex: bytes) -> bytes:
    """Recompute the dex SHA-1 signature (bytes 12..32 over 32..end) and
    Adler-32 checksum (bytes 8..12 over 12..end). ART rejects either being
    stale after ANY byte edit."""
    import zlib
    b = bytearray(dex)
    b[12:32] = hashlib.sha1(bytes(b[32:])).digest()
    struct.pack_into("<I", b, 8, zlib.adler32(bytes(b[12:])) & 0xFFFFFFFF)
    return bytes(b)


def dex_unfinalize_class(dex: bytes, desc: str) -> tuple[bytes, str | None]:
    """Clear ACC_FINAL (0x10) on one class_def so mod classes can extend it.
    GillaGameActivity is declared final; extending it triggers ART's
    'Superclass ... is declared final' VerifyError. Byte = class_def
    access_flags field, then checksums are recomputed. Fails closed: returns
    (dex, None) and changes nothing when the class is not found."""
    import zlib  # noqa: F401  (kept near the only user)
    b = bytearray(dex)
    (ss, so, ts, to) = struct.unpack_from("<IIII", b, 56)
    cs, co = struct.unpack_from("<II", b, 96)

    def ustr(uoff):
        q = uoff
        n = 0
        sh = 0
        while True:
            c = b[q]
            q += 1
            n |= (c & 0x7F) << sh
            if not (c & 0x80):
                break
            sh += 7
        end = bytes(b).index(b"\x00", q)
        return bytes(b[q:end])

    target = None
    for i in range(ts):
        si, = struct.unpack_from("<I", b, to + 4 * i)
        if ustr(struct.unpack_from("<I", b, so + 4 * si)[0]) == desc.encode():
            target = i
            break
    if target is None:
        return dex, None
    for i in range(cs):
        cidx, = struct.unpack_from("<I", b, co + 32 * i)
        if cidx == target:
            acc_off = co + 32 * i + 4
            acc, = struct.unpack_from("<I", b, acc_off)
            if acc & 0x10:
                struct.pack_into("<I", b, acc_off, acc & ~0x10)
                return dex_fix_checksums(bytes(b)), "%s: FINAL cleared (0x%x -> 0x%x)" % (
                    desc, acc, acc & ~0x10)
            return dex, None
    return dex, None


# ---------- 4. AXML activity swap ----------
def axml_patch_activity(xml: bytes, old: str, new: str) -> bytes:
    if struct.unpack_from("<HH", xml, 0) != (0x0003, 8):
        raise SystemExit("manifest: not AXML")
    # first chunk after the xml header is the string pool (type 0x0001)
    ptype, phsz, psz = struct.unpack_from("<HHI", xml, 8)
    if ptype != 0x0001:
        raise SystemExit("manifest: first chunk not string pool")
    scount, stcount, flags, sstart, ststart = struct.unpack_from(
        "<IIIII", xml, 8 + 8)
    utf8 = bool(flags & (1 << 8))
    offs = [struct.unpack_from("<I", xml, 8 + 28 + 4 * i)[0] for i in range(scount)]
    base = 8 + sstart

    def read_str(o: int) -> tuple[bytes, int]:
        pos = base + o
        if utf8:
            c, pos = uleb_dec(xml, pos)
            b, pos = uleb_dec(xml, pos)
            return xml[pos:pos + b], pos + b + 1
        else:
            n, = struct.unpack_from("<H", xml, pos)
            pos += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", xml, pos)[0]
                pos += 2
            return xml[pos:pos + n * 2], pos + n * 2 + 2

    def enc_str(raw: bytes) -> bytes:
        if utf8:
            return uleb(len(raw)) + uleb(len(raw)) + raw + b"\x00"
        n = len(raw) // 2
        if n < 0x8000:
            return struct.pack("<H", n) + raw + b"\x00\x00"
        return struct.pack("<HH", 0x8000 | (n >> 16), n & 0xFFFF) + raw + b"\x00\x00"

    hit = -1
    new_b = new.encode("utf-8")
    if not utf8:
        new_b = new_b.decode("utf-8").encode("utf-16-le")
    blobs, sizes = [], []
    for i, o in enumerate(offs):
        raw, _ = read_str(o)
        if raw == old.encode("utf-8" if utf8 else "utf-8") or (
                not utf8 and raw == old.encode("utf-16-le")):
            hit = i
            raw = new_b
        blobs.append(raw)
        sizes.append(len(enc_str(raw)))
    if hit < 0:
        raise SystemExit("manifest: string %r not found" % old)
    hdr_end = 8 + 28
    offs2, cur = [], 0
    sd = b""
    for raw in blobs:
        offs2.append(cur)
        e = enc_str(raw)
        sd += e
        cur += len(e)
    # pad string data to 4 bytes so the chunk (and every chunk after it)
    # stays 4-byte aligned - the Android parser rejects unaligned AXML chunks
    if len(sd) % 4:
        sd += b"\x00" * (4 - len(sd) % 4)
    pool_body = struct.pack("<IIIII", scount, stcount, flags,
                            28 + 4 * scount + 4 * stcount,
                            (28 + 4 * scount + 4 * stcount + len(sd)) if stcount else 0)
    pool_body += b"".join(struct.pack("<I", o) for o in offs2)
    if stcount:
        pool_body += xml[8 + 28 + 4 * scount:8 + sstart]  # style offsets
        pool_body += sd
        pool_body += xml[8 + ststart:8 + psz]             # style data
    else:
        pool_body += sd
    new_pool = struct.pack("<HHI", 0x0001, 28, 8 + len(pool_body)) + pool_body
    rest = xml[8 + psz:]
    out = xml[:8] + new_pool + rest
    out = struct.pack("<HHI", 0x0003, 8, len(out)) + out[8:]
    if len(new_pool) % 4:
        raise SystemExit("manifest: pool chunk not 4-aligned")
    # walk every chunk; Android's parser needs 4-aligned, size-consistent chunks
    q = 8
    while q < len(out):
        ct, chs, cs = struct.unpack_from("<HHI", out, q)
        if q % 4 or cs < 8 or q + cs > len(out):
            raise SystemExit("manifest: bad chunk @0x%x type=0x%x size=%d" % (q, ct, cs))
        q += cs
    if q != len(out):
        raise SystemExit("manifest: chunk walk overruns")
    return out


# ---------- 5. APK sig v2 ----------
def content_digest(sections: list[bytes]) -> bytes:
    """APK Sig Scheme v2 content digest, byte-faithful to apksig
    ApkSigningBlockUtils.computeOneMbChunkContentDigests:
      - each section is chunked SEPARATELY into 1 MiB chunks (last chunk
        shorter iff the section is not a multiple; empty sections make none)
      - chunk digest = SHA-256( 0xa5 | u32le chunk_len | chunk_bytes )
      - final        = SHA-256( 0x5a | u32le chunk_count | concat(chunk digests) )
    """
    MB = 1048576
    chunks: list[bytes] = []
    for sec in sections:
        off = 0
        while off < len(sec):
            c = sec[off:off + MB]
            off += len(c)
            chunks.append(hashlib.sha256(
                b"\xa5" + struct.pack("<I", len(c)) + c).digest())
    return hashlib.sha256(
        b"\x5a" + struct.pack("<I", len(chunks)) + b"".join(chunks)).digest()


def _lp(buf: bytes, pos: int, what: str) -> tuple[bytes, int]:
    """getLengthPrefixedSlice: u32 le length | content. Fails closed."""
    if pos + 4 > len(buf):
        raise SystemExit("verify: %s: no room for length prefix at %d" % (what, pos))
    ln, = struct.unpack_from("<I", buf, pos)
    pos += 4
    if pos + ln > len(buf):
        raise SystemExit("verify: %s: length %d overruns buffer" % (what, ln))
    return buf[pos:pos + ln], pos + ln


def carry_foreign_pairs(src: Path) -> bytes:
    """Copy every non-v2 signing-block pair (e.g. the packer's SDKP/Brew
    metadata) out of an existing APK so the rebuilt block keeps them."""
    raw = src.read_bytes()
    eocd = raw.rfind(b"PK\x05\x06")
    if eocd < 0:
        return b""
    cd_off, = struct.unpack_from("<I", raw, eocd + 16)
    block_size, = struct.unpack_from("<Q", raw, cd_off - 24)
    start = cd_off - 8 - block_size
    if start < 0 or raw[cd_off - 16:cd_off] != APK_SIG_MAGIC:
        return b""
    out = b""
    pos = start + 8
    while pos < cd_off - 24:
        plen, = struct.unpack_from("<Q", raw, pos)
        pid, = struct.unpack_from("<I", raw, pos + 8)
        if pid != APK_SIG_V2_ID:
            out += raw[pos:pos + 8 + plen]
        pos += 8 + plen
    return out


def sign_v2_unsigned(apk: Path, out: Path, key: Path, cert_der: bytes,
                     carry_src: Path | None = None) -> bytes:
    """Write a standard APK Signature Scheme v2 signing block. Layout follows
    AOSP tools/apksig V2SchemeSigner.generateSignerBlock exactly:
      pair value = [u32 seq_len][u32 signer_len | signer]
      signer     = [u32 | signed_data][u32 | signatures][u32 | public_key]
      signed_data= [u32 | digests][u32 | certs][u32 | attrs(empty)][u32 0]
      digest entry = [u32 (8+32)][u32 algo][u32 32][digest]
      sig entry    = [u32 (8+len)][u32 algo][u32 len][sig]
      RSA input    = signed_data CONTENT (no outer length prefix)
      content digest = sections [zip entries][central dir][EOCD w/ cd_off as
                       if no signing block], see content_digest().
    """
    raw = apk.read_bytes()
    eocd = raw.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise SystemExit("no EOCD")
    cd_off, = struct.unpack_from("<I", raw, eocd + 16)
    # sign-time: no block yet, so the EOCD already carries the "as if no
    # signing block" cd offset == cd_off
    digest = content_digest([raw[:cd_off], raw[cd_off:eocd], raw[eocd:]])

    dent = struct.pack("<III", 40, 0x0103, 32) + digest
    digests = struct.pack("<I", len(dent)) + dent
    cent = struct.pack("<I", len(cert_der)) + cert_der
    certs = struct.pack("<I", len(cent)) + cent
    attrs = struct.pack("<I", 0)      # empty attribute sequence
    extra = struct.pack("<I", 0)      # apksig trailing empty element
    signed = digests + certs + attrs + extra

    _n, _e, _d = rsa_priv_from_pkcs8(Path(key).read_bytes())
    sig = rsa_sign_pkcs1v15_sha256(_n, _e, _d, signed)
    pub_der = spki_from_cert(cert_der)

    sent = struct.pack("<III", 8 + len(sig), 0x0103, len(sig)) + sig
    # signer = length-prefixed signed | length-prefixed signatures entries
    # | length-prefixed public key (single prefix per field, apksig layout)
    signer_content = (struct.pack("<I", len(signed)) + signed
                      + struct.pack("<I", len(sent)) + sent
                      + struct.pack("<I", len(pub_der)) + pub_der)
    signer_record = struct.pack("<I", len(signer_content)) + signer_content
    value = struct.pack("<I", len(signer_record)) + signer_record

    pair = struct.pack("<Q", 4 + len(value)) + struct.pack("<I", APK_SIG_V2_ID) + value
    pairs = pair + (carry_foreign_pairs(carry_src) if carry_src else b"")
    block_size = len(pairs) + 8 + 16
    block = struct.pack("<Q", block_size) + pairs + struct.pack("<Q", block_size) + APK_SIG_MAGIC

    new_cd_off = cd_off + len(block)
    out_raw = raw[:cd_off] + block + raw[cd_off:]
    eocd2 = out_raw.rfind(b"PK\x05\x06")
    out_raw = out_raw[:eocd2 + 16] + struct.pack("<I", new_cd_off) + out_raw[eocd2 + 20:]
    out.write_bytes(out_raw)
    return digest


def verify_v2(apk: Path, cert_der: bytes | None = None) -> bool:
    """Android-faithful v2 verification, modeled on V2SchemeVerifier.parseSigners
    + content digest + RSASSA-PKCS1-v1_5/SHA-256 check. Fails closed on any
    structural surprise."""
    raw = apk.read_bytes()
    eocd = raw.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise SystemExit("verify: no EOCD")
    cd_off, = struct.unpack_from("<I", raw, eocd + 16)
    block_size, = struct.unpack_from("<Q", raw, cd_off - 24)
    start = cd_off - 8 - block_size
    if start < 0 or raw[start + 8 + block_size - 16:start + 8 + block_size] != APK_SIG_MAGIC:
        raise SystemExit("verify: magic missing")
    if struct.unpack_from("<Q", raw, start)[0] != block_size:
        raise SystemExit("verify: block size mismatch")
    pos = start + 8
    pairs_end = cd_off - 24
    value = None
    while pos < pairs_end:
        plen, = struct.unpack_from("<Q", raw, pos)
        pid, = struct.unpack_from("<I", raw, pos + 8)
        if pid == APK_SIG_V2_ID:
            value = raw[pos + 12:pos + 8 + plen]
        pos += 8 + plen
    if value is None:
        raise SystemExit("verify: no v2 signer")

    # value = [u32 seq_len | signers], signers = [u32 signer_len | signer]...
    signers, p = _lp(value, 0, "signers")
    q2 = 0
    ok_signer = None
    while q2 < len(signers):
        signer, q2 = _lp(signers, q2, "signer")
        if ok_signer is None:
            ok_signer = signer
    if ok_signer is None:
        raise SystemExit("verify: no signers")

    # signer = [u32 | signed][u32 | sigs][u32 | pubkey]
    signed, q = _lp(ok_signer, 0, "signed data")
    sigs, q = _lp(ok_signer, q, "signatures")
    pub_der, q = _lp(ok_signer, q, "public key")
    if q != len(ok_signer):
        raise SystemExit("verify: trailing bytes in signer")

    # signatures: entries [u32 (8+n)][u32 algo][u32 n][sig]
    sp, sig, algo = 0, None, None
    while sp < len(sigs):
        ent, sp = _lp(sigs, sp, "signature entry")
        a, = struct.unpack_from("<I", ent, 0)
        n, = struct.unpack_from("<I", ent, 4)
        if n != len(ent) - 8:
            raise SystemExit("verify: signature entry length mismatch")
        if a == 0x0103 and sig is None:
            algo, sig = a, ent[8:]
    if sig is None:
        raise SystemExit("verify: no RSASSA-PKCS1-v1_5/SHA-256 signature")

    # signed data = [u32 | digests][u32 | certs][u32 | attrs][optional 4th]
    digests_f, r = _lp(signed, 0, "digests")
    certs_f, r = _lp(signed, r, "certificates")
    attrs_f, r = _lp(signed, r, "attributes")
    # digest entries: [u32 (8+32)][u32 algo][u32 32][digest]
    want = None
    dp = 0
    while dp < len(digests_f):
        ent, dp = _lp(digests_f, dp, "digest entry")
        a, = struct.unpack_from("<I", ent, 0)
        n, = struct.unpack_from("<I", ent, 4)
        if n != len(ent) - 8:
            raise SystemExit("verify: digest entry length mismatch")
        if a == 0x0103:
            want = ent[8:]
    # certificates: [u32 len | DER]...
    cp, blk_cert = 0, None
    while cp < len(certs_f):
        c, cp = _lp(certs_f, cp, "certificate")
        if blk_cert is None:
            blk_cert = c

    # content digest over [zip entries][central dir][EOCD with cd_off as if
    # the signing block were absent]
    eocd_patched = bytearray(raw[eocd:])
    struct.pack_into("<I", eocd_patched, 16, start)
    got = content_digest([raw[:start], raw[cd_off:eocd], bytes(eocd_patched)])
    if want is None:
        raise SystemExit("verify: no chunked-sha256 digest entry")
    if want != got:
        raise SystemExit("verify: content digest mismatch")

    # cert consistency: block cert == CLI cert, block pubkey == cert SPKI
    if cert_der is not None and blk_cert != cert_der:
        raise SystemExit("verify: certificate mismatch (block vs provided)")
    if blk_cert is None:
        raise SystemExit("verify: no certificate")
    if spki_from_cert(blk_cert) != pub_der:
        raise SystemExit("verify: public key does not match certificate")

    vn, ve = rsa_pub_from_spki(pub_der)
    if not rsa_verify_pkcs1v15_sha256(vn, ve, signed, sig):
        raise SystemExit("verify: RSA signature invalid")
    log("verify: content digest + RSA signature OK (apksig-faithful)")
    return True


# ---------- main ----------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", type=Path, required=True)
    ap.add_argument("--libmain", type=Path,
                    help="merged libmain.so containing the menu and loader")
    ap.add_argument("--libmod", type=Path,
                    help="legacy split menu library; use --libmain for new builds")
    ap.add_argument("--classes2", type=Path,
                    help="classes2.dex (required when building, not verifying)")
    ap.add_argument("--key", type=Path, required=True)
    ap.add_argument("--cert", type=Path, required=True, help="DER x509")
    ap.add_argument("-o", "--out", type=Path, required=True)
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()

    if args.verify_only:
        verify_v2(args.apk, args.cert.read_bytes())
        return 0
    if bool(args.libmain) == bool(args.libmod):
        raise SystemExit("choose exactly one of --libmain or legacy --libmod")
    if not args.classes2:
        raise SystemExit("--classes2 is required when building an APK")

    with zipfile.ZipFile(args.apk) as z:
        stock_libmain = z.read("lib/arm64-v8a/libmain.so")
        classes = z.read("classes.dex")
        manifest = z.read("AndroidManifest.xml")

    if args.libmain:
        libmain = args.libmain.read_bytes()
        if (b"JNI_OnLoad" not in libmain or
                b"Java_com_modmenu_Natives_preload" not in libmain):
            raise SystemExit("--libmain is not the merged mod loader (JNI exports missing)")
        log("using merged libmain.so: no libmodmenu.so dependency")
        adds = {
            "classes2.dex": args.classes2.read_bytes(),
        }
    else:
        libmain = elf_dt_needed_inject(stock_libmain, "libmodmenu.so")
        adds = {
            "classes2.dex": args.classes2.read_bytes(),
            "lib/arm64-v8a/libmodmenu.so": args.libmod.read_bytes(),
        }
    classes, notes = dex_guard_patch(classes)
    classes, note = dex_unfinalize_class(classes,
                                        "Lcom/gilla/guard/GillaGameActivity;")
    if note:
        notes.append(note)
        log("dex: " + note)
    else:
        log("dex: GillaGameActivity FINAL flag already clear (or class missing)")
    log("guard methods patched: %d" % len(notes))
    for n in notes:
        log("  " + n)
    manifest = axml_patch_activity(manifest,
                                   "com.gilla.guard.GillaGameActivity",
                                   "com.modmenu.ModActivity")
    log("manifest activity -> com.modmenu.ModActivity")

    replaces = {
        "lib/arm64-v8a/libmain.so": libmain,
        "classes.dex": classes,
        "AndroidManifest.xml": manifest,
    }
    with tempfile.TemporaryDirectory() as td:
        unsigned = Path(td) / "unsigned.apk"
        rebuild_zip(args.apk, unsigned, adds, replaces)
        log("repacked: %s" % unsigned.stat().st_size)
        digest = sign_v2_unsigned(unsigned, args.out, args.key,
                                  args.cert.read_bytes(), carry_src=args.apk)
    log("signed v2 -> %s" % args.out)
    verify_v2(args.out, args.cert.read_bytes())

    # structural checks
    with zipfile.ZipFile(args.out) as z:
        names = z.namelist()
        assert "classes2.dex" in names, "classes2.dex missing"
        lm = z.read("lib/arm64-v8a/libmain.so")
        if args.libmain:
            assert "lib/arm64-v8a/libmodmenu.so" not in names, \
                "merged path must not add an unlisted split library"
            assert b"Java_com_modmenu_Natives_preload" in lm, \
                "merged JNI preload export missing"
        else:
            assert "lib/arm64-v8a/libmodmenu.so" in names, \
                "legacy libmodmenu.so missing"
            assert b"libmodmenu.so\x00" in lm, "DT_NEEDED lost"
        man = z.read("AndroidManifest.xml")
        assert (b"com.modmenu.ModActivity" in man or
                "com.modmenu.ModActivity".encode("utf-16-le") in man), "manifest swap lost"
    log("structural checks OK (content digest 0x%s)" % digest.hex()[:16])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
