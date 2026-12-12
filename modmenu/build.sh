#!/bin/sh -e
# Build libmain.so (freestanding aarch64, no NDK required).
#
# inputs:  src/modmenu.c + src/libmain_stub.c + src/jni_min.h
#          + src/font8x8.inc + src/wiring.h
# outputs: libmain.so in this directory (MERGED build: modmenu + the stock
#          Unity loader stub, so the APK carries no unlisted library)
# side effects: writes libmain.so; fails closed on missing wiring.h
#
# toolchain: zig (pip install ziglang), invoked as `python -m ziglang cc`.
# The binary is -nostdlib: every libc/libdl symbol stays undefined and is
# resolved by Android's linker from the process global scope at load time.

if [ -z "${PY:-}" ]; then
    if [ -x /tmp/venv/bin/python ]; then
        PY=/tmp/venv/bin/python
    else
        PY=python3
    fi
fi
if ! command -v "$PY" >/dev/null 2>&1 && [ ! -x "$PY" ]; then
    echo "error: Python interpreter not found: $PY" >&2
    exit 1
fi
if ! "$PY" -c 'import ziglang' >/dev/null 2>&1; then
    echo "error: ziglang is missing for $PY; install it with: $PY -m pip install ziglang" >&2
    exit 1
fi

cd "$(dirname "$0")"

if [ ! -f src/wiring.h ]; then
    echo "error: src/wiring.h missing - run:" >&2
    echo "  python tools/gen_wiring.py --apk app.apk --targets dump/targets.json --tables dump/tables.json -o modmenu/src/wiring.h" >&2
    exit 1
fi

"$PY" -m ziglang cc -target aarch64-linux-musl -nostdlib -shared -fPIC -O2 \
    -Wl,-soname,libmain.so -o libmain.so src/modmenu.c src/libmain_stub.c

# -nostdlib leaves every libc/libdl/liblog symbol undefined with an EMPTY
# dependency table; Android's dlopen resolves undefined symbols only through
# the library's own dependency chain -> "cannot locate symbol vsnprintf".
# Inject the standard NEEDED entries so resolution goes through the deps.
"$PY" ../tools/sofix.py libmain.so libc.so libdl.so liblog.so

"$PY" - <<'EOF'
d = open('libmain.so', 'rb').read()
assert d[:4] == b'\x7fELF' and d[4] == 2, 'not ELF64'
assert d[18:20] == b'\xb7\x00', 'not aarch64'
assert b'Java_com_modmenu_Natives_preload' in d, 'JNI entry missing'
assert b'JNI_OnLoad' in d, 'loader stub missing'
assert b'com/unity3d/player/NativeLoader' in d, 'NativeLoader class missing'
assert b'modmenu.json' in d, 'config path missing'
for lib in (b'libc.so', b'libdl.so', b'liblog.so'):
    assert lib in d, 'DT_NEEDED %s missing' % lib.decode()
print('libmain.so ok: %d bytes' % len(d))
EOF
