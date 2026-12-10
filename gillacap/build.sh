#!/bin/bash
# Build gillacap.apk with the Android SDK on the build host.
# Needs: ANDROID_HOME, JDK 17, zip.
set -e
set -x
cd "$(dirname "$0")"
ROOT="$(pwd)"

BT="$(ls -d "$ANDROID_HOME"/build-tools/* 2>/dev/null | sort -V | tail -1)"
PLAT="$(ls -d "$ANDROID_HOME"/platforms/android-* 2>/dev/null | sort -V | tail -1)"
echo "build-tools: $BT"
echo "platform:    $PLAT"
test -x "$BT/d8" || { echo "d8 not found"; exit 1; }
test -f "$PLAT/android.jar" || { echo "android.jar not found"; exit 1; }

rm -rf out
mkdir -p out/obj

echo "[1/5] javac"
find src -name '*.java' > out/sources.txt
javac --release 8 -encoding UTF-8 -cp "$PLAT/android.jar" -d out/obj @out/sources.txt

echo "[2/5] d8"
"$BT/d8" --min-api 29 --lib "$PLAT/android.jar" --output out out/obj/com/ollfx/gillacap/*.class
test -f out/classes.dex || { echo "classes.dex missing"; exit 1; }

echo "[3/5] aapt2 link"
"$BT/aapt2" link -o out/base.apk -I "$PLAT/android.jar" --manifest AndroidManifest.xml

echo "[4/5] add dex + align"
cp out/classes.dex out/base-work.apk.tmp 2>/dev/null || true
cp out/base.apk out/aligned.apk
(cd out && cp classes.dex . && zip -q aligned.apk classes.dex)
"$BT/zipalign" -f 4 out/aligned.apk out/aligned2.apk

echo "[5/5] sign"
"$BT/apksigner" sign \
  --key "$ROOT/../modmenu/keys/modmenu.pk8" \
  --cert "$ROOT/../modmenu/keys/modmenu.x509.pem" \
  --out out/gillacap.apk out/aligned2.apk
"$BT/apksigner" verify out/gillacap.apk
ls -la out/gillacap.apk
echo "OK out/gillacap.apk"
