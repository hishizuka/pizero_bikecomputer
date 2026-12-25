from dataclasses import dataclass
from enum import StrEnum
from typing import Mapping

from modules import local_extensions
from modules.helper.gpio import GPIOPin


class BoardType(StrEnum):
    AUTO = "auto"
    PIZERO_BIKECOMPUTER = "pizero_bikecomputer"
    CARDPUTERZERO = "cardputerzero"
    BRYTON_RIDER_S800 = "bryton_rider_s800"
    BRYTON_RIDER_S800_BRIDGE = "bryton_rider_s800_bridge"
    ANDROID = "android"
    if local_extensions is not None:
        vars().update(local_extensions.G_BOARD_TYPES)


class ButtonTemplate(StrEnum):
    FIVE_BUTTON = "5_BUTTON"
    FOUR_BUTTON = "4_BUTTON"
    THREE_BUTTON = "3_BUTTON"
    TWO_BUTTON = "2_BUTTON"


class BridgeType(StrEnum):
    UART = "uart"
    CARDPUTERZERO = "cardputerzero"
    ANDROID = "android"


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
    pins: Mapping[str, GPIOPin]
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


@dataclass(frozen=True)
class DisplayPreset:
    use_backlight: bool = False
    auto_backlight_cutoff: int = 10
    name: str | None = None
    size: tuple[int, int] | None = None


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
    nrf_reset_gpio: GPIOPin | None = None
    keyboard_device: str | None = None
    power_session: type | None = None


@dataclass(frozen=True)
class AndroidBoardPreset(BoardPreset):
    i2c_sensors: tuple[I2CSensorChoice, ...] = ()
    bridge: BridgeType = BridgeType.ANDROID
    adapter: str | None = None


_S800_IMU_AXIS = IMUAxisPreset(
    # The mounted BMI270 is FLU; BMM150 defines Y and Z in the opposite directions
    # (Bosch BMI270 and BMM150 datasheets, section 8.2).
    mag_axis_conversion_status=True,
    mag_axis_conversion_coef=(1.0, -1.0, -1.0),
)
_BACKLIT_DISPLAY = DisplayPreset(use_backlight=True, auto_backlight_cutoff=2)

BOARD_PRESETS: dict[BoardType, BoardPreset] = {
    BoardType.AUTO: BoardPreset(i2c_sensors=None),
    BoardType.ANDROID: AndroidBoardPreset(display=DisplayPreset(name="Android")),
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
    board = BoardType(board_type)
    if board not in BOARD_PRESETS and local_extensions is not None:
        return local_extensions.get_board_preset(board)
    return BOARD_PRESETS[board]
