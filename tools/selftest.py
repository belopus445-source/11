#!/usr/bin/env python3
"""Sandbox stand-in for a device test run: one command, every static gate.

There is no public Quest/HorizonOS emulator and this sandbox has no KVM, so
the bug classes that have actually bitten us are verified here instead -
each one maps to a real on-device crash we already shipped past:
  dex rejected by ART        -> mkdex + checkdex + androguard parse
  VerifyError (bad bytecode) -> opcode-level asserts on <init>/<clinit>
  UnsatisfiedLinkError       -> socheck link-hygiene gate
  bad v2 signing             -> rebuild + verify + independent cross-check

inputs:  --apk <base.apk>  enables the full pack+sign stage (any previous
                           gilla-mod build works as the base; entries that
                           the pipeline replaces are swapped, the rest is
                           carried byte-exact)
outputs: step-by-step report; exit 0 = all gates green (fail closed)
"""
import argparse
import hashlib
import struct
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def sh(*cmd: str, cwd: Path = ROOT) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout)
        print(r.stderr, file=sys.stderr)
        raise SystemExit("step failed: %s" % " ".join(cmd))
    return r.stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", help="base apk for the pack+sign stage")
    ap.add_argument("--work", default="/tmp/work")
    args = ap.parse_args()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)

    # --- 1. dex: build + strict validator + androguard cross-parse ---
    dex = work / "selftest-classes2.dex"
    sh(PY, "tools/mkdex.py", "-o", str(dex))
    sh(PY, "tools/checkdex.py", str(dex))
    out = sh(PY, "-c", """
import sys
from androguard.core.dex import DEX
d = DEX(open(sys.argv[1], 'rb').read())
classes = {c.get_name(): c for c in d.get_classes()}
assert set(classes) == {'Lcom/modmenu/ModActivity;','Lcom/modmenu/Overlay;','Lcom/modmenu/Natives;'}
mm = {m.get_name(): m for m in classes['Lcom/modmenu/ModActivity;'].get_methods()}
init_ops = [i.get_name() for i in mm['<init>'].get_instructions()]
assert init_ops[0] == 'invoke-direct' and init_ops[1] == 'return-void', init_ops
nn = {m.get_name(): m for m in classes['Lcom/modmenu/Natives;'].get_methods()}
cl_ops = [i.get_name() for i in nn['<clinit>'].get_instructions()]
assert cl_ops == ['const-string','invoke-static','return-void'], cl_ops
ov = {m.get_name() for m in classes['Lcom/modmenu/Overlay;'].get_methods()}
need = {'<init>','attach','onTouch','surfaceCreated','surfaceChanged','surfaceDestroyed'}
assert need <= ov, need - ov
print('androguard dex asserts OK')
""", str(dex))
    print(out.strip())

    # --- 2. native .so link hygiene ---
    # The current build is a merged libmain.so; the old split
    # libmodmenu.so path remains only for legacy APKs.
    sh(PY, "tools/socheck.py", "modmenu/libmain.so")

    # --- 3. optional pack+sign stage against a real base apk ---
    if args.apk:
        base = Path(args.apk)
        sys.path.insert(0, str(ROOT / "tools"))
        import patch_apk as P
        unsigned = work / "selftest-unsigned.apk"
        outapk = work / "selftest-mod.apk"
        so = (ROOT / "modmenu/libmain.so").read_bytes()
        classes2 = dex.read_bytes()
        replaces = {"classes2.dex": classes2, "lib/arm64-v8a/libmain.so": so}
        P.rebuild_zip(base, unsigned, adds={}, replaces=replaces)
        cert = (ROOT / "modmenu/keys/modmenu.x509.der").read_bytes()
        P.sign_v2_unsigned(unsigned, outapk,
                           ROOT / "modmenu/keys/modmenu.pk8", cert,
                           carry_src=base)
        assert P.verify_v2(outapk, cert), "verify_v2 red"
        print("pack+sign stage: verify_v2 GREEN")
        # independent content digest + openssl cross-check (no patch_apk code)
        import importlib.util
        spec = importlib.util.spec_from_file_location("x", ROOT / "tools/socheck.py")
        raw = outapk.read_bytes()
        eocd = raw.rfind(b"PK\x05\x06")
        cd_size, cd_off = struct.unpack_from("<II", raw, eocd + 12)
        block_size, = struct.unpack_from("<Q", raw, cd_off - 24)
        assert raw[cd_off - 16:cd_off] == b"APK Sig Block 42"
        block_start = cd_off - block_size - 8
        p, end, pairs = block_start + 8, cd_off - 24, {}
        while p < end:
            psz, = struct.unpack_from("<Q", raw, p)
            pid, = struct.unpack_from("<I", raw, p + 8)
            pairs[pid] = raw[p + 12:p + 8 + psz]
            p += 8 + psz

        def lp(buf, pos):
            n, = struct.unpack_from("<I", buf, pos)
            return buf[pos + 4:pos + 4 + n], pos + 4 + n

        MB = 1048576
        def chunks_of(sect):
            out = []
            for i in range(0, len(sect), MB):
                c = sect[i:i + MB]
                out.append(hashlib.sha256(b"\xa5" + struct.pack("<I", len(c)) + c).digest())
            return out

        entries = raw[:block_start]
        cd = raw[cd_off:eocd]
        eocd_mod = bytearray(raw[eocd:eocd + 22])
        struct.pack_into("<I", eocd_mod, 16, block_start)
        allc = chunks_of(entries) + chunks_of(cd) + chunks_of(bytes(eocd_mod))
        want = hashlib.sha256(b"\x5a" + struct.pack("<I", len(allc)) + b"".join(allc)).digest()
        seq, _ = lp(pairs[0x7109871A], 0)
        signer, _ = lp(seq, 0)
        sd, q = lp(signer, 0)
        sigs, q = lp(signer, q)
        digests, _ = lp(sd, 0)
        dentry, _ = lp(digests, 0)
        algo, dlen = struct.unpack_from("<II", dentry, 0)
        assert dentry[8:8 + dlen] == want, "independent digest mismatch"
        sentry, _ = lp(sigs, 0)
        salgo, slen = struct.unpack_from("<II", sentry, 0)
        (work / "x_sig.bin").write_bytes(sentry[8:8 + slen])
        (work / "x_data.bin").write_bytes(sd)
        dl, q3 = lp(sd, 0)
        cl, q3 = lp(sd, q3)
        certder, _ = lp(cl, 0)
        (work / "x_cert.der").write_bytes(certder)
        sh("openssl", "x509", "-inform", "DER", "-in", str(work / "x_cert.der"),
           "-pubkey", "-noout", "-out", str(work / "x_pub.pem"))
        v = sh("openssl", "dgst", "-sha256", "-verify", str(work / "x_pub.pem"),
               "-signature", str(work / "x_sig.bin"), str(work / "x_data.bin"))
        assert "Verified OK" in v, v
        print("cross-check: independent digest MATCH + openssl Verified OK")

    print("selftest: ALL GREEN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
