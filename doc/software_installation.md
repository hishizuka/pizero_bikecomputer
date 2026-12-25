[Back to README.md](../README.md)

# Table of Contents

- [Software Installation](#software-installation)
  - [macOS or Linux](#macOS-or-Linux)
  - [Raspberry Pi OS](#Raspberry-Pi-OS)
    - [common](#common)
    - [Bluetooth and Cloud](#bluetooth-and-cloud)
    - [GPS module](#gps-module)
    - [ANT+ USB dongle](#ant-usb-dongle)
    - [Display](#display)
    - [I2C sensors](#i2c-sensors)
    - [CardputerZero (beta)](#cardputerzero-beta)
  - [Android](android.md)
- [Quick Start](#quick-start)
  - [Run on Wayland / X Window](#run-on-wayland--x-window)
  - [Run in console](#run-in-console)
    - [Manual execution](#manual-execution)
    - [Run as a service](#run-as-a-service)
  - [Usage](#usage)
  - [Button](#button)
    - [Software button](#software-button)
    - [Hardware button](#hardware-button)
  - [Menu screen](#menu-screen)
    - [Sensors](#sensors)
    - [Courses](#courses)
    - [Connectivity](#connectivity)
    - [Upload Activity](#upload-activity)
    - [Map and Data](#map-and-data)
    - [Profile](#profile)
    - [System](#System)
  - [Settings](#settings)
    - [setting.conf](#settingconf)
    - [state.pickle](#statepickle)
    - [layout.yaml](#layoutyaml)
    - [map.yaml](#mapyaml)
    - [config.py](#configpy)
  - [Prepare course files and maps](#prepare-course-files-and-maps)

# Software Installation

Requires Python version 3.13 or later, Qt 6.8 or later (PyQt6 or PySide6).
Raspberry Pi OS Trixie or later. Bookworm is not supported.

## macOS or Linux

Please build a python virtual environment since the pip command is used.

```
# macOS (Homebrew)
$ brew install python pyqt
$ python3 -m venv .venv
$ source .venv/bin/activate
$ pip install -U pip setuptools
$ pip install PyQt6 numpy cython pillow pyqtgraph fitparse oyaml polyline aiohttp qasync psutil requests pygeomag

# or Linux (Debian/Ubuntu)
$ python3 -m venv .venv
$ source .venv/bin/activate
$ pip install -U pip setuptools
$ pip install PyQt6 numpy cython pillow pyqtgraph fitparse oyaml polyline aiohttp qasync psutil requests pygeomag
$ sudo apt install sqlite3 libsqlite3-dev

# optional: cloud upload / live track
$ pip install garminconnect tb-mqtt-client mmh3 timezonefinder

$ git clone https://github.com/hishizuka/pizero_bikecomputer.git
$ cd pizero_bikecomputer
```

The RDP implementation from `hishizuka/crdp` is vendored in this repository,
so no separate `crdp` installation is required.

## Raspberry Pi OS

The program works with any Raspberry Pi OS [32-bit/64-bit] * [Lite/desktop].

Execute the following commands on the Raspberry Pi immediately after installation with the Internet connection.

```
$ /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/hishizuka/pizero_bikecomputer/refs/heads/master/install.sh)"
```

This command will install following ranges and you can at a minimum run the program without sensors.

- [Common](#common)
- [Bluetooth and Cloud](#bluetooth-and-cloud)
- [GPS module](#gps-module)
- [ANT+ USB dongle](#ant-usb-dongle)
- [Display / JDI & SHARP MIP display](#jdi--sharp-mip-display)

After executing the command, reboot and resume from [Quick Start](#quick-start).
Or, if you want to use a specific display/sensor, please read the following sections carefully.

The following are the steps for manual installation.
Here is [my setup guide in Japanese](https://qiita.com/hishi/items/8bdfd9d72fa8fe2e7573).

### Common

Install in the home directory of default user "pi". Also, your Raspberry Pi is connected to internet and updated with `apt update & apt upgrade`.

```
$ cd

$ sudo apt install git cython3 cmake python3.13-venv python3-setuptools python3-numpy sqlite3 libsqlite3-dev python3-pil python3-aiohttp python3-psutil python3-pyqt6 python3-pyqt6.qtsvg qt6-svg-plugins pyqt6-dev-tools

# If there is no python virtual environment.
$ python -m venv --system-site-packages ~/.venv
$ source ~/.venv/bin/activate
$ echo "source ~/.venv/bin/activate" >> ~/.bashrc

$ pip install fitparse oyaml polyline qasync pyqtgraph requests pygeomag

$ git clone https://github.com/hishizuka/pizero_bikecomputer.git
$ cd pizero_bikecomputer
```

The RDP implementation from `hishizuka/crdp` is vendored in this repository,
so no separate `crdp` installation is required.

The app and boot launcher discover the Raspberry Pi header GPIO controller
by its kernel label. Use `gpiodetect` to list the available controllers and
`gpioinfo` to inspect their lines. The Sony CXD56xx I²C driver has its own
[GPIO setup](#sony-cxd56xx-gnss-over-i2c).

### Bluetooth and Cloud

Gadgetbridge, Strava, Garmin and ThingsBoard

```
$ sudo apt install bluez-obexd
$ pip install bleak pycycling
$ pip install gadgetbridge-rpi-link
$ pip install garminconnect tb-mqtt-client mmh3 timezonefinder
```

`install.sh` sets the BlueZ discovery scan to a 60 ms interval with a 30 ms
window and limits the ATT MTU for compatibility with the CA600 power-meter
relay. For a manual installation, edit `/etc/bluetooth/main.conf` and set these
values in the existing sections:

```ini
[LE]
ScanIntervalDiscovery = 96
ScanWindowDiscovery = 48

[GATT]
ExchangeMTU = 247
```

The discovery values use BlueZ's 0.625 ms units. Compared with the controller's
11.25/11.25 ms discovery defaults on the tested CM0, the 60/30 ms setting reduced
scan radio duty and improved Wi-Fi throughput during repeated BLE discovery.
The 247-byte ATT MTU avoids a CA600 service-discovery response ending partway
through a characteristic entry at BlueZ's 517-byte default. The application
still uses standard HRS, CSCS and CPS profiles without device-name or
address-specific handling.

Reboot after changing the discovery values. Restarting `bluetooth.service` is
not sufficient on the tested controller because it can retain the previously
loaded interval and window until the next reboot. The MTU can be applied by
restarting Bluetooth, but make sure the current network connection does not use
Bluetooth PAN before running `sudo systemctl restart bluetooth`.

BlueZ stores the last connection parameters a sensor requested and uses them for
its next connection. To start every connection at 30-50 ms with a 5-second
supervision timeout, the application loads these values per device, which requires
`CAP_NET_ADMIN`. The installed service grants it with
`AmbientCapabilities=CAP_NET_ADMIN`. Without this capability BLE sensors still work,
but reconnecting can take about three times longer.

On Raspberry Pi Compute Module 0, `install.sh` also sets `btc_mode=1` in the
board-specific CYW43439 NVRAM. The packaged file sets `btc_mode=0`, and BLE sensor
connections failed with that value while Wi-Fi was connected. Other Raspberry Pi
Wi-Fi chips already use `btc_mode=1`. For a manual installation, run the following
commands and reboot:

```bash
sudo dpkg-divert --local --rename --divert '/usr/lib/firmware/brcm/brcmfmac43439-sdio.raspberrypi,0-compute-module.txt.distrib' --add '/usr/lib/firmware/brcm/brcmfmac43439-sdio.raspberrypi,0-compute-module.txt'
```

```bash
sed -E 's/^btc_mode=0$/btc_mode=1/' /usr/lib/firmware/cypress/cyfmac43439-sdio.txt | sudo tee '/usr/lib/firmware/brcm/brcmfmac43439-sdio.raspberrypi,0-compute-module.txt' > /dev/null
```

To restore the packaged CM0 NVRAM, remove the generated file and remove the
diversion. The diverted symbolic link is then restored automatically:

```bash
sudo rm -f '/usr/lib/firmware/brcm/brcmfmac43439-sdio.raspberrypi,0-compute-module.txt'
sudo dpkg-divert --local --rename --divert '/usr/lib/firmware/brcm/brcmfmac43439-sdio.raspberrypi,0-compute-module.txt.distrib' --remove '/usr/lib/firmware/brcm/brcmfmac43439-sdio.raspberrypi,0-compute-module.txt'
sudo reboot
```

### GPS module

`install.sh` displays a GPS menu. Choose one option by number:

| Input | GPS option |
| --- | --- |
| `0` | No GPS |
| `1` | u-blox direct UBX using pyubx2 (MAX-M10S/N etc., UART or I2C) |
| `2` | UART GPS through GPSD (NMEA receivers) |
| `3` | Sony CXD56xx GNSS over I2C |
| `q` | Quit the installer before installing packages |

Only the selected GPS option's packages are installed. Invalid input prompts
you to choose again.

For all GPS paths:

```
$ pip install timezonefinder
$ pip uninstall -y flatbuffers
$ PIP_CONFIG_FILE=/dev/null pip install -U --no-cache-dir -i https://pypi.org/simple flatbuffers
```

#### u-blox direct UBX GPS

Use this for u-blox receivers such as MAX-M10S/N when the application talks to
the receiver directly with the UBX protocol. This path does not use `gpsd`.
Enable UART if the receiver is connected by UART, and enable I2C if the
receiver is connected by I2C.

```
$ sudo apt install python3-smbus2 python3-serial
$ pip install pyubx2 azarashi
```

On Raspberry Pi OS, install pySerial through `python3-serial` for both ANT+
and u-blox. The virtual environment from [Common](#common) uses
`--system-site-packages` to access it.

For u-blox AssistNow Live/Predictive Orbits, add the ZTP token to
`setting.conf`. If `assistnow_token` is empty, AssistNow is skipped.

```
[GPSD_UBLOX_PARAM]
assistnow_token =
use_power_save = False

[GPS_QZSS_DCR]
status = False
popup_distance_km = 100.0
```

QZSS DCR settings are shared by u-blox and CXD56xx receivers in
`[GPS_QZSS_DCR]`. Set `status=True` to receive reports and use
`popup_distance_km` for the notification area margin. With u-blox, disable
`use_power_save` in `[GPSD_UBLOX_PARAM]` before enabling DCR. The GPS menu only
saves a change after receiver confirmation; u-blox also verifies settings by
readback.

DCR decoding requires `azarashi>=0.17.1`. CXD56xx integration also requires a
source build of `rpi-cxd56xx-gnss` providing `wait_ready`, `session_status`,
`read_dcreports`, `DCReport.to_azarashi_packet`, and `CXD56xxSessionError`; the
package version alone does not identify these APIs. Install that checkout into
the application's virtual environment before starting the application. Receiver
creation, configuration confirmation and close run outside the Qt event loop.

The CXD56xx backend uses `DCReport.to_azarashi_packet(reconstruct_crc=True)` to
prepare decoder input. The library reconstructs the CRC; the application passes
the resulting packet directly to the shared decoder and store without keeping
separate original and reconstructed copies. The u-blox input path is unchanged.

Japanese report labels and bodies require Japanese fonts. On minimal Raspberry
Pi OS installations, install them with `sudo apt install fonts-noto-cjk`.

Only reports accepted by azarashi enter history and popups. Invalid messages are
counted without per-message warnings or CRC notifications. Host UTC must be qualified
by system NTP synchronization or agreement with valid GNSS UTC; a position fix
is not required. Reports received before clock qualification or across a clock
step are discarded, and alert lifetimes use a monotonic clock.

The integration was tested without GNSS hardware on macOS 27.0.1 arm64 with
Python 3.14, azarashi 0.17.1 and pyubx2 1.3.1. Automated tests use a mocked
CXD56xx device and u-blox transport, including recorded library packets for marine,
northwest Pacific tsunami and NULL messages. Raspberry Pi I2C/GPIO startup,
DCR toggles and shutdown were verified on 2026-10-23. The updated application
path using the packet adapter was verified on 2026-10-25 with a Raspberry Pi
Zero 2 W, Debian 13.7 Trixie, Python 3.13.5 and CXD5610 v00.201. Live reception,
Japanese body display through Qt LinuxFB, DCR toggles, continued 3D positioning,
normal shutdown, shutdown during a setting change and reopening all passed.

#### UART GPS through GPSD

Use this for NMEA GPS receivers managed by `gpsd`. Assume Serial interface is
on and login shell is off in raspi-config and the GPS device is connected as
`/dev/ttyS0`. If the GPS device is `/dev/ttyAMA0`, modify gpsd config
file(`/etc/default/gpsd`).

```
$ sudo apt install gpsd python3-gps libffi-dev
$ sudo cp scripts/install/etc/default/gpsd /etc/default/gpsd
$ sudo systemctl enable gpsd
$ sudo systemctl enable gpsd.socket
```

Check with `cgps` or `gpsmon` command.

#### Sony CXD56xx GNSS over I2C

This backend uses [rpi-cxd56xx-gnss](https://github.com/hishizuka/rpi-cxd56xx-gnss)
and its `CXD56xx` Python class. The current driver targets CXD5610;
CXD5605 compatibility is unverified. Python 3.13+ and libgpiod 2.0+ are required.

Use the application's virtual environment from [Common](#common). Install the
build dependencies and ensure your user can access the I2C and GPIO devices.

```sh
sudo apt install git build-essential python3-dev python3-smbus2 python3-libgpiod libgpiod-dev gpiod
sudo usermod -aG i2c,gpio "$USER"
```

If you just added the group memberships, log out and back in before continuing.

Connect the GNSS module's I2C and interrupt signals according to its voltage
requirements. The default connections on Raspberry Pi are `/dev/i2c-1` at
address `0x24` and BCM GPIO 17 for the interrupt.

When you select Sony CXD56xx in `./install.sh`, the installer uses the
application's GPIO detector and rebuilds `rpi-cxd56xx-gnss` with the detected
chip path. Export `CXD56XX_GPIO_CHIP` before running the installer to select a
specific chip.

For manual installation, run the detector from the repository root.

```sh
CXD56XX_GPIO_CHIP=$(
    python - <<'PY'
from modules.helper.gpio import detect_gpio

line = detect_gpio().resolve(17)
if line is None:
    raise SystemExit("Could not find BCM GPIO 17. Check gpiodetect and gpioinfo.")
print(line[0])
PY
) && export CXD56XX_GPIO_CHIP
```

The package compiles this path into the driver. If the path changes after
installation, run the pip command below again with `--force-reinstall`.
For other wiring settings, follow the package's
[README](https://github.com/hishizuka/rpi-cxd56xx-gnss#readme).

To install the package manually from PyPI, use the resolved path.

```sh
CXD56XX_GPIO_CHIP="${CXD56XX_GPIO_CHIP:?Resolve the GPIO chip first}" \
    python -m pip install --no-cache-dir rpi-cxd56xx-gnss
```

The pip package does not modify `config.txt`.
The installer automatically enables I2C at 400kHz without asking
`Configure I2C at 400kHz?`, reusing an existing baudrate setting without adding
another one. Reboot after installation. For manual setup, follow the steps below.
The installer keeps enable and baudrate settings on separate lines because
`raspi-config` replaces the entire `dtparam=i2c_arm=...` line.

Enable I2C at **400kHz** in `/boot/firmware/config.txt`. Back up the file first:

```sh
sudo cp -an /boot/firmware/config.txt /boot/firmware/config.txt.before-cxd56xx
sudo nano /boot/firmware/config.txt
```

Set these lines near the top, before conditional sections or `dtoverlay`
directives. Edit existing I2C settings instead of adding duplicates:

```ini
dtparam=i2c_arm=on
dtparam=i2c_arm_baudrate=400000
```

Reboot to apply the I2C settings.

```sh
sudo reboot
```

After reconnecting, confirm the configured clock is `400000 Hz`:

```sh
python3 - <<'PY'
from pathlib import Path

path = Path("/sys/bus/i2c/devices/i2c-1/of_node/clock-frequency")
print(int.from_bytes(path.read_bytes(), "big"), "Hz")
PY
```

Activate the application's virtual environment and run `cxd56xx-gnss` for a
standalone reception check. Stop it with Ctrl+C before starting the application.
The application selects `CXD56xx_GPS` when address `0x24` responds and the
package can be imported. If hardware or the package is unavailable, detection
continues with the other GPS backends.

The driver is built when the package is installed; it is no longer built at
application startup. Older in-tree CXD5610 extensions are not used.


### ANT+ USB dongle

Run the `pip3` command with the virtual environment from [Common](#common)
activated.

```
$ sudo apt install python3-pip python3-usb python3-serial
$ pip3 install --ignore-installed git+https://github.com/hishizuka/openant.git
$ openant_udev_installer="$(command -v openant-install-udev)"
$ sudo "$openant_udev_installer"
$ sudo usermod -aG dialout "$USER"
```

`openant-install-udev` installs openant's udev rules. Log out and back in, or
reboot, before using ANT+ so the udev and group changes are applied.

#### Optional official ANT+ icons

Official ANT+ icon files are not distributed with this project. ANT+ Adopters
who are authorized to use them can manually download the
[ANT+ Brand Tools package](https://www.thisisant.com/developer/ant-plus/certification/#115_tab)
(login required) and place the official PNG files at:

```
img/logos/ant_plus_icon_standard.png
img/logos/ant_plus_icon_reverse.png
```

The files are excluded from Git. Their use remains subject to the ANT+ Adopter
Agreement and ANT Wireless Brand Guidelines. If either file is absent, the
application displays `(ANT+)` instead.
 

### Display

Assume SPI interface is on in raspi-config.

#### JDI & SHARP MIP display

For `MIP_*` displays, select one of these paths:

- [Memory LCD DRM Driver](https://github.com/hishizuka/memory-lcd-drm), the recommended
  kernel driver (`QT_QPA_PLATFORM=linuxfb:fb=/dev/fb0`)
- `spidev` + `libgpiod` (`QT_QPA_PLATFORM=offscreen`)

Both paths use the Linux backlight class at `/sys/class/backlight/backlight/`.
The kernel generates the hardware PWM, and the app uses the same manual and
automatic brightness controls with either display backend.

The public repository is named `memory-lcd-drm`; the kernel module and device tree
overlay still use `sharp-drm`, and sysfs uses `/sys/module/sharp_drm/`. Existing
display detection and `dtoverlay=sharp-drm` settings remain compatible.

In `install.sh`, select **MIP with Memory LCD DRM** or **MIP with spidev**.
Choose the panel, then select the GPIO18 backlight, GPIO13 buzzer, and Bryton
Rider S800 touchscreen as applicable. The DRM profile also offers
`max_framebuffers=0` for a MIP-only framebuffer. The spidev profile uses
active-high SPI0 CE0 (GPIO8) and assumes CE1 is unused.
The two-panel DRM preset uses both CE0 and CE1. Select the
`pizero_bikecomputer` board in `setting.conf` for that board's dual-screen
layout and controls.

The installer writes these boot settings inside the
`# BEGIN Pi Zero Bikecomputer display` / `# END Pi Zero Bikecomputer display`
block in `/boot/firmware/config.txt`. It appends the block under `[all]` on the
first run and replaces that block on later runs. It keeps the first pre-change
copy as `/boot/firmware/config.txt.before-pizero-display`. If the installer lists
conflicting overlay lines from an older installation or an included file, review
them and comment out the obsolete lines before retrying. Choose **Keep existing
display settings** to continue using a custom or non-MIP configuration, or
**PWM1 buzzer only** to set up the GPIO13 PWM output without a managed MIP panel.
For an existing managed MIP panel, enable the buzzer in its MIP profile.

The installer records the selected MIP panel in `[GENERAL]` in `setting.conf`.
With `BOARD = auto`, it also sets `USE_BACKLIGHT` in `[DISPLAY_PARAM]`; specific
board presets supply their own backlight setting. A running bike computer service
is stopped when applying a MIP profile so it can save its settings first.
If switching an existing service between DRM and spidev, also select
**Install services** to apply the new Qt platform. Reboot to apply the boot
configuration and start the enabled service.

The DRM profile clones the driver source into `~/memory-lcd-drm`, installs the
matching kernel image and headers metapackages, then runs `sudo make install_dkms`
to install the module, overlay, and udev rules. An existing source directory is
reused. If the running kernel's headers are missing after a kernel update, reboot
and rerun the installer. DKMS rebuilds the module on later kernel updates when
matching headers are installed.

The separate DMA-BUF presenter option builds `libsharp_presenter.so` from the
same checkout. It does not change the GUI or service selection; PyQt remains
the default. See the [PyQt GPU map guide](gpu_map_presenter.md).

For manual installation:

```sh
sudo apt install git build-essential device-tree-compiler dkms
cd ~
git clone https://github.com/hishizuka/memory-lcd-drm.git
cd ~/memory-lcd-drm
uname -r
```

Install the packages matching the running kernel:

| Running kernel suffix | Kernel image and headers |
|:-|:-|
| `rpt-rpi-2712` | `sudo apt install linux-image-rpi-2712 linux-headers-rpi-2712` |
| `rpt-rpi-v8` | `sudo apt install linux-image-rpi-v8 linux-headers-rpi-v8` |
| `rpt-rpi-v6` | `sudo apt install linux-image-rpi-v6 linux-headers-rpi-v6` |
| `rpt-rpi-v7` | `sudo apt install linux-image-rpi-v7 linux-headers-rpi-v7` |
| `rpt-rpi-v7l` | `sudo apt install linux-image-rpi-v7l linux-headers-rpi-v7l` |

If installing these packages updates the kernel, reboot and verify its headers
before continuing:

```sh
cd ~/memory-lcd-drm
ls /lib/modules/$(uname -r)/build/Makefile
sudo make install_dkms
sudo usermod -aG video "$USER"
```

See the driver's
[installation guide](https://github.com/hishizuka/memory-lcd-drm#quick-installation)
for supported kernels and validation details.

For example, an AUO U340QBN01 (272x451, 64 colors) uses:

```ini
[all]
dtparam=spi=on
dtoverlay=sharp-drm,width=272,height=451,colors=64
```

Choose the appropriate line from the driver's
[panel configuration examples](https://github.com/hishizuka/memory-lcd-drm#panel-configuration-examples).
For driver-controlled backlight, add `backlight_pwm` to the `sharp-drm` line.
PWM0 alone needs no separate `pwm` overlay. When also using a PWM1 buzzer, place
`dtoverlay=pwm-2chan,pin=18,func=2,pin2=13,func2=4` after the `sharp-drm` line,
as described in the driver's
[backlight guide](https://github.com/hishizuka/memory-lcd-drm#backlight-pwm).

The recommended PyQt/linuxfb setup uses one MIP framebuffer, `/dev/fb0`.
Set `max_framebuffers=0` in `/boot/firmware/config.txt` to omit the firmware
framebuffer, and keep `enable_uart=1` when UART hardware is used. In the single-line
`/boot/firmware/cmdline.txt`, keep `console=tty1` and use `fbcon=map:9` to keep the
kernel console off the MIP display and the UART. Remove any `console=` token
that selects the GPS or nRF52840 UART, such as `console=serial0,115200`.
Run the application with
`QT_QPA_PLATFORM=linuxfb:fb=/dev/fb0`.

`install.sh` defaults the DRM service to `linuxfb:fb=/dev/fb0`. Set the console
options in `cmdline.txt` separately if needed. Leave HDMI detection automatic
for this software rendering setup.
Verify that `/proc/fb` contains only `0 sharp_drmdrmfb` and
`/sys/class/graphics/fb0/name` contains `sharp_drmdrmfb`.

##### Hardware PWM backlight with spidev

On Raspberry Pi Zero, Zero W/WH and Zero 2 W, connect the backlight PWM input
to GPIO18 (header pin 12). The `mip-pwm-backlight` overlay uses Linux's
`pwm-backlight` driver with PWM channel 0 at 64 Hz and 256 linear brightness
levels. It works with the Python and C++ paths of the `spidev` display backend.

Run `install.sh`, choose **MIP with spidev**, and select the GPIO18 MIP backlight.
The installer installs the overlay, configures the PWM pins, and grants the
`video` group access to `brightness` and `bl_power`. Reboot to apply the boot settings.

For manual installation, run these commands from the repository root:

```bash
sudo apt install device-tree-compiler python3-spidev python3-libgpiod libgpiod-dev
sudo dtc -@ -I dts -O dtb -o /boot/firmware/overlays/mip-pwm-backlight.dtbo \
    scripts/install/boot/overlays/mip-pwm-backlight.dts
sudo install -m 644 scripts/install/etc/udev/rules.d/99-mip-pwm-backlight.rules /etc/udev/rules.d/
sudo usermod -aG gpio,spi,video "$USER"
```

Add the following to `/boot/firmware/config.txt`:

```ini
[all]
dtparam=spi=on
dtoverlay=spi0-1cs-inverted
dtoverlay=pwm,pin=18,func=2
dtoverlay=mip-pwm-backlight
dtoverlay=
dtparam=audio=off
```

If the buzzer also uses GPIO13, replace the `pwm` line with
`dtoverlay=pwm-2chan,pin=18,func=2,pin2=13,func2=4`. Apply the PWM pin overlay
only once. This example uses active-high CE0 and leaves CE1 unused.
The empty `dtoverlay=` line ends overlay parameter scope so `audio=off`
applies to the base device tree.

With `BOARD = auto`, set `USE_BACKLIGHT = True` in `[DISPLAY_PARAM]` in
`setting.conf`. An explicit board preset supplies its own backlight setting.
After rebooting, check that
`/sys/class/backlight/backlight/brightness` and `bl_power` are writable by the
app's user. If the kernel backlight is unavailable, the panel can still display
images and the app disables its backlight controls.

#### Display HAT Mini, Pirate Audio

```
$ pip install st7789
```

#### ST7789 Breakout

```
$ pip install st7789
```

#### PiTFT 2.4

see [hardware_installation_pitft.md](./hardware_installation_pitft.md#display)

#### E-ink Displays

##### PaPiRus ePaper / eInk Screen HAT for Raspberry Pi

Follow [official setup guide](https://github.com/PiSupply/PaPiRus)

##### DFRobot e-ink Display Module for Raspberry Pi 4B/3B+/Zero W

Follow [official setup guide](https://wiki.dfrobot.com/Raspberry_Pi_e-ink_Display_Module_SKU%3A_DFR0591) and install manually.


### I2C sensors

Assume I2C interface is on in raspi-config.

BHI360/BHI385 Shuttle Board 3.0 and Sony CXD56xx GNSS require I2C at
**400kHz**. Back up `/boot/firmware/config.txt`, then update the existing I2C
settings to the following lines near the top, before conditional sections or
`dtoverlay` directives. Avoid duplicate settings and reboot after editing:

```ini
dtparam=i2c_arm=on
dtparam=i2c_arm_baudrate=400000
```

When I2C is enabled without selecting Sony CXD56xx, `install.sh` asks
`Configure I2C at 400kHz?`. Answer `y` to apply the setting above, or `n` to
preserve the existing baudrate. Sony CXD56xx automatically enables I2C at
400kHz and skips this question. Reboot after changing the settings.

Next, install `smbus2` if not installed.

```
$ sudo apt install python3-smbus2
```

#### Main sensors (pressure, temperature, IMU and light)

Install pip packages of the sensors you own.

Here is an example.
```
$ pip install adafruit-circuitpython-bmp280
```

| Manufacturer+Sensor | Product | Recommend | additional pip package |
|:-|:-|:-|:-|
| [Bosch BMP280](https://www.adafruit.com/product/2651) | [Adafruit](https://www.adafruit.com/product/2651) | | None |
| [Bosch BMP390](https://www.adafruit.com/product/4816) | [Adafruit](https://www.adafruit.com/product/4816) | | optional Cython helper(*1), Python driver included |
| [Bosch BMP581](https://www.sparkfun.com/products/20170) | [SparkFun](https://www.sparkfun.com/products/20170) | o | bundled Cython helper(*1) |
| [Bosch BMI270](https://www.bosch-sensortec.com/products/motion-sensors/imus/bmi270/) | | o | bundled Cython helper(*1) |
| [Bosch BMM150 (Obsolete)](https://www.bosch-sensortec.com/products/motion-sensors/magnetometers/bmm150/) | | o | bundled Cython helper(*1) |
| [Bosch BMM350](https://www.bosch-sensortec.com/products/motion-sensors/magnetometers/bmm350/) | | | bundled Cython helper(*1) |
| [Bosch BHI360 Shuttle Board 3.0](https://www.bosch-sensortec.com/en/products/smart-sensor-systems/bhi360) | | o | bundled Cython helper(*1) |
| [Bosch BHI385 Shuttle Board 3.0](https://www.bosch-sensortec.com/en/products/smart-sensor-systems/bhi385) | | o | bundled Cython helper(*1) |
| [Bosch BNO055](https://www.bosch-sensortec.com/products/smart-sensor-systems/bno055/) | [Adafruit](https://www.adafruit.com/product/4646) | | adafruit-circuitpython-bno055(*2) | 
| [MEMSIC MMC5983MA](https://www.memsic.com/magnetometer-5) | [SparkFun](https://www.sparkfun.com/products/19895) | | None |
| [STMicroelectronics LIS3MDL](https://www.st.com/en/mems-and-sensors/lis3mdl.html) | [Adafruit](https://www.adafruit.com/product/4485) | | adafruit-circuitpython-lis3mdl |
| [STMicroelectronics ISM330DHCX](https://www.st.com/en/mems-and-sensors/ism330dhcx.html) | [SparkFun](https://www.sparkfun.com/products/19895) | | adafruit-circuitpython-lsm6ds |
| [Vishay VCNL4040](https://www.vishay.com/en/product/84274/) | [Adafruit](https://www.adafruit.com/product/4161) | o | None (bundled smbus2 driver) |
| [Lite-On LTR-308ALS-01](https://optoelectronics.liteon.com/upload/download/DS86-2016-0027/LTR-308ALS-01_Final_%20DS_V2.1.PDF) | | | None (bundled smbus2 driver) |
| | [ozzmaker Berry GPS IMU v4](https://ozzmaker.com/product/berrygps-imu/) | | adafruit-circuitpython-lsm6ds adafruit-circuitpython-lis3mdl |
| | [GPS PIE](https://gps-pie.com/) | | adafruit-circuitpython-bno055(*2) |
| | [waveshare Environment Sensor HAT](https://www.waveshare.com/environment-sensor-hat.htm) | | adafruit-circuitpython-bme280 adafruit-circuitpython-icm20x adafruit-circuitpython-tsl2591 adafruit-circuitpython-ltr390 adafruit-circuitpython-sgp40 |
| (Obsolete) Bosch BMX160+BMP388 | [DFRobot](https://www.dfrobot.com/product-1928.html) | | BMX160(*3) | 
| (Obsolete) [STMicroelectronics LPS33HW](https://www.st.com/resource/en/product_presentation/Sensors2018_Water_resistant_Pressure_Sensor_LPS33HW.pdf) | [Adafruit](https://www.adafruit.com/product/4414), [Strawberry Linux](https://strawberry-linux.com/catalog/items?code=12133)| | None |
| STMicroelectronics LSM6DS3TR-C (CardputerZero beta) | | | bundled smbus2 driver |
| (Obsolete) STMicroelectronics LSM6DS33 | [Adafruit](https://www.adafruit.com/product/4485) | | adafruit-circuitpython-lsm6ds |
| (Obsolete) [STMicroelectronics LSM9DS1](https://www.st.com/ja/mems-and-sensors/lsm9ds1.html) | [Adafruit](https://www.adafruit.com/product/4634) | | adafruit-circuitpython-lsm9ds1 | 
| | (Obsolete) [Pimoroni Enviro pHAT](https://learn.pimoroni.com/article/getting-started-with-enviro-phat) | | None |

BHI360 Shuttle Board 3.0 and BHI385 Shuttle Board 3.0 are handled by the same BHI3 Cython helper. The helper reads the chip ID register before loading firmware and selects the BHI360 or BHI385 build target automatically.

The application computes tilt and magnetic heading from BHI3 observations using
the board's `IMUAxisPreset` or the axes in `[SENSOR_IMU]`.

*1 It is also possible to use the official BOSCH C library with cython. Create a shared library with the following command and name and place it under LD_LIBRARY_PATH (e.g. /usr/local/lib).
Place the headers in a compiler include directory such as `/usr/local/include`.

- [BMP3_SensorAPI](https://github.com/boschsensortec/BMP3_SensorAPI)
  ```
  $ gcc -shared -fPIC -O2 -o libbmp3.so bmp3.c
  $ sudo mv libbmp3.so /usr/local/lib/
  $ sudo cp bmp3.h bmp3_defs.h /usr/local/include/
  $ sudo ldconfig
  ```
- [BMP5_SensorAPI](https://github.com/boschsensortec/BMP5_SensorAPI)
  - 
  ```
  $ gcc -shared -fPIC -O2 -o libbmp5.so bmp5.c
  $ sudo mv libbmp5.so /usr/local/lib/
  $ sudo cp bmp5.h bmp5_defs.h /usr/local/include/
  $ sudo ldconfig
  ```
- [BMI270_SensorAPI](https://github.com/boschsensortec/BMI270_SensorAPI/)
  - 
  ```
  $ gcc -shared -fPIC -O2 -o libbmi270.so bmi270.c bmi2.c
  $ sudo mv libbmi270.so /usr/local/lib/
  $ sudo cp bmi2.h bmi270.h bmi2_defs.h /usr/local/include/
  $ sudo ldconfig
  ```
- [BMM150_SensorAPI](https://github.com/boschsensortec/BMM150_SensorAPI/)
  - 
  ```
  $ gcc -shared -fPIC -O2 -o libbmm150.so bmm150.c
  $ sudo mv libbmm150.so /usr/local/lib/
  $ sudo cp bmm150.h bmm150_defs.h /usr/local/include/
  $ sudo ldconfig
  ```
- [BMM350_SensorAPI](https://github.com/boschsensortec/BMM350_SensorAPI/)
  - 
  ```
  $ gcc -shared -fPIC -O2 -o libbmm350.so bmm350.c
  $ sudo mv libbmm350.so /usr/local/lib/
  $ sudo cp bmm350.h bmm350_defs.h /usr/local/include/
  $ sudo ldconfig
  ```

- [BHI360_SensorAPI](https://github.com/boschsensortec/BHI360_SensorAPI)
  - Use v2.3.1 (latest verified on 2026-09-06). Run these commands from the SDK repository root.
  - Build the SensorAPI core used by the helper. The COINES console parser and API dispatch table are not required.
  ```
  $ git fetch --tags origin
  $ git checkout v2.3.1
  $ gcc -shared -fPIC -O2 -Wl,--no-undefined -o libbhi360.so source/bhi360.c source/bhi360_hif.c source/bhi360_*param.c source/bhi360_event_data.c source/bhi360_logbin.c
  $ sudo install -m 755 libbhi360.so /usr/local/lib/
  $ sudo cp source/bhi*.h /usr/local/include/
  $ sudo cp -a firmware/bhi360 /usr/local/include/
  $ sudo ldconfig
  ```

- [BHI385_SensorAPI](https://github.com/boschsensortec/BHI385_SensorAPI)
  - Use v2.1.1 (latest verified on 2026-09-06). Run these commands from the SDK repository root.
  - Build the SensorAPI core as for BHI360 above.
  ```
  $ git fetch --tags origin
  $ git checkout v2.1.1
  $ gcc -shared -fPIC -O2 -Wl,--no-undefined -o libbhi385.so source/bhi385.c source/bhi385_hif.c source/bhi385_*param.c source/bhi385_event_data.c source/bhi385_logbin.c
  $ sudo install -m 755 libbhi385.so /usr/local/lib/
  $ sudo cp source/bhi*.h /usr/local/include/
  $ sudo cp -a firmware/bhi385 /usr/local/include/
  $ sudo ldconfig
  ```

Update the shared library, headers, and firmware together. After an SDK update,
stop the application and remove the generated `bhi3_s_helper*.so` and
`bhi3_s_helper*.c` files under
`modules/sensor/i2c/cython/bhi3_shuttle_board_3/` (including its `__pycache__/`
directory), as well as matching helper build artifacts under `~/.pyxbld/`.
Then restart to rebuild the Cython helper.
BHI360 v2.3.1 uses the `BMM350_BMP58X_BME688_bsxsam_ndof` firmware and BMP
pressure sensor ID 150. The helper logs the BSX version and magnetic distortion
state changes; it does not configure a product-specific SIC matrix.
BHI360 and BHI385 use uncalibrated accelerometer (ID 3) and gyro
(ID 12) at 50 Hz. The helper also requests uncalibrated magnetic field (ID 21)
at 50 Hz when the firmware advertises it. The startup log reports whether
ID 21 is advertised, configured and received in the first FIFO poll. GPS
course supplies heading only on units without a magnetometer.
`bhi3_shuttle_board_3/build.py` prints these readings, pressure and temperature.

`G_BHI3_FIFO_LATENCY_MS` controls the firmware report latency and defaults to
500 ms. The Python motion update uses `G_SENSOR_REPORT_INTERVAL_MS`. Startup
reads back gyro IDs 12 and 14 and polls the FIFO after a 500 ms wait. The
`first_poll_done` and debug `ID14 totals` log lines show received bias samples.
The FIFO reader integrates ID 12 by the trapezoidal rule and returns each
interval once, with its duration, sensor-clock endpoint and continuity.

Automatic pause uses speed and the acceleration-based motion indicator
(`m_stat`) when wheel speed and BMI270 motion counters are unavailable. The
indicator confirms a stop after the standard deviation of the leveled
vertical acceleration in a two-second window stays below 15 mg for two seconds.
`m_stat` records `0` for complete stillness, `1` for stopped, and `2` for moving.
Both `0` and `1` count as stopped. Complete stillness requires the gyroscope and
accelerometer to pass the five-second stationary test. The `M_Stat` display
keeps the last confirmed state while samples are missing or a stop is being
confirmed. It shows `3.0` (unknown) until the first confirmed state.
Debug ride `imu.db` records uncalibrated and host-corrected interval
gyro and magnetic values, BSX offsets (ID 14), and the latest game rotation at
each environmental update.

On the S800 with direct I2C, both BMI270 drivers drain the 50 Hz accelerometer
and gyroscope FIFO at `G_SENSOR_REPORT_INTERVAL_MS`
(250 ms by default, or 500 ms). The driver checks continuity using the BMI270
sensor clock and integrates the gyro samples with the trapezoidal rule. The
application consumes the interval mean in rad/s, its duration, sensor-clock
endpoint, and continuity. UART, native BMI270 and BHI use the same Python
interval-angle processing without an additional rate low-pass filter. Native
intervals are available through `take_gyro_intervals()`. The application selects
the Python BMI270 driver when the C helper is unavailable. On the Bosch BMP5 C
path, pressure and temperature keep their existing OSR and IIR settings.

The S800 nRF52840 bridge reads the BMI270 feature status on each FIFO poll
and sends the two boot-relative counters in BMI270 `sensors/2` packets.
The acceleration graph shows the most recent count differences, and the ride
DB and CSV store per-recording-interval counts in `any_motion_events` and
`no_motion_events`. Automatic pause compares about one second of counter
differences with the reference rate of 50 reads per second. Each status read can
count at most one notification of each kind. With direct BMI270 I2C, automatic
pause uses speed and `m_stat`, as on BHI3.

The LSM6DS33, ISM330DHCX, LSM9DS1, BMX160, and ICM20948 paths poll the gyro
about every 20 ms in a worker and integrate consecutive readings using host
monotonic timestamps. They publish the same interval fields at
`G_SENSOR_REPORT_INTERVAL_MS`. Read failures and gaps longer than 30 ms start
a new interval. Gyro output rates are set to 52 Hz on LSM6DS33 and ISM330DHCX,
and 50 Hz on BMX160. Acceleration and magnetometer readings use the latest
values at the report cadence. ICM20948 already supplies rad/s, and the BMX160
driver supplies degrees per second.

Motion observations use the latest acceleration in g, including gravity, and
the latest valid magnetic field in microtesla. Both are converted to the
configured axes and carry separate observation timestamps. UART uses the bridge timestamps. BHI3 maps each FIFO timestamp to the host clock, and
direct BMI270 and LSM6DS3TR-C use the combined FIFO endpoint with a host-clock
estimate. Direct register reads are timestamped at the read. Magnetic heading
uses the magnetic observation time, and fused headings use the orientation time.
The LSM303D and LSM9DS1 magnetic calibration keys now end in `_uT`. Run the
magnetic calibration again on these sensors to save corrections in microtesla.

For BMP388/BMP390, auto detection tries the BMP3 C helper at `0x77` and `0x76`
and falls back to the bundled Python driver at `0x77` when the helper is unavailable.
Both drivers use 12.5 Hz, pressure oversampling ×32, temperature oversampling
×2, and IIR coefficient 15. After adding `libbmp3.so` to an existing setup,
remove the generated `i2c_helper*.so` under `modules/sensor/i2c/cython/` before
starting the application so the helper rebuilds with BMP3 support.

*2 You must enable i2c slowdown. Follow [the adafruit guide](https://learn.adafruit.com/circuitpython-on-raspberrypi-linux/i2c-clock-stretching).

*3 Install manually https://github.com/spacecraft-design-lab-2019/CircuitPython_BMX160


For automatic magnetic declination, existing installations can add the WMM2025 calculator:

```
$ pip install pygeomag
```

#### Button SHIM

```
$ sudo apt install python3-buttonshim
```

#### IO Expander (with MCP23008/MCP23009 and some buttons)

No additional Python package is required by this repository.

#### PiJuice HAT

Follow [official setup guide](https://github.com/PiSupply/PiJuice/tree/master/Software) of PiSupply/PiJuice

#### PiSugar3

No additional Python package is required by this repository.

### CardputerZero (beta)

This support is work in progress (W.I.P.). In particular, the built-in keyboard
assignments below have not yet been confirmed by pressing every key on the device.

Tested with Raspberry Pi Compute Module 0, Raspberry Pi OS Trixie (Debian 13.7),
kernel `6.18.39+rpt-rpi-v8`, Python 3.13.5, and Qt 6.8.2.
The existing M5Stack kernel drivers provide the 320x170 ST7789 LCD through
`/dev/fb_lcd` and the M5IOE1 backlight through
`/sys/class/backlight/backlight/brightness`. Keep the supplied display and
keyboard overlays. This preset uses Qt linuxfb and sysfs backlight control.

Complete [Common](#common), then install the direct I2C dependency:

```bash
sudo apt install python3-smbus2
```

With a virtual environment created without `--system-site-packages`, install
`smbus2` using that environment's `pip` instead. Adafruit packages and `evdev`
are not required for this preset.

Set the following in `setting.conf`:

```ini
[GENERAL]
board = cardputerzero

[DISPLAY_PARAM]
use_auto_backlight = False
manual_backlight_brightness = 75
```

The board preset selects `display = CardputerZero`, enables manual backlight
control, and leaves GPIO buttons and the buzzer disabled. The application reads
`/dev/input/cardputer-zero-internal` directly and grabs it while running, so the
launcher, the console and SysRq do not receive key presses. If the grab fails,
the keyboard is disabled. Keys are identified by their physical position, so a
latched Fn layer does not change the controls. While Sym is latched, F/Z/X/C
send no key events because the M5Stack keymap reserves them in that layer.
Long presses use the common 1-second threshold. Set `QT_QPA_FB_DISABLE_INPUT=1`
so that Qt does not read the same keyboard. SSH stdin controls remain available
with `--headless`.

Keys 4 to 8 sit directly below the display and cover riding use. The other keys
are aliases for desk use. The assignments target the PyQt GUI.

| Key | Main | Menu / dialog | Map |
|:-|:-|:-|:-|
| 4 | Lap / long: reset | Back (dialog: close) | Zoom out / long: previous overlay time |
| 5, Z | Previous page / long: screenshot | Previous item | Previous page / long: screenshot |
| 6, Enter, Space | Start/stop | Select | Map move mode / long: change overlay |
| 7, C | Next page | Next item | Next page |
| 8 | Menu / long: quick actions | Back (dialog: none) | Zoom in / long: menu |
| Esc | None | Back (dialog: close) | None |
| F, X | None | Previous / next item | None |

In map move mode, F/Z/X/C (or 5/7) move the map, 4/8 zoom, a long press of 8
searches a route, and 6, Enter, Space or Esc leave the mode. Course profile
pages follow the map: 5/7 change pages (or move in move mode), 4/8 zoom and 6
switches the mode. On numeric entry pages such as altitude, wheel size and CP,
0-9 enter digits, Backspace deletes a digit (long press: clear), Enter or Space
sets the value and Esc goes back.

On the M5Stack image, stop the launcher before testing and restore it afterward:

```bash
systemctl --user stop APPLaunch.service
QT_QPA_PLATFORM=linuxfb:fb=/dev/fb_lcd QT_QPA_FB_HIDECURSOR=1 \
  QT_QPA_FB_DISABLE_INPUT=1 \
  <venv>/bin/python3 pizero_bikecomputer.py --headless --demo --fullscreen \
  --layout layouts/layout-cardputerzero.yaml --debug
systemctl --user start APPLaunch.service
```

Replace `<venv>` with the configured virtual environment path. If the framebuffer
alias is absent, use the LCD's actual framebuffer device. In `--headless` mode,
send `n`/`p` to change pages, `m` to open the menu, `b` to go back, `S` to save a
screenshot, and `q` to exit, each followed by Enter. The compact layout contains
six values and a SIMPLE_MAP page. Backlight levels are selected in the System
menu and saved; automatic brightness is unavailable without a light sensor.
For SSH stdin control, use `ssh -T user@host '<launch command>'`. Replace
`user@host` with your SSH login. The `-T` option keeps Qt linuxfb from taking over
terminal input by disabling remote pseudo-terminal allocation.
After `q`, close stdin (Ctrl-D in an interactive local terminal) to release any
pending input thread. An input pipe closes automatically when its producer exits.

This beta has an ST IMU at I2C1 address `0x6A`, with `WHO_AM_I = 0x6A`, consistent
with LSM6DS3TR-C. The bundled `smbus2` driver configures 52 Hz, +/-2 g and
+/-125 dps. It stores acceleration, gyro and the 25 us sensor timestamp in the
FIFO and drains complete patterns at `G_SENSOR_REPORT_INTERVAL_MS`
(250 ms by default, or 500 ms). The FIFO layout and timestamp handling follow
[ST AN5130](https://www.st.com/resource/en/application_note/dm00472670-lsm6ds3tr-c-always-on-3d-accelerometer-and-3d-gyroscope-stmicroelectronics.pdf).
Trapezoidal integration supplies the same
interval-average rad/s, measured duration, sensor-clock endpoint and continuity
as the BMI270 and BHI paths. Overflow, saturation, incomplete reads and clock
gaps break continuity and reset the FIFO. A 500 ms batch uses about 468 bytes
of the 4 kB FIFO. The instantaneous properties retain acceleration in g and
gyro in rad/s. An absent or incompatible IMU leaves the application usable.
Magnetometer,
barometer, light sensor and battery acquisition are not enabled by this preset;
mounting-axis orientation remains to be measured. The
[current M5Stack product documentation](https://docs.m5stack.com/en/CardputerZero)
lists Bosch BMI270/BMM150, so this beta preset does not claim support for that
production sensor arrangement. Use either a kernel IIO driver or this direct
I2C driver for the ST IMU, rather than both simultaneously.

The interactive installer does not yet provide a CardputerZero service option;
use the manual steps above without enabling the JDI/Sharp display or GPIO PWM
overlays.


# Quick Start

If cython is available, it will take a few minutes to run for the first time to compile the program.

## Run on Wayland / X Window

Use Raspberry Pi OS with desktop.

```
$ python3 pizero_bikecomputer.py
```

### PiTFT

see [hardware_installation_pitft.md](./hardware_installation_pitft.md#run-on-x-window)

## Run in console

For legacy MIP / SHARP / E-ink displays in console mode, use `QT_QPA_PLATFORM=offscreen`.
If you use the newer `sharp-drm` driver, use `QT_QPA_PLATFORM=linuxfb:fb=/dev/fb0`
with the single-framebuffer setup described in [Display](#display).

If your Qt build includes the VNC platform plugin, `QT_QPA_PLATFORM=vnc` can still be used for temporary remote debugging, but it is not a primary workflow for this project.

### Manual execution

#### JDI & SHARP MIP display

For JDI MIP Reflective color LCD module and Adafruit SHARP Memory Display Breakout.

Before running the program, choose one of the following platform plugins:

```
# spidev backend
$ QT_QPA_PLATFORM=offscreen python3 pizero_bikecomputer.py

# sharp-drm framebuffer driver
$ QT_QPA_PLATFORM=linuxfb:fb=/dev/fb0 python3 pizero_bikecomputer.py
```

`ctrl + c` to exit the application.

#### PiTFT

see [hardware_installation_pitft.md](./hardware_installation_pitft.md#run-on-console)


### Run as a service

The old `install/` paths and shutdown helper service are no longer used in this repository.
The current service template lives at `scripts/install/etc/systemd/system/pizero_bikecomputer.service`,
and the recommended way is to run `install.sh` and answer `Install services? -> y`.

`install.sh` fills the placeholders in the template, installs `rotate_debug_log.sh`,
and enables `pizero_bikecomputer.service` automatically. Its default Qt platform
is `linuxfb:fb=/dev/fb0` for the Memory LCD DRM profile and `offscreen` for the
spidev profile. You can override it at the service prompt. The environment variables
are written directly to `/etc/systemd/system/pizero_bikecomputer.service`.

The [MIP installer profiles](#jdi--sharp-mip-display) set up PWM as follows
for the spidev display backend:

| Backlight | Buzzer | Overlays in load order |
|:-|:-|:-|
| Yes | Yes | `dtoverlay=pwm-2chan,pin=18,func=2,pin2=13,func2=4`, then `dtoverlay=mip-pwm-backlight` |
| Yes | No | `dtoverlay=pwm,pin=18,func=2`, then `dtoverlay=mip-pwm-backlight` |
| No | Yes | `dtoverlay=pwm,pin=13,func=4` |
| No | No | No PWM overlay for these outputs |

For Memory LCD DRM, the installer adds `backlight_pwm` to the panel's
`sharp-drm` line to enable PWM0. With both outputs, it loads
`dtoverlay=pwm-2chan,pin=18,func=2,pin2=13,func2=4` after `sharp-drm`.
It disables the onboard analog audio when either PWM output is selected.

When the Bryton Rider S800 display is selected, the installer enables its Sitronix
touch panel, adds a udev rule for the stable `/dev/input/touchscreen` name, and
uses that name in the same service file.

The `linuxfb` output platform and `USE_DRM` display backend do not imply touch input.
At display initialization, the application checks whether `/dev/input/touchscreen`
is a readable character device (existing PiTFT touch support is retained).
The main-screen software button bar is shown only when touch or desktop mouse
input is available and no physical buttons were initialized. Physical-button
availability combines GPIO buttons with detected MCP230XX and Button SHIM devices.
Touch plus usable physical buttons hides this bar without hiding the map controls.
The `offscreen` platform does not imply mouse input. Desktop mouse controls
remain available independently of touchscreen detection. The startup log reports
the Qt platform, display class, touch/mouse/button capabilities, and button-bar decision.

The application log is written to `log/debug.log`.

If you want to manage the service manually, use `scripts/install/etc/systemd/system/pizero_bikecomputer.service`
as a template and fill at least:

- `WorkingDirectory`
- `ExecStartPre`
- `ExecStart`
- `ExecStopPost`
- `User`
- `Group`
- `StandardOutput`
- `@AFTER@` (a dependency line or empty)
- `@ENVIRONMENT@` (environment lines for the selected display and touch input)

Then reload and start it as usual:

```
$ sudo systemctl daemon-reload
$ sudo systemctl enable pizero_bikecomputer.service
$ sudo systemctl start pizero_bikecomputer.service
```

### Boot launcher (MIP boards with GPIO buttons)

The boot launcher supports GPIO buttons and a `sharp-drm` panel with the
`bryton_rider_s800_bridge`, `bryton_rider_s800`, and `pizero_bikecomputer` presets.
It starts the app, shows SSH status, switches the network paths (Wi-Fi, BT
tethering to `bt_pan_device`, and rpi-ble-tunnel when installed) for maintenance
access, and powers off or restarts the device without starting the app. Network
changes made there are temporary: the app applies its own settings when it starts
and disconnects BT tethering when it quits. Buttons follow the app's MENU page of the board's
button template (S800: A/C move, D select, B back); a readable
`/dev/input/touchscreen` also accepts taps.

- At boot, the launcher starts the app immediately if the previous ride is still open.
- Menu > Quit (shown only when the app runs as a service and the launcher is
  installed) returns to the launcher. A crash also returns to it with the reason.
  `systemctl stop`, restart and Power Off do not show it.

In `install.sh`, answer Yes to **Install services?** and **Install the boot
launcher?**. If the board in `setting.conf` is set to `auto`, select the preset
that matches the device's GPIO buttons when prompted. Keep the existing boot
settings only if `sharp-drm` is already configured.

To install the launcher separately after `pizero_bikecomputer.service`:

```
$ bash scripts/install/install-launcher.sh
$ sudo reboot
```

The installer configures `pizero_launcher.service` to start at boot and launch
the app when selected. To remove the launcher, run
`bash scripts/install/install-launcher.sh --uninstall`. To restore direct app
startup at boot, enable `pizero_bikecomputer.service` after uninstalling the launcher.

Before running the app manually (for example in `screen`), stop the launcher so
that it releases the display and the GPIO lines:

```
$ sudo systemctl stop pizero_launcher
```

##### Tailcat remote SSH

On the Pi, answer Yes to **Install the Tailcat binary for remote SSH?** in
`install.sh`. It uses a working system installation if one exists. Otherwise,
it installs the [latest stable Tailcat release](https://github.com/tailscale/tailcat/releases/latest)
and checks downloaded binaries against the release's SHA-256 digest. On the
original Pi Zero W/WH (ARMv6), it builds the same release from source if an
ARMv6 binary is unavailable. The build takes time and needs temporary space
for Go and its build cache. Enable the boot launcher to use the **Remote SSH**
control. If the launcher is already installed, rerun `install-launcher.sh`
to update its controls.

Install Tailcat on the Mac separately. Generate a client key once and save
the printed `nodekey:…` public key. The same Mac public key can be registered on
more than one device.

```sh
tailcat genkey --client --key=client-default
```

Open an existing SSH connection to the Pi, such as BLE SSH, as the user who
runs the launcher. With Internet access on the Pi, run the following command
with the Mac's actual public key in place of `nodekey:…`.

```sh
/usr/local/libexec/pizero-tailcat pair 'nodekey:…'
```

Copy the returned `tc…` address into the Mac's `~/.ssh/config`. Treat this
address as a secret. Use the Pi's SSH username and, if you have already pinned
its host key under a different name, set that name with `HostKeyAlias`.

```sshconfig
Host bike-tailcat
    User YOUR_PI_USER
    ProxyCommand tailcat 'tc…' 22
```

Turn **Remote SSH** on in **Maintenance**, then connect from the Mac with
`ssh bike-tailcat`. The same SSH credentials apply. Tailcat stays on through
launcher and ride-app switches until turned off or the Pi shuts down. To
replace the Mac key, first turn **Remote SSH** off and repeat `pair` with the new
public key. The Pi keeps its existing `tc…` address.

# Usage

## Button

### Software button

<img width="400" alt="screen01" src="https://user-images.githubusercontent.com/12926652/206077256-f8bda5e5-e4a3-4c39-a7ff-ea343067756c.png">

The buttons at the bottom of the screen are assigned the following functions from left to right. 

| Button | Short press | Long press |
|:-|:-|:-|
| Left (<) | Screen switching(Back) | None |
| LAP | Lap | Reset |
| MENU | Menu | None |
| Start/Stop  | Start/Stop | Quit the program |
| Right (>) | Screen switching(Forward) | None |

### Hardware button

The hardware buttons are designed to roughly match the software screen.
You can change both short and long presses in `modules/button_config.py`.

Button actions are generated from the `ButtonTemplate` definitions and hardware/profile definitions in `button_profile_defs`. The generated result is stored in `button_def`.

For display-attached GPIO buttons, edit `gpio_buttons` only when the BCM GPIO pin assignment differs from the built-in profile. Direct GPIO buttons on supported boards are selected by the board presets in `modules/board_config.py`.

`OVERRIDES` in `button_profile_defs` only needs to contain actions that differ from the selected template. Omitted keys keep the template defaults.

#### PiTFT 2.4

see [hardware_installation_pitft.md](./hardware_installation_pitft.md#hardware-button)

### Button shim

<img src="https://user-images.githubusercontent.com/12926652/91799330-cfc50580-ec61-11ea-9045-e1991aed205c.png" width=240 />

#### Main

From left to right, the button assignments are as follows.

| Button | Short press | Long press |
|:-|:-|:-|
| A | Left (<) | Screenshot |
| B | Lap | Reset |
| C | ANT+ MultiScan | None |
| D | Start/Stop | None |
| E | Right (>) | Menu |

#### Map

| Button | Short press | Long press |
|:-|:-|:-|
| A | Left (<) | Screenshot |
| B | Zoom out | Previous rain/wind time |
| C | Change overlay | Change button mode |
| D | Zoom in | Next rain/wind time |
| E | Right (>) | Change tile mode |

Another button mode

| Button | Short press | Long press |
|:-|:-|:-|
| A | Move left | None |
| B | Move down | Zoom out |
| C | Change overlay | Restore button mode |
| D | Move up | Zoom in |
| E | Move right | Search route(*) |

(*)Search route by Google Routes API. Set your API key in setting.conf.

#### Course Profile

| Button | Short press | Long press |
|:-|:-|:-|
| A | Left (<) | None |
| B | Zoom out | None |
| C | Change button mode | None |
| D | Zoom in | None |
| E | Right (>) | Menu |

Another button mode

| Button | Short press | Long press |
|:-|:-|:-|
| A | Move left | None |
| B | Zoom out | None |
| C | Restore button mode | None |
| D | Zoom in | None |
| E | Move right | None |

#### Menu

In the menu, the button assignments are changed.

| Button | Short press | Long press |
|:-|:-|:-|
| A | Back | None |
| B | Brightness control(*) | None |
| C | Enter | None |
| D | Select items (Back) | None |
| E | Select items (Forward) | None |

(*) If you use the MIP Reflective color LCD with backlight model.

### Garmin Edge Remote (ANT+)

#### Main

The button assignments are as follows.

| Button | Short press | Long press |
|:-|:-|:-|
| PAGE | Left (<) | Right (>) |
| CUSTOM | ANT+ Light ON/OFF | Menu |
| LAP | Lap | None |

#### Map

| Button | Short press | Long press |
|:-|:-|:-|
| PAGE | Left (<-) | Right (->) |
| CUSTOM | Change button mode | Zoom out |
| LAP | Zoom in | None |

Another button mode

| Button | Short press | Long press |
|:-|:-|:-|
| PAGE | None | None  |
| CUSTOM | Restore button mode| Zoom out |
| LAP | Zoom in | None |

#### Course Profile

| Button | Short press | Long press |
|:-|:-|:-|
| PAGE | Left (<-) | Right (->) |
| CUSTOM | Change button mode | Zoom out |
| LAP | Zoom in | None |

Another button mode

| Button | Short press | Long press |
|:-|:-|:-|
| PAGE | None | None  |
| CUSTOM | Restore button mode| Move left |
| LAP | Move right | None |

#### Menu

In the menu, the button assignments are changed.

| Button | Short press | Long press |
|:-|:-|:-|
| PAGE | Select items (Forward) | None |
| CUSTOM | Select items (Back) | Back |
| LAP | Enter | None |

## Map

<img width="400" alt="map-01" src="https://user-images.githubusercontent.com/12926652/206341071-5f9bee00-d959-489b-832a-9b4bf7fe2279.png">

Touch UI:

- left side
  - lock / unlock
  - zoom in
  - zoom out
  - route search by Google Routes API (shown only when token is configured)
- right side
  - overlay selector
  - previous / next time buttons for rain and wind overlays

When unlocked, you can drag the map directly.

## Course profile
<img width="400" alt="map-02" src="https://user-images.githubusercontent.com/12926652/206341086-7935cfbd-8ed3-4068-9f2b-93f676a8932a.png">

Touch UI:

- left side
  - lock / unlock
  - zoom in
  - zoom out

When unlocked, you can drag the profile horizontally.

## Menu screen

<img width="400" alt="menu-01" src="https://github.com/hishizuka/pizero_bikecomputer/assets/12926652/46291e12-9104-4486-a896-aaf7010d7cd2">

### Sensors

<img width="400" alt="menu-02-sensors" src="https://user-images.githubusercontent.com/12926652/206076191-4b8a4084-64a0-443b-a434-f6c6b4d51e2a.png">

- Heart Rate
  - Pair or disconnect an ANT+ heart-rate sensor or a BLE HRS heart-rate sensor.
- Power
  - Pair or disconnect an ANT+ power meter or a BLE CPS power meter.
  - A CPS device can share one BLE connection with the Cadence role when both roles use the same device.
- Cadence
  - Pair or disconnect an ANT+ cadence sensor or a BLE CSCS/CPS cadence sensor.
  - A BLE sensor without crank revolution data is shown as disconnected for this role.
- BLE sensor information
  - After starting measurement notifications, the sensor backend reads the optional manufacturer, model, serial number, firmware, hardware and software revisions from HRS/CSCS/CPS devices.
  - Battery percentage is read at connection and refreshed every five minutes when the Battery Service is available. Missing or invalid values remain unknown; optional reads do not prevent measurement or reconnection.
  - Information is shared by roles using the same BLE device. Battery percentage is cleared on disconnect, and device information is refreshed on reconnection.
- Light
  - Pair or disconnect an ANT+ bike light.
  - Auto Control automatically controls a paired ANT+ bike light from ambient light and braking hints while recording.
- Control
  - Pair or disconnect an ANT+ remote or a BLE Zwift Click V2 remote.
- Temperature
  - Pair or disconnect an ANT+ temperature sensor.
- ANT+ pairing
  - For a USB ANT+ adapter, install the ANT+ library and configure the [SENSOR_ANT section](#sensor_ant-section) of `setting.conf`.
  - The pairing setting is saved in setting.conf when a sensor is connected, so it will be automatically connected next time you start the program.
- ANT+ ON/OFF
  - The global ANT+ transport switch is under **Connectivity**, separate from sensor roles.
- ANT+ MultiScan
- Speed
  - Pair or disconnect an ANT+ speed sensor or a BLE CSCS speed sensor.
  - Wheel Size
    - Enter the wheel circumference in mm when the ANT+ speed sensor is available.
    - It is used to calculate the distance.
    - The default value is 2,105mm, which is the circumference of 700x25c tire.
    - The value is saved in setting.conf
  - Auto Stop
    - Enable or disable automatic stopwatch start/stop.
  - Auto Stop Cutoff
    - Enter the speed threshold in km/h for automatic stopwatch start/stop.
    - This item is available when Auto Stop is enabled.
  - Gross Ave Speed
    - Enter the target gross average speed in km/h.
- Internal Sensors
  - GPS
    - Configure the available u-blox GPS functions.
  - Adjust Altitude
    - Enter the current altitude to correct the sea level and increase the accuracy when an internal pressure sensor is connected.
  - Mag Calibration / Pitch/Roll Calibration
    - Calibrate the available internal motion sensors.
    - Each magnetic calibration saves a CSV in `log/mag_calibration/` with the session start time in the filename. Finish and the five-minute timeout both run a quality check. The app applies accepted results, shows a warning for marginal results and keeps the previous calibration if the check fails. Cancel, sensor disconnection and shutdown also keep the previous calibration and save the observations collected so far.
    - The CSV is available in normal and debug modes. It contains timestamped accelerometer, gyroscope, magnetometer, and barometer readings as supplied by the active connection, before the app's axis conversions. The header describes the coordinates and sensors. The footer includes the calibration result, sampling rates, and quality measurements. Read the CSV with `pandas.read_csv(path, comment="#")`.
    - UART requests a 100 ms sensor output period during calibration and restores the configured period afterward. I2C FIFO samples are recorded individually. Extra I2C pressure reads go into the calibration CSV only. For BHI3, the log uses the timestamps provided by the driver.
  - The Android sample layout groups diagnostic headings by source. See [Android heading diagnostics](#android-heading-diagnostics) for the source variables, definitions, reference frames, and declination calculation.
  - The Heading display and map use the same heading. A window of consistent magnetic observations establishes the reference, even at a stop. Synchronized gyro integration follows turns. Accepted magnetic observations gradually correct the reference. GPS course feeds F1 learning. The ride records GPS heading separately from the displayed heading.
  - When gyro data are missing or the fused estimate becomes too uncertain, the display uses fresh magnetic heading if it passes the magnetic checks. It uses the learned F1 coefficients whenever the model is ready, including during GPS outages. During model warm-up the display uses the calibrated compass. Fusion resumes once the gyro stream and magnetic observations agree again.
  - F1 teachers use explicit motion and observation checks, without headAcc, bearing accuracy, epd, epx/epy or DOP. Recording must be running, physical calibration must be idle, and magnetic supervision must not be rejecting observations. GPS speed must be at least 5 m/s. When fresh ANT+/BLE wheel data is available, wheel speed must also be at least 5 m/s and agree with GPS within the larger of 1 m/s or 15% of wheel speed. GPS course and fix mode must be finite, mode must be at least 3, and the GPS observation must be no more than 1.5 seconds old. Position quality must be ACCEPTED, or UNVERIFIED when wheel data is unavailable; REJECTED positions are excluded. Pausing or failing the observation checks retains coefficients and discards pending teachers. A separate position/velocity direction-consistency gate is not required.
  - Teachers use qualified GPS history interpolated at the magnetic observation timestamp. Both GPS brackets must exist with a gap no larger than 1.5 seconds; no extrapolation is used. Teachers remain approximately one per second even with faster magnetic delivery. Straightness uses the full angular range divided by the observation window's duration, so opposite turns cannot cancel into a straight teacher. With fresh wheel data, the window extends two seconds on each side and permits at most 1.5 deg/s; GPS-only learning extends it to three seconds on each side and tightens the limit to 1 deg/s. When continuous gyro history covers the window, its yaw excursion must also pass the same limit; unavailable gyro history alone does not reject a GPS-qualified teacher. A change in wheel-data availability restarts the pending window. The model-residual gate is applied only after the current 45-degree phase bin has 30 teachers; the absolute target gate remains active for every bin.
  - The UART bridge supervises magnetic changes using continuous `sensors/2` three-axis gyro intervals and magnetic timestamps on the nRF clock. Missing intervals, clock resets and observation gaps cannot count as zero rotation. New S800 firmware sends separate `bmi270_aux` records for the chip temperature, offset registers and IOC status. Existing firmware can still supply gyro intervals.
  - On BHI360 and BHI385, tilt calibration measures the uncalibrated gyro bias during a stationary window and saves it on the Pi. The Pi subtracts this bias and refines the residual bias in strict stops. Virtual sensor 128 provides the temperature proxy for stationary bias updates.
  - The ride DB and CSV keep the existing `temperature` value and also record `temperature_source`, `baro_temperature`, `imu_temperature`, and `imu_temperature_source`. Chip-temperature columns require readings from the respective sensors. The BHI3 temperature from virtual sensor 128 is labeled `BHI3_TEMP128` in ride records and `bhi3_temp128` in the debug IMU DB.
  - In debug mode the ride's IMU DB records sensor temperatures, gyro offsets in sensor axes, and BHI3 game rotation vectors. A magnetic calibration capture also records available gyro-chip and barometer temperatures as `temperature` rows at the environmental update rate.
  - The shared `G_SENSOR_REPORT_INTERVAL_MS = 250` setting requests 250 ms gyro integration windows and packets using the existing `sensors period` command. This nRF stream period applies to all sensors, including pressure/light. For interval-capable UART, `G_IMU_INTERVAL = 0.25` sets the Pi-side motion processing rate to 4 Hz. Use `0.5` for 2 Hz or `1.0` for 1 Hz. The native BMI270 and BHI interval readers follow `G_SENSOR_REPORT_INTERVAL_MS`. Legacy I2C and old UART protocols use `G_I2C_INTERVAL`. Pressure filters, altitude, vertical speed, light, temperature and battery processing remain together at `G_I2C_INTERVAL = 1.0`; GPS, aggregation, display and ride recording remain at their existing intervals. Only the IMU path consumes gyro/magnetic queues; aggregation reads the latest heading result. Gyro values remain interval-average rad/s, with rotation calculated using actual `dt_us`. Magnetic calibration can increase the motion and diagnostic sampling rates. The environmental update interval stays at its configured value. Startup/reconnect logs include the requested UART transport period.
  - `sensor_i2c.supports_gyro_intervals` identifies paths that provide integrated rotation with interval timing. UART and I²C can supply timed intervals through their supported adapters. The capability identifies the format. Freshness and continuity are checked on each interval.
  - During a turn the heading follows the synchronized gyro. Magnetic jumps suspend magnetic corrections. Recovery uses a fresh magnetic observation window, the gyro rotation, magnetic field strength and tilt. A confirmed magnetic jump can remain rejected across a gyro gap while the shifted observation persists.
  - Integrated values expose `heading_selection_reason`, `heading_magnetic_state` and `heading_gyro_state`. Gyro residuals, checked observation IDs and pending counts are recorded directly from the motion result in heading diagnostics, without duplicate integrated fields.
  - During debug rides, the ride's IMU database records the selected heading, timestamps, magnetic rejection and recovery, and synchronized interval inputs. Join `ride_sample` to the ride CSV using `record_id`. The ID stays the same when GNSS time corrects a ride timestamp.
  - During a debug ride, the IMU DB records each GNSS report in `gnss_fix` with the available position, timing, velocity, accuracy, and status fields, including u-blox reports without a fix. Course accuracy is `head_acc` (degrees) and speed accuracy is `s_acc` (m/s). Missing values are NULL. For u-blox the IMU DB also records satellite statistics in `gnss_sat`, receiver identification and configuration readbacks in `gnss_receiver`, and NED position and velocity covariance with validity flags in `gnss_cov` when the receiver supports NAV-COV. Installer-generated systemd services require `--debug` in `ExecStart` to enable the ride IMU DB.
  - `motion_correction.gravity_residual_deg` measures the angle between the predicted up direction and the measured acceleration before gravity correction. It is available for intervals with acceleration near 1 g and low estimated lateral acceleration or yaw rate. Two successive acceleration directions must agree before the attitude is adjusted. The adjustment preserves compass yaw, and its angular step is limited to 7 degrees per second. Routine event windows can retain one additional gravity observation per second.
  - Relative GPS changes require finite fix mode of at least 3, finite speed of at least 5 m/s and position quality ACCEPTED, or UNVERIFIED when wheel data is unavailable, without receiver accuracy fields or DOP. Held observations are not new evidence; stale/future data, gaps over 1.5 seconds and calibration resets break the histories. Magnetic phases remove declination and evaluate both ends with the same current F1 model. GPS/magnetic change differences are reported only when both interval endpoints agree within 50 ms; unmatched windows remain unaligned rather than being labeled disagreement. The six-second comparison additionally requires matching history endpoints.
  - `WAITING_FOR_GYRO` means the latest magnetic observation is awaiting a covering interval. It cannot update the fused heading at that point. Paths without timed intervals report `UNAVAILABLE`; the displayed heading then requires a fresh magnetic observation.
  - This prototype uses a constant angular velocity approximation within each transmitted average. It does not recover the order of 50 Hz rotations or certify road disturbance detection thresholds.

#### Courses

<img width="400" alt="menu-03-courses" src="https://github.com/hishizuka/pizero_bikecomputer/assets/12926652/35322fa8-e41e-4f8d-a922-fc86c8481cf5">

- Local Storage
  - Select a `.tcx` or `.fit` course file in the `courses` folder.
  - Loading `.fit` files uses the `fitparse` package included by the standard installation.
- Ride with GPS
  - Set your [Ride with GPS token](#ridewithgps_api-section), then select a course from your account. Internet access is required.
  - Route data is downloaded as JSON together with the map preview and elevation profile images.
- Android Google Maps
  - Receive routes from Google Maps on Android via Bluetooth. The result is parsed using [https://mapstogpx.com](https://mapstogpx.com).
  - `bluez-obexd` must be installed in advance.
  - This entry is available only on Raspberry Pi and only when `/usr/libexec/bluetooth/obexd` exists.
  - If properly paired, Android Google Maps directions can be sent with `Share Directions` > `Bluetooth` > your Raspberry Pi.
    - <img width="320" alt="Bluetooth option in the Android share menu" src="https://github.com/hishizuka/pizero_bikecomputer/assets/12926652/d6fbfb22-5c93-47e5-920f-8ef4fc9c02de">
- Cancel Course
  - Remove the currently loaded course.
- Course Calc
  - Toggle course indexing and on-course calculation.


### Connectivity
 
<img width="400" alt="livetrack-01" src="https://github.com/hishizuka/pizero_bikecomputer/assets/12926652/9f9660fd-eca4-4b97-a60a-d2ff890bf3f0">

- Auto BT Tethering
  - Provide the network connection used by the ThingsBoard MQTT fallback through a smartphone paired with `bluetoothctl`.
  - The following `Select BT device` must also be specified.
  - Since it operates intermittently once every three minutes by default, the power consumption of the Raspberry Pi and smartphone is much lower than a constant connection via Wifi tethering.
- Select BT device
  - Specify the device to use for bluetooth tethering.
- Live Track
  - Enable real-time data upload to the [ThingsBoard](https://thingsboard.io) dashboard.
  - When Gadgetbridge is connected, telemetry and the course attribute are uploaded through its HTTP bridge.
  - If that HTTP request fails, the program retries through MQTT over Bluetooth tethering.
  - The `tb-mqtt-client` package and a ThingsBoard device access token in [THINGSBOARD_API](#thingsboard_api-section) are required.
  - Import and connect the provided dashboard as described in [thingsboard_setup.md](./thingsboard_setup.md).
  - To use **Send a message**, [configure the recipient, template and rule chain](./thingsboard_setup.md#configure-dashboard-messages) in your ThingsBoard tenant.
  - For [messages from visitors without a login](./thingsboard_setup.md#allow-messages-without-signing-in), set up the HTTP integration and private inbox device.
  - To view rides on Android or iOS, follow the [ThingsBoard Cloud mobile app setup](./thingsboard_setup.md#view-the-dashboard-on-your-phone).
- Gadgetbridge
  - Enable BLE UART service for the Android [Gadgetbridge](https://gadgetbridge.org) app.
- Get Location
  - Use Gadgetbridge as a GPS source.


### Upload Activity

Uploads the most recent activity record file(.fit) created by the reset operation after the power is turned on.

- `Auto Upload`
  - Enable or disable the upload confirmation shown after an activity is reset.
  - Select each service toggle to choose the automatic upload destinations.
- The Strava, Garmin, and Ride with GPS upload buttons remain available for manual uploads.

- Strava
  - Direct upload is a legacy, unsupported feature. See the
    [Strava API section](#strava_api-section).
  - For automatic delivery to Strava, upload to Garmin Connect or Ride with GPS
    and configure that service to sync activities to Strava.
- Garmin
  - You need to set the Garmin setting in [GARMINCONNECT_API section](#garminconnect_api-section) of setting.conf.
- Ride with GPS
  - You need to set the Ride with GPS Token in [RIDEWITHGPS_API section](#ridewithgps_api-section) of setting.conf.

### Map and Data

<img width="400" alt="menu-05-map" src="https://user-images.githubusercontent.com/12926652/206076200-383c1d24-ec26-4b79-95e9-a6fd88e161dd.png"> <img width="400" alt="menu-06-map_overlay" src="https://user-images.githubusercontent.com/12926652/206076202-29989a71-34c0-4892-8433-48305868326d.png">

- Select Map
  - Select a standard map.
- Map Overlay
  - Toggle map overlay(heatmap, rain map and wind map) and select an overlay map.
  - Heatmaps are cached, but rain map and wind map require internet connection to fetch the latest images.
- External Data Sources
  - Toggle and configure wind data source and DEM tile source used for calculations.

#### Heatmap

Strava heatmap (bluered)

![map_overlay-strava](https://user-images.githubusercontent.com/12926652/205793586-0b754cde-d1e7-4e57-81d2-2bbd60fc8b11.png)

#### Rain map

RainViewer

The public API provides the past two hours of radar frames at 10-minute
intervals. The overlay uses the Universal Blue color scheme without smoothing,
with separate snow colors (`2/0_1.png`).
Native tiles are limited to zoom 7; closer map views enlarge those tiles.
Future radar forecasts are no longer available from this API. See the
[RainViewer API changes](https://www.rainviewer.com/api/transition-faq.html).

![map_overlay_rainviewer](https://user-images.githubusercontent.com/12926652/205876664-ae1b629c-5b3f-4d8a-b789-d3ac24753d7f.png)

気象庁降水ナウキャスト(Japan)

<img src ="https://user-images.githubusercontent.com/12926652/205563333-549cf4dc-abbd-4392-9233-b8391687e0bc.png" width=400/> 

#### Wind map

openportguide

![map_overlay_weather openportguide de](https://user-images.githubusercontent.com/12926652/205876684-253b672f-615d-410c-8496-5eb9a13b2558.png)

#### External Data Sources

- Wind
  - Toggle the external wind data source used for headwind / wind direction calculations.
- Wind Source
  - Select `openmeteo` or a supported SCW source.
- DEM Tile
  - Toggle DEM tile usage.
- DEM Tile source
  - Select the DEM tile source.

### Profile

If ANT+ powermeter is available, set both parameters are used in W'balance (%). They are determined by histrical activity data with bicycle power with [GoldenCheetah](http://www.goldencheetah.org) or [intervals.icu](https://intervals.icu).

<img width="400" alt="menu-07-profile" src="https://user-images.githubusercontent.com/12926652/206076204-197f2454-940b-4267-a626-52740391ddac.png">

### System

<img width="400" alt="menu-08-system" src="https://github.com/hishizuka/pizero_bikecomputer/assets/12926652/402692a5-1612-4bf3-a645-a84ba91b766b">

- Network
  - See below.
- Display
  - Auto Brightness
    - Automatically controls the display backlight from the internal ambient light sensor.
  - Brightness
    - Select a fixed backlight level supported by the current display.
    - Selecting a fixed level disables Auto Brightness.
  - Dithering (MIP)
    - Shows memory-lcd-drm modes for the current color count: Off and ordered Bayer for
      monochrome; Off, ordered 27/125 apparent colors and error diffusion for
      8 colors; Off, ordered 343/2197 apparent colors, blue noise and error
      diffusion for 64 colors. The active mode is selected when the list opens.
    - Saves the selected mode separately for each color count in `setting.conf`
      and restores it at application startup. Displays without a backlight can
      also open this menu.
- Language
  - Reserved menu item. Currently not configurable from this menu.
- Update
  - Execute the application update flow.
- Debug
  - Open the debug submenu described below.
- Power Off
  - Power off the raspberry pi zero when the program is started with the service.

#### Network

<img width="400" alt="menu-09-network" src="https://github.com/hishizuka/pizero_bikecomputer/assets/12926652/48a617c4-73a5-4c4d-ac7b-d2471ed1d404">

- Wifi, Bluetooth
  - Turn Wifi and BT On/Off at the software level using `rfkill`.
- connect Wifi via WPS
  - Try WPS association from the menu.
- Auto Wifi Off
  - Turn Wifi off automatically while recording.
- BT Pairing
  - Scan and pair a Bluetooth device from the menu.
- BT Paired Devices
  - Show and remove paired Bluetooth devices.
- BT Tethering
  - Show available BT PAN devices and optionally start Bluetooth tethering.
- Reset Bluetooth
  - Reset the Bluetooth stack from the menu.

#### Debug

- `Debug Log`
  - View `log/debug.log`.
- `Debug Level Log`
  - Toggle debug log level.
- `Disable Wifi/BT`, `Enable Wifi/BT`
  - Modify `/boot/firmware/config.txt` and require reboot.
- `IP Address`
  - Show current IP address.
- `Restart`
  - Restart the application.
- `Reboot`
  - Reboot Raspberry Pi.

#### Gadgetbridge

- Install [GadgetBridge](https://gadgetbridge.org) on Android and enable the `Connectivity` menu items.
- The `gadgetbridge-rpi-link` package installed in
  [Bluetooth and Cloud](#bluetooth-and-cloud) is required.
- When only one `[SENSOR_BLE]` adapter is enabled, Gadgetbridge uses that same
  BlueZ adapter. On a board without usable built-in Bluetooth, set
  `use_internal = False` and `use_external = True`. BLE sensor and Zwift Click
  discovery briefly pause while the Gadgetbridge advertisement is registered,
  then resume.
- GadgetBridge app settings
  - Enable all permissions. Most Android app permissions are enabled by default when the app is installed.
  - `Settings` > `Discovery and Pairing options` > `Discover unsupported devices`: On.
  - From `Connect new device` in the menu or `+` button, enter `Device discovery`. Select the device (shown as host name), long press, and pair it as `Bangle.js`.
  - Open the device settings in GadgetBridge and enable `Allow Intents`.
- For `Get Location`
  - Open the device settings in GadgetBridge and enable `Use phone gps data`.
  - Set `GPS data update interval` to around `1000-5000` (1s - 5s).
- For Google Maps navigation notifications
  - Gadgetbridge reads Google Maps turn-by-turn instructions from Android notifications.
  - On recent Android versions, Google Maps `Live Updates` notifications can prevent Gadgetbridge from reading the navigation instruction details.
  - If navigation messages are received only as `{"t":"nav"}` or do not include `action` and `distance`, open Android `Settings` > `Apps` > `Maps` > `Notifications` and disable the `Live Updates` notification category for Google Maps.
  - The exact label may vary by Android version and vendor, but it is usually shown as `Live Updates`, `Live info`, or a similar live navigation notification category.

## Settings

There are four runtime configuration files (`setting.conf`, `state.pickle`, `layout.yaml`, `map.yaml`).
`config.py` is code, not a user-edited config file in normal use.

### setting.conf

The settings are dependent on the user environment.

Set the value before starting the program. If the value is set during running, it will not be read.

#### GENERAL section

- `board`
  - Select the board preset, including I2C sensors, GPIO buttons, buzzer, and display mode.
  - `auto`: detect all supported I2C sensors and do not enable custom GPIO buttons.
  - `pizero_bikecomputer`: use the Pi Zero Bikecomputer PCB preset.
  - `cardputerzero`: use the CardputerZero beta LCD, built-in keyboard and optional ST IMU preset.
  - `bryton_rider_s800`: use the Bryton Rider S800 board preset.
  - `bryton_rider_s800_bridge`: use the nRF52840 bridge board, GPIO4/23/20/21 buttons, and UART sensor stream.
  - `android`: use the Android bridge for GPS, built-in sensors, battery data and Bluetooth, with Qt touch controls. Follow the [Android setup guide](android.md) to install the bridge and [start the app](android.md#start-and-stop-the-app) with `pizero-android`.
- `display`
  - Set the type of display.
  - There are definitions in `modules/display/display_core.py`.
  - `None`: default (no hardware control)
  - `MIP_JDI_color_400x240`: JDI 2.7 inch MIP reflective color LCD module. (LPM027M128C/LPM027M128B)
  - `MIP_JDI_color_640x480`: JDI 4.4 inch MIP reflective color LCD module. (LPM044M141A)
  - `MIP_Azumo_color_272x451`: Azumo 3.4 inch MIP reflective color LCD module. (14793-06, AUO U340QBN01.1)
  - `MIP_Sharp_mono_400x240`: SHARP 2.7 inch MIP monochrome LCD module. (Sharp LS027B7DH01)
  - `MIP_Sharp_mono_320x240`: SHARP 4.4 inch MIP monochrome LCD module. (Sharp LS044Q7DH01)
  - `Papirus`: PaPiRus ePaper / eInk Screen HAT
  - `DFRobot_RPi_Display`: e-ink Display Module
  - `Pirate_Audio`, `Pirate_Audio_old`: Pirate Audio ("old" assigns the Y button to GPIO 20.)
  - `Display_HAT_Mini`: Display HAT Mini
  - `ST7789_Breakout`: generic ST7789 breakout
  - `CardputerZero`: kernel framebuffer LCD, 320x170, with sysfs backlight control (selected by its board preset).
  - `PiTFT`: PiTFT2.4 (or a PiTFT2.8 with the same resolution)
- `autostop_status`
  - Enable or disable automatic stopwatch start/stop.
  - If disabled, the stopwatch starts/stops only by button operation.
  - The default value is `True`.
- `autostop_cutoff`
  - Set the threshold for the speed at which the stopwatch will automatically stop/start after it is activated.
  - This value is used only when `autostop_status` is enabled.
  - The default value is `4` [km/h].
- `wheel_circumference`
  - Set the wheel circumference required for ANT+ speed sensor use.
  - It can also be set on the screen.
  - The default value is `2105` (unit is mm) for 700x25c.
- `gross_ave_speed`
  - Set the gross average speed, which is used in the brevet and the like.
  - It is used for cycling long distances with a set time limit.
  - The screen shows the actual gross average and the gained time from this gross average speed.
  - The default value is `15` [km/h].
- `lang`
  - The language setting of the label of items.
  - The default is `EN`.
- `font_file`
  - Place the font in `fonts/` and specify its filename, for example `InterVariable.ttf`.
  - QZSS alerts use Noto Sans CJK JP Black when available, independently of this font.
- `font_weight`
  - Optional numeric weight for `font_file`: for example, `400` (Regular), `600` (SemiBold), or `700` (Bold).
  - Omit this option to keep the existing Qt font selection behavior.
  - Available weights depend on the font file; `InterVariable.ttf` supports weights from `100` to `900`.
  - In PyQt, open **System > Display > Font** to select a font file, then choose its weight on the next screen.
  - Font files (`.ttf`, `.otf`, `.ttc`, `.otc`) are listed from `fonts/`, including subfolders. Changes take effect immediately and are saved to `setting.conf`.
  - The font list is scanned in **Font** preprocessing, so files added while the application is running appear on the next visit. Selecting a file opens **Font Weight**, with choices generated from that font. Confirming a weight returns to **Display** in PyQt. Back without confirming returns to the font file list.
  - **Default (unspecified)** removes `font_weight` from the saved settings. Switching to a font without the selected weight also resets it to unspecified. **Default** in the file list restores the system font.
- `auto_wifi_off`
  - Turn Wifi off automatically while recording.

#### nRF52840 UART sensor bridge

Set `board = bryton_rider_s800_bridge` in `[GENERAL]`. This preset uses GPIO4,
GPIO23, GPIO20, and GPIO21 for the four buttons, receives sensor samples through
`/dev/serial0`, and does not probe the on-board sensors from the Pi I2C bus.
Select the BLE adapter separately in `[SENSOR_BLE]`. GPIO26 controls the nRF
reset circuit; GPIO16/17 are not used for UART flow control in the current build.

The controller UART is 115200 bps without RTS/CTS. It is a physical UART, not a
third USB CDC port. Disable the Linux serial console/getty on this UART and
keep `dtoverlay=disable-bt` and `gpio=16-17=a3` commented out in
`/boot/firmware/config.txt`. Do not configure GPIO26 as an output at boot, and
do not run a control UART capture script while the application uses `/dev/serial0`.

Install the udev rule supplied with the nRF52840 bridge firmware before running
the application. It must create the `/dev/ttyANT` and `/dev/ttyGPS` aliases:

```sh
sudo install -m 644 /path/to/99-bikecomputer-serial.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
```

Reconnect the nRF USB device, then verify `/dev/ttyANT` and `/dev/ttyGPS`.
GPS is detected only on `/dev/ttyGPS`; the receiver is switched from its current
38400 or 9600 bps setting to 115200 bps before the application enables UBX
navigation and optional QZSS `RXM-SFRBX` output. To receive QZSS DC Reports,
set `status = True` in `[GPS_QZSS_DCR]` and `use_power_save = False` in
`[GPSD_UBLOX_PARAM]`.

#### AUTO_UPLOAD section

- `status`
  - Enable or disable the upload confirmation shown after an activity is reset.
- `strava`, `garmin`, `rwgps`
  - Select the services used by automatic activity upload.
  - These values can also be changed from the Upload Activity menu.

#### BT section

- `bt_pan_device`
  - Default Bluetooth PAN device used by tethering.
- `auto_bt_tethering`
  - Enable automatic Bluetooth tethering.
- `gadgetbridge_status`
  - Enable Gadgetbridge BLE UART service at startup.
- `gadgetbridge_use_gps`
  - Enable GPS acquisition from Gadgetbridge.
#### MAP_AND_DATA section

- `map`
  - Select the base map.
  - Presets are defined in `modules/map_config.py` and can be extended from `map.yaml`.
  - `openstreetmap`, `wikimedia`, and `jpn_kokudo_chiri_in` are built in.
  - You can also add raster mbtiles mapsets generated from [mb-util](https://github.com/mapbox/mbutil). The definition in `map.yaml` is as follows for `maptile/sample_mbtile.mbtiles`.

```
map.yaml entry

  sample_mbtile:
    url: 
    attribution: some attribution.
    use_mbtiles: true
```

- `use_heatmap_overlay_map`, `heatmap_overlay_map`
  - Enable heatmap overlay and select the source.
- `use_rain_overlay_map`, `rain_overlay_map`
  - Enable rain overlay and select the source.
- `use_wind_overlay_map`, `wind_overlay_map`
  - Enable wind overlay and select the source.
- `use_wind_data_source`, `wind_data_source`
  - Enable external wind data and select the source.
- `use_dem_tile`, `dem_map`
  - Enable DEM tile usage and select the source.

#### SENSOR_ANT section

- For an OpenANT adapter such as a USB dongle, stop the application and set
  `ant_network_key` in `setting.conf`. Copy the eight comma-separated `0xNN`
  values from the 64-bit **ANT+ Network Key** entry as shown in
  [Garmin Network Keys](https://developer.garmin.com/ant-program/ant-ant-plus/network-keys/)
  and paste them after `ant_network_key =`, replacing the eight placeholders below.

  ```ini
  [SENSOR_ANT]
  status = True
  ant_network_key = 0xXX, 0xXX, 0xXX, 0xXX, 0xXX, 0xXX, 0xXX, 0xXX
  ```

  The setting also accepts 16 hexadecimal digits with optional spaces between bytes.
- Set `status = True` in the same section and restart. If the key is missing or
  malformed, the OpenANT adapter stays disabled.
- Pair sensors from the Sensors menu. The application saves the pairing settings
  and reconnects to paired sensors at startup.

#### PROFILE section

Set `cp` as CP and `w_prime` as W prime balance when a power meter is available.
`cda` sets the rider and bicycle drag area used for the wind impact metrics. The
default is `0.40` m². `total_weight` sets the total weight of the rider, bike, and
gear. The default is `80.0` kg. `crr` sets the rolling resistance coefficient used
to calculate `Wind Diff` and `Wind Time`. The default is `0.004`.
Wind items marked `(C/T)` show the power-meter-based rider cost on the left and
the total aerodynamic wind effect on the right.

#### SENSOR_IMU section

`change_axis()` maps raw accelerometer, gyroscope, and magnetometer vectors to
the right-handed body frame FLU. X is forward toward the top edge of the mounted
unit, Y is left, and Z is up out of a flat, upward-facing screen.

- Acceleration is approximately `(0, 0, +1)` in g when flat. X becomes positive
  when the front edge rises and Y becomes positive when the left side rises.
- Gyro rates follow the right-hand rule in rad/s. Z is positive for a
  counterclockwise turn viewed from above, X when the right side goes down,
  and Y when the front goes down.
- The magnetic field is measured in µT. The horizontal field points along +X
  when facing magnetic north and along +Y when facing magnetic east. In the
  northern hemisphere the vertical component points down, so Z is negative.

Pitch is positive when the front goes down, roll is positive when the left
side rises, and heading increases clockwise from north.

Enable `axis_swap_xy_status` to swap X and Y. Then enable
`axis_conversion_status` to apply the ±1 values in
`axis_conversion_coef = [X, Y, Z]` to the axes after swapping. Each transform
must preserve handedness. A swap plus one sign flip, or two sign flips, are
valid examples. The accelerometer and gyroscope share a transform. For the
magnetometer, use `mag_axis_swap_xy_status`, `mag_axis_conversion_status`, and
`mag_axis_conversion_coef` in the same order.

Values explicitly set in this section override the selected board's defaults
in `modules/board_config.py`. Omitted values use those defaults. The S800
defaults use the BMI270 axes directly and apply `[1, -1, -1]` to the BMM150.
Remove obsolete S800 axis entries from this section to use the new defaults.
When changing the BMM150 axes manually, discard the stored `mag_min_BMM150`
and `mag_max_BMM150` and run the MAG calibration.

In PyQt, open **Sensors → Internal Sensors → Axis Diagnostics**. After the
guided test, **Save** writes supported corrections to this section and
applies them immediately. Save with the ride recording stopped. Calibrate tilt
again after changing the accelerometer/gyro axes, and calibrate MAG again after
changing the magnetometer axes. The app discards the affected calibration and
learned heading correction when saving, while retaining gyroscope bias in its
native sensor frame.

`mag_declination` supplies the initial correction. With `pygeomag`, the first
valid 3D GPS fix dated 2025–2029 supplies the input for an offline WMM2025 calculation.


#### DISPLAY_PARAM section

(experimental)
- `spi_clock`: specify SPI clock of the following displays.
  - applies to legacy `MIP_*` backends
- `use_backlight`
  - Enable backlight control for supported MIP color displays.
- `use_auto_backlight`
  - Enable automatic display backlight control from the ambient light sensor.
- `auto_backlight_cutoff`
  - Threshold for automatic backlight control.
- `manual_backlight_brightness`
  - Store the fixed backlight percentage selected from the System menu.

With `board = auto`, `spi_clock`, `use_backlight`, and `auto_backlight_cutoff`
are read from `setting.conf`. For a specific board, those hardware values are
defined by its preset. `use_auto_backlight` and `manual_backlight_brightness`
are user settings and are read for every board type.

#### STRAVA_API section

Set up for uploading your .fit file to Strava in the "Strava Upload" of the menu. The upload is limited to the most recently reset and exported .fit file.

A paid [Strava subscription](https://developers.strava.com/docs/getting-started/)
is required to set up direct upload because Strava requires a subscription to
create the API application used by this feature.

**Maintenance status (July 2026):** Direct Strava upload is retained temporarily
for existing users, but the project author does not intend to support it after
July 2026. If a future Strava API or authentication change breaks the current
implementation, the feature will be removed rather than updated.

For automatic uploads to Strava, use Garmin Connect or Ride with GPS as the
upload destination in Pi Zero Bikecomputer, then connect that service to Strava:

- [Garmin Connect and Strava automatic sync](https://support.strava.com/en-us/articles/15401903-garmin-and-strava)
- [Ride with GPS Connected Services](https://support.ridewithgps.com/hc/en-us/articles/4419008470299-Connected-Services-Garmin-Connect-Strava-Relive-Wahoo-Hammerhead-and-Coros)

Ride with GPS can forward activity files uploaded directly to it, including
files uploaded by Pi Zero Bikecomputer. It does not forward activities that it
received automatically from another connected service.

To get the Strava token, see "[Trying the Authorization Method (OAuth2) of the Strava V3 API (In Japanese)](https://hhhhhskw.hatenablog.com/entry/2018/11/06/014206)".
Set the `client_id`, `client_secret`, `code`, `access_token` and `refresh_token` as described in the article. Once set, they will be updated automatically.

#### STRAVA_COOKIE section

If you want to use Strava HeatMap, open the Global Heatmap in a browser signed
in to Strava and inspect a `content-a.strava.com` tile request in the browser's
developer tools. Copy the `Key-Pair-Id`, `Policy`, and `Signature` query
parameters and the `_strava_idcf` request cookie to `setting.conf`:

```ini
[STRAVA_COOKIE]
key_pair_id =
policy =
signature =
idcf =
```

The application does not load these values from `.env`; store them in
`setting.conf`. These authentication values can expire; obtain fresh values
when tile requests return 401 or 403. Treat all four values as secrets and do
not commit or share them.
The built-in overlay uses
`https://content-a.strava.com/identified/globalheat/sport_Ride/{style}/{z}/{x}/{y}.png`
at its native 512-pixel tile size. The signed query parameters and cookie are
added automatically. A tile without heatmap data can return 404; this is
expected and its log output is suppressed for the Strava Heatmap only.

#### RIDEWITHGPS_API section

If you want to use heatmap or upload activities to RidewithGPS, set your `token` of the Ride with GPS API.

- Sign up for an account with [RideWithGPS](https://ridewithgps.com/signup).
- Create an API key and sign in to obtain your `auth_token` on the
  [Ride with GPS API page](https://ridewithgps.com/api).
- Set `apikey` and `token` in `[RIDEWITHGPS_API]` in `setting.conf`.

#### GARMINCONNECT_API section

If you want to upload activities to Garmin Connect, set your `email` and
`password` for the first login. Authentication tokens are stored by
`garminconnect` in `tokenstore` and refreshed automatically. After a successful
tokenstore login, the application clears `email` and `password` from
`setting.conf` when it can write the file.

```ini
[GARMINCONNECT_API]
email =
password =
tokenstore = ~/.garminconnect

# Garmin LiveTrack
livetrack_status = False
livetrack_messages = False
```

`livetrack_status` enables Garmin LiveTrack. `livetrack_messages` enables the
message form on the sharing page and receives its text messages while an
activity is recording. The Messages toggle is selectable while Garmin LiveTrack
is enabled. The app manages the messaging credentials automatically.

Garmin API requests and token refreshes with a saved tokenstore use IPv4 to avoid
long connection timeouts on Bluetooth PAN links with unreachable IPv6 routes.
This requires no additional packages or NetworkManager changes and does not
change other services' transports. First-time password/MFA authentication may
create separate sessions inside the SDK.

ThingsBoard and Garmin LiveTrack share the same position sampling window. At
the normal 180-second interval, four samples at about 45, 90, 135, and 180
seconds are sent together. Each attempted upload closes that window; failed
points are not accumulated into the next interval.

LiveTrack samples are queued only while GPS reports a valid position. Retained
coordinates during loss of GPS fix are not queued. An interval with no valid
samples skips telemetry transmission; explicit Garmin STOP/reset requests still
run without position samples.

Garmin session creation and closure use direct HTTP so that their result can be
confirmed. The first upload after startup also uses direct HTTP for an existing
session. If that request returns 404/410, the publisher's session list is checked.
The session is recreated only when that response confirms it is missing or its
server-reported end time has passed. Unconfirmed or shortened responses preserve
the local session. Normal track points may still use Gadgetbridge; its legacy
HTTP bridge does not return an HTTP status and does not trigger session recovery.
A session from another activity is closed before a new session is created.

Sessions are not discarded based on their age. New sessions request a 24-hour
duration, and their end time is extended by 24 hours when less than one hour
remains, preserving the session ID and URL. Connection failures and timeouts
preserve the session and allow the next regular upload instead of disabling
LiveTrack. Authentication failures continue to use the existing token refresh
and notification handling.

The app saves pending Garmin session closure requests across restarts. A
transient failure is retried once after the Bluetooth tethering cooldown
(normally 180 seconds), or handled when recording next starts. HTTP 404 and 410
mean the remote session is already closed. If both attempts fail, the app saves
the warning and displays a popup explaining that location sharing may still be active.
**Menu > Connectivity > Live Track > Reset Garmin Session** attempts one final
remote STOP, then clears the local active and pending session state even if the
remote request fails.

Messages are checked at the same interval as LiveTrack position updates
(`INTERVAL_SEC`, normally 180 seconds), displayed without persistent storage,
then acknowledged as delivered and read. Gadgetbridge responses containing a
`messages` array are accepted as successful; missing, bodyless or malformed
bridge responses are retried at the next interval without disabling the
feature. Changing the Messages toggle synchronizes the sharing-page form when a
session is active. Outside a session it only saves the setting, which is sent at
the next session start. Direct HTTP failures are retried with the next LiveTrack
update. A Gadgetbridge request is sent once per session or setting change because
its HTTP result is unavailable. An expired BTF credential produces one popup
while leaving the setting unchanged; offline and timed-out requests are retried
later.

Garmin LiveTrack is disabled by default and uses an unofficial private API that
may stop working if Garmin changes it.

Tokens saved by versions earlier than 0.3 are incompatible, so the first upload
after upgrading requires a fresh login. If Garmin MFA is enabled, create this
token once with an interactive `garminconnect` login before uploading from the
application.

#### GOOGLE_ROUTES_API section

If you want to search for a route on a map, set your `token` of the Google Routes API.
The `token` value is your Google Maps Platform API key. You usually do not need to
create a new API key when migrating from the legacy route search API, but you must
enable the Routes API in the same Google Cloud project and allow the Routes API in
the API key restrictions if you use them.

#### THINGSBOARD_API section

Open your device in **Entities > Devices** on ThingsBoard Cloud. Set `server`
to the hostname in the browser address bar, either `thingsboard.cloud` (North
America) or `eu.thingsboard.cloud` (Europe). Use **Copy access token** on
the same device to set `token`. See [Find your Cloud server](thingsboard_setup.md#find-your-cloud-server)
for the HTTPS and MQTT endpoints. The server is blank by default.
The `status` setting stores the current Live Track on/off state.
The access token is a secret. Do not include it in dashboard exports, logs, or
committed configuration files.


### state.pickle

It stores temporary variables such as values for quick recovery in the event of a power failure and sensor calibration results.
BHI3 host gyro bias and magnetic extrema for uncalibrated inputs use the
`BHI3_S_RAW` calibration label. On the first start, the host gyro bias begins
at zero and the stationary estimator learns during a qualifying stop. Run
`[MAG]` to calibrate the uncalibrated magnetic field when ID 21 is available.
`[PITCH_ROLL]` can refresh the mounting angles and save the host gyro bias for
subsequent starts.

BHI3 recovery makes up to three attempts and reloads the firmware and virtual
sensor settings. The log reports when timestamped acceleration and gyro data
resume. Debug `imu.db` records the attempts and durations in `event`.

Most of them are deleted on reset.

### layout.yaml

Set up the placement of each item on the display of a screen consisting only of numerical values.
(Maps and graphs cannot be edited with this setting.)

The following is an example of a top screen.

```
MAIN:
  STATUS: true
  LAYOUT:
    Power: [0, 0, 1, 2]
    HR: [0, 2]
    Speed: [1, 0]
    Cad.: [1, 1]
    Timer: [1, 2]
    Dist.: [2, 0]
    Work: [2, 1]
    Ascent: [2, 2]
```

- `MAIN`: The name is optional. It is not used in the program, but the following `STATUS` and `LAYOUT` are displayed on one screen. The number of screens can be increased or decreased.
- `STATUS`: Show this screen or not.
  - Set the boolean value of `true` or `false` of yaml format.
- `LAYOUT`: Specify the position of each element.
  - Each element is defined in `modules/gui_config.py` under `G_ITEM_DEF`. You can also add your own variables there.
  - The position is set up in the form of [Y, X], with the top left as the origin [0, 0], the right as the positive direction of the X axis, and the bottom as the positive direction of the Y axis. The implementation is the coordinate system of QGridLayout.
  - If you want to merge multiple cells, the third argument should be the bottom Y coordinate + 1, and the fourth argument should be the right X coordinate + 1. For example, `Power: [0, 0, 1, 2]` merges the [0, 0] cell with the right next [0, 1] cell.

#### Android heading diagnostics

`layouts/layout-android.yaml` contains `ANDROID_HEADING` and `ANDROID_ROTATION` pages.
The RV heading is shown only as `Heading(RV True)` on both pages. Existing items
retain their display formats: `Heading_RAW(GPS)` and `Heading_Tilt` use integer
angles, and `Heading` uses compass-point text. The comparison page reuses these
definitions directly, without additional display aliases. The following
shorthands refer to the sensor's shared value dictionaries:

- `I = sensor.values["I2C"]`: the common internal-sensor namespace, populated by
  `SensorAndroid` on Android.
- `G = sensor.values["GPS"]`: the GPS observations.
- `H = sensor.values["integrated"]`: the application-level correction and selection outputs.

| Display item | Source variable | Definition |
|---|---|---|
| `Heading(RV True)` | `I["heading_rotation_vector_true_deg"]` | Android `TYPE_ROTATION_VECTOR` quaternion converted to the magnetic azimuth of the native device +Y axis, then `(azimuth + G_IMU_MAG_DECLINATION) % 360`. This is a comparison-only value. |
| `Heading_Tilt` | `I["heading_magnetic_deg"]` | The Python magnetic heading, using configured sensor-axis conversion and magnetic calibration, tilt compensation with stored `fixed_pitch` / `fixed_roll`, and magnetic declination. |
| `Heading (C)` | `H["heading_magnetic_corrected_deg"]` | Standalone magnetic heading. The synchronized path uses the bank-compensated phase, and a ready F1 model applies the learned correction. `heading_magnetic_model_used` distinguishes F1 from the uncorrected phase. A missing input produces NaN. |
| `Heading_RAW(GPS)` | `G["heading_gps_deg"]` | Android `Location.getBearing()`, delivered as `bearing_deg` by the bridge: the direction of travel relative to true north, rather than the direction the device points. |
| `Heading` | `H["heading_deg"]` | Synchronized gyro heading with accepted F1 updates, or the available fallback selected in Internal Sensors. This uses the normal `Heading` item and its compass-point display format. |
| `Heading (S)` | `H["heading_source"]` | Source of the selected heading. `FUSED` uses the synchronized gyro, `MAGNETIC` identifies compass fallback, and `INVALID` indicates missing heading. |

Related internal variables clarify the correction stage:

- `H["heading_magnetic_model_used"]`: `F1` when the learned correction is applied,
  otherwise `NONE`.
- `H["heading_magnetic_state"]`: the magnetic confirmation state used for admission.
- `H["heading_selection_reason"]`: the reason for the final selection or rejection.

The rotation page groups RV in its upper two rows and GRV in its lower two rows:

| Display item | Source field in `I["rotation_vectors"]` | Definition |
|---|---|---|
| `Pitch(RV)` / `Roll(RV)` | `["rotation_vector"].pitch_deg` / `.roll_deg` | Pitch and roll converted from the Android rotation-vector quaternion in the native Android device frame. |
| `Yaw(GRV)` | `["game_rotation_vector"].azimuth_deg` | The game rotation vector's relative yaw; its zero is not north and may drift. |
| `Pitch(GRV)` / `Roll(GRV)` | `["game_rotation_vector"].pitch_deg` / `.roll_deg` | Pitch and roll converted from the Android game rotation-vector quaternion. |

RV uses Android's accelerometer/gyroscope/magnetometer fusion. GRV uses
accelerometer/gyroscope fusion without magnetic north. These Android-frame angles
do not apply the Python raw-sensor axis conversions or mounting calibration.
GPS heading is a third reference: direction of travel. Align the device and mounting
references when comparing the values. Missing, stale, invalid, or disconnected RV
observations display `-`.

For `Heading(RV True)`, the Android bridge uses the same local WMM2025 calculation
as the Pi. It applies the configured declination until the first valid 3D GPS fix
with a supported UTC date. The model uses the fix coordinates and an altitude of
0 m. It also supplies the field strength and inclination for magnetic calibration
diagnostics.

The display mappings are in `modules/gui_config.py`; RV conversion is in
`modules/sensor/rotation_vector.py` and `sensor_android.py`; Python
magnetic processing is in `modules/sensor/sensor_imu.py`; learned correction and
selection are in `modules/utils/magnetic_heading_correction.py`,
`modules/utils/heading_fusion.py`, and `modules/sensor_core.py`.

### map.yaml

Register custom map names, tile URLs, tile sizes, and attribution in this file.
The following is an example:

```
opentopomap:
  url: https://a.tile.opentopomap.org/{z}/{x}/{y}.png
  attribution: © OpenTopoMap
  tile_size: 256
```

- Entry name: Map name
  - This is the string to be set to [MAP_AND_DATA](#map_and_data-section) -> `map` in `setting.conf`.
- `url`: Tile URL
  - Set the tile URL. Tile coordinates X, Y, and zoom Z should be listed with `{x}`, `{y}`, and `{z}`.
- `attribution`: Copyright
  - Set the copyright required for the map.
- `tile_size`: Tile size in pixels
  - This is optional and defaults to 256.

### config.py

There are some settings which the user doesn't need to care about and some variables defined in the above configuration file.

## Prepare course files and maps

Put `.tcx` or `.fit` course files in the `courses/` folder. They are listed in the `Courses > Local Storage` menu.

To download the map in advance, run the program manually with the --demo option. It will start in demo mode.
Demo mode uses simulated GPS positions even when a GPS receiver is connected. If the log database contains position history, that history is replayed; otherwise, the position moves along the selected course.

```console
$ python3 pizero_bikecomputer.py --demo
```

Press the left button to move to the map screen and leave it for a while. The current position will move along the course and download the required area of the map. 


[Back to README.md](../README.md)
