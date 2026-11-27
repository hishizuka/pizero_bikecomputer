"""Exit intent shared by the app and the launcher.

The app writes why it is exiting. When the app unit ends (successfully or not),
systemd starts the launcher through OnSuccess=/OnFailure=, and the launcher
reads the intent to decide whether to show HOME. Standard library only, and
portable, because the app imports this module on every platform.
"""

from pathlib import Path

APP_SERVICE = "pizero_bikecomputer.service"
LAUNCHER_SERVICE = "pizero_launcher.service"
LAUNCHER_UNIT_FILE = Path("/etc/systemd/system") / LAUNCHER_SERVICE
# Created per boot by tmpfiles.d (see scripts/install/install-launcher.sh).
RUNTIME_DIR = Path("/run/pizero_launcher")
INTENT_FILE = RUNTIME_DIR / "exit-intent"

# Menu Quit: show the launcher HOME.
LAUNCHER = "launcher"
# Menu Power Off: the device is shutting down, draw nothing.
POWEROFF = "poweroff"
# SIGTERM (stop, restart, OS shutdown): draw nothing.
STOP = "stop"


def launcher_installed():
    return LAUNCHER_UNIT_FILE.is_file()


def write_exit_intent(value, only_if_absent=False, path=INTENT_FILE):
    try:
        with path.open("x" if only_if_absent else "w") as stream:
            stream.write(value)
    except (FileExistsError, FileNotFoundError):
        # Preserve an existing intent in exclusive mode and allow no launcher.
        return


def consume_exit_intent(path=INTENT_FILE):
    try:
        value = path.read_text().strip()
    except FileNotFoundError:
        return None
    path.unlink(missing_ok=True)
    return value
