#!/bin/sh -e
# Build libmodmenu.so (freestanding aarch64, no NDK required).
#
# inputs:  src/modmenu.c + src/jni_min.h + src/font8x8.inc + src/wiring.h
# outputs: libmodmenu.so in this directory
# side effects: writes libmodmenu.so; fails closed on missing wiring.h
#
# toolchain: zig (pip install ziglang), invoked as `python -m ziglang cc`.
# The binary is -nostdlib: every libc/libdl symbol stays undefined and is
# resolved by Android's linker from the process global scope at load time.

PY="${PY:-/tmp/venv/bin/python}"
cd "$(dirname "$0")"

if [ ! -f src/wiring.h ]; then
    echo "error: src/wiring.h missing - run:" >&2
    echo "  python tools/gen_wiring.py --apk app.apk --targets dump/targets.json --tables dump/tables.json -o modmenu/src/wiring.h" >&2
    exit 1
fi

$PY -m ziglang cc -target aarch64-linux-musl -nostdlib -shared -fPIC -O2 \
    -Wl,-soname,libmodmenu.so -o libmodmenu.so src/modmenu.c

$PY - <<'EOF'
d = open('libmodmenu.so', 'rb').read()
assert d[:4] == b'\x7fELF' and d[4] == 2, 'not ELF64'
assert d[18:20] == b'\xb7\x00', 'not aarch64'
assert b'Java_com_modmenu_Natives_preload' in d, 'JNI entry missing'
assert b'modmenu.json' in d, 'config path missing'
print('libmodmenu.so ok: %d bytes' % len(d))
EOF
