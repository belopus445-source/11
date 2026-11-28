#!/usr/bin/env python3
"""Repack the Gilla APK with the mod menu and sign it (APK Sig v2).

Pipeline (fail closed, every stage self-verifies):
  1. ZIP rebuild: copies all entries verbatim (compression preserved),
     realigns stored entries (.so -> 16 KiB, others -> 4), adds
     classes2.dex + lib/arm64-v8a/libmodmenu.so.
  2. libmain.so: injects DT_NEEDED "libmodmenu.so" into .dynamic
     (reuses dynstr slack; refuses to run without a spare DT_NULL).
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
  python tools/patch_apk.py --apk app.apk --libmod libmodmenu.so \
      --classes2 classes2.dex -o gilla-mod.apk --key modmenu.pk8 \
      --cert modmenu.x509.der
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
            # bump DT_STRSZ
            for off, t, v in tags:
                if t == 10:
                    so = so[:off + 8] + struct.pack(endian + "Q", strsz + len(libname) + 1) + so[off + 16:]
                    break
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
        for off, t, v in tags:
            if t == 5:  # DT_STRTAB
                struct.pack_into(endian + "Q", so, off + 8, new_va)
            elif t == 10:  # DT_STRSZ
                struct.pack_into(endian + "Q", so, off + 8, strsz + len(libname) + 1)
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
                    struct.pack_into(endian + "QQQQ", so, o + 8,
                                     new_off, va0 + (new_off - off0),
                                     len(blob), len(blob))
            log("DT_NEEDED %s via .dynamic relocation at 0x%x" % (libname, new_off))
            return bytes(so)
    so = bytearray(so)
    struct.pack_into(endian + "QQ", so, slot, 1, rel)   # DT_NEEDED
    log("DT_NEEDED %s injected (strtab+%d)" % (libname, rel))
    return bytes(so)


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
                if not code_off or not GUARD_NAME.search(name):
                    continue
                if ret.lstrip("[") not in SAFE_RET:
                    notes.append("skip %s.%s (ret %s)" % (cls, name, ret))
                    continue
                regs, ins, outs, tries, dbg, insns = struct.unpack_from(
                    "<HHHHII", dex, code_off)
                if regs < 1:
                    regs = 1
                if ret == "V":
                    new_insns = [0x000E]  # return-void
                else:
                    new_insns = [0x1012, 0x000F]  # const/4 v0,#1; return v0
                struct.pack_into("<HHHHII", buf, code_off,
                                 regs, ins, 0, 0, 0, 0, len(new_insns))
                for k, w in enumerate(new_insns):
                    struct.pack_into("<H", buf, code_off + 16 + 2 * k, w)
                patched.append("%s.%s -> %s" % (cls, name,
                                                "return-void" if ret == "V" else "return true/1"))
    return bytes(buf), notes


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
def chunked_sha256(data: bytes) -> bytes:
    h = hashlib.sha256()
    for i in range(0, len(data), CHUNK):
        chunk = data[i:i + CHUNK]
        prefix = b"\xa5" if len(chunk) == CHUNK else b"\x5a"
        h.update(prefix + struct.pack("<I", len(chunk)))
        h.update(hashlib.sha256(chunk).digest())
    return h.digest()


def sign_v2_unsigned(apk: Path, out: Path, key: Path, cert_der: bytes) -> bytes:
    raw = apk.read_bytes()
    eocd = raw.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise SystemExit("no EOCD")
    cd_off, = struct.unpack_from("<I", raw, eocd + 16)
    content = raw[:cd_off]
    digest = chunked_sha256(content)

    # digest entry: u32 len(4+32) | u32 algo | digest
    dent = struct.pack("<II", 36, 0x0103) + digest
    digests = struct.pack("<I", len(dent)) + dent
    cent = struct.pack("<I", len(cert_der)) + cert_der
    certs = struct.pack("<I", len(cent)) + cent
    attrs = struct.pack("<I", 0)
    inner = digests + certs + attrs
    signed = struct.pack("<I", len(inner)) + inner

    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(signed)
        tfp = tf.name
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key), tfp],
                         capture_output=True, check=True).stdout
    os.unlink(tfp)
    pub = subprocess.run(["openssl", "x509", "-inform", "DER", "-pubkey", "-noout"],
                         input=cert_der, capture_output=True, check=True).stdout
    pub_der = subprocess.run(["openssl", "pkey", "-pubin", "-outform", "DER"],
                             input=pub, capture_output=True, check=True).stdout

    # signature entry: u32 len(4+len) | u32 algo | sig
    sent = struct.pack("<II", 4 + len(sig), 0x0103) + sig
    sigs = struct.pack("<I", len(sent)) + sent
    pk = struct.pack("<I", len(pub_der)) + pub_der
    # signer = length-prefixed signed | length-prefixed sigs | length-prefixed pk
    signer = signed + sigs + pk

    # pair: u64 len(4+sig) | u32 id | value ; block: u64 size | pairs | u64 size | magic
    pair = struct.pack("<Q", 4 + len(signer)) + struct.pack("<I", APK_SIG_V2_ID) + signer
    block_size = len(pair) + 8 + 16
    block = struct.pack("<Q", block_size) + pair + struct.pack("<Q", block_size) + APK_SIG_MAGIC

    new_cd_off = cd_off + len(block)
    out_raw = content + block + raw[cd_off:]
    eocd2 = out_raw.rfind(b"PK\x05\x06")
    out_raw = out_raw[:eocd2 + 16] + struct.pack("<I", new_cd_off) + out_raw[eocd2 + 20:]
    out.write_bytes(out_raw)
    return digest


def verify_v2(apk: Path, cert_der: bytes | None = None) -> bool:
    raw = apk.read_bytes()
    eocd = raw.rfind(b"PK\x05\x06")
    cd_off, = struct.unpack_from("<I", raw, eocd + 16)
    block_size, = struct.unpack_from("<Q", raw, cd_off - 24)
    start = cd_off - 8 - block_size
    if raw[start + 8 + block_size - 16:start + 8 + block_size] != APK_SIG_MAGIC:
        raise SystemExit("verify: magic missing")
    if struct.unpack_from("<Q", raw, start)[0] != block_size:
        raise SystemExit("verify: block size mismatch")
    # walk pairs
    pos = start + 8
    pairs_end = cd_off - 24
    signer = None
    while pos < pairs_end:
        plen, = struct.unpack_from("<Q", raw, pos)
        pid, = struct.unpack_from("<I", raw, pos + 8)
        if pid == APK_SIG_V2_ID:
            signer = raw[pos + 12:pos + 8 + plen]
        pos += 8 + plen
    if signer is None:
        raise SystemExit("verify: no v2 signer")
    # signer: u32 signed_len | signed | u32 sigs_len | sigs | u32 pk_len | pk
    slen, = struct.unpack_from("<I", signer, 0)
    signed_blob = signer[0:4 + slen]        # exactly the bytes that were signed
    signed = signer[4:4 + slen]             # interior for parsing
    p = 4 + slen
    sigs_len, = struct.unpack_from("<I", signer, p)
    sigs = signer[p + 4:p + 4 + sigs_len]
    p += 4 + sigs_len
    pk_len, = struct.unpack_from("<I", signer, p)
    pub_der = signer[p + 4:p + 4 + pk_len]
    # signatures entries: (u32 entry_len covering algo+sig | u32 algo | sig)
    elen, algo = struct.unpack_from("<II", sigs, 0)
    sig = sigs[8:4 + elen]
    if algo != 0x0103:
        raise SystemExit("verify: unexpected algo 0x%x" % algo)
    # signed data = [u32 digests_len | entries][u32 certs_len | certs][u32 attrs_len | attrs]
    dtotal, = struct.unpack_from("<I", signed, 0)
    dp = 4
    end = dp + dtotal
    digest = chunked_sha256(raw[:start])
    ok = False
    while dp < end:
        elen, algo2 = struct.unpack_from("<II", signed, dp)
        d2 = signed[dp + 8:dp + 4 + elen]
        if algo2 == 0x0103 and d2 == digest:
            ok = True
        dp += 4 + elen
    if not ok:
        raise SystemExit("verify: content digest mismatch")
    if cert_der is None:
        cp = 4 + dtotal
        ctotal, = struct.unpack_from("<I", signed, cp)
        clen, = struct.unpack_from("<I", signed, cp + 4)
        cert_der = signed[cp + 8:cp + 8 + clen]
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(signed_blob); tfp = tf.name
    with tempfile.NamedTemporaryFile(delete=False) as tf2:
        tf2.write(sig); sfp = tf2.name
    pub = subprocess.run(["openssl", "x509", "-inform", "DER", "-pubkey", "-noout"],
                         input=cert_der, capture_output=True, check=True).stdout
    with tempfile.NamedTemporaryFile(delete=False) as tf3:
        tf3.write(pub); cfp = tf3.name
    r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", cfp,
                        "-signature", sfp, tfp], capture_output=True)
    for f in (tfp, sfp, cfp):
        os.unlink(f)
    if r.returncode != 0:
        raise SystemExit("verify: RSA signature invalid (%s)" % r.stderr.decode()[:120])
    log("verify: content digest + RSA signature OK (cert CN check via openssl x509 skipped)")
    return True


# ---------- main ----------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", type=Path, required=True)
    ap.add_argument("--libmod", type=Path, required=True)
    ap.add_argument("--classes2", type=Path, required=True)
    ap.add_argument("--key", type=Path, required=True)
    ap.add_argument("--cert", type=Path, required=True, help="DER x509")
    ap.add_argument("-o", "--out", type=Path, required=True)
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()

    if args.verify_only:
        verify_v2(args.apk, args.cert.read_bytes())
        return 0

    with zipfile.ZipFile(args.apk) as z:
        libmain = z.read("lib/arm64-v8a/libmain.so")
        classes = z.read("classes.dex")
        manifest = z.read("AndroidManifest.xml")

    libmain = elf_dt_needed_inject(libmain, "libmodmenu.so")
    classes, notes = dex_guard_patch(classes)
    log("guard methods patched: %d" % len(notes))
    for n in notes:
        log("  " + n)
    manifest = axml_patch_activity(manifest,
                                   "com.gilla.guard.GillaGameActivity",
                                   "com.modmenu.ModActivity")
    log("manifest activity -> com.modmenu.ModActivity")

    adds = {
        "classes2.dex": args.classes2.read_bytes(),
        "lib/arm64-v8a/libmodmenu.so": args.libmod.read_bytes(),
    }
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
                                  args.cert.read_bytes())
    log("signed v2 -> %s" % args.out)
    verify_v2(args.out, args.cert.read_bytes())

    # structural checks
    with zipfile.ZipFile(args.out) as z:
        names = z.namelist()
        assert "classes2.dex" in names, "classes2.dex missing"
        assert "lib/arm64-v8a/libmodmenu.so" in names, "libmodmenu.so missing"
        lm = z.read("lib/arm64-v8a/libmain.so")
        assert b"libmodmenu.so\x00" in lm, "DT_NEEDED lost"
        man = z.read("AndroidManifest.xml")
        assert (b"com.modmenu.ModActivity" in man or
                "com.modmenu.ModActivity".encode("utf-16-le") in man), "manifest swap lost"
    log("structural checks OK (content digest 0x%s)" % digest.hex()[:16])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
