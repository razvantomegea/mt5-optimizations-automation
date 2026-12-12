#!/usr/bin/env bash
# Install MetaTrader 5 under Wine into /opt/mt5 (portable layout).
# Follows MetaQuotes' mt5linux.sh recipe: wine-staging + WebView2 + win11 prefix.
# /auto still shows license dialogs; xdotool dismisses them under Xvfb.
set -euo pipefail

MT5_SETUP_URL="${MT5_SETUP_URL:-https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe}"
MT5_SETUP_SHA256="${MT5_SETUP_SHA256:-}"
WEBVIEW_URL="${WEBVIEW_URL:-https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/f2910a1e-e5a6-4f17-b52d-7faf525d17f8/MicrosoftEdgeWebview2Setup.exe}"
MT5_OPT="/opt/mt5"
WINEPREFIX="${WINEPREFIX:-/opt/wine-prefix}"
export WINEPREFIX WINEARCH=win64 WINEDLLOVERRIDES="mscoree,mshtml="
export DISPLAY="${DISPLAY:-:99}"
# Soft-GL overrides avoid GLXBadFBConfig under Xvfb (WineHQ FAQ / AskUbuntu).
export MESA_GL_VERSION_OVERRIDE="${MESA_GL_VERSION_OVERRIDE:-4.5}"
export LIBGL_ALWAYS_SOFTWARE="${LIBGL_ALWAYS_SOFTWARE:-1}"

mkdir -p /tmp/mt5-setup "$MT5_OPT" "$WINEPREFIX"
cd /tmp/mt5-setup

echo "[install-mt5] Initializing Wine prefix (win11)…"
wineboot --init
wineserver -w || true
winecfg -v win11 || true

echo "[install-mt5] Downloading WebView2 + MT5 installer…"
curl -fsSL -o webview2.exe "$WEBVIEW_URL"
curl -fsSL -o mt5setup.exe "$MT5_SETUP_URL"
ACTUAL_SHA="$(sha256sum mt5setup.exe | awk '{print $1}')"
echo "[install-mt5] mt5setup.exe sha256=${ACTUAL_SHA}"
if [[ -n "$MT5_SETUP_SHA256" ]]; then
  if [[ "${ACTUAL_SHA,,}" != "${MT5_SETUP_SHA256,,}" ]]; then
    echo "[install-mt5] ERROR: SHA-256 mismatch (expected ${MT5_SETUP_SHA256})" >&2
    exit 1
  fi
fi
echo "$ACTUAL_SHA" > /opt/mt5-setup.sha256

echo "[install-mt5] Installing WebView2 Runtime…"
set +e
timeout 300 wine webview2.exe /silent /install
echo "[install-mt5] webview2 exit=${?}"
set -e
# Do not `wineserver -w` here — Edge updater children can hang the build forever.
wineserver -k || true
sleep 2

dismiss_dialogs() {
  for _ in $(seq 1 180); do
    xdotool key --clearmodifiers Return 2>/dev/null || true
    xdotool key --clearmodifiers space 2>/dev/null || true
    xdotool key --clearmodifiers Tab 2>/dev/null || true
    xdotool key --clearmodifiers alt+n 2>/dev/null || true
    xdotool key --clearmodifiers alt+a 2>/dev/null || true
    xdotool key --clearmodifiers alt+f 2>/dev/null || true
    sleep 2
  done
}

find_terminal() {
  # Prefer the /auto target path when both C:\mt5 and Program Files exist.
  if [[ -f "${WINEPREFIX}/drive_c/mt5/terminal64.exe" ]]; then
    echo "${WINEPREFIX}/drive_c/mt5/terminal64.exe"
    return 0
  fi
  local found
  found="$(find "${WINEPREFIX}/drive_c" -name terminal64.exe 2>/dev/null | head -n 1 || true)"
  if [[ -n "$found" ]]; then
    echo "$found"
    return 0
  fi
  return 1
}

echo "[install-mt5] Running MT5 installer (MetaQuotes recipe; dismiss dialogs)…"
dismiss_dialogs &
DISMISS_PID=$!
set +e
# Prefer /auto /path when available; fall back to interactive (xdotool) only if
# no terminal was written. /auto often exits non-zero after a usable C:\mt5 tree
# exists; retrying interactive then installs a second copy under Program Files
# (stock Free Robots .mq5) and fails docker/check-image.sh.
wine mt5setup.exe /auto '/path:C:\mt5'
INSTALL_RC=$?
if [[ "$INSTALL_RC" -ne 0 ]]; then
  if find_terminal >/dev/null; then
    echo "[install-mt5] /auto exited ${INSTALL_RC} but terminal64.exe is present; skipping interactive retry"
  else
    echo "[install-mt5] /auto failed (rc=${INSTALL_RC}); retrying interactive…"
    wine mt5setup.exe
    INSTALL_RC=$?
  fi
fi
set -e
kill "$DISMISS_PID" 2>/dev/null || true
wait "$DISMISS_PID" 2>/dev/null || true
echo "[install-mt5] installer exit code=${INSTALL_RC}"

INSTALL_UNIX=""
DEADLINE=$((SECONDS + 240))
while (( SECONDS < DEADLINE )); do
  if INSTALL_UNIX="$(find_terminal)"; then
    echo "[install-mt5] terminal64.exe found at ${INSTALL_UNIX}"
    break
  fi
  sleep 5
done
if [[ -z "$INSTALL_UNIX" || ! -f "$INSTALL_UNIX" ]]; then
  echo "[install-mt5] ERROR: terminal64.exe not found after install" >&2
  find "${WINEPREFIX}/drive_c" -iname '*meta*' -o -iname '*mt5*' 2>/dev/null | head -n 80 || true
  exit 1
fi

INSTALL_DIR="$(dirname "$INSTALL_UNIX")"
wineserver -k || true
sleep 2

echo "[install-mt5] Copying portable tree to ${MT5_OPT}…"
cp -a "${INSTALL_DIR}/." "$MT5_OPT/"

echo "[install-mt5] Unpacking MQL5 standard library…"
cd "$MT5_OPT"
timeout 120 wine terminal64.exe /portable || true
wineserver -k || true
sleep 2

if [[ ! -f "$MT5_OPT/MQL5/Include/Trade/Trade.mqh" ]]; then
  for terminal_data in "$WINEPREFIX/drive_c/users/"*/AppData/Roaming/MetaQuotes/Terminal/*/MQL5; do
    if [[ -d "$terminal_data" ]]; then
      mkdir -p "$MT5_OPT/MQL5"
      cp -a "$terminal_data/." "$MT5_OPT/MQL5/"
      break
    fi
  done
fi
if [[ ! -f "$MT5_OPT/MQL5/Include/Trade/Trade.mqh" ]]; then
  echo "[install-mt5] WARNING: Trade.mqh still missing — compile may need a runtime login" >&2
else
  echo "[install-mt5] Standard library ready"
fi

# Runtime MT5 is /opt/mt5 only. Drop Wine-prefix installer copies so stock
# .mq5/.ex5 under Program Files or C:\mt5 cannot fail check-image.sh.
echo "[install-mt5] Removing Wine-prefix MT5 install copies…"
while IFS= read -r leftover; do
  [[ -n "$leftover" ]] || continue
  leftover_dir="$(dirname "$leftover")"
  echo "[install-mt5] rm -rf ${leftover_dir}"
  rm -rf "$leftover_dir"
done < <(find "${WINEPREFIX}/drive_c" -name terminal64.exe 2>/dev/null || true)
rm -rf "${WINEPREFIX}/drive_c/users/"*/AppData/Roaming/MetaQuotes/Terminal

mkdir -p "$MT5_OPT/config"
cat > "$MT5_OPT/config/common.ini" <<'EOF'
[Common]
ProxyEnable=0
NewsEnable=0
EOF

rm -rf /tmp/mt5-setup
echo "[install-mt5] Done."
ls -la "$MT5_OPT" | head -n 40
