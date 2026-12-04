# Gilla mod menu

Drawer menu + feature wiring for `com.playgilla.gilla` (Quest/HorizonOS VR,
Unity 6000.5.2f1 il2cpp). Everything here is source; binaries are built
locally and never committed.

## What ships

| part | file | role |
|------|------|------|
| menu core | `src/modmenu.c` | freestanding aarch64 .so: drawer UI (software framebuffer + 8x8 font), touch/key input, UDP control on `127.0.0.1:27015`, JSON config, feature calls via `wiring.h` RVAs |
| JNI ABI | `src/jni_min.h` | exact `JNINativeInterface` slot layout, no system headers |
| font | `src/font8x8.inc` | generated bitmap font (PIL default, 8x8 cell) |
| wiring | `src/wiring.h` | generated: method name -> RVA table (see below) |
| dex helper | `tools/mkdex.py` | builds `classes2.dex`: `ModActivity` (subclass of `com.gilla.guard.GillaGameActivity`, boots the menu before the game), `Overlay` (SurfaceView drawer + input), `Natives` (JNI bridge) |
| patcher | `tools/patch_apk.py` | repack + verification pipeline (below) |
| wiring gen | `tools/gen_wiring.py` | joins the il2cpp dump to `methodPointers` |

## Wiring

`tools/dump_il2cpp.py` (repo root `tools/`) parses the decrypted metadata
(`tools/decrypt_metadata.py` output) into `dump/targets.json` /
`dump/tables.json`. `tools/gen_wiring.py` then locates the
`methodPointers` array in `libil2cpp.so` (tolerant code-pointer run in
`.data.rel.ro`, length matched against the method-row count from the
dump) and emits RVAs into `src/wiring.h`. A target whose RVA resolves to
0 renders as `UNRESOLVED` in the menu footer and its button stays inert -
fail closed, never a wild call.

Feature list lives in `tools/gen_wiring.py` (`FEATURES`). `set_timeScale`
drives the time-scale slider (static float setter); the rest are no-arg
action buttons.

## Verification (the APK passes it)

`tools/patch_apk.py` runs five stages, each self-checked:

1. **ZIP rebuild** - entries copied with compression preserved, stored
   entries realigned (`.so` -> 16 KiB, rest -> 4), `classes2.dex` +
   `libmodmenu.so` added.
2. **`libmain.so` DT_NEEDED injection** - `libmodmenu.so` added to
   `.dynamic` (dynstr slack reuse, keeps a `DT_NULL` terminator; refuses
   to continue without one). The menu loads at `System.loadLibrary("main")`
   time, i.e. before any game code.
3. **Guard neutralizer** - methods in `com/gilla/guard/*` whose names look
   like integrity/signature checks (`check|verify|valid|detect|tamper|
   frida|root|sign|...`) get their bodies rewritten to `return true/1`
   (or `return-void`); void/Z/I/B/S returns only, everything else is
   reported and skipped. This is what keeps a re-signed APK from tripping
   the game's own signature/tamper verification.
4. **Manifest swap** - AXML string-pool edit: the launcher activity
   becomes `com.modmenu.ModActivity` (subclass of the real activity), so
   the menu boots first and `super.onCreate()` runs the game afterwards.
5. **APK Signature Scheme v2** - RSA-2048 + SHA-256 signing block before
   the central directory; `--verify-only` re-computes the chunked content
   digest and verifies the RSA signature from scratch.

Signing key: `keys/modmenu.pk8` + `keys/modmenu.x509.der` - self-signed
mod key, intentionally committed so builds are reproducible. Android
package verification only needs a consistent signer; it is not a secret.

## Build

```sh
# 1. decrypt + dump metadata (once)
/tmp/venv/bin/python tools/decrypt_metadata.py app.apk -o out/
/tmp/venv/bin/python tools/dump_il2cpp.py out/ --apk app.apk -o dump/

# 2. wiring + dex + so
/tmp/venv/bin/python tools/gen_wiring.py --apk app.apk \
    --targets dump/targets.json --tables dump/tables.json -o modmenu/src/wiring.h
/tmp/venv/bin/python tools/mkdex.py -o classes2.dex
sh modmenu/build.sh                       # -> modmenu/libmodmenu.so

# 3. repack + sign + verify
/tmp/venv/bin/python tools/patch_apk.py --apk app.apk \
    --libmod modmenu/libmodmenu.so --classes2 classes2.dex \
    --key modmenu/keys/modmenu.pk8 --cert modmenu/keys/modmenu.x509.der \
    -o gilla-mod.apk
```

`modmenu/build.sh` needs only `pip install ziglang` (no NDK): the .so is
built `-nostdlib` against `aarch64-linux-musl` and every libc/libdl symbol
is resolved by the Android linker at load time. `__android_log_print` is
a weak import with a stderr fallback.

## Controls

- touch the drawer: tap = activate, swipe up/down = scroll, swipe
  left/right = decrement/increment (sliders)
- `VOLUMEUP` = next item, `VOLUMEDOWN` = activate, controller `A` =
  activate, `B` = hide/show, `X` = previous, `Y` = next tab
- UDP (adb shell or scripts): `echo 'SET timescale 1.5' | nc 127.0.0.1 27015`,
  commands: `TOGGLE n`, `ACT n`, `SET timescale f`, `SHOW`, `HIDE`,
  `SAVE`, `LOAD`, `TAB n`, `CUR n`
- config: `/sdcard/Android/data/com.playgilla.gilla/files/modmenu.json`

## Inventory (bench standard)

- inputs: JNI touch/key from `classes2.dex`, TCP lines on loopback:27015,
  config JSON
- outputs: `ANativeWindow` framebuffer at 20 fps cap, feature calls at
  `il2cpp_base + rva`, config file
- side effects: runs game code through resolved RVAs only, rewrites
  guard methods offline (listed in patch output), binds one loopback port
- error modes: unresolvable wiring -> inert buttons + footer `UNRESOLVED`;
  missing `libandroid` dlopen -> menu still runs without surface; dex
  classes missing -> natives never register, game unaffected
- perf: one-time `/proc/self/maps` + wiring lookup at boot; render loop
  50 ms sleep + one RGBA blit of 520x760; UDP accepted serially
- teardown: none needed (process lifetime); threads never touch state
  without the mutex
