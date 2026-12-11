#!/usr/bin/env bash
# phone-agent-kit / device-check.sh
#
# Reports what this phone can run: chip and cores, RAM, storage, GPU, Android
# version, battery and temperatures, the Claude Code version in Ubuntu, and the
# largest local AI model (4-bit) that should fit in free RAM right now.
#
# Read-only: it changes no settings. It writes a JSON and a text report to
# ~/.phone-kit/reports/ and copies the JSON into the sandbox
# (/root/phone/device-report.json) so Claude can read it.
#
# Usage: bash device-check.sh [--json] [--no-claude] [--no-sandbox-copy] [--out DIR]

set -uo pipefail   # no -e: a missing sensor must not stop the report
KIT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=lib/common.sh
. "$KIT_DIR/lib/common.sh"

SYS="${DEVCHECK_SYSROOT:-}"            # test hook: fake /sys and /proc root
OUT_DIR="$PK_STATE_DIR/reports"
ROOTFS=$(pk_rootfs) || ROOTFS=""
JSON_ONLY=0 WITH_CLAUDE=1 SANDBOX_COPY=1

while (($#)); do
  case "$1" in
    --json) JSON_ONLY=1 ;;
    --no-claude) WITH_CLAUDE=0 ;;
    --no-sandbox-copy) SANDBOX_COPY=0 ;;
    --out) OUT_DIR="${2:?--out needs a folder}"; shift ;;
    -h|--help) pk_help "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

# ---------- helpers ----------
rd()   { local v; { IFS= read -r v || [[ -n "$v" ]]; } 2>/dev/null < "$SYS$1" && printf '%s' "$v"; }
prop() { getprop "$1" 2>/dev/null; }
js()   { # JSON string, or null when empty
  [[ -n "${1:-}" ]] || { printf 'null'; return; }
  local s; s=$(printf '%s' "$1" | tr -d '\000-\010\013\014\016-\037')
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\t'/\\t}; s=${s//$'\n'/\\n}; s=${s//$'\r'/}
  printf '"%s"' "$s"
}
jn()   { [[ "${1:-}" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] && printf '%s' "$1" || printf 'null'; }
jb()   { [[ "${1:-}" == 1 ]] && printf 'true' || printf 'false'; }
join() { local IFS=,; printf '%s' "$*"; }
kv()   { # kv KEY <<< "json text": value of a flat JSON key
  sed -n "s/.*\"$1\": *\"\{0,1\}\([^\",}]*\).*/\1/p" | head -n1
}

# ---------- device and Android ----------
manufacturer=$(prop ro.product.manufacturer); model=$(prop ro.product.model)
android=$(prop ro.build.version.release); sdk=$(prop ro.build.version.sdk)
patch=$(prop ro.build.version.security_patch)
soc_vendor=$(prop ro.soc.manufacturer); soc_model=$(prop ro.soc.model)
platform=$(prop ro.board.platform)
kernel=$(uname -r); arch=$(uname -m)

# ---------- CPU ----------
mhz() { [[ "${1:-}" =~ ^[0-9]+$ ]] && echo $(($1 / 1000)); }
cores=() maxes=()
for d in "$SYS"/sys/devices/system/cpu/cpu[0-9]*; do
  [[ -d "$d" ]] || continue
  id=${d##*cpu}; p=${d#"$SYS"}
  online=$(rd "$p/online"); online=${online:-1}
  mx=$(rd "$p/cpufreq/cpuinfo_max_freq"); mn=$(rd "$p/cpufreq/cpuinfo_min_freq")
  cur=$(rd "$p/cpufreq/scaling_cur_freq")
  mx=$(mhz "$mx"); mn=$(mhz "$mn"); cur=$(mhz "$cur")
  [[ -n "$mx" ]] && maxes+=("$mx")
  cores+=("{\"id\":$(jn "$id"),\"online\":$(jb "$online"),\"min_mhz\":$(jn "$mn"),\"max_mhz\":$(jn "$mx"),\"cur_mhz\":$(jn "$cur")}")
done
core_count=${#cores[@]}
((core_count)) || core_count=$(nproc 2>/dev/null || echo 0)
clusters=$( ((${#maxes[@]})) && printf '%s\n' "${maxes[@]}" | sort -n | uniq -c \
            | awk '{printf "%s%sx %s MHz", (NR>1?" + ":""), $1, $2}')

# ---------- memory and storage ----------
read -r mem_total mem_avail swap_total swap_free < <(
  awk '/^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ {v[$1]=int($2/1024)}
       END {print v["MemTotal:"]+0, v["MemAvailable:"]+0, v["SwapTotal:"]+0, v["SwapFree:"]+0}' \
      "$SYS/proc/meminfo" 2>/dev/null || echo "0 0 0 0")
df_mb() { df -Pk "$1" 2>/dev/null | awk 'NR==2 {print int($2/1024), int($4/1024)}'; }
read -r disk_total disk_free < <(df_mb "$HOME")
shared_total="" shared_free=""
[[ -d "$HOME/storage/shared" ]] && read -r shared_total shared_free < <(df_mb "$HOME/storage/shared/")

# ---------- GPU ----------
egl=$(prop ro.hardware.egl); vk_hal=$(prop ro.hardware.vulkan)
gpuinfo=$(rd /sys/class/misc/mali0/device/gpuinfo)
vk_name="" vk_api=""
if pk_has vulkaninfo; then
  vk=$(timeout 20 vulkaninfo --summary 2>/dev/null)
  vk_name=$(awk -F'= ' '/deviceName/ {print $2; exit}' <<<"$vk")
  vk_api=$(awk -F'= ' '/apiVersion/ {print $2; exit}' <<<"$vk")
fi

# ---------- battery ----------
bat_src="" bat_pct="" bat_temp="" bat_status="" bat_health=""
if pk_has termux-battery-status && bj=$(timeout 10 termux-battery-status 2>/dev/null) && [[ -n "$bj" ]]; then
  bat_src="termux-api"
  bat_pct=$(kv percentage <<<"$bj"); bat_temp=$(kv temperature <<<"$bj")
  bat_status=$(kv status <<<"$bj"); bat_health=$(kv health <<<"$bj")
else
  b=/sys/class/power_supply/battery
  bat_pct=$(rd "$b/capacity")
  if [[ -n "$bat_pct" ]]; then
    bat_src="sysfs"; bat_status=$(rd "$b/status"); bat_health=$(rd "$b/health")
    t=$(rd "$b/temp"); [[ "$t" =~ ^-?[0-9]+$ ]] && bat_temp=$(awk -v t="$t" 'BEGIN{printf "%.1f", t/10}')
  fi
fi

# ---------- temperatures ----------
zones=() hot_c="" hot_zone=""
for z in "$SYS"/sys/class/thermal/thermal_zone*; do
  [[ -d "$z" ]] || continue
  p=${z#"$SYS"}; type=$(rd "$p/type"); raw=$(rd "$p/temp")
  [[ "$raw" =~ ^-?[0-9]+$ ]] || continue
  c=$(awk -v t="$raw" 'BEGIN{ if (t>=1000||t<=-1000) t/=1000; if (t<-40||t>150) exit 1; printf "%.1f", t }') || continue
  zones+=("{\"zone\":$(js "${z##*/}"),\"type\":$(js "$type"),\"celsius\":$c}")
  if [[ -z "$hot_c" ]] || awk -v a="$c" -v b="$hot_c" 'BEGIN{exit !(a>b)}'; then hot_c=$c hot_zone=$type; fi
done

# ---------- Claude Code in Ubuntu (phase 0) ----------
claude_ver="" claude_ok=0 ubuntu=0
[[ -n "$ROOTFS" ]] && ubuntu=1
if ((WITH_CLAUDE && ubuntu)) && pk_has proot-distro; then
  claude_ver=$(pk_claude_version)
  pk_version_ge "$claude_ver" "$PK_MIN_CLAUDE" && claude_ok=1
fi

# ---------- local model suggestion ----------
# Budget: the smaller of 70% of available RAM and 50% of total RAM, minus
# ~0.75 GB for the runtime and context. A 4-bit (Q4_K_M) GGUF needs about
# 0.65 GB per billion parameters. Snap down to common model sizes.
read -r budget_gb max_params tier file_gb < <(awk -v avail="$mem_avail" -v total="$mem_total" 'BEGIN{
  b = avail*0.7; if (total*0.5 < b) b = total*0.5; b = b/1024 - 0.75; if (b < 0) b = 0
  p = b/0.65; n = split("0.5 1 1.5 2 3 4 7 8 12 14", s, " "); t = 0
  for (i = 1; i <= n; i++) if (s[i] <= p) t = s[i]
  printf "%.2f %.1f %s %.1f\n", b, p, t, t*0.65 }')
if [[ "$tier" == 0 ]]; then
  advice="Too little free RAM for a local model right now. Close apps and re-run."
else
  advice="Up to about ${tier}B parameters at 4-bit (Q4_K_M, ~${file_gb} GB file). Start smaller (1B to 2B) and measure speed and heat."
fi
((${disk_free:-0} < 4096)) && advice+=" Storage is low: keep at least 4 GB free for model files."

# ---------- JSON ----------
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
json=$(cat <<EOF
{
  "generated_at": $(js "$now"),
  "kit": "phone-agent-kit device-check 0.1",
  "device": {"manufacturer": $(js "$manufacturer"), "model": $(js "$model"), "android": $(js "$android"), "sdk": $(jn "$sdk"), "security_patch": $(js "$patch"), "kernel": $(js "$kernel"), "arch": $(js "$arch"), "termux_version": $(js "${TERMUX_VERSION:-}"), "termux_source": $(js "${TERMUX_APK_RELEASE:-}")},
  "soc": {"vendor": $(js "$soc_vendor"), "model": $(js "$soc_model"), "platform": $(js "$platform")},
  "cpu": {"cores": $(jn "$core_count"), "clusters": $(js "$clusters"), "per_core": [$(join "${cores[@]}")]},
  "memory_mb": {"total": $(jn "$mem_total"), "available": $(jn "$mem_avail"), "swap_total": $(jn "$swap_total"), "swap_free": $(jn "$swap_free")},
  "storage_mb": {"termux_total": $(jn "$disk_total"), "termux_free": $(jn "$disk_free"), "shared_total": $(jn "$shared_total"), "shared_free": $(jn "$shared_free")},
  "gpu": {"egl": $(js "$egl"), "vulkan_hal": $(js "$vk_hal"), "vulkan_device": $(js "$vk_name"), "vulkan_api": $(js "$vk_api"), "mali_gpuinfo": $(js "$gpuinfo")},
  "battery": {"source": $(js "$bat_src"), "percent": $(jn "$bat_pct"), "celsius": $(jn "$bat_temp"), "status": $(js "$bat_status"), "health": $(js "$bat_health")},
  "thermal": {"hottest_celsius": $(jn "$hot_c"), "hottest_zone": $(js "$hot_zone"), "zones": [$(join "${zones[@]}")]},
  "claude_code": {"ubuntu_installed": $(jb "$ubuntu"), "version": $(js "$claude_ver"), "meets_minimum": $(jb "$claude_ok"), "minimum": $(js "$PK_MIN_CLAUDE")},
  "local_model": {"ram_budget_gb": $(jn "$budget_gb"), "max_params_b_4bit": $(jn "$max_params"), "suggested_max_b": $(jn "$tier"), "advice": $(js "$advice")}
}
EOF
)

# ---------- text report ----------
na() { printf '%s' "${1:-n/a}"; }
report=$(cat <<EOF
Device check  $(date '+%Y-%m-%d %H:%M')
Phone      $(na "$manufacturer $model") | Android $(na "$android") (SDK $(na "$sdk")) | $arch
Chip       $(na "${soc_vendor:+$soc_vendor }$soc_model") platform $(na "$platform")
CPU        $core_count cores: $(na "$clusters")
RAM        ${mem_avail} MB free of ${mem_total} MB (swap ${swap_free}/${swap_total} MB)
Storage    $(na "$disk_free") MB free of $(na "$disk_total") MB for Termux
GPU        $(na "${vk_name:-$egl}") $( [[ -n "$vk_api" ]] && echo "(Vulkan $vk_api)" )
Battery    $(na "$bat_pct")% $(na "$bat_status"), $(na "$bat_temp") C [$(na "$bat_src")]
Hottest    $(na "$hot_c") C ($(na "$hot_zone")) across ${#zones[@]} sensors
Claude     $( ((ubuntu)) && echo "${claude_ver:-not found} (needs $PK_MIN_CLAUDE+: $( ((claude_ok)) && echo ok || echo NO))" || echo "Ubuntu not installed yet")
Model      $advice
EOF
)
[[ -n "$hot_c" ]] && awk -v t="$hot_c" 'BEGIN{exit !(t>=45)}' \
  && report+=$'\nWarning    The phone is hot. Let it cool before speed tests or long jobs.'

# ---------- save ----------
mkdir -p "$OUT_DIR"
stamp=$(date +%Y%m%d-%H%M%S)
printf '%s\n' "$json" > "$OUT_DIR/device-$stamp.json"
printf '%s\n' "$report" > "$OUT_DIR/device-$stamp.txt"
if ((SANDBOX_COPY)) && [[ -n "$ROOTFS" && -d "$ROOTFS$PK_SANDBOX" ]]; then
  # Claude can turn these into links that point at Termux's files: never write through one.
  if [[ -L "$ROOTFS/root" || -L "$ROOTFS$PK_SANDBOX" ]]; then
    pk_warn "Skipped the copy in the sandbox: $PK_SANDBOX is a link."
  else
    tmp=$(mktemp "$ROOTFS$PK_SANDBOX/.device-report.XXXXXX")
    printf '%s\n' "$json" > "$tmp"
    mv -f "$tmp" "$ROOTFS$PK_SANDBOX/device-report.json"   # replaces a planted link, never follows it
  fi
fi

if ((JSON_ONLY)); then
  printf '%s\n' "$json"
else
  printf '%s\n\nSaved: %s/device-%s.{json,txt}\n' "$report" "$OUT_DIR" "$stamp"
fi
