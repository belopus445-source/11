#!/usr/bin/env python3
"""Generate modmenu/src/wiring.h from the il2cpp dump + libil2cpp.so.

Joins dump/targets.json named rows (method table region F) to the
methodPointers array found in libil2cpp.so .data.rel.ro/.data, emitting
static RVAs. Fails closed: names without a confident pointer mapping are
emitted with rva=0 and the menu shows them UNRESOLVED.

Usage:
  python tools/gen_wiring.py --apk app.apk --targets dump/targets.json \
      --tables dump/tables.json -o modmenu/src/wiring.h
"""
from __future__ import annotations

import argparse
import io
import json
import struct
import sys
import zipfile
from pathlib import Path

# feature list: (name, kind) - kind: V = void(*)(), F = void(*)(float)
# names must exist as F-region rows in dump/targets.json
FEATURES = [
    ("TeleportToSpawn", "V"),
    ("SpawnProp", "V"),
    ("Kill", "V"),
    ("Reset", "V"),
    ("Spawn", "V"),
    ("set_gravity", "F"),
]

# These are only compatibility defaults for old dumps that predate the
# registration record. A current dump carries both values in
# targets.json["registration"] and wins over these defaults.
WIRE_ARRAY_VA = 0x65E0548
WIRE_ARRAY_LEN = 181670


def find_method_pointers(so: bytes, method_rows: int):
    from elftools.elf.elffile import ELFFile
    elf = ELFFile(io.BytesIO(so))
    exec_ranges = []
    for sname in (".text", "il2cpp", ".init"):
        s = elf.get_section_by_name(sname)
        if s:
            exec_ranges.append((s["sh_addr"], s["sh_addr"] + s["sh_size"]))

    def in_exec(v: int) -> bool:
        return any(a <= v < b for a, b in exec_ranges)

    def v2o(v: int) -> int:
        for seg in elf.iter_segments():
            if seg["p_type"] == "PT_LOAD" and seg["p_vaddr"] <= v < seg["p_vaddr"] + seg["p_filesz"]:
                return v - seg["p_vaddr"] + seg["p_offset"]
        return -1

    best = None
    for sname in (".data.rel.ro", ".data"):
        s = elf.get_section_by_name(sname)
        if not s:
            continue
        data, base = s.data(), s["sh_addr"]
        n = len(data) // 8
        run_start, bad = None, 0
        for i in range(n):
            v = struct.unpack_from("<Q", data, i * 8)[0]
            ok = in_exec(v) or v == 0
            if run_start is None:
                if ok:
                    run_start, bad = i, 0
            else:
                if not ok:
                    bad += 1
                    if bad > 40:
                        ln = i - run_start
                        if ln > 3000:
                            cand = (base + run_start * 8, ln)
                            if best is None or abs(ln - method_rows) < abs(best[1] - method_rows):
                                best = cand
                        run_start = None
        if run_start is not None and n - run_start > 3000:
            ln = n - run_start
            cand = (base + run_start * 8, ln)
            if best is None or abs(ln - method_rows) < abs(best[1] - method_rows):
                best = cand
    return best, in_exec, v2o


def executable_ranges(so: bytes) -> list[tuple[int, int]]:
    """Return load-bias-relative executable ranges from an arm64 ELF.

    The generated rva is later checked against the live method pointer. This
    range check catches a name/index mismatch before it reaches the target
    process; it does not replace the exact pointer comparison in modmenu.c.
    """
    from elftools.elf.elffile import ELFFile

    elf = ELFFile(io.BytesIO(so))
    ranges = []
    for seg in elf.iter_segments():
        if seg["p_type"] == "PT_LOAD" and (seg["p_flags"] & 1):
            start = int(seg["p_vaddr"])
            end = start + int(seg["p_memsz"])
            if end > start:
                ranges.append((start, end))
    return ranges


def parse_int(value, field: str) -> int:
    if isinstance(value, bool):
        raise SystemExit("%s: boolean is not an integer" % field)
    try:
        return int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        raise SystemExit("%s: invalid integer %r" % (field, value))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", type=Path,
                    help="base APK; validates every generated RVA against libil2cpp.so")
    ap.add_argument("--targets", type=Path, required=True)
    ap.add_argument("--tables", type=Path, required=True)
    ap.add_argument("-o", "--out", type=Path, required=True)
    args = ap.parse_args()

    tables = json.loads(args.tables.read_text())
    ftab = next((t for t in tables if t.get("region") == "F"), None)
    if not ftab:
        raise SystemExit("tables.json: region F missing")

    target_doc = json.loads(args.targets.read_text())
    registration = target_doc.get("registration") or {}
    if "method_pointers_va" not in registration or "count" not in registration:
        raise SystemExit(
            "targets.json: registration.method_pointers_va/count missing; "
            "rerun dump_il2cpp.py against the current APK")
    array_va = parse_int(registration["method_pointers_va"],
                         "registration.method_pointers_va")
    array_len = parse_int(registration["count"], "registration.count")
    if array_va <= 0 or array_len <= 0:
        raise SystemExit("targets.json: invalid method-pointer registration")

    exec_ranges = []
    if args.apk:
        try:
            with zipfile.ZipFile(args.apk) as z:
                il2cpp = z.read("lib/arm64-v8a/libil2cpp.so")
        except (OSError, KeyError, zipfile.BadZipFile) as exc:
            raise SystemExit("APK: cannot read lib/arm64-v8a/libil2cpp.so: %s" % exc)
        exec_ranges = executable_ranges(il2cpp)
        if not exec_ranges:
            raise SystemExit("libil2cpp.so: no executable PT_LOAD range")

    targets = target_doc.get("targets") or {}
    rows = []
    for name, kind in FEATURES:
        candidates = []
        for key, ents in targets.items():
            if not key.endswith(":" + name):
                continue
            for e in ents:
                idx = parse_int(e.get("index"), "%s.index" % name)
                if e.get("region") != "F" or idx < 0 or idx >= array_len:
                    continue
                rva = parse_int(e.get("rva", 0), "%s.rva" % name)
                if rva > 0:
                    candidates.append((e, idx, rva))

        if not candidates:
            raise SystemExit(
                "feature %s: no current F row with an RVA (array length %d); "
                "fix FEATURES or refresh the dump" % (name, array_len))
        found, idx, rva = candidates[0]
        if exec_ranges and not any(lo <= rva < hi for lo, hi in exec_ranges):
            raise SystemExit(
                "feature %s: RVA 0x%x is outside libil2cpp executable PT_LOADs" %
                (name, rva))
        print("  %-24s idx=%-7d rva=0x%x" % (name, idx, rva))
        rows.append((name, kind, idx, rva))

    with open(args.out, "w") as fh:
        fh.write("/* generated by tools/gen_wiring.py - do not edit */\n")
        fh.write("#ifndef WIRING_H\n#define WIRING_H\n\n")
        fh.write("enum { WIRE_VOID = 0, WIRE_F32 = 1 };\n\n")
        fh.write("typedef struct WireTarget {\n")
        fh.write("    const char *name;\n")
        fh.write("    int idx;\n")
        fh.write("    int kind;\n")
        fh.write("    unsigned long rva;\n")
        fh.write("} WireTarget;\n\n")
        fh.write("/* runtime-filled method table (link-time VA; add il2cpp base) */\n")
        fh.write("#define WIRE_ARRAY_VA 0x%xUL\n" % array_va)
        fh.write("#define WIRE_ARRAY_LEN %d\n\n" % array_len)
        fh.write("static const WireTarget wire_targets[] = {\n")
        for name, kind, idx, rva in rows:
            k = "WIRE_F32" if kind == "F" else "WIRE_VOID"
            fh.write('    { "%s", %d, %s, 0x%xUL },\n' %
                      (name, idx, k, rva))
        fh.write("};\n\n#endif\n")
    print("wrote %s (%d targets)" % (args.out, len(rows)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
