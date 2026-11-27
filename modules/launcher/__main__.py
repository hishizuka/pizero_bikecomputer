"""Launcher entry point: `python -m modules.launcher`."""

import argparse
import sys

from modules.launcher.boot import resume_if_needed


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m modules.launcher")
    parser.add_argument("--fb", help="write one screen to this PNG instead of /dev/fb0")
    parser.add_argument(
        "--screen",
        choices=("home", "starting", "crash", "maintenance", "power", "stopped"),
        default="home",
    )
    parser.add_argument("--font-dir", help="directory with the DejaVu fonts")
    args = parser.parse_args(argv)
    # Resume before importing the UI so a brief power loss costs only this check.
    if args.fb is None and resume_if_needed():
        print("Unreset ride: requested pizero_bikecomputer start", flush=True)
        return 0
    from modules.launcher.app import run

    return run(args)


if __name__ == "__main__":
    sys.exit(main())
