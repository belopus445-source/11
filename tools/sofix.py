#!/usr/bin/env python3
"""Inject DT_NEEDED entries into a freestanding .so.

build.sh links libmodmenu.so with -nostdlib (no dependency table). Android's
dlopen then fails with "cannot locate symbol vsnprintf referenced by
libmodmenu.so" because undefined symbols must resolve through the library's
OWN dependency chain. Injecting libc.so / libdl.so / liblog.so restores the
normal NDK-style resolution path.

inputs:  <so-path> <needed-name>...
outputs: rewrites the .so in place; fails closed on non-ELF input
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from patch_apk import elf_dt_needed_inject  # noqa: E402


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    p = pathlib.Path(sys.argv[1])
    so = p.read_bytes()
    for lib in sys.argv[2:]:
        so = elf_dt_needed_inject(so, lib)
    p.write_bytes(so)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
