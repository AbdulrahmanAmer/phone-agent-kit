#!/usr/bin/env bash
# phone-agent-kit / uninstall.sh
#
# Undoes setup.sh:
#   1. Stops the wake word and removes its model, settings and start-at-boot file
#   2. Backs up the sandbox (/root/phone, your change log) to ~/phone-sandbox-<time>.tar.gz
#   3. Switches the phone bridge off (kill switch), removes the phone-wake, phone-rc,
#      phone-device-check and phone-bridge commands and the kit copy
#   4. Removes Ubuntu (with Claude Code, its sign-in and the sandbox), but only if
#      setup.sh installed it. If Ubuntu was there before, it prints what to remove.
#   5. Releases the wake lock and deletes ~/.phone-kit (logs, reports, state)
# Termux packages stay (proot-distro, python, pulseaudio, termux-api, bzip2) and so
# does the speech engine; the end of the run shows the commands to remove them.
#
# Usage: bash uninstall.sh [--dry-run] [--yes] [--keep-ubuntu] [--no-backup] [--keep-logs]

set -Eeuo pipefail
KIT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=lib/common.sh
. "$KIT_DIR/lib/common.sh"

ASSUME_YES=0 KEEP_UBUNTU=0 BACKUP=1 KEEP_LOGS=0
while (($#)); do
  case "$1" in
    --dry-run) PK_DRY=1 ;;
    -y|--yes) ASSUME_YES=1 ;;
    --keep-ubuntu) KEEP_UBUNTU=1 ;;
    --no-backup) BACKUP=0 ;;
    --keep-logs) KEEP_LOGS=1 ;;
    -h|--help) pk_help "$0"; exit 0 ;;
    *) pk_die "Unknown option: $1" ;;
  esac
  shift
done

pk_is_termux || pk_die "Run this inside Termux."

rootfs=$(pk_rootfs) || rootfs=""
remove_ubuntu=0
[[ -n "$rootfs" && "$(pk_state_get INSTALLED_UBUNTU)" == 1 ]] && ((!KEEP_UBUNTU)) && remove_ubuntu=1

pk_log "This removes the wake word, the phone-agent-kit commands$( ((remove_ubuntu)) && echo ', Ubuntu (with Claude Code, its sign-in and the sandbox)') and ~/.phone-kit."
((ASSUME_YES || PK_DRY)) || pk_ask "Continue?" || { pk_log "Cancelled. Nothing changed."; exit 0; }

wake="$PK_HOME/bin/phone-wake"
[[ -x "$wake" ]] || wake="$KIT_DIR/bin/phone-wake"
if ((PK_DRY)); then pk_run phone-wake remove; else bash "$wake" remove || pk_warn "Couldn't stop the wake word cleanly."; fi

if ((BACKUP)) && [[ -n "$rootfs" && -d "$rootfs$PK_SANDBOX" ]]; then
  pk_run tar -czf "$HOME/phone-sandbox-$(date +%Y%m%d-%H%M%S).tar.gz" -C "$rootfs$(dirname "$PK_SANDBOX")" "$(basename "$PK_SANDBOX")"
fi

if pk_has phone-bridge; then
  if ((PK_DRY)); then pk_run phone-bridge kill; else phone-bridge kill || pk_warn "Couldn't switch the bridge off cleanly."; fi
fi

for cmd in phone-wake phone-rc phone-device-check phone-bridge; do
  [[ -L "$PREFIX/bin/$cmd" || -e "$PREFIX/bin/$cmd" ]] && pk_run rm -f "$PREFIX/bin/$cmd"
done

if ((remove_ubuntu)); then
  pk_run proot-distro remove "$PK_DISTRO"
elif [[ -n "$rootfs" ]]; then
  pk_run rm -rf "$rootfs$(dirname "$PK_RC_SETTINGS")" "$rootfs$PK_SPOOL" "$rootfs/usr/local/bin/phone"
  cat <<'EOF'
Ubuntu was kept (it was there before setup, or you passed --keep-ubuntu).
To remove the rest by hand, run inside Ubuntu (proot-distro login ubuntu):
  claude auth logout
  rm -rf ~/.local/bin/claude ~/.local/share/claude ~/.claude ~/.claude.json
  rm -rf /root/phone        # the sandbox (backed up above)
EOF
fi

if ((PK_DRY)); then pk_run termux-wake-unlock; else pk_wake unlock; fi
((KEEP_LOGS)) || pk_run rm -rf "$PK_STATE_DIR"
[[ -d "$PK_HOME" ]] && pk_run rm -rf "$PK_HOME"   # last: this script may be running from it
cat <<'EOF'
Done. Optional, if nothing else uses them:
  pip uninstall -y sherpa-onnx sherpa-onnx-core
  pkg uninstall proot-distro pulseaudio termux-api android-tools cloudflared tmux
EOF
