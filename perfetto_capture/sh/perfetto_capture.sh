#!/usr/bin/env bash
#
# perfetto_capture.sh
#
# Capture a Perfetto trace on an Android 13+ device via adb.
# Mirrors the behaviour of py/perfetto_capture.py (same CLI semantics).
#
# Usage examples:
#     bash sh/perfetto_capture.sh -d 10 -v
#     bash sh/perfetto_capture.sh -d 30 -p sched -n mytrace
#     bash sh/perfetto_capture.sh -d 5 --dry-run
#
# Output: ./traces/<timestamp>/<name>.perfetto-trace
# Open with https://ui.perfetto.dev

set -euo pipefail

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# THIS_DIR = repo_root/sh  ;  PARENT_DIR = repo_root (where configs/ lives)
PARENT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# On-device locations (Android 13+ convention)
DEVICE_CFG_DIR="/data/misc/perfetto-configs"              # staged textproto config dir (persistent)
DEVICE_CFG="$DEVICE_CFG_DIR/perfetto_cfg.pbtx"           # staged textproto config
DEVICE_OUT="/data/misc/perfetto-traces/trace.pb"         # perfetto output file


# ---------------------------------------------------------------------------
# Ctrl+C trap
#
# Without `adb shell -t`, perfetto on the device has no PTY. When the user
# presses Ctrl+C, adb forward a hard SIGTERM/SIGKILL that perfetto cannot
# catch — the trace.pb loses its footer and becomes unparseable.
#
# We install a trap that simply flips a flag. The perfetto invocation uses
# `adb shell -t`, so Ctrl+C is forwarded as SIGINT to perfetto itself, which
# then flushes its ring buffer and writes the footer before exiting.
# After the perfetto call returns, main() checks the flag and still pulls
# the (now valid, but shorter) trace so the user gets something useful.
# ---------------------------------------------------------------------------
INTERRUPTED=0
on_sigint() {
  INTERRUPTED=1
  # Do NOT exit here — let main() continue to pull.
}
trap on_sigint SIGINT


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

usage() {
  cat <<EOF
usage: $0 [OPTIONS]

Capture a Perfetto trace on an Android 13+ device via adb.

options:
  -s SERIAL         adb device serial (required when multiple online)
  -o OUTDIR         local output directory (default ./traces/<timestamp>)
  -n NAME           trace file stem (default perfetto_<preset>)
  -d DURATION_SEC   trace duration in seconds (default 10)
  -p PRESET         config preset name -> configs/<preset>.pbtx (default base)
  -c CONFIG         absolute path to custom .pbtx (highest priority)
  --no-pull         run on device but do not pull trace to host
  --no-cleanup      do not remove device tmp config and trace.pb
  -v                verbose — print every adb command
  --dry-run         print final config + adb commands; do NOT execute
  -h                show this help

exit codes:  0 OK   1 param/adb error   2 empty trace output

Open traces with https://ui.perfetto.dev
EOF
}

adb_v() {
  # Print the adb command to stderr when VERBOSE=1, then run it.
  if [ "${VERBOSE:-0}" = "1" ]; then
    echo "\$ adb $*" >&2
  fi
  adb "$@"
}

die()  { echo "[ERROR] $*" >&2; exit 1; }
die2() { echo "[ERROR] $*" >&2; exit 2; }

SERIAL=""
OUTDIR=""
NAME=""
DURATION=10
PRESET="base"
CONFIG=""
NO_PULL=0
NO_CLEANUP=0
VERBOSE=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -s) SERIAL="$2"; shift 2 ;;
    -o) OUTDIR="$2"; shift 2 ;;
    -n) NAME="$2"; shift 2 ;;
    -d) DURATION="$2"; shift 2 ;;
    -p) PRESET="$2"; shift 2 ;;
    -c) CONFIG="$2"; shift 2 ;;
    --no-pull)    NO_PULL=1; shift ;;
    --no-cleanup) NO_CLEANUP=1; shift ;;
    -v) VERBOSE=1; shift ;;
    --dry-run)    DRY_RUN=1; shift ;;
    -h|--help)    usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

# Build adb flags once so -s is always injected consistently
ADB_ARGS=()
if [ -n "$SERIAL" ]; then
  ADB_ARGS=(-s "$SERIAL")
fi


# ---------------------------------------------------------------------------
# Pre-flight checks
# ---------------------------------------------------------------------------

require_adb() {
  command -v adb >/dev/null 2>&1 \
    || die "adb not found in PATH. Install Android platform-tools first."
}

require_device() {
  adb "${ADB_ARGS[@]}" get-state 2>/dev/null | grep -q "device" \
    || {
         echo "[ERROR] device offline or not connected. adb devices:" >&2
         adb "${ADB_ARGS[@]}" devices >&2
         exit 1
       }
}

require_perfetto() {
  local p
  p="$(adb "${ADB_ARGS[@]}" shell 'which perfetto' 2>/dev/null | tr -d '\r')"
  [[ "$p" == *perfetto* ]] \
    || die "perfetto not found on device. Requires Android 13+ /system/bin/perfetto."
}


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

# Patch the `duration_ms:` line in a textproto file.
# We use awk so this works on every POSIX awk (macOS / Linux).
patch_duration() {
  local in="$1" ms="$2"
  awk -v ms="$ms" '
    # Match any "duration_ms: <number>" line and substitute the number.
    /^[[:space:]]*duration_ms[[:space:]]*:/ { print "duration_ms: " ms; next }
    { print }
  ' "$in"
}

resolve_config_path() {
  # Priority: -c > -p > default -p base
  if [ -n "$CONFIG" ]; then
    [ -f "$CONFIG" ] || die "custom config not found: $CONFIG"
    echo "$CONFIG"
    return
  fi

  local cand="$PARENT_DIR/configs/$PRESET.pbtx"
  if [ ! -f "$cand" ]; then
    local_list=()
    for f in "$PARENT_DIR"/configs/*.pbtx; do
      [ -f "$f" ] || continue
      local_list+=("$(basename "$f" .pbtx)")
    done
    [ ${#local_list[@]} -eq 0 ] && die "no presets found under $PARENT_DIR/configs"
    die "preset '$PRESET' not found. available: ${local_list[*]}"
  fi
  echo "$cand"
}


# ---------------------------------------------------------------------------
# Main capture flow
# ---------------------------------------------------------------------------

main() {
  require_adb
  require_device
  require_perfetto

  local cfg_path local_ms local_tmp name
  cfg_path="$(resolve_config_path)"
  local_ms=$(( DURATION * 1000 ))
  name="${NAME:-perfetto_${PRESET}}"

  # Write the patched config into a local temp file, then adb push it.
  # Perfetto on the device cannot reliably read piped stdin over adb shell.
  local_tmp="$(mktemp "${TMPDIR:-/tmp}/perfetto_cfg_XXXX.pbtx")"
  patch_duration "$cfg_path" "$local_ms" > "$local_tmp"

  # --- dry-run: show what WOULD happen -------------------------------
  if [ "$DRY_RUN" = "1" ]; then
    echo "===== RESOLVED CONFIG ====="
    echo "  source : $cfg_path"
    echo "  preset : $PRESET"
    echo "  dur(s) : $DURATION"
    echo "  name   : $name"
    echo "===== FINAL PBTX ====="
    cat "$local_tmp"
    echo "===== ADB COMMANDS (planned) ====="
    echo "  adb ${ADB_ARGS[*]} push $local_tmp $DEVICE_CFG"
    echo "  adb ${ADB_ARGS[*]} shell rm -f $DEVICE_OUT"
    echo "  adb ${ADB_ARGS[*]} shell \"perfetto -c $DEVICE_CFG --txt -o $DEVICE_OUT\"  # blocking"
    if [ "$NO_PULL" -eq 0 ]; then
      echo "  adb ${ADB_ARGS[*]} pull $DEVICE_OUT <outdir>/${name}.perfetto-trace"
    fi
    if [ "$NO_CLEANUP" -eq 0 ]; then
      echo "  adb ${ADB_ARGS[*]} shell rm -f $DEVICE_CFG $DEVICE_OUT"
    fi
    rm -f "$local_tmp"
    return 0
  fi

  # --- 1) Ensure staging dir exists, then push config ----------------
  adb_v "${ADB_ARGS[@]}" shell "mkdir -p $DEVICE_CFG_DIR" >/dev/null
  adb_v "${ADB_ARGS[@]}" push "$local_tmp" "$DEVICE_CFG" >/dev/null
  rm -f "$local_tmp"

  # --- 2) Remove any stale output ------------------------------------
  adb_v "${ADB_ARGS[@]}" shell "rm -f $DEVICE_OUT" >/dev/null

  # --- 3) Run perfetto (blocking — exits when duration_ms expires) ----
  # `adb shell -t` allocates a PTY so perfetto can handle SIGINT (Ctrl+C)
  # gracefully. Older adb (< 1.0.42) silently ignores -t, so we always pass it.
  local start_s end_s elapsed
  start_s=$(date +%s.%N)
  # Perfetto writes stderr diagnostics; we let it surface when VERBOSE=1.
  adb_v "${ADB_ARGS[@]}" shell -t \
    "perfetto -c $DEVICE_CFG --txt -o $DEVICE_OUT" || true
  end_s=$(date +%s.%N)
  elapsed=$(awk -v s="$start_s" -v e="$end_s" 'BEGIN{printf "%.1f", e-s}')

  # Perfetto returns 130 when terminated by SIGINT; treat that as "interrupted".
  if [ "$INTERRUPTED" -eq 1 ]; then
    echo "[WARN] Ctrl+C caught. Pulling whatever perfetto flushed (trace is shorter than requested)." >&2
  fi

  # --- 4) Verify non-empty trace on the device -----------------------
  local sz
  sz="$(adb "${ADB_ARGS[@]}" shell "stat -c %s $DEVICE_OUT 2>/dev/null || echo 0" \
        | tr -d '\r')"
  sz="${sz:-0}"
  if [ "$sz" -le 0 ]; then
    [ "$NO_CLEANUP" -eq 0 ] \
      && adb "${ADB_ARGS[@]}" shell "rm -f $DEVICE_CFG" >/dev/null 2>&1 || true
    die2 \
      "trace output is empty. check config / tracefs / perfetto data sources. use --dry-run."
  fi

  # --- 5) Pull trace to the host -------------------------------------
  local outdir local_out host_sz
  if [ -n "$OUTDIR" ]; then
    outdir="$OUTDIR"
  else
    local ts
    ts="$(date +%Y%m%d_%H%M%S)"
    outdir="$PARENT_DIR/traces/$ts"
  fi
  mkdir -p "$outdir"
  outdir="$(cd "$outdir" && pwd)"
  local_out="$outdir/${name}.perfetto-trace"

  host_sz="N/A"
  if [ "$NO_PULL" -eq 0 ]; then
    adb_v "${ADB_ARGS[@]}" pull "$DEVICE_OUT" "$local_out" >/dev/null
    host_sz=$(stat -c %s "$local_out" 2>/dev/null || echo 0)
  fi

  # --- 6) Cleanup ----------------------------------------------------
  if [ "$NO_CLEANUP" -eq 0 ]; then
    adb_v "${ADB_ARGS[@]}" shell "rm -f $DEVICE_CFG $DEVICE_OUT" >/dev/null 2>&1 || true
  fi

  # --- Done ---------------------------------------------------------
  echo "OK: $local_out  (device=${sz}B, host=${host_sz}B, ${elapsed}s)"
  echo "Open in Perfetto UI: https://ui.perfetto.dev"
}

main "$@"
