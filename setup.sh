#!/usr/bin/env bash
# phone-agent-kit / setup.sh
#
# Turns an Android phone into a Claude Code computer, with no PC. Runs in Termux.
#   - "Hey Claude" wake word: listens offline and opens Claude Duet (phone-wake)
#   - Ubuntu (proot-distro) with Claude Code from Anthropic's official installer
#   - A sandbox folder, /root/phone in Ubuntu, that is a git repo, isolated from Android's files
#   - The phone bridge: phone reports and controls for Claude, with an OK step on the phone,
#     a change log, job-done notifications, and an optional custom connector (MCP)
#   - Commands: phone-wake, phone-rc, phone-device-check, phone-bridge; `phone` inside Ubuntu
#
# Safe to re-run: each step skips what is already done.
# It never reads, stores or prints your sign-in. You sign in yourself.
#
# Usage: bash setup.sh [--dry-run] [--yes] [--wake-only | --no-wake]
#                      [--login | --no-login] [--skip-upgrade] [--full-upgrade]

set -Eeuo pipefail
KIT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=lib/common.sh
. "$KIT_DIR/lib/common.sh"

MIN_FREE_MB=3072   # Ubuntu + Claude Code take about 2 GB
ASSUME_YES=0 SKIP_UPGRADE=0 FULL_UPGRADE="" LOGIN=ask WAKE=1 CLAUDE=1
APT_KEEP_CONF=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)
KIT_FILES=(lib/common.sh bin/phone-rc bin/phone-wake bin/phone-bridge wake/listen.py wake/android.py wake/requirements.txt
           device-check.sh setup.sh uninstall.sh
           templates/CLAUDE.md templates/.gitignore templates/rc-settings.json templates/bridge-config.toml
           bridge/phone bridge/pyproject.toml "$KIT_DIR"/bridge/phonekit/*.py
           bridge/android/UsfHiber.java bridge/android/usf-hiber.dex bridge/android/build.sh
           bridge/android/AppLabels.java bridge/android/app-labels.dex)
KIT_FILES=("${KIT_FILES[@]#"$KIT_DIR/"}")

usage() {
  pk_help "$0"
  cat <<'EOF'

  --dry-run       Show every step and command without changing anything
  -y, --yes       Don't ask "continue?"
  --wake-only     Only set up the "Hey Claude" wake word (about 40 MB)
  --no-wake       Skip the wake word
  --login         Start the Claude sign-in at the end without asking
  --no-login      Skip sign-in (run `phone-rc login` later)
  --skip-upgrade  Skip the Termux pkg upgrade (not advised: old SSL breaks the installer)
  --full-upgrade  Also upgrade every Ubuntu package (slow; off by default)
EOF
}

while (($#)); do
  case "$1" in
    --dry-run) PK_DRY=1 ;;
    -y|--yes) ASSUME_YES=1 ;;
    --wake-only) CLAUDE=0 ;;
    --no-wake) WAKE=0 ;;
    --login) LOGIN=yes ;;
    --no-login) LOGIN=no ;;
    --skip-upgrade) SKIP_UPGRADE=1 ;;
    --full-upgrade) FULL_UPGRADE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; pk_die "Unknown option: $1" ;;
  esac
  shift
done
export PK_DRY
((WAKE || CLAUDE)) || pk_die "Nothing to do: --no-wake with --wake-only."

# ---------- logging ----------
exec 3>&1 4>&2   # the real terminal, kept for the interactive sign-in
LOG_FILE=""
if ((!PK_DRY)); then
  mkdir -p "$PK_STATE_DIR/logs"
  LOG_FILE="$PK_STATE_DIR/logs/setup-$(date +%Y%m%d-%H%M%S).log"
  exec > >(tee -a "$LOG_FILE") 2>&1
  trap 'pk_wake unlock' EXIT
fi
trap 'pk_warn "Stopped at line $LINENO. ${LOG_FILE:+Log: $LOG_FILE. }Re-running is safe."' ERR

in_distro() {  # run a script inside Ubuntu, or only print it in dry-run mode
  if ((PK_DRY)); then
    printf '[dry-run] inside %s:\n' "$PK_DISTRO"
    while IFS= read -r line; do printf '    | %s\n' "$line"; done <<<"$1"
    return 0
  fi
  pk_in_distro "$1"
}

# ---------- steps ----------
preflight() {
  pk_is_termux || pk_die "Run this inside the Termux app (PREFIX is '${PREFIX:-unset}')."
  [[ "$(id -u)" != 0 ]] || pk_die "Run this as the normal Termux user, not root."
  local arch free_mb need=$((CLAUDE ? MIN_FREE_MB : 200))
  arch=$(uname -m)
  [[ "$arch" == aarch64 ]] || pk_die "This needs a 64-bit ARM (aarch64) phone; this one is '$arch'."
  pk_log "Android $(getprop ro.build.version.release 2>/dev/null || echo '?'), $arch, Termux ${TERMUX_VERSION:-?}"
  [[ "${TERMUX_APK_RELEASE:-}" != GOOGLE_PLAY_STORE ]] ||
    pk_warn "This Termux is from Google Play (experimental). F-Droid or GitHub builds are recommended."
  free_mb=$(df -Pk "$HOME" | awk 'NR==2 {print int($4/1024)}')
  pk_log "Free space: ${free_mb} MB"
  if ((free_mb < need)); then
    ((PK_DRY)) || pk_die "Need ${need} MB free; only ${free_mb} MB. Free some space and re-run."
    pk_warn "Under ${need} MB free; a real run would stop here."
  fi
  local what=()
  ((WAKE)) && what+=("the wake word")
  ((CLAUDE)) && what+=("Ubuntu and Claude Code (about 2 GB)")
  pk_log "Keep Termux open in front until setup finishes; Android may stop it in the background."
  ((ASSUME_YES || PK_DRY)) || pk_ask "Set up $(printf '%s and ' "${what[@]}" | sed 's/ and $//') now?" || pk_die "Stopped. Nothing was changed."
}

keep_awake() { if ((PK_DRY)); then pk_run termux-wake-lock; else pk_wake lock; fi; }

termux_packages() {
  if ((SKIP_UPGRADE)); then pk_warn "Skipping pkg upgrade."; else pk_run pkg upgrade -y "${APT_KEEP_CONF[@]}"; fi
  ((CLAUDE)) || return 0
  local pkgs=() tool
  # tool:package. The bridge needs Python, Termux:API (battery, notifications), adb and tmux.
  for tool in proot-distro:proot-distro python3:python termux-notification:termux-api adb:android-tools tmux:tmux; do
    pk_has "${tool%%:*}" || pkgs+=("${tool#*:}")
  done
  if ((${#pkgs[@]})); then pk_run pkg install -y "${pkgs[@]}"; else pk_log "Termux packages already installed."; fi
}

install_kit() {  # copy the kit to $PREFIX/share and link its commands into $PREFIX/bin
  if [[ "$KIT_DIR" != "$PK_HOME" ]]; then
    local f mode
    for f in "${KIT_FILES[@]}"; do
      mode=644; [[ "$f" == bin/* || "$f" == wake/*.py || "$f" == bridge/phone || ( "$f" == *.sh && "$f" != lib/* ) ]] && mode=755
      pk_copy "$KIT_DIR/$f" "$PK_HOME/$f" "$mode"
    done
  fi
  pk_run ln -sf "$PK_HOME/bin/phone-wake" "$PREFIX/bin/phone-wake"
  pk_run ln -sf "$PK_HOME/bin/phone-rc" "$PREFIX/bin/phone-rc"
  pk_run ln -sf "$PK_HOME/device-check.sh" "$PREFIX/bin/phone-device-check"
  pk_run ln -sf "$PK_HOME/bin/phone-bridge" "$PREFIX/bin/phone-bridge"
  local cfg="$PK_STATE_DIR/bridge/config.toml"
  if [[ -e "$cfg" ]]; then pk_log "Keeping your $cfg"; else pk_copy "$KIT_DIR/templates/bridge-config.toml" "$cfg" 600; fi
}

wake_word() {  # a dry run shows phone-wake's own steps, from this copy of the kit
  local wake="$PK_HOME/bin/phone-wake"
  ((PK_DRY)) && wake="$KIT_DIR/bin/phone-wake"
  bash "$wake" setup || pk_warn "The wake word isn't ready. Fix what it says, then run: phone-wake setup"
}

install_ubuntu() {
  local rootfs
  if rootfs=$(pk_rootfs); then
    pk_log "Ubuntu already installed at $rootfs"
  else
    pk_run proot-distro install "$PK_DISTRO"
    pk_state_set INSTALLED_UBUNTU 1
  fi
  # Android can kill a long apt run (low memory or the phantom-process limit), so each
  # batch is small, starts by finishing any half-done install, and is retried.
  local batch
  for batch in "update" "ca-certificates curl" "git procps" ${FULL_UPGRADE:+upgrade}; do
    apt_step "$batch"
  done
}

apt_step() {  # apt_step "update" | "upgrade" | "pkg pkg...": one small apt run, up to 3 tries
  local cmd try
  case "$1" in
    update) cmd="apt-get update" ;;
    upgrade) cmd="apt-get -y ${APT_KEEP_CONF[*]} upgrade" ;;
    *) cmd="apt-get install -y --no-install-recommends ${APT_KEEP_CONF[*]} $1" ;;
  esac
  for try in 1 2 3; do
    in_distro "export DEBIAN_FRONTEND=noninteractive
dpkg --configure -a --force-confdef --force-confold && apt-get -f install -y ${APT_KEEP_CONF[*]} && $cmd" && return 0
    ((try < 3)) && pk_warn "Ubuntu step '$1' was stopped (try $try of 3). Keep Termux open; retrying."
  done
  pk_die "Ubuntu step '$1' kept being stopped. Keep Termux open in front, see 'Keep it running' in the README, then re-run."
}

install_claude() {
  # shellcheck disable=SC2016  # these expand inside Ubuntu
  in_distro 'set -e
if command -v claude >/dev/null; then
  echo "Claude Code already installed: $(claude --version)"
else
  tmp=$(mktemp)
  curl -fsSL https://claude.ai/install.sh -o "$tmp"
  bash "$tmp"
  rm -f "$tmp"
fi
line="export PATH=\"\$HOME/.local/bin:\$PATH\""
grep -qxF "$line" ~/.bashrc 2>/dev/null || echo "$line" >> ~/.bashrc'
  ((PK_DRY)) && return 0
  local ver
  ver=$(pk_claude_version || true)
  [[ -n "$ver" ]] || pk_die "Claude Code didn't start inside Ubuntu. See the log, then re-run."
  if ! pk_version_ge "$ver" "$PK_MIN_CLAUDE"; then
    pk_log "Claude Code $ver is older than $PK_MIN_CLAUDE; updating."
    pk_in_distro 'claude update'
    ver=$(pk_claude_version || true)
    pk_version_ge "$ver" "$PK_MIN_CLAUDE" || pk_die "Claude Code is ${ver:-?}; this needs $PK_MIN_CLAUDE or later."
  fi
  pk_log "Claude Code $ver"
  pk_state_set CLAUDE_VERSION "$ver"
}

make_sandbox() {
  local rootfs f
  if ! rootfs=$(pk_rootfs); then
    ((PK_DRY)) || pk_die "Can't find Ubuntu's files under $PK_PD_DIR."
    rootfs="<ubuntu-rootfs>"
  fi
  for f in CLAUDE.md .gitignore; do
    if [[ -e "$rootfs$PK_SANDBOX/$f" ]]; then pk_log "Keeping your $PK_SANDBOX/$f"
    else pk_copy "$KIT_DIR/templates/$f" "$rootfs$PK_SANDBOX/$f"; fi
  done
  pk_copy "$KIT_DIR/templates/rc-settings.json" "$rootfs$PK_RC_SETTINGS" 644
  pk_copy "$KIT_DIR/bridge/phone" "$rootfs/usr/local/bin/phone" 755
  pk_run mkdir -p "$rootfs$PK_SPOOL/req" "$rootfs$PK_SPOOL/res" "$rootfs$PK_SANDBOX/.phone"
  in_distro "set -e
cd $PK_SANDBOX
[ -d .git ] || git init -q
git config user.name 'Phone Claude'
git config user.email 'phone-claude@localhost'
git add CLAUDE.md .gitignore
git diff --cached --quiet || git commit -q -m 'Set up phone sandbox'
echo \"Sandbox change log: \$(git rev-list --count HEAD) commit(s)\""
}

sign_in() {
  if [[ "$LOGIN" == ask ]]; then
    LOGIN=no
    if ((!PK_DRY)) && pk_ask "Sign in to Claude now? You open a link and paste back a code."; then LOGIN=yes; fi
  fi
  if [[ "$LOGIN" == no ]]; then pk_log "Skipped. When ready, run: phone-rc login"
  elif ((PK_DRY)); then pk_run phone-rc login
  else "$PREFIX/bin/phone-rc" login >&3 2>&4 || pk_warn "Sign-in didn't finish. Run: phone-rc login"
  fi
}

STEPS=("preflight:Checking this is Termux on a 64-bit ARM phone"
       "keep_awake:Keeping the phone awake during setup"
       "termux_packages:Updating Termux packages"
       "install_kit:Installing the phone-wake, phone-rc and phone-device-check commands")
((WAKE)) && STEPS+=("wake_word:Setting up the \"Hey Claude\" wake word")
((CLAUDE)) && STEPS+=("install_ubuntu:Installing Ubuntu inside Termux"
                      "install_claude:Installing Claude Code with Anthropic's official installer"
                      "make_sandbox:Creating the sandbox $PK_SANDBOX (a git repo with rules for Claude)"
                      "sign_in:Sign in to Claude (you do this yourself)")

pk_log "phone-agent-kit setup${LOG_FILE:+ (log: $LOG_FILE)}"
((PK_DRY)) && pk_log "DRY RUN: nothing will be changed."
for i in "${!STEPS[@]}"; do
  pk_step "$((i + 1))/${#STEPS[@]} ${STEPS[i]#*:}"
  "${STEPS[i]%%:*}"
done

printf '\nSetup finished. Next:\n'
((WAKE)) && cat <<'EOF'
  - phone-wake start      listen for "Hey Claude"; it opens Claude Duet, then tap the voice button
EOF
((CLAUDE)) && cat <<'EOF'
  - phone-rc login        sign in, if you haven't
  - phone-device-check    RAM, storage, chip, temperatures, model size
  - phone-bridge start    phone reports and controls for Claude (see docs/BRIDGE.md);
                          turn on Wireless debugging and run phone-bridge adb-pair once first
  - phone-rc start        start Remote Control as the computer "Phone"
                          First time: answer y to "Trust /root/phone?" and "Enable Remote Control?"
  - In Claude Duet, ask for a task on your computer "Phone",
    e.g. "print uname -a and free memory"
EOF
echo "Undo: bash $PK_HOME/uninstall.sh"
