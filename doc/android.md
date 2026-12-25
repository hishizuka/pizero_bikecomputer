# Running Pi Zero Bikecomputer on Android

Pi Zero Bikecomputer runs in Debian on the phone. Termux:X11 displays the
interface, and the Pi Zero Bikecomputer Bridge app provides GPS, built-in
sensors, battery data, Bluetooth and optional USB ANT+ access. This setup
does not require root access on Android or Google Play services.

Use the same revision of the project for the bridge APK and the Python app.
The commands below assume that the Debian container is named `debian` and
that the project is in `$HOME/pizero_bikecomputer` in Termux.

## Build and install the bridge

The bridge supports Android 8.0 (API 26) and later. On the computer used
to build it, install Python 3, JDK 17 or later, and the Android SDK with
`platforms;android-36`, `build-tools;36.1.0` and Platform Tools.

From the project root, build the APK and install it on a device with USB
debugging enabled and authorized for this computer.

```sh
python3 android/build.py --sdk /path/to/Android/sdk --java-home /path/to/jdk
adb install -r android/build/pizero-android-bridge-debug.apk
```

You can omit the two path options if `ANDROID_HOME` and `JAVA_HOME` are set.

## Pair the bridge

1. Open **Pi Zero Bikecomputer Bridge** and tap **Start / Update permissions**.
   Allow precise location for GPS and Bluetooth access for BLE sensors.
   Allow notifications to see the running status and the **Stop** button.
2. Tap **Save authentication file** and save `android_bridge.auth` in Downloads.
   The installer will copy this file into both environments.
3. Tap **Stop** if you want the launcher to start and stop the bridge for you.
   A bridge that you start manually stays running after the ride.

Keep the file private. Delete the copy in Downloads after setup succeeds.
If you clear the bridge app's data or reinstall it, export a new file and
repeat setup with `--auth-file`.

## Set up Termux and Debian

Install Termux and the [Termux:X11 Android app](https://github.com/termux/termux-x11#readme).
In Termux, install Python and PRoot-Distro, then grant access to Downloads.

```sh
pkg install python proot-distro
termux-setup-storage
```

Use an existing Debian 13 or later container, or create one using the
[PRoot-Distro instructions](https://github.com/termux/proot-distro#readme).
The installer reuses the container. If it has a different name, add
`--distro NAME` to the installer commands.

Place a copy of the project in `$HOME/pizero_bikecomputer` in Termux.
Run the following commands **in Termux**, outside Debian.

```sh
cd "$HOME/pizero_bikecomputer"
python3 scripts/install/android.py termux \
  --auth-file "$HOME/storage/downloads/android_bridge.auth"
python3 -B scripts/install/android.py termux --check
```

Setup installs the Termux:X11 package and Debian dependencies, creates
`/root/.venvs/pizero` with Debian's Python, checks graphics support and
installs the `pizero-android` command. The read-only `--check` verifies the
installation and authentication files. The first launch tests the live
connection to the bridge.

For a new installation, setup sets `BOARD = android` in the `[GENERAL]`
section of `setting.conf`. To switch an existing configuration from another
board, add `--board android` to the setup command. The installer saves the
previous file as `setting.conf.android.bak` once and preserves the other settings.

## Start and stop the app

In Termux, run the launcher to open the app full screen with the standard layout.

```sh
pizero-android
```

To check sensor readings, use the Android layout. Custom arguments replace
the default arguments, so include `--fullscreen` if you want it.

```sh
pizero-android --fullscreen --layout layouts/layout-android.yaml
```

If swiping moves a pointer instead of changing pages, select **Direct touch**
in Termux:X11 or run `termux-x11-preference "touchMode:Direct touch"` in Termux.

Choose **Quit** in **System** or **Quick Actions**, or press Ctrl+C in Termux.
Wait for the app to save the ride and settings. The launcher leaves an existing
X11 session running. If it exits with code 75, check the app and its logs and
finish quitting before closing the remaining session.

## Bluetooth sensors

Enable Bluetooth in Android and grant the bridge Bluetooth permission.
With the bike computer closed, set `USE_INTERNAL = True` in the
`[SENSOR_BLE]` section of `setting.conf`. Restart the app and pair sensors
from the **Sensors** menu. Use Android's Bluetooth settings for tethering.

## USB ANT+ sensors

Use a phone with USB Host support and an ANTUSB2 or ANT USB-m dongle.
Bluetooth and GPS permissions are independent of USB access.

1. Connect the dongle, tap **Allow USB ANT+** in the bridge and approve the
   Android prompt. You may need to repeat this after reconnecting the dongle.
2. Install an OpenANT wheel with Android USB Host auto-discovery support in
   the Debian environment used by the app. For example, put the wheel in your
   Termux home directory and substitute its filename in this command.

   ```sh
   proot-distro login debian --bind "$HOME" -- \
     /root/.venvs/pizero/bin/python -m pip install "$HOME/openant-0.4-py3-none-any.whl"
   ```

3. With the app closed, set `status = True` and enter your network key in the
   [SENSOR_ANT section](software_installation.md#sensor_ant-section).
4. Start `pizero-android` and pair sensors from **Sensors**.

With `OPENANT_BACKEND` unset or set to `auto`, OpenANT uses the bridge when
it finds one authorized dongle. If the bridge reports no dongles, OpenANT
tries native USB and serial devices. If permission is denied or the choice
is ambiguous, grant access or connect only the intended dongle and retry.
To use only the Android bridge, run the following command in Termux.

```sh
OPENANT_BACKEND=usb_android pizero-android
```

## Update an installation

Update the project on the phone and install the matching bridge APK.
Rerun setup in Termux to refresh the launcher's local copy. If the pairing
file is still valid, setup reuses the installed copy.

```sh
cd "$HOME/pizero_bikecomputer"
python3 scripts/install/android.py termux
```
