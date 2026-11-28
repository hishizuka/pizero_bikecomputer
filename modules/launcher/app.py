"""Launcher UI loop: HOME, Maintenance, Power, and the hand-off to the app."""

import logging
import select
import signal
import socket
import time
from contextlib import ExitStack
from dataclasses import replace

from modules.helper.gpio import detect_gpio
from modules.launcher import boot
from modules.launcher.inputs import GpioButtons, Touch, resolve_buttons
from modules.launcher.intent import LAUNCHER, POWEROFF, STOP, consume_exit_intent
from modules.launcher.screen import Backlight, Fonts, Framebuffer, PngOutput
from modules.launcher.status import (
    LauncherSettings,
    app_active_state,
    last_failure,
    maintenance_info,
    system_stopping,
)
from modules.launcher.views import HOME_ROWS, PATH_LABELS, PATH_PLACEHOLDERS, Painter
from modules.launcher.worker import NetworkWorker

logger = logging.getLogger("pizero_launcher")

BACKLIGHT_ON_SEC = 30
LOOP_TIMEOUT_SEC = 0.5
APP_RUNNING_STATES = ("active", "activating", "reloading")
HOME_FOCUS = {name: i for i, (_, name, _) in enumerate(HOME_ROWS, 1)}
# Open on Back or Cancel to avoid activating an action on a second press.
INITIAL_FOCUS = {"maintenance": len(PATH_PLACEHOLDERS), "power": 2}


class Launcher:
    def __init__(
        self, output, painter, settings, backlight, failure=None, network=True
    ):
        self.output = output
        self.painter = painter
        self.settings = settings
        self.backlight = backlight
        self.title = socket.gethostname()
        self.alert = (
            ["pizero stopped unexpectedly:", f"{failure}."] if failure else None
        )
        self.screen = "home"
        self.focus = 0
        self.items = []
        self.network = network
        self.worker = None
        self.paths = PATH_PLACEHOLDERS
        self.applying = None
        self.path_errors = {}
        self.touch_item = None
        self.done = False
        self.light_until = 0.0

    # Drawing

    def draw(self):
        p = self.painter
        if self.screen in ("home", "starting"):
            image, self.items = p.home(
                self.title, self.alert, self.focus, starting=self.screen == "starting"
            )
        elif self.screen == "maintenance":
            image, self.items = p.maintenance(self.info, self._path_rows(), self.focus)
        elif self.screen == "power":
            image, self.items = p.power(self.title, self.focus)
        else:
            image, self.items = p.message(self.title, *self.message)
        self.output.show(image)

    def show_message(self, heading, lines):
        self.message = (heading, lines)
        self.go("message")

    def show_stopped(self):
        self.show_message(
            "Launcher stopped",
            ["Start it again with:", "sudo systemctl start", "  pizero_launcher"],
        )

    def _path_rows(self):
        rows = []
        for row in self.paths:
            if row.name == self.applying:
                row = replace(row, value="…", detail="Applying…")
            elif row.name in self.path_errors:
                row = replace(row, detail=f"Failed: {self.path_errors[row.name]}")
            rows.append(row)
        return rows

    def go(self, screen, focus=None):
        self.screen = screen
        self.focus = INITIAL_FOCUS.get(screen, 0) if focus is None else focus
        self.touch_item = None
        if screen == "maintenance":
            self.info = maintenance_info()
            if self.network:
                if self.worker is None:
                    self.worker = NetworkWorker(self.settings)
                self.worker.submit()
        self.draw()

    def go_back(self):
        self.go("home", HOME_FOCUS[self.screen])

    def on_network_result(self, name, rows, error):
        if rows is not None:
            self.paths = rows
        elif name is None:
            self.paths = tuple(
                replace(row, value="—", detail=f"Failed: {error}", enabled=False)
                for row in PATH_PLACEHOLDERS
            )
        if name is not None:
            self.applying = None
            if error:
                self.path_errors[name] = error
            logger.info("network %s: %s", name, error or "done")
        if self.screen == "maintenance":
            self.draw()

    # Input

    def wake(self):
        self.backlight.set(True)
        self.light_until = time.monotonic() + BACKLIGHT_ON_SEC

    def tick(self):
        if self.backlight.on and time.monotonic() > self.light_until:
            self.backlight.set(False)

    def on_button(self, action):
        self.wake()
        if action == "back":
            if self.screen in HOME_FOCUS:
                self.go_back()
            return
        count = len(self.items)
        if action in ("prev", "next") and count:
            step = -1 if action == "prev" else 1
            # Skip rows that cannot be selected (for example "Not installed").
            for _ in range(count):
                self.focus = (self.focus + step) % count
                if self.items[self.focus].enabled:
                    break
            self.draw()
        elif action == "select" and count and self.items[self.focus].enabled:
            self.activate(self.items[self.focus].name)

    def on_touch(self, kind, x, y):
        self.wake()
        hit = next(
            (i for i, item in enumerate(self.items) if item.contains(x, y)), None
        )
        if kind == "down":
            self.touch_item = hit
            return
        pressed, self.touch_item = self.touch_item, None
        if hit is not None and hit == pressed and self.items[hit].enabled:
            self.focus = hit
            self.activate(self.items[hit].name)

    def activate(self, name):
        if name == "start":
            self.go("starting")
            code = boot.start_app()
            if code == 0:
                self.done = True
                return
            self.alert = ["Could not start pizero:", f"systemctl exit {code}."]
            self.go("home")
        elif name in HOME_FOCUS:
            self.go(name)
        elif name in ("back", "cancel"):
            self.go_back()
        elif name in PATH_LABELS:
            # One network operation at a time; the row shows Applying… meanwhile.
            if self.applying is None:
                self.applying = name
                self.path_errors.pop(name, None)
                self.worker.submit(name)
                self.draw()
        elif name in ("poweroff", "restart"):
            command, heading = (
                ("poweroff", "Powering off…")
                if name == "poweroff"
                else ("reboot", "Restarting…")
            )
            self.show_message(heading, [])
            time.sleep(1)
            self.backlight.set(False)
            self.output.clear()
            code = boot.systemctl(command)
            if code == 0:
                self.done = True
                return
            self.alert = [f"Could not {command}:", f"systemctl exit {code}."]
            self.go("home")
            self.wake()

    def on_terminate(self):
        """SIGTERM: leave a frame that tells the truth about what happens next."""
        if app_active_state() in APP_RUNNING_STATES:
            # The app's ExecStartPre stopped us: keep the Starting frame.
            self.go("starting")
        elif system_stopping():
            self.backlight.set(False)
            self.output.clear()
        else:
            self.show_stopped()
            self.backlight.set(False)


def render_once(launcher, screen):
    """Development aid: draw one screen to a PNG and exit."""
    if screen == "maintenance":
        try:
            from modules.launcher.network import NetworkPaths

            launcher.paths = NetworkPaths(launcher.settings).read()
        except ImportError as exc:  # Missing app dependencies on a desktop.
            logger.warning("network paths unavailable: %s", exc)
    if screen == "crash":
        launcher.alert = ["pizero stopped unexpectedly:", "signal 11 at 21:05."]
        screen = "home"
    if screen == "stopped":
        launcher.show_stopped()
    else:
        launcher.go(screen)
    return 0


def run(args):
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    preview = args.fb is not None
    failure = None
    if not preview:
        state = app_active_state()
        if state in APP_RUNNING_STATES:
            logger.info("pizero_bikecomputer is %s; nothing to do", state)
            return 0
        intent = consume_exit_intent()
        if intent in (POWEROFF, STOP):
            logger.info("exit intent %s; not showing the launcher", intent)
            return 0
        if intent != LAUNCHER:
            failure = last_failure()

    settings = LauncherSettings()
    button_set = resolve_buttons(settings.board_preset)
    output = PngOutput(args.fb) if preview else Framebuffer()
    painter = Painter(
        output.size, Fonts(args.font_dir), button_set.help_text if button_set else ""
    )
    display = settings.board_preset.display if settings.board_preset else None
    backlight = Backlight(
        settings.backlight_percent,
        enabled=not preview and display is not None and display.use_backlight,
    )
    launcher = Launcher(
        output, painter, settings, backlight, failure, network=not preview
    )
    if preview:
        return render_once(launcher, args.screen)
    if button_set is None:
        launcher.show_message(
            "No launcher buttons",
            [
                f"board = {settings.board}",
                "Set a board with GPIO buttons",
                "in setting.conf.",
            ],
        )
        logger.error("board %r has no GPIO buttons for the launcher", settings.board)
        return 1

    with ExitStack() as stack:
        if launcher.worker is not None:
            stack.callback(launcher.worker.close)
        buttons = []
        try:
            for chip, actions in detect_gpio().group(button_set.actions).items():
                inputs = GpioButtons(chip, actions, button_set.pull_up)
                stack.callback(inputs.close)
                buttons.append(inputs)
        except (OSError, RuntimeError) as error:
            logger.error("Launcher GPIO unavailable: %s", error)
            launcher.show_message("GPIO buttons unavailable", [str(error)])
            return 1
        touch = Touch.open(output.size)
        if touch is not None:
            stack.callback(touch.close)
        return run_loop(launcher, buttons, touch)


def run_loop(launcher, buttons, touch):
    terminated = False

    def terminate(signum, frame):
        nonlocal terminated
        terminated = True

    previous_handler = signal.signal(signal.SIGTERM, terminate)
    sources = {inputs.fd: (inputs.read, launcher.on_button) for inputs in buttons}
    if touch is not None:
        sources[touch.fd] = (touch.read, lambda event: launcher.on_touch(*event))
    try:
        launcher.go("home")
        launcher.wake()
        logger.info("HOME shown")
        while not terminated:
            worker = launcher.worker
            if worker is not None and worker.fd not in sources:
                sources[worker.fd] = (
                    worker.results,
                    lambda result: launcher.on_network_result(*result),
                )
            ready, _, _ = select.select(sources, [], [], LOOP_TIMEOUT_SEC)
            for fd in ready:
                read, handle = sources[fd]
                for event in read():
                    if terminated:
                        break
                    handle(event)
                    if launcher.done:
                        return 0
            launcher.tick()
        launcher.on_terminate()
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
    return 0
