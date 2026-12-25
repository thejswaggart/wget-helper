#!/usr/bin/env bash
# Install wget-helper to a generic location and start it at login.
#
#   1. Copies the project to ~/.local/share/wget-helper/
#   2. Generates wget-helper.service with the real install path substituted
#   3. Installs the unit to ~/.config/systemd/user/ and enables it
#
# No root needed — it's a per-user service.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT_SRC="$(cd "$HERE/.." && pwd)"
INSTALL_DIR="$HOME/.local/share/wget-helper"
UNIT_DST="$HOME/.config/systemd/user/wget-helper.service"

echo "Installing to: $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
cp -r "$PROJECT_SRC/." "$INSTALL_DIR/"

# cp (without -p) does NOT preserve the execute bit, and systemd's
# ExecStart needs run.sh to be executable.  Make it so, explicitly.
chmod +x "$INSTALL_DIR/helper/run.sh"

# Generate the service with the real install path substituted.
sed "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
  "$INSTALL_DIR/helper/wget-helper.service" > "$UNIT_DST"

mkdir -p "$(dirname "$UNIT_DST")"
systemctl --user daemon-reload
systemctl --user enable wget-helper.service
systemctl --user start  wget-helper.service

echo ""
echo "Installed. Current state:"
systemctl --user status wget-helper.service || true
echo ""
echo "Useful commands:"
echo "  systemctl --user status  wget-helper.service   # check status"
echo "  systemctl --user stop    wget-helper.service   # stop"
echo "  systemctl --user disable wget-helper.service   # stop auto-start"
echo "  journalctl --user -u wget-helper.service -f    # live logs"
