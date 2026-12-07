#!/bin/sh
# VoltCage QNX - cross-compile all 4 QNX 8.0 x86_64 binaries on Linux / WSL / macOS.
# Uses QNX_SDP_ROOT if set, otherwise ~/qnx800.
set -e
QNX_SDP_ROOT="${QNX_SDP_ROOT:-$HOME/qnx800}"
if [ ! -f "$QNX_SDP_ROOT/qnxsdp-env.sh" ]; then
  echo "ERROR: $QNX_SDP_ROOT/qnxsdp-env.sh not found. Set QNX_SDP_ROOT." >&2
  exit 1
fi
. "$QNX_SDP_ROOT/qnxsdp-env.sh" >/dev/null
echo "=== qcc -V ==="
qcc -V 2>&1 || true
cd "$(dirname "$0")/../qnx_target"
make "$@"
for f in evse_safety_rm evse_ai_advisor evse_supervisor evse_fault_cli; do
  test -f "build/$f" || { echo "MISSING $f" >&2; exit 1; }
  echo "  qnx_target/build/$f"
done
echo "BUILD OK"
