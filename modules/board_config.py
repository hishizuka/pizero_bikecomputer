from dataclasses import dataclass
from enum import StrEnum
from typing import Mapping, Sequence

# GPIO chip for direct GPIO buttons (the Raspberry Pi kernel provides this alias).
GPIOCHIP_PATH = "/dev/gpiochip4"


class BoardType(StrEnum):
    AUTO = "auto"
    PIZERO_BIKECOMPUTER = "pizero_bikecomputer"
    CARDPUTERZERO = "cardputerzero"
    BRYTON_RIDER_S800 = "bryton_rider_s800"
    BRYTON_RIDER_S800_BRIDGE = "bryton_rider_s800_bridge"


class ButtonTemplate(StrEnum):
    FIVE_BUTTON = "5_BUTTON"
    FOUR_BUTTON = "4_BUTTON"
    THREE_BUTTON = "3_BUTTON"
    TWO_BUTTON = "2_BUTTON"


class BridgeType(StrEnum):
    UART = "uart"
    CARDPUTERZERO = "cardputerzero"


class I2CDevice(StrEnum):
    BHI3 = "bhi3"
    VCNL4040 = "vcnl4040"
    LTR308ALS = "ltr308als"
    BMP581 = "bmp581"
    BMI270 = "bmi270"
    BMM150 = "bmm150"
    LSM6DS3TRC = "lsm6ds3trc"


@dataclass(frozen=True)
class I2CSensorChoice:
    candidates: tuple[I2CDevice, ...]
    required: bool = False


@dataclass(frozen=True)
class GPIOButtonPreset:
    template: ButtonTemplate
    pins: Mapping[str, int]
    overrides: Mapping[str, Mapping[str, tuple[str, str]]] | None = None
    pull_up: bool = True


@dataclass(frozen=True)
class IMUAxisPreset:
    axis_swap_xy_status: bool = False
    axis_conversion_status: bool = False
    axis_conversion_coef: tuple[float, float, float] = (1.0, 1.0, 1.0)
    mag_axis_swap_xy_status: bool = False
    mag_axis_conversion_status: bool = False
    mag_axis_conversion_coef: tuple[float, float, float] = (1.0, 1.0, 1.0)
    acc_rest_z_sign: int = 1


@dataclass(frozen=True)
class DisplayPreset:
    use_backlight: bool = False
    auto_backlight_cutoff: int = 10
    name: str | None = None


@dataclass(frozen=True)
class BoardPreset:
    i2c_sensors: tuple[I2CSensorChoice, ...] | None
    gpio_buttons: GPIOButtonPreset | None = None
    imu_axis: IMUAxisPreset | None = None
    display: DisplayPreset | None = None
    use_buzzer: bool = False
    dual_display_mode: bool = False
    bridge: BridgeType | None = None
    control_profile: str | None = None
    control_uart_rtscts: bool = False
    nrf_reset_gpio: int | None = None
    nrf_reset_gpiochip: str = "/dev/gpiochip4"
    keyboard_device: str | None = None


_S800_IMU_AXIS = IMUAxisPreset(
    axis_conversion_status=True,
    axis_conversion_coef=(1.0, 1.0, -1.0),
    mag_axis_conversion_status=True,
    mag_axis_conversion_coef=(1.0, -1.0, 1.0),
    acc_rest_z_sign=-1,
)
_BACKLIT_DISPLAY = DisplayPreset(use_backlight=True, auto_backlight_cutoff=2)

BOARD_PRESETS: dict[BoardType, BoardPreset] = {
    BoardType.AUTO: BoardPreset(i2c_sensors=None),
    BoardType.CARDPUTERZERO: BoardPreset(
        bridge=BridgeType.CARDPUTERZERO,
        i2c_sensors=(I2CSensorChoice((I2CDevice.LSM6DS3TRC,)),),
        keyboard_device="/dev/input/cardputer-zero-internal",
        display=DisplayPreset(use_backlight=True, name="CardputerZero"),
    ),
    BoardType.PIZERO_BIKECOMPUTER: BoardPreset(
        i2c_sensors=(
            I2CSensorChoice((I2CDevice.BHI3,), required=True),
            I2CSensorChoice((I2CDevice.VCNL4040,), required=True),
        ),
        gpio_buttons=GPIOButtonPreset(
            template=ButtonTemplate.FIVE_BUTTON,
            pins={"A": 4, "B": 27, "C": 5, "D": 6, "E": 26},
            overrides={
                "MAIN": {
                    "C": ("bhi3_raw_log", ""),
                },
            },
        ),
        imu_axis=IMUAxisPreset(
            axis_swap_xy_status=True,
            axis_conversion_status=True,
            axis_conversion_coef=(1.0, 1.0, -1.0),
            mag_axis_swap_xy_status=True,
            mag_axis_conversion_status=True,
            mag_axis_conversion_coef=(1.0, 1.0, -1.0),
        ),
        display=_BACKLIT_DISPLAY,
        use_buzzer=True,
        dual_display_mode=True,
    ),
    BoardType.BRYTON_RIDER_S800: BoardPreset(
        i2c_sensors=(
            I2CSensorChoice((I2CDevice.BMI270,), required=True),
            I2CSensorChoice((I2CDevice.BMM150,), required=True),
            I2CSensorChoice((I2CDevice.BMP581,), required=True),
            I2CSensorChoice((I2CDevice.LTR308ALS,), required=True),
        ),
        gpio_buttons=GPIOButtonPreset(
            template=ButtonTemplate.FOUR_BUTTON,
            pins={"A": 23, "B": 4, "C": 26, "D": 16},
        ),
        imu_axis=_S800_IMU_AXIS,
        display=_BACKLIT_DISPLAY,
        use_buzzer=True,
    ),
    BoardType.BRYTON_RIDER_S800_BRIDGE: BoardPreset(
        i2c_sensors=(),
        bridge=BridgeType.UART,
        control_profile="s800",
        nrf_reset_gpio=26,
        gpio_buttons=GPIOButtonPreset(
            template=ButtonTemplate.FOUR_BUTTON,
            pins={"A": 23, "B": 4, "C": 21, "D": 20},
            overrides={
                "MAIN": {"A": ("scroll_prev", "open_quick_actions")},
                "MAP": {"A": ("scroll_prev", "open_quick_actions")},
                "COURSE_PROFILE": {"A": ("scroll_prev", "open_quick_actions")},
                "MENU": {"A": ("press_shift_tab", "open_quick_actions")},
            },
        ),
        imu_axis=_S800_IMU_AXIS,
        display=_BACKLIT_DISPLAY,
        use_buzzer=True,
    ),
}


def get_board_preset(board_type: BoardType | str) -> BoardPreset:
    return BOARD_PRESETS[BoardType(board_type)]


def get_bhi3_s_heading_corr(
    mag_axis_swap_xy_status: bool,
    mag_axis_conversion_status: bool,
    mag_axis_conversion_coef: Sequence[float],
) -> int:
    if (
        not mag_axis_swap_xy_status
        and mag_axis_conversion_status
        and tuple(mag_axis_conversion_coef) == (1.0, -1.0, -1.0)
    ):
        return 90
    return 0
