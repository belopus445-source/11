"""Build a guard-clear test apk: store-base + ALL com.gilla.guard methods
neutralized, nothing else changed (no mod lib, no manifest swap).
Usage: python mk_guardclear.py store-base.apk out.apk modmenu.pk8 modmenu.x509.der
Keeps the patched dex next to the apk as <out>-dex.bin for inspection.
"""
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import patch_apk as p  # noqa: E402


def verify_dex(dex: bytes) -> list[str]:
    """Re-walk the patched dex: every method's code must stay in range and
    every class_def must parse. Returns a list of problems (empty = ok)."""
    import struct
    problems: list[str] = []
    if dex[:4] != b"dex\n":
        return ["bad magic"]
    (file_size,) = struct.unpack_from("<I", dex, 32)
    if file_size != len(dex):
        problems.append("file_size %d != len %d" % (file_size, len(dex)))
    cs, co = struct.unpack_from("<II", dex, 96)
    ms, mo = struct.unpack_from("<II", dex, 88)
    if mo + 8 * ms > len(dex) or co + 32 * cs > len(dex):
        problems.append("ids out of range")
        return problems
    for ci in range(cs):
        cdo, = struct.unpack_from("<I", dex, co + 32 * ci + 24)
        if not cdo:
            continue
        pos = cdo
        try:
            nsf, pos = p.uleb_dec(dex, pos)
            nif, pos = p.uleb_dec(dex, pos)
            ndm, pos = p.uleb_dec(dex, pos)
            nvm, pos = p.uleb_dec(dex, pos)
            for _ in range(nsf + nif):
                _, pos = p.uleb_dec(dex, pos)
                _, pos = p.uleb_dec(dex, pos)
            for grp in (ndm, nvm):
                for _ in range(grp):
                    _, pos = p.uleb_dec(dex, pos)
                    _, pos = p.uleb_dec(dex, pos)
                    code_off, pos = p.uleb_dec(dex, pos)
                    if code_off and code_off + 16 > len(dex):
                        problems.append("class %d code_off %d out of range"
                                        % (ci, code_off))
        except (IndexError, struct.error) as e:
            problems.append("class %d walk broken: %s" % (ci, e))
    return problems


def main() -> None:
    src, out, key, cert = (Path(x) for x in sys.argv[1:5])
    replaces: dict[str, bytes] = {}
    z = zipfile.ZipFile(src)
    for name in z.namelist():
        base = name.rsplit("/", 1)[-1]
        if base.startswith("classes") and base.endswith(".dex"):
            dex = z.read(name)
            pdex, notes = p.dex_guard_patch(dex)
            changed = [n for n in notes if n.startswith("clear")]
            skipped = [n for n in notes if n.startswith("skip")]
            print("[%s] cleared %d, skipped %d" % (name, len(changed), len(skipped)))
            for n in skipped[:20]:
                print("  ", n)
            if changed:
                pdex = p.dex_fix_checksums(pdex)
                problems = verify_dex(pdex)
                print("verify problems:", problems if problems else "none")
                if problems:
                    raise SystemExit("patched dex failed verify")
                replaces[name] = pdex
                out.with_name(out.stem + "-dex.bin").write_bytes(pdex)
    z.close()
    if not replaces:
        raise SystemExit("no guard methods cleared - abort")
    unsigned = out.with_name("gc-unsigned.apk")
    p.rebuild_zip(src, unsigned, {}, replaces)
    p.sign_v2_unsigned(unsigned, out, key, cert.read_bytes())
    p.verify_v2(out, cert.read_bytes())
    unsigned.unlink()
    print("OK", out)


if __name__ == "__main__":
    main()
