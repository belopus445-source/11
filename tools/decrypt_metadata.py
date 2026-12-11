#!/usr/bin/env python3
"""Decrypt Gilla's il2cpp global-metadata.dat (com.playgilla.gilla, Unity 6000.5.2f1).

The game ships a protected metadata file: the stock il2cpp header/sanity was
replaced by a custom 0x5b8-byte header, and the header plus seven data
sections are each encrypted with a different seed of the same custom stream
cipher. The cipher lives in MetadataCache::Initialize inside libil2cpp.so
(file offset 0x2df6078), where the runtime decrypts exactly like this tool.

Cipher (per byte, 64-bit state `s`, S-box substitution):
    s    = s ^ (s << 13)
    t    = s ^ (s >> 7)
    s    = t ^ (t << 17)
    mix  = ((s >> 16) & 0xFFFF) ^ ((s >> 8) & 0xFFFFFFFF) ^ (s >> 24) ^ (t & 0xFFFFFFFF)
    out  = data[i] ^ SBOX[mix & 0xFF]

The 256-byte S-box is a fixed permutation stored at libil2cpp.so .rodata
file offset 0x185635b (embedded below). Every state update is mod 2^64.

Inputs : the APK (zip) or the raw global-metadata.dat
Outputs: out/global-metadata.dec   - header (0x5b8) decrypted
         out/sect_<X>.dec          - the seven decrypted data sections
         out/metadata_report.json  - header u32 dump + section inventory

Nothing here is guessed: seeds, section (count, offset, bias) triples and
the header length are lifted 1:1 from the runtime disassembly.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import zipfile
from pathlib import Path

M64 = (1 << 64) - 1

# libil2cpp.so .rodata @ 0x185635b, 256-byte substitution permutation.
SBOX = bytes.fromhex(
    "54e5c08bad9aec6f5769e72c8179be9fa0cb8f2f6ae6e9e219bbffe01f14747c"
    "6c9dc60c5d00624d4a8ae31adccd7f06229182d3c9ab121736a39e6dd80730cc"
    "4b52a270a92e6e4811a1f792f020df83417527a48cb9b87b016876b0aab1289b"
    "4c53ef02943a340e2b551cda497d96eb1d29def41331c51e7ee4d1472a40f10b"
    "355efbfd7790cff610087197a8d9b4edb7c25a454f374e426539f2b6d7afbf32"
    "6388a68e99f956501651ee04841b25157ac4c8f305fc2389602d0fd5d47861e1"
    "24859ca53bfa0d265bba3e64ac21f8595c6658ea09dd678dd2c78673b3388095"
    "cadb180ad6d0445f3cbd9843339372a7fe87f5b26b3de803b5cebcaec13f46c3",
)

# MetadataCache::Initialize stream seeds.
HEADER_LEN = 0x5B8
HEADER_SEED = 0x321A13EB2C481603

# (name, header_count_field, header_offset_field, offset_bias, seed)
# The offset field holds (file_offset - bias); add bias to get the real start.
SECTIONS = [
    ("A", 0x1C8, 0x1D0, +0x1594, 0x4A73B50C89FBC9FE),
    ("B", 0x54C, 0x554, +0x0E44, 0x8B80533498DB7117),
    ("C", 0x2A0, 0x2A8, -0x0BC8, 0xEB8440895BAEAB25),
    ("D", 0x2DC, 0x2E4, -0x1D2C, 0x4725E117EDE2EF3A),
    ("E", 0x5A0, 0x5A8, +0x1948, 0xB5E04259FDC1473E),
    ("F", 0x264, 0x26C, +0x16F0, 0x2A9247D5BD6AEB4F),
    ("G", 0x27C, 0x284, -0x049C, 0x23A902BF85864D86),
]

METADATA_MEMBER = "assets/bin/Data/Managed/Metadata/global-metadata.dat"


def dec_stream(data: bytes, seed: int) -> bytes:
    """Apply the MetadataCache stream cipher (it is symmetric: same call decrypts)."""
    s = seed
    out = bytearray(len(data))
    for i, b in enumerate(data):
        s = (s ^ ((s << 13) & M64)) & M64
        t = (s ^ (s >> 7)) & M64
        s = (t ^ ((t << 17) & M64)) & M64
        mix = (
            ((s >> 16) & 0xFFFF)
            ^ ((s >> 8) & 0xFFFFFFFF)
            ^ (s >> 24)
            ^ (t & 0xFFFFFFFF)
        ) & 0xFFFFFFFF
        out[i] = b ^ SBOX[mix & 0xFF]
    return bytes(out)


def load_metadata(path: Path) -> bytes:
    raw = path.read_bytes()
    if raw[:2] == b"PK":  # an APK
        with zipfile.ZipFile(path) as z:
            return z.read(METADATA_MEMBER)
    return raw


def printable_ratio(buf: bytes) -> float:
    if not buf:
        return 0.0
    sample = buf[:20000]
    return sum(32 <= c < 127 or c in (9, 10, 13) for c in sample) / len(sample)


def top_strings(buf: bytes, n: int = 8) -> list[str]:
    return [m.decode() for m in re.findall(rb"[\x20-\x7e]{8,}", buf[:65536])[:n]]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input", type=Path, help="app.apk or global-metadata.dat")
    ap.add_argument("-o", "--out", type=Path, default=Path("out"), help="output dir")
    args = ap.parse_args()

    blob = load_metadata(args.input)
    if len(blob) < HEADER_LEN:
        print("file too small to be metadata", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)

    hdr = dec_stream(blob[:HEADER_LEN], HEADER_SEED)
    (args.out / "global-metadata.dec").write_bytes(hdr)
    header_u32 = struct.unpack("<%dI" % (HEADER_LEN // 4), hdr)

    report = {
        "file_size": len(blob),
        "header_len": HEADER_LEN,
        "header_u32": [hex(v) for v in header_u32],
        "sections": [],
    }

    print("header decrypted: %d bytes, first u32s: %s"
          % (len(hdr), " ".join(hex(v) for v in header_u32[:8])))

    for name, cnt_f, off_f, bias, seed in SECTIONS:
        length = struct.unpack("<i", hdr[cnt_f:cnt_f + 4])[0]
        start = struct.unpack("<i", hdr[off_f:off_f + 4])[0] + bias
        if not (0 < length and 0 <= start and start + length <= len(blob)):
            print("section %s: BAD range start=0x%x len=%d" % (name, start, length),
                  file=sys.stderr)
            return 1
        sec = dec_stream(blob[start:start + length], seed)
        (args.out / ("sect_%s.dec" % name)).write_bytes(sec)
        entry = {
            "name": name,
            "start": hex(start),
            "length": length,
            "seed": hex(seed),
            "offset_field": hex(off_f),
            "offset_bias": bias,
            "printable_ratio": round(printable_ratio(sec), 3),
            "sample_strings": top_strings(sec),
        }
        report["sections"].append(entry)
        print("sect %s: 0x%08x..0x%08x  %8d B  printable=%.2f  %s"
              % (name, start, start + length, length, entry["printable_ratio"],
                 entry["sample_strings"][:3]))

    (args.out / "metadata_report.json").write_text(json.dumps(report, indent=2))
    print("report -> %s" % (args.out / "metadata_report.json"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
