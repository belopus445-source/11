"""Build a guard-clear test apk: store-base + ALL com.gilla.guard methods
neutralized, nothing else changed (no mod lib, no manifest swap).
Usage: python mk_guardclear.py store-base.apk out.apk modmenu.pk8 modmenu.x509.der
"""
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import patch_apk as p  # noqa: E402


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
                replaces[name] = p.dex_fix_checksums(pdex)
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
