#!/bin/sh
# Install the OpenHusbandry host update watcher as a systemd user service.
#
# Usage:  ./scripts/install-updater.sh
#
# The service runs scripts/host-updater.sh, which polls data/.update-requested
# (written by Settings → System → Update now) and rebuilds the container.
#
# Also enables lingering for this user so the watcher survives logouts and
# starts on boot — required for the "Update now" flow to work unattended.
set -eu

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WATCHER="$REPO_DIR/scripts/host-updater.sh"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/openhusbandry-updater.service"
SERVICE_NAME="openhusbandry-updater.service"

if [ ! -f "$WATCHER" ]; then
    echo "ERROR: $WATCHER not found" >&2
    exit 1
fi
chmod +x "$WATCHER"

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
systemctl --user enable --now "$SERVICE_NAME"

# Lingering: the user's services run without an active login session, so the
# watcher starts at boot and keeps polling even after logout/reboot.
LOGIN_USER="${USER:-$(id -un)}"
if ! loginctl show-user "$LOGIN_USER" -p Linger 2>/dev/null | grep -q "Linger=yes"; then
    echo "NOTE: enabling lingering so the watcher runs at boot without login."
    echo "      (If prompted for a password, run: sudo loginctl enable-linger $LOGIN_USER)"
    loginctl enable-linger "$LOGIN_USER" 2>/dev/null \
        || sudo loginctl enable-linger "$LOGIN_USER"
fi

echo ""
echo "Installed $SERVICE_NAME"
systemctl --user --no-pager --full status "$SERVICE_NAME" || true
echo ""
echo "The watcher polls $REPO_DIR/data/.update-requested every 5s."
echo "Logs: journalctl --user -u $SERVICE_NAME"