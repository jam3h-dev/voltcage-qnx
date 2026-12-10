#!/bin/sh
# VoltCage QNX - cross-compile all 4 QNX 8.0 target binaries on Linux / WSL / macOS.
# Uses QNX_SDP_ROOT if set; otherwise probes ~/qnx800, /opt/qnx800, /c/qnx800, or a pre-sourced QNX environment.
set -e
TARGET_ARCH="${ARCH:-x86_64}"
for arg in "$@"; do
  case "$arg" in
    ARCH=*) TARGET_ARCH="${arg#ARCH=}" ;;
  esac
done
if [ -z "$TARGET_ARCH" ] || [ "$TARGET_ARCH" = "x86_64" ]; then
  BUILD_DIR="build"
else
  BUILD_DIR="build-$TARGET_ARCH"
fi
if [ -n "${QNX_SDP_ROOT:-}" ]; then
  if [ ! -f "$QNX_SDP_ROOT/qnxsdp-env.sh" ]; then
    echo "ERROR: $QNX_SDP_ROOT/qnxsdp-env.sh not found. Set QNX_SDP_ROOT." >&2
    exit 1
  fi
  . "$QNX_SDP_ROOT/qnxsdp-env.sh" >/dev/null
else
  FOUND_SDP=""
  for cand in "$HOME/qnx800" "/opt/qnx800" "/c/qnx800"; do
    if [ -f "$cand/qnxsdp-env.sh" ]; then
      FOUND_SDP="$cand"
      break
    fi
  done
  if [ -n "$FOUND_SDP" ]; then
    QNX_SDP_ROOT="$FOUND_SDP"
    export QNX_SDP_ROOT
    . "$QNX_SDP_ROOT/qnxsdp-env.sh" >/dev/null
  elif [ -n "${QNX_HOST:-}" ] && [ -n "${QNX_TARGET:-}" ] && command -v qcc >/dev/null 2>&1; then
    :
  else
    echo "ERROR: QNX SDP not found (checked \$HOME/qnx800, /opt/qnx800, /c/qnx800). Set QNX_SDP_ROOT or source qnxsdp-env.sh." >&2
    exit 1
  fi
fi
echo "=== qcc -V ==="
qcc -V 2>&1 || true
cd "$(dirname "$0")/../qnx_target"
make "$@"
for f in evse_safety_rm evse_ai_advisor evse_supervisor evse_fault_cli; do
  test -f "$BUILD_DIR/$f" || { echo "MISSING $BUILD_DIR/$f" >&2; exit 1; }
  echo "  qnx_target/$BUILD_DIR/$f"
done
echo "BUILD OK"
