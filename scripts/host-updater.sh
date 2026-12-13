#!/bin/sh
# OpenHusbandry host-side update watcher.
#
# Two jobs:
#   1. MANUAL: poll <repo>/data/.update-requested (written by the app's
#      Settings → System "Update now" button) and, when it appears, pull the
#      repo and rebuild the container.
#   2. AUTO: periodically check GitHub for a newer release; when
#      auto-update is enabled in data/.update-config and a newer version is
#      published, run the same pull + rebuild automatically.
#
# Progress is appended to <repo>/data/update.log, which the Settings page
# tails via /settings/update/status.
#
# Runtime support (auto-detected):
#   - podman (rootless or rootful): file I/O in ./data goes through
#     `podman unshare` so subuid-owned files can be written without chown.
#   - docker: file I/O in ./data goes through a throwaway alpine container
#     (container files are owned by UID 10001, not the host user).
#
# Install as a background service (systemd user service, OpenRC service on
# Alpine, or a nohup fallback where neither exists): ./scripts/install-updater.sh
set -u

REPO_DIR="${OPENHUSBANDRY_REPO:-}"
if [ -z "$REPO_DIR" ]; then
    # Derive from this script's location: <repo>/scripts/host-updater.sh
    REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
fi
DATA_DIR="$REPO_DIR/data"
REQUEST_FILE="$DATA_DIR/.update-requested"
CONFIG_FILE="$DATA_DIR/.update-config"
LOG_FILE="$DATA_DIR/update.log"
POLL_SECONDS="${OPENHUSBANDRY_UPDATE_POLL:-5}"
CHECK_HOURS="${OPENHUSBANDRY_UPDATE_CHECK_HOURS:-6}"
LOCK_FILE="/tmp/openhusbandry-update.lock"
GITHUB_LATEST="https://api.github.com/repos/cameronscomputers/OpenHusbandry/releases/latest"

RUNTIME=""
if command -v podman >/dev/null 2>&1; then
    RUNTIME="podman"
elif command -v docker >/dev/null 2>&1; then
    RUNTIME="docker"
fi

# --- file I/O helpers (data/ is owned by the container runtime, not us) ----

write_log() {
    # Append one timestamped line to data/update.log.
    line="$(date -u '+%Y-%m-%dT%H:%M:%SZ') $1"
    printf '%s\n' "$line"
    case "$RUNTIME" in
        podman)
            printf '%s\n' "$line" | podman unshare tee -a "$LOG_FILE" 9>&- >/dev/null 2>&1 \
                || { [ -e "$LOG_FILE" ] || printf '%s\n' "$line" >>"$LOG_FILE" 2>/dev/null; }
            ;;
        docker)
            printf '%s\n' "$line" | docker run --rm -i -v "$DATA_DIR:/data" alpine \
                tee -a /data/update.log >/dev/null 2>&1 9>&- \
                || { [ -e "$LOG_FILE" ] || printf '%s\n' "$line" >>"$LOG_FILE" 2>/dev/null; }
            ;;
        *)
            printf '%s\n' "$line" >>"$LOG_FILE" 2>/dev/null
            ;;
    esac
}

remove_file() {
    case "$RUNTIME" in
        podman) podman unshare rm -f "$1" 9>&- 2>/dev/null ;;
        docker) docker run --rm -v "$DATA_DIR:/data" alpine rm -f "/data/$(basename "$1")" 2>/dev/null 9>&- ;;
        *) rm -f "$1" 2>/dev/null ;;
    esac
}

write_request_file() {
    # Write the .update-requested JSON through the runtime (host user cannot
    # write into data/ directly — it is owned by the container runtime UID).
    # $1 = JSON content on stdin.
    case "$RUNTIME" in
        podman) podman unshare tee "$REQUEST_FILE" 9>&- >/dev/null ;;
        docker) docker run --rm -i -v "$DATA_DIR:/data" alpine \
                    sh -c 'cat > /data/.update-requested' >/dev/null 9>&- ;;
        *) cat >"$REQUEST_FILE" ;;
    esac
}

compose() {
    if [ "$RUNTIME" = "podman" ]; then
        (cd "$REPO_DIR" && podman compose "$@" 9>&-)
    elif [ "$RUNTIME" = "docker" ]; then
        (cd "$REPO_DIR" && docker compose "$@" 9>&-)
    else
        return 127
    fi
}

# --- update logic -----------------------------------------------------------

version_gt() {
    # 1 = $1 is a strictly newer version than $2 (dotted numbers, v-prefix
    # and -prerelease suffixes tolerated; suffix ignored like the app does).
    a="$(printf '%s' "${1#v}" | sed 's/[-+].*$//' | tr '.' ' ')"
    b="$(printf '%s' "${2#v}" | sed 's/[-+].*$//' | tr '.' ' ')"
    for x in $a $b; do
        case "$x" in (*[!0-9]*|'') return 1 ;; esac
    done
    set -- $a
    a1="${1:-0}"; a2="${2:-0}"; a3="${3:-0}"
    set -- $b
    b1="${1:-0}"; b2="${2:-0}"; b3="${3:-0}"
    [ "$a1" -gt "$b1" ] && return 0
    [ "$a1" -lt "$b1" ] && return 1
    [ "$a2" -gt "$b2" ] && return 0
    [ "$a2" -lt "$b2" ] && return 1
    [ "$a3" -gt "$b3" ] && return 0
    return 1
}

auto_update_enabled() {
    # data/.update-config: {"auto_update": true} — written by the app's
    # Settings → System toggle. Missing file = disabled (fail safe).
    [ -f "$CONFIG_FILE" ] || return 1
    grep -q '"auto_update"[[:space:]]*:[[:space:]]*true' "$CONFIG_FILE"
}

current_version() {
    # Version this checkout reports as its own (what the app displays in
    # Settings), falling back to the nearest git tag. Preferring APP_VERSION
    # avoids false positives when the local clone is behind on tags.
    ver="$(sed -n 's/^APP_VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
        "$REPO_DIR/app/config.py" 2>/dev/null | head -1)"
    if [ -n "$ver" ]; then
        printf '%s' "$ver"
        return 0
    fi
    (cd "$REPO_DIR" && git describe --tags --abbrev=0 2>/dev/null 9>&-) || echo "0.0.0"
}

fetch_latest_tag() {
    curl -fsS --max-time 10 -H 'Accept: application/vnd.github+json' \
        "$GITHUB_LATEST" 2>/dev/null 9>&- \
        | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
        | head -1
}

run_update() {
    # $1 = human-readable origin of the request ("manual" / "auto: v1.2.3")
    write_log "update starting ($1)"

    if [ -z "$RUNTIME" ]; then
        write_log "ERROR: neither podman nor docker found — cannot rebuild"
        return 1
    fi

    write_log "git fetch + reset to origin/main"
    # fetch + reset instead of pull --ff-only: local-only commits or a
    # diverged main can never block an update, and the tree always ends up
    # exactly at origin/main. ./data and docker-compose.override.yml are
    # untracked/ignored, so reset never touches them.
    # --force on tags: a stale local tag that differs from its remote
    # counterpart (re-pointed/re-pushed upstream) would otherwise fail the
    # fetch with "would clobber existing tag" and abort the update. We reset
    # to origin/main and never consult local tags, so overwriting them is safe.
    fetch_out="$(cd "$REPO_DIR" && git fetch --force origin main --tags 2>&1 9>&-)"
    fetch_rc=$?
    if [ "$fetch_rc" -eq 0 ]; then
        fetch_out="$(cd "$REPO_DIR" && git reset --hard origin/main 2>&1 9>&-)"
        fetch_rc=$?
    fi
    if [ -n "$fetch_out" ]; then
        printf '%s\n' "$fetch_out" | while IFS= read -r ln; do
            write_log "    $ln"
        done
    fi
    if [ "$fetch_rc" -ne 0 ]; then
        write_log "ERROR: git fetch/reset failed — update aborted (request file kept)"
        return 1
    fi

    write_log "rebuilding container (compose down + up --build)"
    if compose down && compose up -d --build; then
        write_log "rebuild complete — app restarting"
        remove_file "$REQUEST_FILE"
        return 0
    else
        write_log "ERROR: rebuild failed — request file kept so you can retry"
        return 1
    fi
}

handle_request() {
    # Manual trigger from the GUI: .update-requested exists.
    target="$(sed -n 's/.*"target"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
        "$REQUEST_FILE" 2>/dev/null | head -1)"
    [ -n "$target" ] || target="latest"
    run_update "manual → $target"
}

auto_check() {
    # Periodic GitHub check; installs automatically when enabled + newer.
    auto_update_enabled || return 0
    latest="$(fetch_latest_tag)"
    [ -n "$latest" ] || return 0
    cur="$(current_version)"
    if version_gt "$latest" "$cur"; then
        write_log "auto-update: found $latest (running $cur)"
        # Leave a request file behind so the GUI's progress view works and a
        # failed auto-update can be retried from the "Update now" button.
        printf '{\n  "requested_at": "%s",\n  "requested_by": "auto-update",\n  "target": "%s",\n  "current_version": "%s",\n  "auto": true\n}\n' \
            "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$latest" "$cur" \
            | write_request_file 2>/dev/null
        run_update "auto → $latest" || true
    fi
}

# --- main loop ---------------------------------------------------------------

# Single-instance guard: a second watcher must not run alongside the first.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "another openhusbandry-updater is already running; exiting" >&2
    exit 1
fi

# The lock lives on fd 9. Every command the watcher runs must close it again
# (9>&-), otherwise a long-lived child — e.g. the aardvark-dns / rootlessport
# daemons that `podman compose` spawns during a rebuild — inherits the fd and
# keeps the lock pinned after the watcher exits, so the next restart can never
# acquire it and the service crash-loops on "already running".

if [ -z "$RUNTIME" ]; then
    write_log "WARNING: neither podman nor docker found — manual updates only"
fi
write_log "watcher started (repo: $REPO_DIR, runtime: ${RUNTIME:-none}, auto-check every ${CHECK_HOURS}h)"

last_auto_check=0
fail_until=0
check_interval=$((CHECK_HOURS * 3600))

while :; do
    now="$(date +%s)"
    if [ -f "$REQUEST_FILE" ] && [ "$now" -ge "$fail_until" ]; then
        if handle_request; then
            fail_until=0
        else
            # Back off after a failed pull/rebuild; the request file is kept
            # so the GUI can retry manually.
            fail_until=$((now + 300))
        fi
        last_auto_check="$now"
    elif [ $((now - last_auto_check)) -ge "$check_interval" ]; then
        last_auto_check="$now"
        auto_check
    fi
    sleep "$POLL_SECONDS"
done