#!/usr/bin/env python3
"""Set up the common Android runtime in Termux and an existing Debian container."""

import argparse
import asyncio
import configparser
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from modules import local_extensions  # noqa: E402
from scripts.run_android import (  # noqa: E402
    G_ANDROID_BOARDS,
    G_AUTH_FILE,
    G_BRIDGE_PORT,
    G_GRAPHICS_FILE,
    CleanupBlocked,
    VirGLServer,
    child_environment,
    graphics_environment,
    guest_env_args,
    read_graphics,
)

if local_extensions is not None:
    G_ANDROID_BOARDS += tuple(local_extensions.G_BOARD_TYPES.values())

G_OPENGL_PROBE = "scripts/install/opengl_probe.py"
G_NATIVE_PACKAGES = (
    "libxcb-cursor0",
    "qt6-svg-plugins",
    "fonts-dejavu-core",
    "xkb-data",
    "libegl1",
    "libgles2",
    "libgl1",
    "libgl1-mesa-dri",
)
G_APT_PACKAGES = (
    "ca-certificates",
    "build-essential",
    "cython3",
    "python3-dev",
    "python3-venv",
    "python3-pip",
    "python3-pyqt6",
    "python3-pyqt6.qtsvg",
    "python3-numpy",
    "python3-pil",
    "python3-aiohttp",
    "python3-aiofiles",
    "python3-requests",
    "python3-psutil",
    "python3-pyqtgraph",
    "python3-serial",
    "python3-qasync",
    "python3-yaml",
    *G_NATIVE_PACKAGES,
    "sqlite3",
)
G_PIP_PACKAGES = ("oyaml", "fitparse", "polyline", "pycycling", "pygeomag")
G_LAUNCHER_MARKER = "# Managed by scripts/install/android.py"
G_DEPENDENCY_CHECK = """
import importlib, json, sys, sysconfig
if 'android' in (sysconfig.get_config_var('HOST_GNU_TYPE') or ''):
    raise SystemExit('Use a Debian Python virtual environment, not Termux Python')
from PyQt6 import QtCore, QtSvg
for name in ('numpy', 'PIL', 'aiohttp', 'psutil', 'pyqtgraph', 'serial',
             'qasync', 'oyaml', 'fitparse', 'polyline', 'Cython', 'pycycling', 'aiofiles',
             'requests', 'pygeomag.wmm.wmm_2025'):
    importlib.import_module(name)
if sys.version_info < (3, 13) or QtCore.QT_VERSION < 0x060800:
    raise SystemExit('Python 3.13+ and Qt 6.8+ are required')
print(json.dumps({'python_version': list(sys.version_info[:3]),
                  'qt_version': QtCore.QT_VERSION_STR}))
"""


class SetupError(Exception):
    pass


def probe_graphics(command, backend=None, socket_path=None):
    if backend is None:
        environment = os.environ.copy()
    else:
        environment = child_environment(graphics_environment(backend, socket_path))
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["MESA_SHADER_CACHE_DISABLE"] = "true"
    try:
        process = subprocess.Popen(
            list(map(str, command)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            start_new_session=True,
        )
    except OSError as error:
        return {"ok": False, "error": str(error)}
    try:
        output, errors = process.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        # PRoot wrappers and their actual probe must end together.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired as error:
            raise SetupError(
                "OpenGL試験プロセスの終了を確認できませんでした。"
            ) from error
        return {"ok": False, "error": "OpenGL probe timed out"}
    try:
        info = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {
            "ok": False,
            "error": f"OpenGL probe exited {process.returncode}: {errors.strip()[:500]}",
        }
    if process.returncode and info["ok"]:
        return {"ok": False, "error": f"OpenGL probe exited {process.returncode}"}
    return info


def probe_command(args):
    return [
        args.venv / "bin/python3",
        "-B",
        args.repo / G_OPENGL_PROBE,
        "--platform",
        "mesa",
    ]


def software_graphics(args):
    result = probe_graphics(probe_command(args), "software")
    if not result["ok"]:
        raise SetupError("CPU描画の確認に失敗しました: " + result["error"])
    if result["hardware"]:
        raise SetupError(
            "CPU描画の指定が反映されませんでした。Mesaの設定を確認してください。"
        )
    return {"backend": "software", **result}


async def detect_graphics(cpu, native_probe, install_gpu, guest_probe, server):
    native = await asyncio.to_thread(native_probe)
    if not native["ok"] or not native["hardware"]:
        return {
            **cpu,
            "reason": (
                native["error"]
                if not native["ok"]
                else "Android OpenGL uses a software renderer"
            ),
        }
    # Package/network errors must be repaired, not disguised as a GPU limitation.
    await asyncio.to_thread(install_gpu)
    try:
        try:
            await server.start()
            result = await asyncio.to_thread(guest_probe, server.path)
        except (OSError, RuntimeError, TimeoutError) as error:
            result = {"ok": False, "error": str(error) or "VirGL startup timed out"}
    finally:
        await server.close()
    if result["ok"] and result["hardware"]:
        return {"backend": "virgl", **result}
    return {
        **cpu,
        "reason": (
            result["error"]
            if not result["ok"]
            else "VirGL did not expose a hardware renderer"
        ),
    }


def run(command, *, capture=False, input=None, label=None):
    result = subprocess.run(
        [str(part) for part in command],
        input=input,
        stdin=subprocess.DEVNULL if input is None else None,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
    )
    if result.returncode:
        # Input can contain authentication material; never include it in errors.
        message = (
            f"{label}に失敗しました。"
            if label
            else f"コマンドが失敗しました: {shlex.join(map(str, command))}"
        )
        if capture and input is None and result.stderr:
            message += "\n" + result.stderr.strip()
        raise SetupError(message)
    return result.stdout


def private_write(path, content, *, mode=0o600):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".android-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_auth(path, *, private=False):
    if private and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SetupError(
            "認証ファイルを所有者だけが読める権限にしてください（chmod 600）。"
        )
    try:
        token = path.read_text(encoding="utf-8").strip()
    except UnicodeError as error:
        raise SetupError(
            "認証ファイルはAPKから保存したテキストを指定してください。"
        ) from error
    return validate_auth(token)


def validate_auth(token):
    if not token or "\n" in token or "\r" in token:
        raise SetupError(
            "認証ファイルが空、または複数行です。APKから保存し直してください。"
        )
    return token


def read_settings(workdir):
    config = configparser.ConfigParser(interpolation=None)
    config.read(workdir / "setting.conf", encoding="utf-8")
    return config


def board_for_setup(config, requested):
    board = requested or config.get("GENERAL", "BOARD", fallback="android")
    if board not in G_ANDROID_BOARDS:
        raise SetupError(
            "既存設定がAndroid以外のボードです。変更する場合は --board android を明示してください。"
        )
    return board


def source_check(args):
    for name in (
        "pizero_bikecomputer.py",
        "scripts/run_android.py",
        "scripts/install/android.py",
        "modules/helper/app_session.py",
        G_OPENGL_PROBE,
    ):
        if not (args.repo / name).is_file():
            raise SetupError(
                f"Android対応のソース一式を配置してください: {args.repo / name}"
            )


def configure_debian(args, config, token):
    board = board_for_setup(config, args.board)
    auth = G_AUTH_FILE.expanduser()
    if token is not None:
        private_write(auth, token + "\n")
    path = args.workdir / "setting.conf"
    if config.get("GENERAL", "BOARD", fallback=None) != board:
        if not config.has_section("GENERAL"):
            config.add_section("GENERAL")
        config.set("GENERAL", "BOARD", board)
        if path.exists():
            backup = path.with_name("setting.conf.android.bak")
            if not backup.exists():
                private_write(backup, path.read_text(encoding="utf-8"))
        output = io.StringIO()
        config.write(output)
        private_write(path, output.getvalue())
    if args.workdir != args.repo:
        for name in ("img", "fonts"):
            target = args.workdir / name
            if not target.exists() and not target.is_symlink():
                target.symlink_to(args.repo / name, target_is_directory=True)
    return auth


def check_debian_environment():
    if "android" in (sysconfig.get_config_var("HOST_GNU_TYPE") or ""):
        raise SetupError(
            "Debianの /usr/bin/python3 で実行してください。Termux版Pythonは使用できません。"
        )
    os_release = Path("/etc/os-release")
    if not os_release.is_file():
        raise SetupError("Debian 13以降の環境内で実行してください。")
    release = dict(
        line.split("=", 1)
        for line in os_release.read_text().splitlines()
        if "=" in line
    )
    if (
        release.get("ID", "").strip('"') != "debian"
        or int(release.get("VERSION_ID", "0").strip('"').split(".")[0]) < 13
    ):
        raise SetupError("Debian 13以降の環境内で実行してください。")
    if sys.version_info < (3, 13):
        raise SetupError(
            "Python 3.13以降が必要です。Debian環境のバージョンを確認してください。"
        )


def debian_setup(args):
    source_check(args)
    config = read_settings(args.workdir)
    board_for_setup(config, args.board)
    check_debian_environment()
    if not args.check:
        if os.geteuid() != 0:
            raise SetupError(
                "Debian内のrootユーザーで実行してください。Androidのroot取得は不要です。"
            )
        token = args.token
        if args.auth_file is not None:
            token = read_auth(args.auth_file)
        if token is None:
            read_auth(G_AUTH_FILE.expanduser(), private=True)
        if (args.venv / "pyvenv.cfg").exists():
            if (
                "include-system-site-packages = true"
                not in (args.venv / "pyvenv.cfg").read_text()
            ):
                raise SetupError(
                    "既存venvを変更せず停止しました。--system-site-packagesで作成したvenvを指定してください。"
                )
            run(
                [
                    args.venv / "bin/python3",
                    "-B",
                    "-c",
                    "import sys, sysconfig; sys.exit(sys.version_info < (3, 13) "
                    "or 'android' in (sysconfig.get_config_var('HOST_GNU_TYPE') or ''))",
                ]
            )
        elif args.venv.exists():
            raise SetupError(
                f"仮想環境ではない既存ディレクトリを保護しました: {args.venv}"
            )
        run(["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update"])
        run(
            [
                "env",
                "DEBIAN_FRONTEND=noninteractive",
                "apt-get",
                "install",
                "-y",
                "--no-install-recommends",
                *G_APT_PACKAGES,
            ]
        )
        if not (args.venv / "pyvenv.cfg").exists():
            run(
                [sys.executable, "-m", "venv", "--system-site-packages", str(args.venv)]
            )
        run(
            [
                args.venv / "bin/python3",
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                *G_PIP_PACKAGES,
            ]
        )
        configure_debian(args, config, token)
        private_write(
            G_GRAPHICS_FILE.expanduser(), json.dumps(software_graphics(args)) + "\n"
        )
    return debian_check(args)


def debian_check(args):
    python = args.venv / "bin/python3"
    if not python.is_file():
        raise SetupError(f"仮想環境がありません: {args.venv}")
    versions = json.loads(
        run(
            [python, "-B", "-c", G_DEPENDENCY_CHECK],
            capture=True,
            label="Python・Qt依存の確認",
        )
    )
    native = run(
        ["dpkg-query", "-W", "-f=${db:Status-Status}\n", *G_NATIVE_PACKAGES],
        capture=True,
    )
    if native.splitlines() != ["installed"] * len(G_NATIVE_PACKAGES):
        raise SetupError(
            "Qt描画またはXKBの依存パッケージが不足しています。セットアップを再実行してください。"
        )
    config = read_settings(args.workdir)
    board = config.get("GENERAL", "BOARD", fallback="")
    if board not in G_ANDROID_BOARDS or (
        args.board is not None and args.board != board
    ):
        raise SetupError("setting.confのGENERAL.BOARDを確認してください。")
    auth = G_AUTH_FILE.expanduser()
    read_auth(auth, private=True)
    return {
        **versions,
        "board": board,
        "repo": str(args.repo),
        "workdir": str(args.workdir),
        "python": str(python),
        "port": G_BRIDGE_PORT,
        "graphics": read_graphics(G_GRAPHICS_FILE.expanduser()),
    }


def guest_command(args, *command):
    return [
        "proot-distro",
        "login",
        args.distro,
        "--shared-tmp",
        "--bind",
        str(Path.home()),
        "--",
        *map(str, command),
    ]


def guest_setup_command(args):
    command = [
        # PRoot may resolve a bare command against the host PATH before entry.
        "/usr/bin/python3",
        "-B",
        args.repo / "scripts/install/android.py",
        "debian",
        "--repo",
        args.repo,
        "--workdir",
        args.workdir,
        "--venv",
        args.venv,
    ]
    if args.board is not None:
        command += ["--board", args.board]
    return command


def termux_setup(args):
    prefix = Path(os.environ.get("PREFIX", ""))
    if not (prefix / "bin/pkg").is_file() or not (prefix / "bin/python3").is_file():
        raise SetupError(
            "Pythonを導入したTermux内で実行してください（pkg install python）。"
        )
    if args.token is not None:
        raise SetupError("--auth-stdinはDebian側への内部転送専用です。")
    home = Path.home()
    auth = home / ".config/pizero_bikecomputer/android_bridge.auth"
    token = (
        read_auth(args.auth_file)
        if args.auth_file is not None
        else read_auth(auth, private=True)
    )
    launcher = prefix / "bin/pizero-android"
    if launcher.exists() and G_LAUNCHER_MARKER not in launcher.read_text():
        raise SetupError(f"同名の既存コマンドを保護しました: {launcher}")
    if not args.check:
        run(["pkg", "install", "-y", "x11-repo"])
        run(["pkg", "install", "-y", "proot-distro", "termux-x11-nightly"])
    for command in ("proot-distro", "termux-x11"):
        if shutil.which(command) is None:
            raise SetupError(f"Termuxに必要なコマンドがありません: {command}")
    # Reuse a provisioned container; never reinstall or reset a user's rootfs.
    run(
        guest_command(args, "/bin/test", "-f", args.repo / "scripts/install/android.py")
    )
    command = guest_setup_command(args)
    if not args.check:
        run(
            guest_command(
                args,
                "/bin/sh",
                "-c",
                ". /etc/os-release; "
                '[ "$ID" = debian ] && [ "$(id -u)" = 0 ] || exit 2; '
                "export DEBIAN_FRONTEND=noninteractive; "
                "command -v python3 >/dev/null 2>&1 || { apt-get update && "
                "apt-get install -y --no-install-recommends python3; }",
            )
        )
        run(guest_command(args, *command, "--auth-stdin"), input=token + "\n")
    info = json.loads(
        run(guest_command(args, *command, "--check", "--json"), capture=True)
    )
    runtime = home / ".local/share/pizero_bikecomputer/run_android.py"
    graphics_path = G_GRAPHICS_FILE.expanduser()
    if args.check:
        if not runtime.is_file() or not launcher.is_file():
            raise SetupError(
                "通常起動コマンドが未配置です。--checkを外してセットアップしてください。"
            )
        graphics = read_graphics(graphics_path)
        if (
            graphics["backend"] == "virgl"
            and not (prefix / "bin/virgl_test_server_android").is_file()
        ):
            raise SetupError("VirGLが未導入です。セットアップを再実行してください。")
    else:
        native_probe = Path(__file__).resolve().parents[2] / G_OPENGL_PROBE
        server = VirGLServer(tempfile.gettempdir(), "/system/bin/sh")

        def guest_probe(socket_path):
            guest_socket = "/tmp/" + socket_path.parent.name + "/renderer"
            return probe_graphics(
                guest_command(
                    args,
                    "env",
                    *guest_env_args(graphics_environment("virgl", guest_socket)),
                    info["python"],
                    "-B",
                    args.repo / G_OPENGL_PROBE,
                    "--platform",
                    "mesa",
                )
            )

        graphics = asyncio.run(
            detect_graphics(
                info["graphics"],
                lambda: probe_graphics(
                    [sys.executable, "-B", native_probe, "--platform", "android"]
                ),
                lambda: run(["pkg", "install", "-y", "virglrenderer-android"]),
                guest_probe,
                server,
            )
        )
        source = run(
            guest_command(args, "/bin/cat", args.repo / "scripts/run_android.py"),
            capture=True,
        )
        private_write(auth, token + "\n")
        private_write(runtime, source)
        private_write(graphics_path, json.dumps(graphics) + "\n")
        arguments = [
            sys.executable,
            str(runtime),
            "--distro",
            args.distro,
            "--repo",
            info["repo"],
            "--workdir",
            info["workdir"],
            "--python",
            info["python"],
            "--auth-file",
            str(auth),
            "--graphics-config",
            str(graphics_path),
        ]
        private_write(
            launcher,
            f"#!{prefix}/bin/sh\n{G_LAUNCHER_MARKER}\n"
            f'exec {shlex.join(arguments)} -- "$@"\n',
            mode=0o700,
        )
    return {**info, "graphics": graphics, "launcher": str(launcher)}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=("termux", "debian"))
    parser.add_argument(
        "--check", action="store_true", help="Read-only readiness check"
    )
    parser.add_argument(
        "--json", action="store_true", help="Print machine-readable check results"
    )
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--workdir", type=Path)
    parser.add_argument("--venv", type=Path, default=Path("/root/.venvs/pizero"))
    parser.add_argument("--distro", default="debian")
    parser.add_argument("--board", choices=G_ANDROID_BOARDS)
    parser.add_argument(
        "--auth-file", type=Path, help="Pairing file explicitly exported from the APK"
    )
    parser.add_argument("--auth-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.repo is None:
        if args.environment == "termux":
            args.repo = Path.home() / "pizero_bikecomputer"
        else:
            args.repo = Path(__file__).resolve().parents[2]
    args.workdir = args.workdir or args.repo
    for name in ("repo", "workdir", "venv"):
        if not vars(args)[name].is_absolute():
            parser.error(f"--{name} must be an absolute path inside Debian")
    if args.auth_file is not None:
        args.auth_file = args.auth_file.expanduser()
    if args.auth_stdin and (args.auth_file is not None or args.check):
        parser.error("--auth-stdin cannot be combined with --auth-file or --check")
    if args.check and args.auth_file is not None:
        parser.error("--check verifies the installed pairing file; omit --auth-file")
    if args.json and not args.check:
        parser.error("--json requires --check")
    args.token = validate_auth(sys.stdin.read().strip()) if args.auth_stdin else None
    return args


def main():
    try:
        args = parse_args()
        info = (
            termux_setup(args) if args.environment == "termux" else debian_setup(args)
        )
        if args.json:
            print(json.dumps(info, ensure_ascii=False))
        else:
            print("Android共通環境の確認が完了しました。")
            print(
                f"描画: {info['graphics']['backend']} ({info['graphics']['renderer']})"
            )
            if "launcher" in info:
                print(f"通常起動: {info['launcher']}")
    except configparser.Error:
        print(
            "設定ファイルを読み込めませんでした。内容を確認してください。",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, SetupError, CleanupBlocked) as error:
        print(f"セットアップを完了できませんでした: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
