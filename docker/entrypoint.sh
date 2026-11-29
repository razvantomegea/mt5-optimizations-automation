#!/usr/bin/env bash
# Wine sandbox entrypoint: Xvfb → optional broker login → install EA → heartbeat.
set -euo pipefail

export WINEPREFIX="${WINEPREFIX:-/opt/wine-prefix}"
export WINEARCH=win64
export WINEDLLOVERRIDES="${WINEDLLOVERRIDES:-mscoree,mshtml=}"
export DISPLAY="${DISPLAY:-:99}"
# Linux-side Python reads MT5 FILE_COMMON exports via APPDATA. Wine writes them
# under the prefix; without this, portfolio equity looks missing after a good test.
export APPDATA="${APPDATA:-${WINEPREFIX}/drive_c/users/root/AppData/Roaming}"

MT5_HOME="${MT5_HOME:-/opt/mt5}"
WORK_DIR="${WORK_DIR:-/opt/optimizer}"
EAS_SRC="${EAS_SRC:-/opt/eas}"
DATA_VOLUME="${DATA_VOLUME:-/data}"
MARKER="${DATA_VOLUME}/.mt5_login_done"
LOGIN_INI=""

cleanup_login_ini() {
  if [[ -n "$LOGIN_INI" ]]; then
    rm -f "$LOGIN_INI"
  fi
}
trap cleanup_login_ini EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

log() {
  echo "[mt5-sandbox] $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"
}

start_xvfb() {
  if xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then
    return 0
  fi
  if [[ "$DISPLAY" =~ ^:([0-9]+)(\.[0-9]+)?$ ]]; then
    local number="${BASH_REMATCH[1]}"
    local lock="/tmp/.X${number}-lock"
    if [[ -f "$lock" ]]; then
      local pid
      pid="$(tr -d '[:space:]' < "$lock")"
      if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
        local command_line
        command_line="$(tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null || true)"
        if [[ "$command_line" == *"Xvfb ${DISPLAY}"* ]]; then
          log "ERROR: Xvfb display ${DISPLAY} is locked by a running Xvfb process"
          exit 1
        fi
      fi
      log "Removing stale Xvfb display ${DISPLAY} lock"
      rm -f "$lock" "/tmp/.X11-unix/X${number}"
    fi
  fi
  log "Starting Xvfb on ${DISPLAY}"
  Xvfb "$DISPLAY" -screen 0 1280x720x24 -ac +extension GLX +render -noreset &
  local xvfb_pid=$!
  # Wait until the display is ready.
  for _ in $(seq 1 30); do
    if xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then
      return 0
    fi
    if ! kill -0 "$xvfb_pid" 2>/dev/null; then
      break
    fi
    sleep 0.5
  done
  log "ERROR: the virtual display Xvfb ${DISPLAY} did not start inside the container"
  log "Recreate the container (docker rm -f, then the start command). If it repeats, send these logs to support."
  exit 1
}

link_reports_to_volume() {
  mkdir -p "${DATA_VOLUME}/reports"
  local reports="${WORK_DIR}/reports"
  if [[ -L "$reports" ]]; then
    # Already a symlink — ensure it points at the volume.
    ln -sfn "${DATA_VOLUME}/reports" "$reports"
    return 0
  fi
  if [[ -d "$reports" ]]; then
    if [[ -n "$(ls -A "$reports" 2>/dev/null || true)" ]]; then
      log "ERROR: ${reports} is a non-empty directory; refuse to replace with volume symlink"
      log "Move contents to ${DATA_VOLUME}/reports and recreate the container"
      exit 1
    fi
    rmdir "$reports"
  elif [[ -e "$reports" ]]; then
    log "ERROR: ${reports} exists and is not a directory or symlink"
    exit 1
  fi
  ln -sfn "${DATA_VOLUME}/reports" "$reports"
}

# Copy the image's MT5 program files over the volume copy while keeping user
# data: tick history (Bases), tester cache/results, config, logs, MQL5, profiles.
refresh_mt5_program() {
  log "MT5_REFRESH_PROGRAM=1 — refreshing MT5 program files (keeping Bases, Tester, config, logs, MQL5, Profiles, Files)"
  (cd "$MT5_HOME" && tar \
    --exclude=./Bases --exclude=./bases \
    --exclude=./Tester --exclude=./tester \
    --exclude=./config --exclude=./Config \
    --exclude=./logs --exclude=./Logs \
    --exclude=./MQL5 --exclude=./Profiles --exclude=./Files \
    -cf - .) | tar -C "${DATA_VOLUME}/mt5" -xf -
  log "MT5 program refresh finished. Remove MT5_REFRESH_PROGRAM from the run command to stop refreshing on every boot."
}

ensure_portable_tree() {
  mkdir -p "$DATA_VOLUME"
  # Persist the portable MT5 tree + reports on the volume after first boot.
  # Prefer baked /opt/mt5; else a host-mounted tree at MT5_HOME (Windows copy).
  if [[ ! -f "${DATA_VOLUME}/mt5/terminal64.exe" ]]; then
    if [[ ! -f "${MT5_HOME}/terminal64.exe" ]]; then
      log "ERROR: no terminal64.exe at ${MT5_HOME} and none on volume"
      log "Bake MT5 into the image, or mount a Windows MT5 install at MT5_HOME"
      exit 1
    fi
    log "Seeding portable MT5 into ${DATA_VOLUME}/mt5 from ${MT5_HOME}"
    mkdir -p "${DATA_VOLUME}/mt5"
    cp -a "${MT5_HOME}/." "${DATA_VOLUME}/mt5/"
  elif [[ -f "${MT5_HOME}/terminal64.exe" ]]; then
    if [[ "${MT5_REFRESH_PROGRAM:-0}" == "1" ]]; then
      refresh_mt5_program
    elif ! cmp -s "${MT5_HOME}/terminal64.exe" "${DATA_VOLUME}/mt5/terminal64.exe"; then
      log "NOTE: the image ships a newer MT5 than the kept copy on the volume."
      log "Image updates change the worker code only. To upgrade MT5 keeping ticks and reports, recreate the container once with -e MT5_REFRESH_PROGRAM=1"
    fi
  fi
  export MT5_TERMINAL="${DATA_VOLUME}/mt5/terminal64.exe"
  export MT5_DATA_DIR="${DATA_VOLUME}/mt5"
  export MT5_PORTABLE=1
  # No default MT5_EXPERT — subscribers must set it in optimizer.env.
  export MT5_SET_DIR="${MT5_SET_DIR:-${DATA_VOLUME}/SetFiles}"
  mkdir -p "$MT5_SET_DIR" \
    "${DATA_VOLUME}/reports" \
    "${DATA_VOLUME}/Experts" \
    "${DATA_VOLUME}/mt5/MQL5/Experts" \
    "${DATA_VOLUME}/mt5/MQL5/Include"
  link_reports_to_volume
}

sync_broker_servers() {
  local source="${DATA_VOLUME}/Broker/servers.dat"
  local target="${DATA_VOLUME}/mt5/config/servers.dat"
  if [[ ! -e "$source" ]]; then
    log "WARNING: ${source} not found. Copy servers.dat into your host Broker folder and add -v <host folder>/Broker:/data/Broker:ro to the start command; broker login may fail without it"
    return 0
  fi
  if [[ ! -s "$source" ]]; then
    log "ERROR: ${source} is empty. Copy servers.dat from File → Open Data Folder → config in a working MT5 terminal into your host Broker folder, mounted at ${DATA_VOLUME}/Broker"
    exit 1
  fi
  mkdir -p "$(dirname "$target")"
  if ! cmp -s "$source" "$target"; then
    cp "$source" "$target"
    log "Loaded broker server list from ${source}"
  fi
}

LOG_OFFSETS="${LOG_OFFSETS:-/tmp/mt5_log_offsets.json}"

# Record each retained journal's size so only lines written by the next login
# attempt are considered. Old logs from a previous account must never count.
snapshot_mt5_logs() {
  python3 - "$DATA_VOLUME/mt5/logs" "$LOG_OFFSETS" <<'PY'
import json
import sys
from pathlib import Path

logs_dir = Path(sys.argv[1])
sizes = {}
if logs_dir.is_dir():
    for path in logs_dir.glob("*.log"):
        try:
            sizes[path.name] = path.stat().st_size
        except OSError:
            pass
Path(sys.argv[2]).write_text(json.dumps(sizes), encoding="utf-8")
PY
}

broker_authorized() {
  local login="$1"
  local server="$2"
  # MT5 writes UTF-16LE journals: `'<login>': authorized on <server> ...`.
  # Match account AND server, only in bytes appended since snapshot_mt5_logs.
  python3 - "$DATA_VOLUME/mt5/logs" "$server" "$login" "$LOG_OFFSETS" <<'PY'
import json
import re
import sys
from pathlib import Path

logs_dir = Path(sys.argv[1])
server = sys.argv[2]
login = sys.argv[3]
try:
    offsets = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))
except (OSError, ValueError):
    offsets = {}
if not logs_dir.is_dir():
    raise SystemExit(1)
pattern = re.compile(
    r"(?<!\w)'?" + re.escape(login) + r"'?\s*:\s*authorized on\s+" + re.escape(server) + r"(?![\w-])",
    re.IGNORECASE,
)
for path in logs_dir.glob("*.log"):
    try:
        data = path.read_bytes()
    except OSError:
        continue
    start = offsets.get(path.name, 0)
    if start > len(data):  # rotated / truncated: treat whole file as new
        start = 0
    start -= start % 2  # keep UTF-16LE code units aligned
    fresh = data[start:]
    for encoding in ("utf-16le", "utf-8"):
        if pattern.search(fresh.decode(encoding, errors="ignore")):
            raise SystemExit(0)
raise SystemExit(1)
PY
}

broker_login() {
  # Previous images wrote this file to the persistent volume. Remove it even
  # when this boot skips login because the marker already exists.
  rm -f "${DATA_VOLUME}/mt5/config/login.ini"
  local login="${MT5_LOGIN:-}"
  local password="${MT5_PASSWORD:-}"
  local server="${MT5_SERVER:-}"
  if [[ -z "$login" || -z "$password" || -z "$server" ]]; then
    log "MT5_LOGIN/MT5_PASSWORD/MT5_SERVER not all set — skipping broker login"
    return 0
  fi
  local expected="${login}@${server}"
  if [[ -f "$MARKER" ]]; then
    local previous
    previous="$(tr -d '\r\n' < "$MARKER" || true)"
    if [[ "$previous" == "$expected" ]]; then
      log "Broker login already completed (marker=${expected})"
      return 0
    fi
    log "Broker login marker mismatch (have='${previous}', want='${expected}') — re-authorizing"
    rm -f "$MARKER"
  fi
  log "Performing first-boot broker login (server=${server}, login=${login})"
  # /dev/shm is container memory, so a crash cannot leave a live-account
  # password in the persistent /data volume.
  local ini
  ini="$(mktemp /dev/shm/mt5-login.XXXXXX.ini)"
  LOGIN_INI="$ini"
  snapshot_mt5_logs
  # ASCII, no BOM — required for Wine MT5 /config parsing.
  cat > "$ini" <<EOF
[Common]
Login=${login}
Password=${password}
Server=${server}
ProxyEnable=0
KeepPrivate=1
NewsEnable=0

[StartUp]
ShutdownTerminal=1
EOF
  # ShutdownTerminal alone may not exit; timeout is expected. Do not use exit code.
  # MT5 ignores /config paths with forward slashes even though winepath resolves them.
  local wine_ini="Z:${ini//\//\\}"
  (cd "${DATA_VOLUME}/mt5" && timeout 180 wine terminal64.exe /portable "/config:${wine_ini}" ) || true
  wineserver -k || true
  cleanup_login_ini
  LOGIN_INI=""
  if broker_authorized "$login" "$server"; then
    printf '%s\n' "$expected" > "$MARKER"
    log "Broker login authorized (marker=${expected})"
  else
    log "WARNING: broker login not confirmed in MT5 logs — will retry on next boot"
    log "Heartbeat still starts so the worker can show online; check broker credentials and /data/Broker/servers.dat"
  fi
}

# Strategy Tester under Wine needs [Common] Login/Password/Server in every
# /config ini — [Tester] Login= alone exits with "account is not specified".
# Keep credentials in memory-backed shm so the worker can inject them after
# MT5_PASSWORD is unset from the process environment.
write_tester_common_auth() {
  local login="${MT5_LOGIN:-}"
  local password="${MT5_PASSWORD:-}"
  local server="${MT5_SERVER:-}"
  local out="/dev/shm/mt5_common_auth.ini"
  local old_umask
  rm -f "$out"
  if [[ -z "$login" || -z "$password" || -z "$server" ]]; then
    log "MT5_LOGIN/MT5_PASSWORD/MT5_SERVER not all set — Strategy Tester [Common] auth skipped"
    return 0
  fi
  # Create under umask 077 so a typical 022 host umask cannot leave the file
  # world-readable before chmod 600. Restore the previous umask afterwards.
  old_umask="$(umask)"
  umask 077
  cat > "$out" <<EOF
[Common]
Login=${login}
Password=${password}
Server=${server}
ProxyEnable=0
KeepPrivate=1
NewsEnable=0
EOF
  umask "$old_umask"
  chmod 600 "$out"
  log "Wrote Strategy Tester [Common] auth to ${out} (memory-backed)"
}

install_subscriber_experts() {
  local experts="${DATA_VOLUME}/mt5/MQL5/Experts"
  local src="${DATA_VOLUME}/Experts"
  if [[ ! -d "$src" ]]; then
    return 0
  fi
  local count=0
  shopt -s nullglob
  for ex5 in "${src}"/*.ex5; do
    cp -f "$ex5" "${experts}/$(basename "$ex5")"
    count=$((count + 1))
  done
  shopt -u nullglob
  if [[ "$count" -gt 0 ]]; then
    log "Installed ${count} .ex5 from ${src} into MQL5/Experts"
  fi
}

find_metaeditor() {
  # Windows NTFS mounts keep MetaEditor64.exe casing; Wine installs metaeditor64.exe.
  for candidate in \
    "${DATA_VOLUME}/mt5/metaeditor64.exe" \
    "${DATA_VOLUME}/mt5/MetaEditor64.exe"
  do
    if [[ -f "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

# Operator path: mount EA sources at /opt/eas; every top-level *.mq5 is compiled at boot.
install_and_compile_ea() {
  local experts="${DATA_VOLUME}/mt5/MQL5/Experts"
  local include_dir="${DATA_VOLUME}/mt5/MQL5/Include"
  if [[ ! -d "$EAS_SRC" ]]; then
    return 0
  fi
  if [[ -d "${EAS_SRC}/include" ]]; then
    cp -f "${EAS_SRC}/include/"*.mqh "${include_dir}/" 2>/dev/null || true
  fi
  local editor=""
  shopt -s nullglob
  for source in "${EAS_SRC}"/*.mq5; do
    local name
    name="$(basename "$source" .mq5)"
    cp -f "$source" "${experts}/${name}.mq5"
    if [[ -f "${experts}/${name}.ex5" ]] && [[ "${experts}/${name}.ex5" -nt "${experts}/${name}.mq5" ]]; then
      log "${name}.ex5 already up to date"
      continue
    fi
    if [[ -z "$editor" ]] && ! editor="$(find_metaeditor)"; then
      log "ERROR: MetaEditor not found under ${DATA_VOLUME}/mt5"
      exit 1
    fi
    log "Compiling ${name}.mq5…"
    (
      cd "$WORK_DIR"
      python3 - "${experts}/${name}.mq5" "$editor" "${DATA_VOLUME}/mt5/${name}_compile.log" <<'PY'
import sys
from pathlib import Path
from mt5_tester_runtime import compile_mql5
compile_mql5(source_path=Path(sys.argv[1]), editor=Path(sys.argv[2]), log_path=Path(sys.argv[3]))
print("compiled ok")
PY
    )
    log "Compiled ${name}.mq5"
  done
  shopt -u nullglob
}

warn_missing_expert() {
  local expert="${MT5_EXPERT:-}"
  if [[ -z "$expert" ]]; then
    log "WARNING: MT5_EXPERT is not set — dashboard Start/Resume will fail until it is"
    return 0
  fi
  if [[ ! -f "${DATA_VOLUME}/mt5/MQL5/Experts/${expert}" ]]; then
    log "WARNING: ${expert} not found in MQL5/Experts — mount it under /data/Experts or compile via /opt/eas"
  fi
}

warn_small_shm() {
  # POSIX df (-P) keeps the KB size in column 2 even when the mount path is long.
  local shm_kb
  shm_kb="$(df -Pk /dev/shm 2>/dev/null | awk 'NR==2 {print $2}')" || true
  if [[ ! "${shm_kb}" =~ ^[0-9]+$ ]]; then
    log "WARNING: could not read /dev/shm size; expected --shm-size=2g on docker run"
  elif [[ "${shm_kb}" -lt 524288 ]]; then
    log "WARNING: /dev/shm is ${shm_kb} KB (Docker default is 64 MB). Recreate with --shm-size=2g"
  fi
}

start_xvfb
warn_small_shm
ensure_portable_tree
sync_broker_servers
broker_login
write_tester_common_auth
unset MT5_PASSWORD
install_subscriber_experts
install_and_compile_ea
warn_missing_expert

if [[ -z "${POSITIONRELAY_USER_ID:-}" ]]; then
  log "ERROR: POSITIONRELAY_USER_ID is not set. Add it to optimizer.env in your host optimizer folder and pass that file with --env-file"
  exit 1
fi

cd "$WORK_DIR"
# Surface the host the heartbeat will call (env override or image default).
log "PositionRelay API base: ${POSITIONRELAY_API_BASE_URL:-https://positionrelay.com}"
log "Starting optimizer heartbeat (image ${OPTIMIZER_IMAGE_VERSION:-unknown})"
exec python3 mt5_heartbeat.py
