#!/usr/bin/env bash
set -euo pipefail

echo "🚀 start_all.sh starting..."

# 1) Start MT5 (owns X/Xvfb)
START_MT5="${START_MT5:-1}"
if [ "${START_MT5}" = "1" ]; then
  echo "🚀 Starting MT5 (MT5 will manage X/Xvfb)..."
  /opt/mt5/start.sh &
  sleep "${MT5_STARTUP_SLEEP:-12}"
else
  echo "ℹ️ MT5 disabled (START_MT5=${START_MT5})"
fi

# 2) Display (fallback :0)
export DISPLAY="${DISPLAY:-:0}"
echo "🖥️ Using DISPLAY=${DISPLAY}"

# wait for X socket
DNUM="${DISPLAY#:}"
for i in {1..30}; do
  if [ -S "/tmp/.X11-unix/X${DNUM}" ]; then
    echo "✅ X socket ready on ${DISPLAY}"
    break
  fi
  echo "⏳ waiting for X socket on ${DISPLAY}..."
  sleep 1
done

# 3) Optional VNC
ENABLE_VNC="${ENABLE_VNC:-false}"
if [[ "${ENABLE_VNC,,}" == "true" ]]; then
  VNC_PORT="${VNC_PORT:-5900}"
  echo "🛰️ ENABLE_VNC=true → starting x11vnc on port ${VNC_PORT}"
  pkill -f "x11vnc.*-rfbport ${VNC_PORT}" >/dev/null 2>&1 || true
  x11vnc -display "${DISPLAY}" -forever -shared -rfbport "${VNC_PORT}" -nopw -bg || true
else
  echo "ℹ️ VNC disabled (ENABLE_VNC=${ENABLE_VNC})"
fi

# 4) Make imports work
export PYTHONPATH="${PYTHONPATH:-Z:\\opt\\tracy}"

echo "🚀 Starting Tracy API (ENGINE_AUTOSTART=${ENGINE_AUTOSTART:-1})..."
cd /opt/tracy

exec wine "C:\\Python310\\python.exe" -m uvicorn api.main:app \
  --host 0.0.0.0 --port 8000 --log-level "${UVICORN_LOG_LEVEL:-info}"
