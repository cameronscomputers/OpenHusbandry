#!/bin/sh
# Install the OpenHusbandry host update watcher (scripts/host-updater.sh).
#
# Usage:  ./scripts/install-updater.sh
#
# The watcher polls data/.update-requested (written by Settings → System →
# Update now) and periodically checks GitHub for new releases, then pulls the
# repo and rebuilds the container.
#
# Init-system support (auto-detected):
#   - systemd:  installs a *user* service + enables lingering (no root needed).
#   - OpenRC:   installs /etc/init.d/openhusbandry-updater (needs root/sudo),
#               runs the watcher as the current user, enables it at boot.
#   - neither:  starts the watcher in the background for this session only
#               (no boot persistence — re-run this script after reboot).
set -eu

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WATCHER="$REPO_DIR/scripts/host-updater.sh"
SERVICE_NAME="openhusbandry-updater"

if [ ! -f "$WATCHER" ]; then
    echo "ERROR: $WATCHER not found" >&2
    exit 1
fi
chmod +x "$WATCHER"

RUN_USER="$(id -un)"
RUN_GROUP="$(id -gn)"

# --- privilege helper (OpenRC paths need root; systemd path never does) -----
as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

# --- systemd (desktop servers, Fedora/Debian/Ubuntu/...) --------------------
install_systemd() {
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    UNIT="$UNIT_DIR/$SERVICE_NAME.service"

    mkdir -p "$UNIT_DIR"
    cat >"$UNIT" <<EOF
[Unit]
Description=OpenHusbandry host update watcher
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$REPO_DIR
ExecStart=$WATCHER
# Rootless podman places the container's network daemons (aardvark-dns,
# rootlessport, pasta) in the cgroup of whatever process started them — when
# the watcher triggers a rebuild, they end up in this unit's cgroup. The
# default KillMode=control-group would kill them on stop/restart and take the
# app's port forwarding down with it; mixed kills only the watcher itself.
KillMode=mixed
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF

    systemctl --user daemon-reload
    systemctl --user enable --now "$SERVICE_NAME.service"

    # Lingering: the user's services run without an active login session, so
    # the watcher starts at boot and keeps polling even after logout/reboot.
    if ! loginctl show-user "$RUN_USER" -p Linger 2>/dev/null | grep -q "Linger=yes"; then
        echo "NOTE: enabling lingering so the watcher runs at boot without login."
        echo "      (If prompted for a password, run: sudo loginctl enable-linger $RUN_USER)"
        loginctl enable-linger "$RUN_USER" 2>/dev/null \
            || sudo loginctl enable-linger "$RUN_USER"
    fi

    echo ""
    echo "Installed $SERVICE_NAME.service (systemd user service)"
    systemctl --user --no-pager --full status "$SERVICE_NAME.service" || true
    echo ""
    echo "The watcher polls $REPO_DIR/data/.update-requested every 5s."
    echo "Logs: journalctl --user -u $SERVICE_NAME.service"
}

# --- OpenRC (Alpine and friends) ---------------------------------------------
install_openrc() {
    INIT_D="/etc/init.d/$SERVICE_NAME"
    SVC_LOG="/var/log/$SERVICE_NAME.log"

    # Generate the service script in a temp file, then install it as root.
    TMP_INIT="$(mktemp)"
    cat >"$TMP_INIT" <<EOF
#!/sbin/openrc-run
# Installed by OpenHusbandry scripts/install-updater.sh — do not edit by hand;
# re-run the installer instead (it overwrites this file).
description="OpenHusbandry host update watcher"

command="$WATCHER"
# Run as the user who owns the repo checkout — they need their git credentials
# for \`git fetch\` and their own (rootless) podman/docker for the rebuild.
command_user="$RUN_USER:$RUN_GROUP"
# The watcher runs in the foreground; let start-stop-daemon daemonize it and
# write the pidfile.
command_background="yes"
pidfile="/run/$SERVICE_NAME.pid"
# Watcher stdout (and stray stderr, e.g. crash traces) lands here; the useful
# progress log is still $REPO_DIR/data/update.log (Settings → System).
output_log="$SVC_LOG"
error_log="$SVC_LOG"

depend() {
    # Soft dependency: start after the network if it's already up, but don't
    # block boot on it — the watcher tolerates being offline and retries.
    use net
}

start_pre() {
    # Make the service log readable by the repo user without sudo.
    checkpath --file --mode 0644 --owner "$RUN_USER:$RUN_GROUP" "$SVC_LOG" 2>/dev/null || true
}
EOF

    as_root sh -c "install -m 0755 '$TMP_INIT' '$INIT_D'"
    rm -f "$TMP_INIT"

    as_root rc-update add "$SERVICE_NAME" default
    as_root rc-service "$SERVICE_NAME" start

    echo ""
    echo "Installed $INIT_D (OpenRC service, runs as $RUN_USER)"
    rc-service "$SERVICE_NAME" status || true
    echo ""
    echo "The watcher polls $REPO_DIR/data/.update-requested every 5s."
    echo "Logs: $REPO_DIR/data/update.log and $SVC_LOG"
}

# --- no init system found (containers, exotic setups) ------------------------
install_manual() {
    echo "WARNING: neither systemd nor OpenRC found — starting the watcher in"
    echo "         the background for this session only. It will NOT survive a"
    echo "         reboot; re-run this script after booting."
    nohup "$WATCHER" >/dev/null 2>&1 &
    sleep 1
    if kill -0 "$!" 2>/dev/null; then
        echo "Watcher running (pid $!)."
    else
        echo "ERROR: watcher failed to start — check $REPO_DIR/data/update.log" >&2
        exit 1
    fi
}

if command -v systemctl >/dev/null 2>&1; then
    install_systemd
elif command -v rc-service >/dev/null 2>&1; then
    install_openrc
else
    install_manual
fi