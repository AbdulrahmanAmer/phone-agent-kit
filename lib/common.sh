# shellcheck shell=bash disable=SC2034  # constants are used by the scripts that source this
# phone-agent-kit shared settings and helpers. Sourced by every script.

PK_DISTRO="ubuntu"
PK_SANDBOX="/root/phone"                            # inside Ubuntu
PK_RC_SETTINGS="/root/.phone-kit/rc-settings.json"  # inside Ubuntu
PK_MIN_CLAUDE="2.1.321"   # remote-control --settings needs 2.1.321; project threads need 2.1.302
PK_STATE_DIR="$HOME/.phone-kit"
PK_HOME="${PREFIX:-}/share/phone-agent-kit"         # installed copy of the kit
PK_PD_DIR="${PREFIX:-}/var/lib/proot-distro"
PK_DRY="${PK_DRY:-0}"                               # 1 = print changes instead of making them
# Isolated: Ubuntu sees none of Termux's or Android's files (the bridge's rules, shared storage).
PK_ISOLATED="${PHONE_ISOLATED:-1}"                  # 0 only for debugging
PK_SPOOL="/root/.phone-bridge"                      # inside Ubuntu: requests to the bridge

pk_ts()   { date +%H:%M:%S; }
pk_log()  { printf '[%s] %s\n' "$(pk_ts)" "$*"; }
pk_warn() { printf '[%s] [!] %s\n' "$(pk_ts)" "$*" >&2; }
pk_die()  { printf '[%s] [x] %s\n' "$(pk_ts)" "$*" >&2; exit 1; }
pk_has()  { command -v "$1" >/dev/null 2>&1; }
pk_step() { printf '\n[%s] ==> %s\n' "$(pk_ts)" "$*"; }

pk_is_termux() { [[ "${PREFIX:-}" == *"/com.termux/"* ]]; }

pk_help() {  # print a script's header comment (from line 2 to the first blank line)
  sed -n '2,/^$/{/^#/s/^# \{0,1\}//p}' "$1"
}

pk_run() {  # run a command, or only print it when PK_DRY=1
  if ((PK_DRY)); then printf '[dry-run] %s\n' "${*@Q}"; return 0; fi
  pk_log "+ $*"
  "$@"
}

pk_ask() {  # pk_ask "question": true only on a typed y at a terminal
  [[ -t 0 ]] || return 1
  local a
  read -r -p "$1 [y/N] " a && [[ "$a" == [Yy]* ]]
}

pk_state_get() { sed -n "s/^$1=//p" "$PK_STATE_DIR/state" 2>/dev/null | tail -n1; }

pk_state_set() {  # record KEY=VALUE in ~/.phone-kit/state
  if ((PK_DRY)); then printf '[dry-run] record %s=%s\n' "$1" "$2"; return 0; fi
  local f="$PK_STATE_DIR/state"
  mkdir -p "$PK_STATE_DIR"
  { grep -v "^$1=" "$f" 2>/dev/null || true; printf '%s=%s\n' "$1" "$2"; } > "$f.tmp"
  mv "$f.tmp" "$f"
}

pk_copy() {  # pk_copy SRC DEST [MODE]: copy only when the content differs
  if cmp -s "$1" "$2"; then pk_log "Up to date: $2"; return 0; fi
  pk_run mkdir -p "$(dirname "$2")"
  pk_run cp "$1" "$2"
  if [[ -n "${3:-}" ]]; then pk_run chmod "$3" "$2"; fi
}

# Ubuntu's root folder as seen from Termux. proot-distro 5 uses
# containers/<name>/rootfs; older versions used installed-rootfs/<name>
# (migrated on first login). Prints nothing and fails if not installed.
pk_rootfs() {
  local d
  for d in "$PK_PD_DIR/containers/$PK_DISTRO/rootfs" "$PK_PD_DIR/installed-rootfs/$PK_DISTRO"; do
    [[ -d "$d/usr" ]] && { printf '%s' "$d"; return 0; }
  done
  return 1
}

pk_login_argv() {  # the proot-distro login words: isolated unless PHONE_ISOLATED=0
  PK_LOGIN=(proot-distro login "$PK_DISTRO")
  if ((PK_ISOLATED)); then PK_LOGIN+=(--isolated); fi
  PK_LOGIN+=(--)
}

pk_login() { pk_login_argv; "${PK_LOGIN[@]}" "$@"; }  # pk_login COMMAND...: run it inside Ubuntu

# Run a bash command line inside Ubuntu as root, with Claude Code on PATH.
# pk_in_distro "commands" [timeout-seconds]
pk_in_distro() {
  pk_login_argv
  local login=("${PK_LOGIN[@]}" /bin/bash -c "export PATH=\"\$HOME/.local/bin:\$PATH\"; $1")
  if [[ -n "${2:-}" ]]; then timeout "$2" "${login[@]}"; else "${login[@]}"; fi
}

pk_claude_version() {
  pk_in_distro 'claude --version' 90 2>/dev/null | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n1
}

pk_version_ge() {  # pk_version_ge A B: true if A >= B
  [[ -n "$1" && "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" == "$2" ]]
}

pk_wake() {  # pk_wake lock|unlock (no-op without the Termux tools)
  pk_has "termux-wake-$1" && "termux-wake-$1"
  return 0
}
