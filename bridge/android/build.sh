#!/usr/bin/env bash
# Rebuilds the helpers' .dex files from their .java sources, on a computer with a JDK (17 or newer).
#   DX_JAR=/path/to/dalvik-dx-16.0.1.jar bridge/android/build.sh
# dx 16.0.1 is AOSP's dx from Maven Central (com.jakewharton.android.repackaged:dalvik-dx), checked here by SHA-256.
# Then put each printed SHA-256 into HELPER_SHA256: usf-hiber.dex in bridge/phonekit/xos.py,
# app-labels.dex in bridge/phonekit/appnames.py.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DX_SHA256=1e4b645628e3bdb097b5331d669e177ef235a551582a8c646dbe36865e541907
: "${DX_JAR:?set DX_JAR to dalvik-dx-16.0.1.jar}"
echo "$DX_SHA256  $DX_JAR" | sha256sum -c --quiet
declare -A DEX=([UsfHiber]=usf-hiber.dex [AppLabels]=app-labels.dex)
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
for cls in "${!DEX[@]}"; do
  mkdir "$out/$cls"
  javac --release 8 -Xlint:-options -g:none -d "$out/$cls" "$cls.java"
  java -cp "$DX_JAR" com.android.dx.command.Main --dex --output="$out/$cls.dex" "$out/$cls"
  cp "$out/$cls.dex" "${DEX[$cls]}"
done
sha256sum "${DEX[@]}"
