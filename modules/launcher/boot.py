"""Boot-time decision made before anything heavy is imported.

After a brief power loss during a ride, the app must come back as fast as
possible, so this module uses the standard library only: no Pillow, gpiod,
numpy, board presets or framebuffer access.
"""

import os
import pickle
import subprocess
from pathlib import Path

from modules.launcher.intent import APP_SERVICE, RUNTIME_DIR

REPO_ROOT = Path(__file__).resolve().parents[2]
# Same file as AppState.pickle_file, relative to the app's WorkingDirectory.
STATE_FILE = REPO_ROOT / "state.pickle"
BOOT_MARKER = RUNTIME_DIR / "booted"
RESUME_KEY = "G_MANUAL_STATUS"


class _NumpyStub:
    """Stand-in for numpy objects so the state can be read without numpy."""

    def __init__(self, *args, **kwargs):
        pass

    def __setstate__(self, state):
        pass


class _StateLoader(pickle.Unpickler):
    def find_class(self, module, name):
        if module.partition(".")[0] == "numpy":
            return _NumpyStub
        return super().find_class(module, name)


def claim_first_launcher(marker=BOOT_MARKER):
    """Return True only for the first launcher of this boot."""
    try:
        marker.touch(exist_ok=False)
    except OSError:
        # Without the runtime directory a later Quit would look like a new boot
        # and resume again, so never auto-resume in that case.
        return False
    return True


def has_unreset_ride(state_file=STATE_FILE):
    try:
        with open(state_file, "rb") as f:
            values = _StateLoader(f).load()
    except (
        EOFError,
        OSError,
        pickle.UnpicklingError,
        AttributeError,
        ImportError,
        ValueError,
        TypeError,
    ):
        # The app also starts without resuming when the state is unreadable.
        return False
    return isinstance(values, dict) and RESUME_KEY in values


def systemctl(*args):
    command = ["systemctl", *args]
    if os.geteuid() != 0:
        command = ["sudo", "-n", *command]
    return subprocess.run(command, check=False).returncode


def start_app():
    # --no-block: the app's ExecStartPre stops this launcher, so waiting for the
    # start job from inside the launcher would wait on itself.
    return systemctl("start", "--no-block", APP_SERVICE)


def resume_if_needed(marker=BOOT_MARKER, state_file=STATE_FILE):
    """Start the app without drawing when an unreset ride exists at boot."""
    # If the start request fails, fall through to HOME instead of a blank screen.
    return (
        claim_first_launcher(marker)
        and has_unreset_ride(state_file)
        and start_app() == 0
    )
