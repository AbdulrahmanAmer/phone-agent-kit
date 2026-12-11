#!/usr/bin/env bash
# Off-phone tests for phone-agent-kit. Runs on any Linux with bash, python3, git.
# Fakes Termux, Android props, sysfs/procfs, proot-distro, apt and the Claude
# installer, microphone and app launcher, so it checks the scripts' logic, not
# real phone behaviour. Set WAKE_MODEL_TARBALL to the downloaded wake model
# (.tar.bz2) to also run the real speech engine end to end.
# shellcheck disable=SC2016,SC2015  # stubs are single-quoted on purpose; ok/bad never fails
set -Euo pipefail

KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T="$(mktemp -d)"; [[ -n "${KEEP_TMP:-}" ]] && echo "temp: $T" || trap 'rm -rf "$T"' EXIT
PASS=0 FAIL=0
ok()   { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL %s\n' "$1"; }
check() { local name=$1; shift; if "$@"; then ok "$name"; else bad "$name"; fi; }

# ---------- fake Termux ----------
export PREFIX="$T/data/data/com.termux/files/usr" HOME="$T/home"
export TERMUX_VERSION=0.118.3 TERMUX_APK_RELEASE=F_DROID
ROOTFS="$PREFIX/var/lib/proot-distro/containers/ubuntu/rootfs"   # proot-distro 5 layout
STUB="$T/stub" DSTUB="$T/distro-stub"
mkdir -p "$PREFIX/bin" "$HOME" "$STUB" "$DSTUB"
# Minimal PATH so no real `claude` on this machine is ever reached.
export PATH="$PREFIX/bin:$STUB:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" CALLS="$T/calls.log"
if command -v claude >/dev/null; then echo "A real claude is on PATH ($(command -v claude)); refusing to run." >&2; exit 1; fi

stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" > "$1"; chmod +x "$1"; }
stub "$STUB/id" 'if [[ "${1:-}" == -u ]]; then echo 10234; else /usr/bin/id "$@"; fi'
stub "$STUB/uname"   'if [[ "${1:-}" == -m ]]; then echo aarch64; else /bin/uname "$@"; fi'
stub "$STUB/getprop" 'case "$1" in
  ro.product.manufacturer) echo ACME;; ro.product.model) echo "Acme P1";;
  ro.build.version.release) echo 15;; ro.build.version.sdk) echo 35;;
  ro.soc.manufacturer) echo Mediatek;; ro.soc.model) echo MT6899;;
  ro.hardware.egl) echo mali;; *) echo "";; esac'
stub "$STUB/termux-battery-status" 'printf "{\n  \"health\": \"GOOD\",\n  \"percentage\": 81,\n  \"plugged\": \"UNPLUGGED\",\n  \"status\": \"DISCHARGING\",\n  \"temperature\": 33.4\n}\n"'
for c in termux-wake-lock termux-wake-unlock termux-vibrate termux-microphone-record; do stub "$STUB/$c" "echo $c >> \"\$CALLS\""; done
stub "$STUB/pkg" 'echo "pkg $*" >> "$CALLS"
  [[ "$1" == install ]] && cp "$FAKE_PD" "$PREFIX/bin/proot-distro" && chmod +x "$PREFIX/bin/proot-distro"; true'
# Android and audio stand-ins for phone-wake
stub "$STUB/pm" 'printf "package:com.android.chrome\npackage:com.anthropic.claude\npackage:com.anthropic.duet.test\n"'
stub "$STUB/am" 'echo "am $*" >> "$CALLS"'
stub "$STUB/pulseaudio" 'echo "pulseaudio $*" >> "$CALLS"'
stub "$STUB/pactl" 'echo "pactl $*" >> "$CALLS"'
stub "$STUB/parec" 'python3 -I -c "import sys,wave; w=wave.open(sys.argv[1]); sys.stdout.buffer.write(w.readframes(w.getnframes()) + bytes(32000))" "$PARE_WAV"; sleep 30'
# Termux's Python is 3.14; this machine's may differ. Report 3.14, run the real one.
REAL_PY=$(command -v python3)
stub "$STUB/python3" "if [[ \"\$*\" == *version_info* ]]; then echo 3.14
elif [[ -n \"\${FAKE_NO_ENGINE:-}\" && \"\$*\" == *'import sherpa_onnx'* ]]; then exit 1
elif [[ \"\$1 \$2\" == '-m pip' ]]; then echo \"pip \$*\" >> \"\$CALLS\"
else exec $REAL_PY \"\$@\"; fi"
stub "$STUB/curl" 'out=""; while (($#)); do [[ "$1" == -o ]] && out=$2; shift; done; cp "$WAKE_MODEL_TARBALL" "$out"'

# proot-distro stand-in: maps /root to the fake rootfs and adds distro stubs.
cat > "$T/proot-distro" <<EOF
#!/usr/bin/env bash
echo "proot-distro \$*" >> "\$CALLS"
R="$ROOTFS"
case "\$1" in
  install) mkdir -p "\$R/usr" "\$R/root" ;;
  remove)  rm -rf "\$R" ;;
  login)   s="\${@: -1}"; s="\${s//\/root/\$R/root}"
           HOME="\$R/root" PATH="$DSTUB:\$PATH" bash -c "\$s" ;;
esac
EOF
export FAKE_PD="$T/proot-distro"
stub "$DSTUB/apt-get" 'echo "apt-get $*" >> "$CALLS"
if [[ -n "${FLAKY_APT:-}" && "$*" == *"git procps"* && ! -e "$FLAKY_APT" ]]; then touch "$FLAKY_APT"; exit 137; fi'
stub "$DSTUB/dpkg" 'echo "dpkg $*" >> "$CALLS"'
stub "$DSTUB/free" 'echo "Mem: 11Gi 5Gi"'
stub "$DSTUB/curl" 'out=${@: -1}; cat > "$out" <<"I"
mkdir -p "$HOME/.local/bin"
printf "#!/usr/bin/env bash\ncase \"\$1\" in --version) echo \"2.1.340 (Claude Code)\";; *) echo \"claude \$*\" >> \"$CALLS\";; esac\n" > "$HOME/.local/bin/claude"
chmod +x "$HOME/.local/bin/claude"
I'

# ---------- fake sysfs / procfs ----------
S="$T/sys"; export DEVCHECK_SYSROOT="$S"
mkdir -p "$S/proc"
printf 'MemTotal:       11534336 kB\nMemFree: 1 kB\nMemAvailable:    5767168 kB\nSwapTotal:       8388608 kB\nSwapFree:        8000000 kB\n' > "$S/proc/meminfo"
for i in 0 1 2 3 4 5 6 7; do
  d="$S/sys/devices/system/cpu/cpu$i/cpufreq"; mkdir -p "$d"
  mx=2200000; ((i >= 4)) && mx=3200000; ((i == 7)) && mx=3350000
  echo "$mx" > "$d/cpuinfo_max_freq"; echo 500000 > "$d/cpuinfo_min_freq"; echo 1800000 > "$d/scaling_cur_freq"
  ((i)) && echo 1 > "$S/sys/devices/system/cpu/cpu$i/online"
done
z() { mkdir -p "$S/sys/class/thermal/thermal_zone$1"; echo "$2" > "$S/sys/class/thermal/thermal_zone$1/type"; echo "$3" > "$S/sys/class/thermal/thermal_zone$1/temp"; }
z 0 soc_max 41250; z 1 cpu-big 47800; z 2 bogus 999999; z 3 battery 33
mkdir -p "$S/sys/class/power_supply/battery"; echo 64 > "$S/sys/class/power_supply/battery/capacity"; echo 312 > "$S/sys/class/power_supply/battery/temp"

jq_py() { python3 -I -c "import json,sys; d=json.load(open(sys.argv[1])); print(eval(sys.argv[2]))" "$1" "$2"; }

echo "device-check.sh"
bash "$KIT/device-check.sh" --json --no-claude --out "$T/r" > "$T/dc.json"
check "JSON is valid" python3 -I -c "import json,sys; json.load(open(sys.argv[1]))" "$T/dc.json"
check "8 cores, 3 clusters" test "$(jq_py "$T/dc.json" "d['cpu']['cores'], d['cpu']['clusters']")" == "(8, '4x 2200 MHz + 3x 3200 MHz + 1x 3350 MHz')"
check "RAM in MB" test "$(jq_py "$T/dc.json" "d['memory_mb']['total'], d['memory_mb']['available']")" == "(11264, 5632)"
check "battery via Termux:API" test "$(jq_py "$T/dc.json" "d['battery']['source'], d['battery']['percent'], d['battery']['celsius']")" == "('termux-api', 81, 33.4)"
check "hottest zone, bogus zone dropped" test "$(jq_py "$T/dc.json" "d['thermal']['hottest_celsius'], d['thermal']['hottest_zone'], len(d['thermal']['zones'])")" == "(47.8, 'cpu-big', 3)"
check "12 GB-class phone -> 4B suggestion" test "$(jq_py "$T/dc.json" "d['local_model']['suggested_max_b']")" == "4"
check "chip from props" test "$(jq_py "$T/dc.json" "d['soc']['model']")" == "MT6899"
check "reports saved" test "$(find "$T/r" -name 'device-*.json' | wc -l)" -eq 1 -a "$(find "$T/r" -name 'device-*.txt' | wc -l)" -eq 1

rm "$STUB/termux-battery-status"
printf 'MemTotal: 7864320 kB\nMemAvailable: 3355443 kB\n' > "$S/proc/meminfo"
bash "$KIT/device-check.sh" --json --no-claude --out "$T/r" > "$T/dc2.json"
check "battery sysfs fallback" test "$(jq_py "$T/dc2.json" "d['battery']['source'], d['battery']['percent'], d['battery']['celsius']")" == "('sysfs', 64, 31.2)"
check "8 GB-class phone -> 2B suggestion" test "$(jq_py "$T/dc2.json" "d['local_model']['suggested_max_b']")" == "2"
check "text report prints" bash -c "bash '$KIT/device-check.sh' --no-claude --out '$T/r' | grep -q 'Hottest    47.8 C'"

echo "setup.sh --dry-run"
before=$(find "$T" -newer "$T/dc2.json" -not -path "$T/r*" | wc -l)
out=$(bash "$KIT/setup.sh" --dry-run --no-login 2>&1)
check "dry run succeeds and shows 9 steps" grep -q '9/9 Sign in to Claude' <<<"$out"
check "dry run includes the wake word steps" grep -q '5/5 Checking the engine' <<<"$out"
check "dry run changes nothing" test "$(find "$T" -newer "$T/dc2.json" -not -path "$T/r*" | wc -l)" -eq "$before"
check "dry run never calls pkg" test ! -s "$CALLS"

echo "setup.sh (simulated real run)"
bash "$KIT/setup.sh" --yes --no-login --no-wake > "$T/setup1.log" 2>&1 && ok "first run succeeds" || { bad "first run succeeds"; tail -20 "$T/setup1.log"; }
check "Ubuntu installed and recorded" grep -qx 'INSTALLED_UBUNTU=1' "$HOME/.phone-kit/state"
check "Claude version recorded" grep -qx 'CLAUDE_VERSION=2.1.340' "$HOME/.phone-kit/state"
check "sandbox is a git repo with 1 commit" test "$(git -C "$ROOTFS/root/phone" rev-list --count HEAD)" -eq 1
check "ask-first settings installed" grep -q '"disableAutoMode": "disable"' "$ROOTFS/root/.phone-kit/rc-settings.json"
check "PATH line added once" test "$(grep -c 'local/bin' "$ROOTFS/root/.bashrc")" -eq 1
check "commands installed" test -x "$PREFIX/bin/phone-rc" -a -x "$PREFIX/bin/phone-device-check" -a -x "$PREFIX/bin/phone-wake"
check "kit copied for the commands" test -f "$PREFIX/share/phone-agent-kit/lib/common.sh" -a -x "$PREFIX/share/phone-agent-kit/wake/listen.py"
check "wake lock taken and released" test "$(grep -c 'termux-wake' "$CALLS")" -eq 2
check "bridge tools installed with Termux packages" grep -q 'pkg install -y proot-distro termux-api android-tools' "$CALLS"
check "phone-bridge command and modules installed" test -x "$PREFIX/bin/phone-bridge" -a -f "$PREFIX/share/phone-agent-kit/bridge/phonekit/core.py"
check "phone client and spool in Ubuntu" test -x "$ROOTFS/usr/local/bin/phone" -a -d "$ROOTFS/root/.phone-bridge/req" -a -d "$ROOTFS/root/.phone-bridge/res"
check "bridge settings private" test "$(stat -c %a "$HOME/.phone-kit/bridge/config.toml")" = 600
check "installed phone-bridge runs" bash -c "phone-bridge policy | grep -q '^screen   allow  ask'"
bash "$KIT/setup.sh" --yes --no-login --no-wake > "$T/setup2.log" 2>&1 && ok "second run succeeds" || bad "second run succeeds"
check "re-run is idempotent (no reinstall, no new commit, PATH once)" bash -c "
  test \$(grep -c 'proot-distro install' '$CALLS') -eq 1 &&
  test \$(git -C '$ROOTFS/root/phone' rev-list --count HEAD) -eq 1 &&
  test \$(grep -c 'local/bin' '$ROOTFS/root/.bashrc') -eq 1"
check "Ubuntu: half-done installs finished first" grep -q 'dpkg --configure -a --force-confdef --force-confold' "$CALLS"
check "Ubuntu: needed packages in small batches" bash -c "grep -q 'apt-get install .* ca-certificates curl\$' '$CALLS' && grep -q 'apt-get install .* git procps\$' '$CALLS'"
check "Ubuntu: no full upgrade by default" bash -c "! grep -q 'apt-get .*upgrade\$' '$CALLS'"
: > "$CALLS"
FLAKY_APT="$T/flaky" bash "$KIT/setup.sh" --yes --no-login --no-wake --full-upgrade > "$T/setup3.log" 2>&1 && ok "a stopped apt step is retried" || { bad "a stopped apt step is retried"; tail -20 "$T/setup3.log"; }
check "retry is announced" grep -q "Ubuntu step 'git procps' was stopped (try 1 of 3)" "$T/setup3.log"
check "--full-upgrade upgrades Ubuntu" grep -q 'apt-get .*upgrade$' "$CALLS"

echo "phone-rc"
phone-rc start --verbose > /dev/null 2>&1
check "start passes name, spawn, settings, extra flags" grep -q 'claude remote-control --name Phone --spawn same-dir --settings .*rc-settings.json --verbose' "$CALLS"
PHONE_RC_NAME="My Phone" phone-rc start > /dev/null 2>&1
check "custom name is quoted" grep -q 'claude remote-control --name My Phone' "$CALLS"
check "bad spawn mode refused" bash -c "! PHONE_RC_SPAWN=evil phone-rc start 2>/dev/null"
check "unknown command refused" bash -c "! phone-rc nope 2>/dev/null"
check "Claude runs in the isolated sandbox" grep -q 'proot-distro login ubuntu --isolated -- /bin/bash -c .*remote-control' "$CALLS"
: > "$CALLS"; PHONE_ISOLATED=0 phone-rc version > /dev/null 2>&1
check "PHONE_ISOLATED=0 turns isolation off" bash -c "grep -q 'proot-distro login ubuntu -- ' '$CALLS' && ! grep -q isolated '$CALLS'"

echo "device-check.sh with Ubuntu present"
bash "$KIT/device-check.sh" --json --out "$T/r" > "$T/dc3.json"
check "reads Claude version through proot" test "$(jq_py "$T/dc3.json" "d['claude_code']['version'], d['claude_code']['meets_minimum']")" == "('2.1.340', True)"
check "copies report into sandbox" test -s "$ROOTFS/root/phone/device-report.json"
rm -f "$ROOTFS/root/phone/device-report.json"; ln -s "$T/planted" "$ROOTFS/root/phone/device-report.json"
bash "$KIT/device-check.sh" --json --out "$T/r" > /dev/null
check "a planted link is replaced, never written through" test ! -e "$T/planted" -a -f "$ROOTFS/root/phone/device-report.json" -a ! -L "$ROOTFS/root/phone/device-report.json"

echo "proot-distro layouts"
check "finds proot-distro 5 rootfs" bash -c ". '$KIT/lib/common.sh'; test \"\$(pk_rootfs)\" = '$ROOTFS'"
check "finds the older installed-rootfs layout" bash -c "PREFIX='$T/legacy'; mkdir -p \"\$PREFIX/var/lib/proot-distro/installed-rootfs/ubuntu/usr\"
  . '$KIT/lib/common.sh'; [[ \"\$(pk_rootfs)\" == */installed-rootfs/ubuntu ]]"

echo "phone-wake"
check "finds Claude Duet's package, not the regular Claude app" test "$(phone-wake app)" == com.anthropic.duet.test
out=$(phone-wake open 2>&1)
check "open without adb falls back to Termux" grep -q 'am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -f 0x10200000 -p com.anthropic.duet.test' "$CALLS"
check "open says why it used Termux" grep -q "Opening it from Termux instead" <<<"$out"
# The phone's own adb (wireless debugging): Claude Duet is the default assistant and its key brings it up.
ADB="$T/adb-stub"; mkdir -p "$ADB"
stub "$ADB/adb" 'if [[ "$1" == devices ]]; then printf "List of devices attached\n127.0.0.1:41234\tdevice\n"; exit; fi
  cmd=${*:4} S=${CALLS%/*}; echo "adb $1 $2 $3 $cmd" >> "$CALLS"
  case "$cmd" in
    "settings get secure assistant"*) echo com.anthropic.duet.test/.Voice ;;
    "input keyevent KEYCODE_ASSIST"*) touch "$S/assist-pressed" ;;
    "dumpsys appops"*) printf "  Uid 1:\n    Package com.termux:\n          Running start at: +1s\n"
      [[ -f "$S/duet-recording" ]] && printf "    Package com.anthropic.duet.test:\n          Running start at: +1s\n"
      [[ "$cmd" == *@@* ]] && printf "@@\n  mCallState=0\n" ;;
    "dumpsys window"*) [[ -f "$S/assist-pressed" ]] && echo "  mCurrentFocus=Window{1 u0 com.anthropic.duet.test/a.Main}" ;;
  esac
  exit 0'
: > "$CALLS"; out=$(PATH="$ADB:$PATH" phone-wake open 2>&1)
check "open through adb presses the assistant key" grep -q 'adb -s 127.0.0.1:41234 shell input keyevent KEYCODE_ASSIST' "$CALLS"
check "open checks Duet came up, without Termux" bash -c '[[ "$1" == *"is in front (assist)"* ]] && ! grep -q "^am start" "$2"' _ "$out" "$CALLS"
touch "$T/duet-recording"
check "mic: Duet recording means busy" bash -c 'PATH="$1:$PATH" phone-wake mic | grep -q "busy, com.anthropic.duet.test is using the microphone"' _ "$ADB"
: > "$CALLS"; out=$(PATH="$ADB:$PATH" phone-wake open 2>&1)
check "a wake during a Duet call changes nothing" bash -c '[[ "$1" == *"already listening"* ]] && ! grep -q keyevent "$2"' _ "$out" "$CALLS"
rm -f "$T/duet-recording"
check "mode refuses what it doesn't know" bash -c "! phone-wake mode sideways 2>/dev/null"
check "unknown command refused" bash -c "! phone-wake nope 2>/dev/null"
check "start refuses before setup" bash -c "! phone-wake start 2>/dev/null"
out=$(FAKE_NO_ENGINE=1 PK_DRY=1 phone-wake setup 2>&1)
check "setup dry run: Termux packages" grep -q "'pkg' 'install' '-y' 'python' 'python-pip' 'pulseaudio' 'termux-api' 'android-tools' 'bzip2'" <<<"$out"
check "setup dry run: engine from pinned hashes" grep -q "'--require-hashes' '-r' '.*wake/requirements.txt'" <<<"$out"
check "setup dry run: model and microphone" bash -c 'grep -q kws-zipformer-gigaspeech <<<"$1" && grep -q termux-microphone-record <<<"$1"' _ "$out"
check "setup dry run writes nothing" test ! -e "$HOME/.phone-kit/wake"
if [[ -n "${WAKE_MODEL_TARBALL:-}" ]] && python3 -I -c 'import sherpa_onnx' 2>/dev/null; then
  phone-wake setup > "$T/wake.log" 2>&1 && ok "setup succeeds (engine finds the sample phrase)" || { bad "setup succeeds"; tail "$T/wake.log"; }
  phone-wake phrase "light up" > /dev/null
  check "phrase saved" test "$(phone-wake phrase)" == "light up"
  export PARE_WAV="$HOME/.phone-kit/wake/model/test_wavs/0.wav"
  : > "$CALLS"; phone-wake start > /dev/null 2>&1
  for _ in $(seq 20); do grep -q '^am start' "$CALLS" && break; sleep 1; done
  check "hearing the phrase opens Claude Duet" grep -q 'am start .* -p com.anthropic.duet.test' "$CALLS"
  check "microphone source loaded" grep -q 'pactl load-module module-sles-source' "$CALLS"
  check "status shows listening" bash -c "phone-wake status | grep -q 'Listening: yes'"
  phone-wake stop > /dev/null
  check "stop ends the listener and recorder" bash -c "! phone-wake status | grep -q 'Listening: yes' && ! pgrep -f '[l]isten.py --model-dir $HOME' >/dev/null"
  phone-wake boot on > /dev/null
  check "boot on writes a Termux:Boot script" test -x "$HOME/.termux/boot/phone-wake"
  check "another phrase isn't heard in the sample" bash -c "phone-wake phrase 'hey claude' >/dev/null && ! phone-wake test '$PARE_WAV' >/dev/null 2>&1"
else
  echo "  skip engine tests (set WAKE_MODEL_TARBALL and install sherpa-onnx to run them)"
fi

echo "uninstall.sh"
bash "$KIT/uninstall.sh" --dry-run > /dev/null
check "dry run keeps everything" test -d "$ROOTFS/usr" -a -x "$PREFIX/bin/phone-rc"
bash "$KIT/uninstall.sh" --yes > "$T/un.log" 2>&1 && ok "uninstall succeeds" || { bad "uninstall succeeds"; cat "$T/un.log"; }
check "sandbox backed up first" test "$(find "$HOME" -maxdepth 1 -name 'phone-sandbox-*.tar.gz' | wc -l)" -eq 1
check "Ubuntu, commands and state removed" test ! -e "$ROOTFS" -a ! -e "$PREFIX/bin/phone-rc" -a ! -e "$PREFIX/bin/phone-wake" -a ! -e "$HOME/.phone-kit"
check "kit copy and boot script removed" test ! -e "$PREFIX/share/phone-agent-kit" -a ! -e "$HOME/.termux/boot/phone-wake"
check "bridge switched off and removed" bash -c "grep -q 'Kill switch done' '$T/un.log' && test ! -e '$PREFIX/bin/phone-bridge'"

echo "phone bridge (Python, its own fakes)"
if python3 -m unittest discover -s "$KIT/tests" -p 'test_*.py' > "$T/bridge.log" 2>&1; then
  ok "bridge tests: $(grep -Eo '^Ran [0-9]+ tests' "$T/bridge.log")"
else
  bad "bridge tests"; tail -30 "$T/bridge.log"
fi

echo "preflight"
check "refuses to run outside Termux" bash -c "! PREFIX=/usr bash '$KIT/setup.sh' --dry-run >/dev/null 2>&1"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
((FAIL == 0))
