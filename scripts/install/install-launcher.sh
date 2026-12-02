#!/bin/bash
# Install the boot launcher (modules/launcher) in place of mip_draw.service.
#
# Usage (from the repository root, as the app user, on the device):
#   bash scripts/install/install-launcher.sh
#   bash scripts/install/install-launcher.sh --select-board
#   bash scripts/install/install-launcher.sh --uninstall
#
# Requires an installed pizero_bikecomputer.service and a setting.conf board
# whose preset has GPIO buttons. Nothing is started; reboot to use it.
set -euo pipefail

repo=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
systemd_dir=/etc/systemd/system
app_unit=$systemd_dir/pizero_bikecomputer.service
launcher_unit=$systemd_dir/pizero_launcher.service
tailcat_service=pizero_tailcat.service
tailcat_unit=$systemd_dir/$tailcat_service
tailcat_control=/usr/local/libexec/pizero-tailcat
tailcat_sudoers=/etc/sudoers.d/pizero_tailcat
drop_in_dir=$systemd_dir/pizero_bikecomputer.service.d
drop_in=$drop_in_dir/launcher.conf
tmpfiles=/etc/tmpfiles.d/pizero_launcher.conf

if [[ $# -gt 1 || ( $# == 1 && "$1" != --uninstall && "$1" != --select-board ) ]]; then
    printf 'Usage: bash %s [--select-board | --uninstall]\n' "$0" >&2
    exit 2
fi

if [[ "${1:-}" == --uninstall ]]; then
    sudo systemctl disable pizero_launcher.service 2>/dev/null || true
    if [[ -f "$tailcat_unit" ]]; then
        sudo systemctl stop "$tailcat_service"
    fi
    sudo rm -f "$launcher_unit" "$drop_in" "$tmpfiles" "$tailcat_unit" "$tailcat_control" "$tailcat_sudoers"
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
if [[ -z "$python" || ! -x "$python" || ! $user =~ ^[[:alnum:]_][[:alnum:]_-]*$ ]]; then
    echo "Could not read ExecStart= and User= from $app_unit." >&2
    exit 1
fi
result=0
(cd "$repo" && "$python" -c '
from configparser import ConfigParser
from io import StringIO
import sys

from modules.board_config import BOARD_PRESETS
from modules.launcher.inputs import resolve_buttons
from modules.launcher.status import SETTING_FILE, LauncherSettings
from scripts.install.display_config import replace_file

settings = LauncherSettings()
if settings.board == "auto" and sys.argv[1] == "--select-board":
    if not SETTING_FILE.is_file():
        sys.exit("Initialize the bike computer to create setting.conf first.")
    boards = [board.value for board, preset in BOARD_PRESETS.items() if preset.gpio_buttons]
    choices = {str(index): board for index, board in enumerate(boards, start=1)}
    print("Select the board preset for the launcher GPIO buttons:")
    for index, board in choices.items():
        print(f"  {index}) {board}")
    while True:
        try:
            answer = input("Choose board number or q to skip the launcher: ").strip().lower()
        except EOFError:
            answer = "q"
        if answer in ("q", "quit"):
            sys.exit(2)
        if answer in choices:
            break
        print("Invalid board number.")
    config = ConfigParser(interpolation=None)
    config.read(SETTING_FILE)
    if not config.has_section("GENERAL"):
        config.add_section("GENERAL")
    config.set("GENERAL", "BOARD", choices[answer])
    output = StringIO()
    config.write(output)
    replace_file(SETTING_FILE, output.getvalue().encode("utf-8"))
    settings = LauncherSettings()
if resolve_buttons(settings.board_preset) is None:
    sys.exit(f"board = {settings.board} has no GPIO buttons for the launcher")
' "${1:-}") || result=$?
case "$result" in
    0) ;;
    2) echo "Skipped boot launcher installation."; exit 0 ;;
    *) exit "$result" ;;
esac

content=$(<"$repo/scripts/install/etc/systemd/system/pizero_launcher.service")
content="${content/WorkingDirectory=/WorkingDirectory=$repo}"
content="${content/ExecStart=/ExecStart=$python -m modules.launcher}"
content="${content/User=/User=$user}"
content="${content/Group=/Group=$user}"
printf '%s\n' "$content" | sudo tee "$launcher_unit" > /dev/null

sudo install -D -m 0755 "$repo/scripts/tailcat-maintenance.sh" "$tailcat_control"
content=$(<"$repo/scripts/install/etc/systemd/system/$tailcat_service")
printf '%s\n' "${content//@USER@/$user}" | sudo tee "$tailcat_unit" > /dev/null
sudoers_stage=$(mktemp)
trap 'rm -f "$sudoers_stage"' EXIT
printf '%s ALL=(root) NOPASSWD: /usr/bin/systemctl start %s, /usr/bin/systemctl stop %s\n' \
    "$user" "$tailcat_service" "$tailcat_service" > "$sudoers_stage"
sudo visudo -cf "$sudoers_stage" > /dev/null
sudo install -m 0440 "$sudoers_stage" "$tailcat_sudoers"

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
