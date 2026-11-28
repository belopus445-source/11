#!/usr/bin/env python3
"""Dump Gilla's il2cpp metadata to dump.cs + targets.json (menu wiring).

Reads the decrypted metadata (tools/decrypt_metadata.py output) and
libil2cpp.so. Each blob is one pass over a sampled row grid: the best
(name_column, stride) wins per region, token columns carry 0x0Txxxxxx
metadata tokens. Joins method rows to methodPointers RVAs when the code
registration block is found in .data.rel.ro.

Usage:
    python tools/dump_il2cpp.py out/ --apk app.apk -o dump/

Outputs:
    dump/dump.cs        - one line per named record (Il2CppDumper-ish)
    dump/targets.json   - name -> {table, index, token, rva} wiring map
    dump/tables.json    - table inventory (stride, columns, ranges)
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import re
import struct
import sys
import zipfile
from collections import Counter
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "decrypt_metadata", Path(__file__).parent / "decrypt_metadata.py")
_dm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_dm)

TOKEN_BASES = {
    0x01: "TypeRef", 0x02: "TypeDef", 0x04: "Field", 0x06: "Method",
    0x08: "Parameter", 0x0A: "InterfaceImpl", 0x0B: "MemberRef",
    0x0C: "Constant", 0x0E: "DeclSecurity", 0x0F: "ClassLayout",
    0x10: "FieldLayout", 0x11: "StandAloneSig", 0x14: "Event",
    0x17: "Property", 0x18: "MethodSemantics", 0x19: "MethodImpl",
    0x1A: "ModuleRef", 0x1B: "TypeSpec", 0x1C: "ImplMap",
    0x1D: "FieldRVA", 0x23: "Assembly", 0x27: "AssemblyRef",
    0x2A: "File", 0x2B: "ExportedType", 0x2C: "ManifestResource",
    0x2D: "GenericParam", 0x2E: "MethodSpec", 0x2F: "GenericParamConstraint",
}

STRIDES = [4, 8, 10, 12, 16, 20, 24, 28, 30, 32, 36, 40, 44, 48, 52, 56,
           60, 64, 68, 72, 76, 88, 92, 104, 112, 120]


def build_names(strings: bytes) -> dict[int, str]:
    """Map heap offsets -> identifier-like strings, computed once."""
    out: dict[int, str] = {}
    i = 0
    n = len(strings)
    while i < n:
        e = strings.find(b"\x00", i)
        if e < 0:
            e = n
        if 0 < e - i <= 120:
            s = strings[i:e].decode("ascii", "replace")
            if re.match(r"^[\w.<>]{1,120}$", s):
                out[i] = s
        i = e + 1
    return out


def ident_at(names: dict[int, str], i: int) -> str | None:
    return names.get(i)


def _rows(n: int, cap: int = 2048) -> range:
    if n <= cap:
        return range(n)
    step = max(1, n // cap)
    return range(0, n, step)


def score_table(buf: bytes, stride: int, names: dict[int, str]) -> dict | None:
    """Sampled best name/token columns for a uniform record array."""
    n = len(buf) // stride
    if n == 0:
        return None
    ncols = (stride + 3) // 4  # allow unaligned 4B fields at tail
    name_col, name_sc = None, 0.0
    scores = {}
    for c in range(ncols):
        hits = rows = 0
        for r in _rows(n):
            v = struct.unpack_from("<I", buf, r * stride + c * 4)[0]
            if ident_at(names, v):
                hits += 1
            rows += 1
        scores[c] = hits / rows
        if scores[c] > name_sc:
            name_col, name_sc = c, scores[c]
    tok_col, tok_base, tok_frac = None, None, 0.0
    for c in range(ncols):
        bases = Counter()
        rows = 0
        for r in _rows(n):
            v = struct.unpack_from("<I", buf, r * stride + c * 4)[0]
            b = v >> 24
            if b in TOKEN_BASES:
                bases[b] += 1
            rows += 1
        if bases:
            base, cnt = bases.most_common(1)[0]
            if cnt / rows > 0.8:
                tok_col, tok_base, tok_frac = c, base, cnt / rows
                break
    return {
        "stride": stride, "count": n,
        "name_col": name_col, "name_score": round(name_sc, 3),
        "col_scores": {str(k): round(v, 3) for k, v in scores.items() if v > 0.01},
        "token_col": tok_col, "token_base": tok_base,
        "token_frac": round(tok_frac, 3) if tok_col is not None else None,
    }


def load_regions(apk: Path, dec: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(apk) as z:
        md = z.read(_dm.METADATA_MEMBER)
    regions = {n: (dec / f"sect_{n}.dec").read_bytes() for n in "ABCDEFG"}
    regions["gap2"] = md[0xB01EE0:0xD1B538]
    regions["tail"] = md[0xD1D050:0xEB14FC]
    return regions


def scan_code_registration(so: bytes, hints: list[int]) -> dict | None:
    """(count, methodPointers*) pairs in .data.rel.ro pointing at code."""
    from elftools.elf.elffile import ELFFile
    elf = ELFFile(io.BytesIO(so))
    relro = elf.get_section_by_name(".data.rel.ro") or elf.get_section_by_name(".data")
    exec_ranges = []
    for sname in (".text", "il2cpp", ".init"):
        s = elf.get_section_by_name(sname)
        if s:
            exec_ranges.append((s["sh_addr"], s["sh_addr"] + s["sh_size"]))
    data, base = relro.data(), relro["sh_addr"]

    def v2o(v: int) -> int:
        for seg in elf.iter_segments():
            if seg["p_type"] == "PT_LOAD" and seg["p_vaddr"] <= v < seg["p_vaddr"] + seg["p_filesz"]:
                return v - seg["p_vaddr"] + seg["p_offset"]
        return -1

    def in_exec(v: int) -> bool:
        return any(a <= v < b for a, b in exec_ranges)

    hints = sorted(set(int(h) for h in hints))
    for off in range(0, len(data) - 16, 4):
        count, ptr = struct.unpack_from("<QQ", data, off)
        if not any(abs(count - h) <= 16 for h in hints):
            continue
        po = v2o(ptr)
        n = int(count)
        if po < 0 or po + n * 8 > len(so) or n == 0:
            continue
        step = max(1, n // 64)
        sample = [struct.unpack_from("<Q", so, po + i * 8)[0] for i in range(0, n, step)]
        if sum(1 for v in sample if in_exec(v)) >= len(sample) * 0.9:
            return {"registration_va": base + off, "count": n,
                    "method_pointers_va": ptr, "method_pointers_off": po}
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dec", type=Path)
    ap.add_argument("--apk", type=Path, required=True)
    ap.add_argument("-o", "--out", type=Path, default=Path("dump"))
    args = ap.parse_args()

    strings = (args.dec / "sect_E.dec").read_bytes()
    names = build_names(strings)
    regions = load_regions(args.apk, args.dec)
    args.out.mkdir(parents=True, exist_ok=True)

    tables, targets = [], {}
    for rname, buf in regions.items():
        best = None
        for stride in STRIDES:
            shape = score_table(buf, stride, names)
            if shape and shape["name_score"] > 0.15 and (best is None or shape["name_score"] > best["name_score"]):
                best = shape
        if best is None:
            best = score_table(buf, 4, names) or {"stride": 4, "count": len(buf) // 4}
        best["region"] = rname
        best["bytes"] = len(buf)
        tables.append(best)
        tok = TOKEN_BASES.get(best.get("token_base"), "-") if best.get("token_base") else "-"
        print("table %-4s len=%-9d stride=%-4d count=%-7d name@%-2s %.2f token=%s@%s"
              % (rname, len(buf), best["stride"], best["count"], best.get("name_col"),
                 best.get("name_score", 0), tok, best.get("token_col")))

    # named-record index
    for t in tables:
        if t.get("name_col") is None:
            continue
        buf = regions[t["region"]]
        tok_name = TOKEN_BASES.get(t.get("token_base"), "Table") if t.get("token_base") else "Table"
        for r in range(t["count"]):
            off = r * t["stride"] + t["name_col"] * 4
            if off + 4 > len(buf):
                break
            name = ident_at(names, struct.unpack_from("<I", buf, off)[0])
            if not name:
                continue
            tok = 0
            if t.get("token_col") is not None:
                toff = r * t["stride"] + t["token_col"] * 4
                if toff + 4 <= len(buf):
                    tok = struct.unpack_from("<I", buf, toff)[0]
            targets.setdefault(f"{tok_name}:{name}", []).append({
                "table": tok_name, "index": r, "token": f"0x{tok:08x}",
                "region": t["region"], "region_off": r * t["stride"],
                "stride": t["stride"],
            })

    # method count hint: the region whose token base is Method, else biggest
    hints = [t["count"] for t in tables if t.get("token_base") == 0x06]
    hints += [t["count"] for t in tables if t.get("name_score", 0) > 0.3]
    hints += [t["count"] // k for t in tables if t.get("name_score", 0) > 0.3 for k in (2, 3, 4)]
    reg = None
    try:
        with zipfile.ZipFile(args.apk) as z:
            so = z.read("lib/arm64-v8a/libil2cpp.so")
        reg = scan_code_registration(so, hints)
        print("code registration:", reg)
    except Exception as e:
        print("registration scan:", e, file=sys.stderr)

    # join: if registration found and a Method-tokened table exists, attach RVAs
    if reg and "method_pointers_off" in reg:
        mtable = next((t for t in tables if t.get("token_base") == 0x06), None)
        if mtable:
            with zipfile.ZipFile(args.apk) as z:
                so = z.read("lib/arm64-v8a/libil2cpp.so")
            n = min(mtable["count"], reg["count"])
            for key, ents in targets.items():
                for e in ents:
                    if e["table"] == "Method" and e["index"] < n:
                        rva = struct.unpack_from("<Q", so, reg["method_pointers_off"] + e["index"] * 8)[0]
                        e["rva"] = f"0x{rva:x}"

    (args.out / "tables.json").write_text(json.dumps(tables, indent=2))
    (args.out / "targets.json").write_text(json.dumps(
        {"registration": reg, "targets": targets}, indent=2))
    with open(args.out / "dump.cs", "w") as fh:
        fh.write("// Gilla (com.playgilla.gilla) il2cpp dump\n")
        for key in sorted(targets):
            for e in targets[key]:
                extra = " rva=%s" % e["rva"] if "rva" in e else ""
                fh.write("%-40s idx=%-7d token=%s%s\n" % (key, e["index"], e["token"], extra))
    print(f"wrote {sum(len(v) for v in targets.values())} named records -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
