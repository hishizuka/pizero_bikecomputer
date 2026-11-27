#!/bin/bash
# Install the boot launcher (modules/launcher) in place of mip_draw.service.
#
# Usage (from the repository root, as the app user, on the device):
#   bash scripts/install/install-launcher.sh
#   bash scripts/install/install-launcher.sh --uninstall
#
# Requires an installed pizero_bikecomputer.service and a setting.conf board
# whose preset has GPIO buttons. Nothing is started; reboot to use it.
set -euo pipefail

repo=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
systemd_dir=/etc/systemd/system
app_unit=$systemd_dir/pizero_bikecomputer.service
launcher_unit=$systemd_dir/pizero_launcher.service
drop_in_dir=$systemd_dir/pizero_bikecomputer.service.d
drop_in=$drop_in_dir/launcher.conf
tmpfiles=/etc/tmpfiles.d/pizero_launcher.conf

if [[ $# -gt 1 || ( $# == 1 && "$1" != --uninstall ) ]]; then
    printf 'Usage: bash %s [--uninstall]\n' "$0" >&2
    exit 2
fi

if [[ $# == 1 ]]; then
    sudo systemctl disable pizero_launcher.service 2>/dev/null || true
    sudo rm -f "$launcher_unit" "$drop_in" "$tmpfiles"
    sudo rmdir "$drop_in_dir" 2>/dev/null || true
    sudo systemctl daemon-reload
    if [[ -f "$systemd_dir/mip_draw.service" ]]; then
        sudo systemctl enable mip_draw.service
    fi
    echo "Launcher removed. pizero_bikecomputer.service stays disabled at boot."
    exit 0
fi

if [[ ! -f "$app_unit" ]]; then
    echo "Install pizero_bikecomputer.service first (install.sh)." >&2
    exit 1
fi
# Run the launcher with the app's interpreter (the venv python) and user, so
# both can write the shared runtime directory.
python=$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "$app_unit" | head -n 1)
user=$(sed -n 's/^User=\(.*\)/\1/p' "$app_unit" | head -n 1)
if [[ -z "$python" || ! -x "$python" || -z "$user" ]]; then
    echo "Could not read ExecStart= and User= from $app_unit." >&2
    exit 1
fi
if ! (cd "$repo" && "$python" -c '
import sys
from modules.launcher.inputs import resolve_buttons
from modules.launcher.status import LauncherSettings
settings = LauncherSettings()
if resolve_buttons(settings.board_preset) is None:
    sys.exit(f"board = {settings.board} has no GPIO buttons for the launcher")
'); then
    exit 1
fi

content=$(<"$repo/scripts/install/etc/systemd/system/pizero_launcher.service")
content="${content/WorkingDirectory=/WorkingDirectory=$repo}"
content="${content/ExecStart=/ExecStart=$python -m modules.launcher}"
content="${content/User=/User=$user}"
content="${content/Group=/Group=$user}"
printf '%s\n' "$content" | sudo tee "$launcher_unit" > /dev/null

sudo mkdir -p "$drop_in_dir"
sudo cp "$repo/scripts/install/etc/systemd/system/pizero_bikecomputer.service.d/launcher.conf" "$drop_in"

content=$(<"$repo/scripts/install/etc/tmpfiles.d/pizero_launcher.conf")
printf '%s\n' "${content//@USER@/$user}" | sudo tee "$tmpfiles" > /dev/null
sudo systemd-tmpfiles --create "$tmpfiles"

sudo systemctl daemon-reload
# The launcher starts the app, so the app no longer starts by itself at boot.
sudo systemctl disable pizero_bikecomputer.service
if [[ -f "$systemd_dir/mip_draw.service" ]]; then
    sudo systemctl disable mip_draw.service
fi
sudo systemctl enable pizero_launcher.service
echo "Launcher installed. Reboot to use it."
