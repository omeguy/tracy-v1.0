FROM omegatega/mt5-exness:latest

ENV WINEARCH=win64
ENV WINEPREFIX=/opt/mt5/wineprefix
ENV DISPLAY=:0
ENV WINEDEBUG=-all

# Stop Wine debugger popups
ENV WINEDLLOVERRIDES="winedbg.exe=d"
ENV WINE_DISABLE_CRASH_DIALOG=1

# Make Python logs UTF-8 clean inside Wine
ENV PYTHONUTF8=1
ENV PYTHONIOENCODING=utf-8

# ✅ Critical for engine subprocess imports under Wine
ENV PYTHONPATH="Z:\\opt\\tracy"

SHELL ["/bin/bash", "-lc"]

WORKDIR /opt/tracy
COPY . /opt/tracy

# deps (winetricks + unzip + downloads + line endings + VNC)
RUN apt-get update && apt-get install -y --no-install-recommends \
    wget ca-certificates cabextract unzip xz-utils dos2unix x11vnc \
 && dos2unix /opt/tracy/docker/start_all.sh || true \
 && chmod +x /opt/tracy/docker/start_all.sh \
 && rm -rf /var/lib/apt/lists/*

# winetricks
RUN wget -O /usr/local/bin/winetricks \
      https://raw.githubusercontent.com/Winetricks/winetricks/master/src/winetricks \
  && chmod +x /usr/local/bin/winetricks

ARG PY_VER=3.10.11
ENV PY_WIN_DIR="C:\\Python310"
ENV PY_LINUX_DIR="/opt/mt5/wineprefix/drive_c/Python310"

# default runtime env (override with --env-file)
ENV ENGINE_LOG_ECHO=1

RUN set -eux; \
    mkdir -p "$WINEPREFIX" /tmp/.X11-unix; \
    rm -f /tmp/.X0-lock /tmp/.X11-unix/X0 || true; \
    echo "🖥️ Starting Xvfb for installs..."; \
    Xvfb :0 -screen 0 1024x768x24 -ac -nolisten tcp & XVFB_PID=$!; \
    sleep 2; \
    wineboot --init; \
    echo "🧱 Installing VC runtime..."; \
    winetricks -q vcrun2019; \
    \
    echo "⬇️ Downloading Python EMBED zip..."; \
    wget -O /tmp/py.zip "https://www.python.org/ftp/python/${PY_VER}/python-${PY_VER}-embed-amd64.zip"; \
    rm -rf "$PY_LINUX_DIR"; \
    mkdir -p "$PY_LINUX_DIR"; \
    unzip -q /tmp/py.zip -d "$PY_LINUX_DIR"; \
    rm -f /tmp/py.zip; \
    \
    echo "🛠 Enabling site-packages..."; \
    if [ -f "$PY_LINUX_DIR/python310._pth" ]; then \
      sed -i 's/^#import site/import site/' "$PY_LINUX_DIR/python310._pth" || true; \
      grep -q 'Lib\\site-packages' "$PY_LINUX_DIR/python310._pth" || echo 'Lib\\site-packages' >> "$PY_LINUX_DIR/python310._pth"; \
    fi; \
    \
    echo "📦 Installing pip..."; \
    wget -O /tmp/get-pip.py https://bootstrap.pypa.io/get-pip.py; \
    wine "$PY_WIN_DIR\\python.exe" "Z:\\tmp\\get-pip.py"; \
    rm -f /tmp/get-pip.py; \
    \
    echo "📦 Installing requirements..."; \
    wine "$PY_WIN_DIR\\python.exe" -m pip install --no-cache-dir -r "Z:\\opt\\tracy\\requirements.txt"; \
    \
    echo "🧹 Stopping Xvfb..."; \
    kill "$XVFB_PID" || true; \
    wait "$XVFB_PID" || true; \
    wineserver -k || true

EXPOSE 8000 5900

CMD ["/bin/bash","-lc","/opt/tracy/docker/start_all.sh"]
