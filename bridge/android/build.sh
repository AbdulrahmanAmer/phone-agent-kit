#!/usr/bin/env bash
# Rebuilds usf-hiber.dex from UsfHiber.java, on a computer with a JDK (17 or newer).
#   DX_JAR=/path/to/dalvik-dx-16.0.1.jar bridge/android/build.sh
# dx 16.0.1 is AOSP's dx from Maven Central (com.jakewharton.android.repackaged:dalvik-dx), checked here by SHA-256.
# Then put the printed SHA-256 into HELPER_SHA256 in bridge/phonekit/xos.py.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DX_SHA256=1e4b645628e3bdb097b5331d669e177ef235a551582a8c646dbe36865e541907
: "${DX_JAR:?set DX_JAR to dalvik-dx-16.0.1.jar}"
echo "$DX_SHA256  $DX_JAR" | sha256sum -c --quiet
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
javac --release 8 -Xlint:-options -g:none -d "$out" UsfHiber.java
java -cp "$DX_JAR" com.android.dx.command.Main --dex --output="$out/classes.dex" "$out"
cp "$out/classes.dex" usf-hiber.dex
sha256sum usf-hiber.dex
