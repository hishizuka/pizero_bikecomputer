#!/usr/bin/env python3
"""Run the Android bridge, X11 and bikecomputer as one owned session."""

import argparse
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile

G_ANDROID_BOARDS = ("android",)
G_BRIDGE_PORT = 8765
G_AUTH_FILE = Path("~/.config/pizero_bikecomputer/android_bridge.auth")
G_GRAPHICS_FILE = Path("~/.config/pizero_bikecomputer/android_graphics.json")
GRAPHICS_VARIABLES = (
    "GALLIUM_DRIVER",
    "VTEST_SOCKET_NAME",
    "LIBGL_ALWAYS_SOFTWARE",
    "PIZERO_QML_RENDERER",
    "QT_QUICK_BACKEND",
    "QSG_RHI_BACKEND",
    "MESA_LOADER_DRIVER_OVERRIDE",
    "MESA_GL_VERSION_OVERRIDE",
    "MESA_GLES_VERSION_OVERRIDE",
    "MESA_GLSL_VERSION_OVERRIDE",
)


def graphics_environment(backend, socket_path=None):
    if backend == "virgl":
        return {
            "GALLIUM_DRIVER": "virpipe",
            "VTEST_SOCKET_NAME": str(socket_path),
            "LIBGL_ALWAYS_SOFTWARE": "0",
            "QSG_RHI_BACKEND": "opengl",
        }
    return {
        "GALLIUM_DRIVER": "llvmpipe",
        "LIBGL_ALWAYS_SOFTWARE": "1",
        "PIZERO_QML_RENDERER": "software",
        "QT_QUICK_BACKEND": "software",
    }


def child_environment(overrides):
    environment = os.environ.copy()
    for name in GRAPHICS_VARIABLES:
        environment.pop(name, None)
    environment.update(overrides)
    return environment


def guest_env_args(overrides):
    return [
        *(arg for name in GRAPHICS_VARIABLES for arg in ("-u", name)),
        *(f"{key}={value}" for key, value in overrides.items()),
    ]


def read_graphics(path):
    profile = json.loads(Path(path).read_text())
    if profile["backend"] not in ("virgl", "software"):
        raise ValueError("Unknown installed Android graphics backend; rerun setup")
    return profile


class CleanupBlocked(RuntimeError):
    """The application has not confirmed that it released its resources."""


class VirGLServer:
    """Own a private Android renderer and retain resources after an uncertain stop."""

    RENDERER = "/data/data/com.termux/files/usr/bin/virgl_test_server_android"

    def __init__(self, temporary, host_shell, *, chroot=False):
        self.temporary, self.host_shell, self.chroot = temporary, host_shell, chroot
        self.directory = None
        self.path = None
        self.process = None
        self.identity = None

    async def start(self, timeout=15, stop=None):
        self.directory = Path(
            tempfile.mkdtemp(prefix="pizero-gpu-", dir=self.temporary)
        )
        self.path = self.directory / "renderer"
        host_path = (
            f"/proc/{os.getpid()}/root{self.path}" if self.chroot else str(self.path)
        )
        command = [
            *shlex.split(self.host_shell),
            "-c",
            "exec "
            + shlex.join(
                [self.RENDERER, "--socket-path", host_path, "--multi-clients"]
            ),
        ]
        self.process = await asyncio.to_thread(
            subprocess.Popen, command, stdin=subprocess.DEVNULL, start_new_session=True
        )
        async with asyncio.timeout(timeout):
            while not self.path.is_socket():
                if stop is not None and stop.is_set():
                    raise RuntimeError("Graphics launch cancelled")
                if self.process.poll() is not None:
                    raise RuntimeError(
                        "Android VirGL exited before its socket was ready"
                    )
                await asyncio.sleep(0.05)
        self.path.chmod(0o600)
        info = self.path.lstat()
        self.identity = (info.st_dev, info.st_ino)

    async def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            try:
                async with asyncio.timeout(10):
                    while self.process.poll() is None:
                        await asyncio.sleep(0.05)
            except TimeoutError as error:
                raise CleanupBlocked(
                    f"VirGL shutdown unconfirmed: PID {self.process.pid}, {self.directory}"
                ) from error
        if self.path is not None and os.path.lexists(self.path):
            info = self.path.lstat()
            if self.identity is None or (info.st_dev, info.st_ino) != self.identity:
                raise CleanupBlocked(
                    f"VirGL socket ownership is unconfirmed: {self.path}"
                )
            self.path.unlink()
        if self.directory is not None:
            self.directory.rmdir()


class AndroidRuntime:
    PACKAGE = "org.pizero.bikecomputer.bridge"
    G_DISPLAY_SCALE_PRESETS = (
        ((1000, 2000), "2.5"),
        ((480, 720), "1.5"),
        ((0, 0), "1"),
    )

    def __init__(self, args):
        self.args = args
        self.stop = asyncio.Event()
        self.ready = asyncio.Event()
        self.ended = asyncio.Event()
        self.app_writer = None
        self.bridge_writer = None
        self.bridge_reader = None
        self.bridge_session = None
        self.application = None
        self.x11 = None
        self.display_size = None
        self.control_server = None
        self.control_directory = None
        self.control_task = None
        self.bridge_task = None
        self.failure = None
        self.adapter = None
        self.graphics = None
        self.graphics_socket = None

    async def start_graphics(self):
        if self.args.graphics == "virgl":
            self.graphics = VirGLServer(
                self.args.session_tmp, self.args.host_shell, chroot=not self.args.distro
            )
            await self.graphics.start(self.args.start_timeout, self.stop)
            self.graphics_socket = str(self.graphics.path)
            if self.args.distro:
                self.graphics_socket = (
                    "/tmp/" + self.graphics.directory.name + "/renderer"
                )
        logging.info("Android graphics selected: %s", self.args.graphics)

    async def command(self, *command):
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(self.args.start_timeout):
                output, error = await process.communicate()
        except BaseException:
            process.terminate()
            await process.wait()
            raise
        if process.returncode:
            # Commands never contain pairing material.
            raise RuntimeError(
                f"Command failed: {shlex.join(command)}\n{error.decode().strip()}"
            )
        return output

    async def android(self, *command):
        return await self.command(
            *shlex.split(self.args.host_shell), "-c", shlex.join(command)
        )

    async def acquire_bridge(self):
        token = await asyncio.to_thread(self.read_token)
        try:
            await self.connect_bridge(token)
        except (ConnectionRefusedError, ConnectionResetError):
            await self.android("pm", "path", self.PACKAGE)
            await self.android(
                "am",
                "start",
                "-W",
                "-n",
                f"{self.PACKAGE}/.BridgeActivity",
                "-a",
                f"{self.PACKAGE}.START_SESSION",
            )
            async with asyncio.timeout(self.args.start_timeout):
                while True:
                    try:
                        await self.connect_bridge(token)
                        break
                    except (ConnectionRefusedError, ConnectionResetError):
                        await asyncio.sleep(0.2)
                    if self.stop.is_set():
                        raise RuntimeError("Launch cancelled")
        response = await self.bridge_request("runtime.acquire", 1)
        if response.get("lifecycle_version") != 1:
            raise RuntimeError("Update the Android bridge APK to 0.4 or later")
        logging.info(
            "Bridge ready (%s)", "managed" if response["managed"] else "reused"
        )

    def read_token(self):
        path = self.args.auth_file
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise PermissionError("Pairing file must have mode 600")
        token = path.read_text().strip()
        if not token:
            raise ValueError("Pairing file is empty")
        return token

    async def connect_bridge(self, token):
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", self.args.port, limit=256 * 1024
            )
            try:
                writer.write(
                    (
                        json.dumps(
                            {"type": "hello", "protocol_version": 1, "token": token}
                        )
                        + "\n"
                    ).encode()
                )
                await writer.drain()
                line = await reader.readline()
                if not line:
                    raise RuntimeError(
                        "Bridge pairing was rejected; check the authentication file"
                    )
                hello = json.loads(line)
                if hello.get("type") != "hello" or hello.get("protocol_version") != 1:
                    raise RuntimeError("Incompatible Android bridge")
                self.bridge_session = hello["session_id"]
            except BaseException:
                writer.close()
                await writer.wait_closed()
                raise
            self.bridge_reader, self.bridge_writer = reader, writer

    async def bridge_request(self, operation, request_id):
        self.bridge_writer.write(
            (
                json.dumps(
                    {
                        "type": "request",
                        "id": request_id,
                        "operation": operation,
                        "params": {},
                    }
                )
                + "\n"
            ).encode()
        )
        await self.bridge_writer.drain()
        async with asyncio.timeout(5):
            while True:
                line = await self.bridge_reader.readline()
                if not line:
                    raise RuntimeError("Bridge disconnected")
                message = json.loads(line)
                if message.get("type") != "response" or message["id"] != request_id:
                    continue
                if "error" in message:
                    raise RuntimeError(
                        "Bridge lifecycle control unavailable; install APK 0.4 or later"
                    )
                return message["result"]

    async def display_ready(self):
        try:
            reader, writer = await asyncio.open_unix_connection(
                str(self.args.x11_socket)
            )
        except (FileNotFoundError, ConnectionRefusedError):
            return False
        try:
            # X11 setup handshake: little endian, protocol 11, no authentication.
            writer.write(struct.pack("<BBHHHHH", ord("l"), 0, 11, 0, 0, 0, 0))
            await writer.drain()
            async with asyncio.timeout(2):
                response = await reader.readexactly(8)
                if response[0] != 1:
                    raise RuntimeError(
                        "Existing X11 rejected the connection; check its access settings"
                    )
                setup_length = struct.unpack_from("<H", response, 6)[0] * 4
                setup = await reader.readexactly(setup_length)
            if len(setup) < 32 or setup[20] == 0:
                raise RuntimeError("X11 returned no screen")
            # Skip the padded vendor string and pixmap formats to the first root.
            vendor_length = struct.unpack_from("<H", setup, 16)[0]
            screen_offset = 32 + ((vendor_length + 3) // 4) * 4 + setup[21] * 8
            if len(setup) < screen_offset + 40:
                raise RuntimeError("X11 returned an incomplete screen description")
            self.display_size = struct.unpack_from("<HH", setup, screen_offset + 20)
            return True
        finally:
            writer.close()
            await writer.wait_closed()

    async def start_display(self):
        if not await self.display_ready():
            self.x11 = await asyncio.to_thread(
                subprocess.Popen,
                shlex.split(self.args.x11_command),
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            async with asyncio.timeout(self.args.start_timeout):
                while not await self.display_ready():
                    if self.x11.poll() is not None:
                        raise RuntimeError("X11 exited before it became ready")
                    if self.stop.is_set():
                        raise RuntimeError("Launch cancelled")
                    await asyncio.sleep(0.1)
            logging.info("Started X11 (PID %s)", self.x11.pid)
        else:
            logging.info("Reusing X11")
        await self.android("am", "start", "-W", "-n", "com.termux.x11/.MainActivity")

    async def observe_application(self, reader, writer):
        if self.app_writer is not None:
            writer.close()
            await writer.wait_closed()
            return
        self.app_writer = writer
        self.control_task = asyncio.current_task()
        closed = False
        try:
            async for line in reader:
                message = json.loads(line)
                if closed:
                    raise RuntimeError("Application sent data after closing")
                if message["state"] == "ready":
                    boards = (self.adapter.board,) if self.adapter else G_ANDROID_BOARDS
                    if message["board"] not in boards:
                        raise RuntimeError(
                            "Application must use an Android board preset"
                        )
                    if message["bridge_session"] != self.bridge_session:
                        raise RuntimeError(
                            "Application connected to a different bridge session"
                        )
                    self.ready.set()
                elif message["state"] in ("closed", "failed"):
                    closed = True
                    if message["state"] == "failed":
                        self.failure = "Application cleanup or initialization failed"
                    elif self.adapter:
                        self.adapter.closed(message)
                elif self.adapter:
                    await self.adapter.handle_message(message, writer)
                else:
                    raise RuntimeError("Invalid application state")
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.failure = str(error)
        finally:
            if not closed and self.failure is None:
                self.failure = "Application disconnected without completing shutdown"
            # EOF confirms the real application released its launcher connection.
            self.ended.set()
            writer.close()
            await writer.wait_closed()

    async def start_application(self):
        self.control_directory = Path(
            tempfile.mkdtemp(prefix="pizero-", dir=self.args.session_tmp)
        )
        socket_path = self.control_directory / "control"
        self.control_server = await asyncio.start_unix_server(
            self.observe_application, path=str(socket_path), limit=4096
        )
        child_socket = str(socket_path)
        if self.args.distro:
            # PRoot shares the randomly named, owner-only directory at /tmp.
            child_socket = "/tmp/" + socket_path.parent.name + "/control"  # nosec B108
        environment = {
            "DISPLAY": self.args.display,
            "QT_XCB_NO_MITSHM": "1",
            "QT_X11_NO_MITSHM": "1",
            "PIZERO_RUNTIME_SOCKET": child_socket,
            **(self.adapter.environment if self.adapter else {}),
            "PIZERO_ANDROID_PORT": str(self.args.port),
            **graphics_environment(self.args.graphics, self.graphics_socket),
        }
        scale = os.environ.get("QT_SCALE_FACTOR")
        if scale is None and self.display_size is not None:
            short, long = sorted(self.display_size)
            for (
                minimum_short,
                minimum_long,
            ), candidate in self.G_DISPLAY_SCALE_PRESETS:
                if short >= minimum_short and long >= minimum_long:
                    scale = candidate
                    break
        if scale is not None:
            environment["QT_SCALE_FACTOR"] = scale
            environment["QT_FONT_DPI"] = os.environ.get("QT_FONT_DPI", "96")
            logging.info("Android display: %s, Qt scale: %s", self.display_size, scale)
        if not self.args.distro:
            environment["PIZERO_ANDROID_AUTH_FILE"] = str(self.args.auth_file)
        backend = os.environ.get("OPENANT_BACKEND", "auto").strip().lower()
        environment["OPENANT_BACKEND"] = backend
        if backend in ("auto", "usb_android"):
            environment["OPENANT_ANDROID_USB_PORT"] = str(self.args.port)
            environment["OPENANT_ANDROID_USB_AUTH_FILE"] = str(self.args.auth_file)
        command = [
            self.args.python,
            str(self.args.repo / "pizero_bikecomputer.py"),
            *self.args.app_args,
        ]
        if self.args.distro:
            command = [
                "proot-distro",
                "login",
                self.args.distro,
                "--shared-tmp",
                "--bind",
                str(Path.home()),
                "--",
                "/bin/sh",
                "-c",
                'cd "$1" || exit; shift; exec env "$@"',
                "pizero",
                str(self.args.workdir),
                *guest_env_args(environment),
                *command,
            ]
            cwd = None
        else:
            cwd = self.args.workdir
        self.application = await asyncio.to_thread(
            subprocess.Popen,
            command,
            cwd=cwd,
            env=child_environment(environment),
            start_new_session=True,
        )
        async with asyncio.timeout(self.args.start_timeout):
            while not self.ready.is_set():
                if (
                    self.failure
                    or self.ended.is_set()
                    or self.application.poll() is not None
                ):
                    raise RuntimeError(
                        self.failure or "Application exited during initialization"
                    )
                if self.stop.is_set():
                    raise RuntimeError("Launch cancelled")
                await asyncio.sleep(0.1)
        logging.info(
            "Application ready (PID %s, session %s)",
            self.application.pid,
            self.control_directory,
        )

    async def stop_application(self):
        if self.application is None:
            return
        if not self.ended.is_set() and self.app_writer is not None:
            with contextlib.suppress(OSError):
                self.app_writer.write(b'{"command":"quit"}\n')
                await self.app_writer.drain()
        try:
            async with asyncio.timeout(self.args.stop_timeout):
                if self.app_writer is not None:
                    await self.ended.wait()
                elif self.application.poll() is None:
                    # SIGTERM uses the application's existing normal shutdown handler.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.application.pid, signal.SIGTERM)
                await self.wait_process(self.application)
        except TimeoutError as error:
            raise CleanupBlocked(
                f"Application shutdown unconfirmed (PID {self.application.pid}, "
                f"session {self.control_directory}). Retaining its environment. "
                "Finish the application before releasing its environment."
            ) from error

    async def cleanup(self):
        await self.stop_application()
        if self.control_server is not None:
            self.control_server.close()
            await self.control_server.wait_closed()
        if self.control_task is not None:
            await self.control_task
        if self.control_directory is not None:
            shutil.rmtree(self.control_directory)
        if self.bridge_task is not None:
            self.bridge_task.cancel()
            await asyncio.gather(self.bridge_task, return_exceptions=True)
        release_error = None
        if self.bridge_writer is not None:
            try:
                await self.bridge_request("runtime.release", 2)
            except (OSError, RuntimeError, TimeoutError) as error:
                release_error = error
            self.bridge_writer.close()
            with contextlib.suppress(OSError):
                await self.bridge_writer.wait_closed()
        if self.x11 is not None and self.x11.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.x11.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.wait_process(self.x11), 5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.x11.pid, signal.SIGKILL)
                await self.wait_process(self.x11)
                release_error = RuntimeError("Owned X11 did not stop normally")
        if self.graphics is not None:
            await self.graphics.close()
        if release_error is not None and self.adapter:
            self.adapter.release_failed(release_error)

    @staticmethod
    async def wait_process(process):
        # Do not use asyncio subprocess transports here: their finalizers kill live
        # children even when shutdown was deliberately deferred with exit code 75.
        while process.poll() is None:
            await asyncio.sleep(0.1)
        return process.returncode

    async def run(self):
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(signum, self.stop.set)
        try:
            await self.start_graphics()
            await self.acquire_bridge()
            self.bridge_task = asyncio.create_task(self.watch_bridge())
            await self.start_display()
            await self.start_application()
            while not self.stop.is_set() and not self.ended.is_set():
                if self.application.poll() is not None:
                    raise RuntimeError(
                        "Application wrapper exited before the application"
                    )
                if self.x11 is not None and self.x11.poll() is not None:
                    raise RuntimeError("Owned X11 exited")
                if self.bridge_reader.at_eof():
                    raise RuntimeError("Android bridge exited")
                if (
                    self.graphics is not None
                    and self.graphics.process.poll() is not None
                ):
                    raise RuntimeError("Owned VirGL exited")
                await asyncio.sleep(0.2)
        finally:
            try:
                await self.cleanup()
            finally:
                for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                    loop.remove_signal_handler(signum)
        if self.failure or self.application.returncode:
            raise RuntimeError(self.failure or "Application failed")

    async def watch_bridge(self):
        try:
            while await self.bridge_reader.readline():
                pass
        except OSError:
            pass
        self.failure = "Android bridge disconnected"
        self.stop.set()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--distro", help="Termux PRoot distro; omit when already inside Debian"
    )
    parser.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument(
        "--workdir", type=Path, help="Application directory containing setting.conf"
    )
    parser.add_argument(
        "--python", default="python3", help="Python executable inside Debian"
    )
    parser.add_argument(
        "--auth-file", type=Path, help="Pairing file visible to this launcher"
    )
    parser.add_argument("--port", type=int, default=G_BRIDGE_PORT)
    parser.add_argument(
        "--host-shell", default="/system/bin/sh", help="Android shell command prefix"
    )
    parser.add_argument("--display", default=":0")
    parser.add_argument("--x11-socket", type=Path)
    parser.add_argument(
        "--x11-command",
        help="Foreground X11 server command in the launcher's environment",
    )
    parser.add_argument("--session-tmp", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--start-timeout", type=float, default=90)
    parser.add_argument("--stop-timeout", type=float, default=60)
    graphics = parser.add_mutually_exclusive_group()
    graphics.add_argument(
        "--graphics", choices=("virgl", "software"), default="software"
    )
    graphics.add_argument("--graphics-config", type=Path)
    parser.add_argument("app_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.graphics_config is not None:
        args.graphics = read_graphics(args.graphics_config)["backend"]
    args.workdir = args.workdir or args.repo
    if args.distro and (not args.repo.is_absolute() or not args.workdir.is_absolute()):
        parser.error("--repo and --workdir must be absolute paths inside Debian")
    if args.auth_file is None:
        if args.distro:
            parser.error("--auth-file must point to a private pairing file in Termux")
        args.auth_file = G_AUTH_FILE
    if args.start_timeout <= 0 or args.stop_timeout <= 0 or not 0 < args.port < 65536:
        parser.error("Timeouts must be positive and port must be between 1 and 65535")
    args.auth_file = args.auth_file.expanduser()
    if not args.display.startswith(":") or not args.display[1:].isdigit():
        parser.error("--display must be a local display such as :0")
    args.x11_socket = args.x11_socket or args.session_tmp / ".X11-unix" / (
        "X" + args.display[1:]
    )
    args.x11_command = (
        args.x11_command or f"termux-x11 {args.display} -ac -nolisten tcp -nocursor"
    )
    if args.app_args[:1] == ["--"]:
        args.app_args.pop(0)
    if not args.app_args:
        args.app_args = ["--fullscreen"]
    return args


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        asyncio.run(AndroidRuntime(parse_args()).run())
    except CleanupBlocked as error:
        logging.error("%s", error)
        return 75
    except (OSError, RuntimeError, ValueError, TimeoutError) as error:
        logging.error("%s", str(error) or "Android runtime startup timed out")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
