#!/usr/bin/env bash
# kDrive AppImage auto-updater
#
# Uses the same unauthenticated kStore update feed the official client uses
# (api.infomaniak.com) to fetch the latest Linux AppImage, verifies its
# SHA-256 checksum, and atomically replaces ~/.local/bin/kDrive.AppImage.
#
# Usage: kdrive-update [--no-restart]
#   --no-restart   don't restart the client after updating (it only restarts
#                  if it was already running)
#
# Intended to be driven by the systemd user timer kdrive-update.timer
# (~/.config/systemd/user/), but works fine standalone.
set -euo pipefail

APPIMAGE="${KDRIVE_APPIMAGE:-$HOME/.local/bin/kDrive.AppImage}"
API_URL="https://api.infomaniak.com/1/app-information/applications/version/no-auth"
CHANNEL="production"          # production | beta
PLATFORM="linux-amd"          # linux-amd | linux-arm
APP_NAME="com.infomaniak.drive"
STATE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/kdrive-update"
APPID_FILE="$STATE_DIR/appid"
RESTART=auto
[[ "${1:-}" == "--no-restart" ]] && RESTART=never

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# --- housekeeping -----------------------------------------------------------
mkdir -p "$STATE_DIR"
# Prevent overlapping runs (e.g. timer fires while a manual run is active)
exec 9>"$STATE_DIR/lock"
if ! flock -n 9; then
    log "Another kdrive-update run is in progress, exiting."
    exit 0
fi

if [[ ! -e "$APPIMAGE" ]]; then
    log "No kDrive AppImage found at $APPIMAGE - doing a fresh install."
fi

# --- current version (best effort, only used for logging) --------------------
current_version="unknown"
if [[ -x "$APPIMAGE" ]]; then
    current_version=$("$APPIMAGE" --version 2>/dev/null \
        | grep -oP 'version \K[0-9]+(\.[0-9]+)+' | head -n1 || true)
fi

# --- stable app id (mimics the client's persistent AppUid) -------------------
if [[ -s "$APPID_FILE" ]]; then
    appid=$(<"$APPID_FILE")
else
    appid=$(python3 -c 'import uuid; print(uuid.uuid4())')
    echo "$appid" >"$APPID_FILE"
fi

os_version=$(. /etc/os-release 2>/dev/null && echo "${VERSION_ID:-unknown}" || echo unknown)

# --- query the update feed ---------------------------------------------------
log "Checking for updates (installed: ${current_version:-unknown}) ..."
response=$(curl -fsS --retry 3 --retry-delay 5 --max-time 60 \
    -G "$API_URL" \
    --data-urlencode "appId=$appid" \
    --data-urlencode "channel=$CHANNEL" \
    --data-urlencode "platform=$PLATFORM" \
    --data-urlencode "os_version=$os_version" \
    --data-urlencode "store=kStore" \
    --data-urlencode "name=$APP_NAME" \
    --data-urlencode "app_version=${current_version:-0.0.0}" \
    2>/dev/null) || {
    log "ERROR: update feed unreachable, will try again on the next timer run."
    exit 1
}

read -r latest_tag download_url checksum <<<"$(python3 -c '
import json, sys
try:
    d = json.loads(sys.argv[1])["data"]
    print(d.get("tag", ""), d.get("download_link", ""), d.get("checksum", ""))
except Exception:
    sys.exit(1)
' "$response")" || { log "ERROR: could not parse update feed response."; exit 1; }

if [[ -z "$download_url" || -z "$checksum" ]]; then
    log "ERROR: update feed returned no download link/checksum."
    exit 1
fi

# --- is the installed AppImage already the latest? ---------------------------
if [[ -f "$APPIMAGE" ]] && [[ "$(sha256sum "$APPIMAGE" | cut -d' ' -f1)" == "$checksum" ]]; then
    log "Up to date: $latest_tag is already installed."
    exit 0
fi

# --- download, verify, install -----------------------------------------------
tmp_file="${APPIMAGE}.download.tmp"
log "Downloading $download_url ..."
if ! curl -fsS --retry 3 --retry-delay 5 -o "$tmp_file" "$download_url"; then
    rm -f "$tmp_file"
    log "ERROR: download failed, keeping current version."
    exit 1
fi

log "Verifying SHA-256 checksum ..."
if [[ "$(sha256sum "$tmp_file" | cut -d' ' -f1)" != "$checksum" ]]; then
    rm -f "$tmp_file"
    log "ERROR: checksum mismatch, keeping current version."
    exit 1
fi

chmod +x "$tmp_file"
# Keep a one-step rollback and swap atomically (safe even while running)
rm -f "${APPIMAGE}.bak"
[[ -f "$APPIMAGE" ]] && ln -f "$APPIMAGE" "${APPIMAGE}.bak"
mv -f "$tmp_file" "$APPIMAGE"
log "Installed kDrive $latest_tag -> $APPIMAGE (previous version kept at ${APPIMAGE}.bak)"

# --- restart the client if it was running ------------------------------------
if [[ "$RESTART" == "auto" ]] && pgrep -f -- "$APPIMAGE" >/dev/null 2>&1; then
    # Capture the session environment from the running instance so the
    # relaunch works even when we were started by a systemd user timer.
    env_args=()
    top_pid=$(pgrep -f -o -- "$APPIMAGE" || true)
    if [[ -n "${top_pid:-}" ]] && [[ -r "/proc/$top_pid/environ" ]]; then
        for var in DISPLAY WAYLAND_DISPLAY XDG_RUNTIME_DIR XDG_SESSION_TYPE \
                   XDG_CURRENT_DESKTOP DBUS_SESSION_BUS_ADDRESS XAUTHORITY; do
            val=$(tr '\0' '\n' <"/proc/$top_pid/environ" \
                  | grep -m1 "^${var}=" | cut -d= -f2- || true)
            [[ -n "$val" ]] && env_args+=("$var=$val")
        done
    fi

    log "Restarting kDrive ..."
    pkill -TERM -f -- "$APPIMAGE" 2>/dev/null || true
    pkill -TERM -f '\.mount_kDrive' 2>/dev/null || true
    for _ in $(seq 1 30); do
        pgrep -f -- "$APPIMAGE" >/dev/null 2>&1 || break
        pgrep -f '\.mount_kDrive' >/dev/null 2>&1 || break
        sleep 1
    done
    # 9>&- is critical: without it the app inherits the flock and blocks
    # all future update runs until it is stopped.
    if setsid -f env "${env_args[@]}" "$APPIMAGE" </dev/null >/dev/null 2>&1 9>&-; then
        log "kDrive restarted."
    else
        log "WARNING: could not relaunch kDrive automatically; please start it manually."
    fi
else
    log "kDrive was not running - it will use the new version on next launch."
fi

# --- desktop notification ------------------------------------------------------
if command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    notify-send -i kdrive-win "kDrive updated" "Updated to version $latest_tag." 2>/dev/null || true
fi

exit 0
