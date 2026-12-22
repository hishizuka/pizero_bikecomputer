import array
import asyncio
import struct
from datetime import datetime
import math
from time import monotonic

from modules.app_logger import app_logger
from modules.utils.cycling_sensor import (
    MAX_CADENCE_RPM,
    MAX_POWER_WATTS,
    MAX_SPEED_MPS,
    counter_delta,
)

from . import ant_device


class ANT_Device_Power(ant_device.ANT_Device):
    ant_config = {
        "interval": (8182, 16364, 32728),  # 4091, 8182, 16364, 32728
        "type": 0x0B,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Channel.Type.BIDIRECTIONAL_RECEIVE,
    }
    pre_values = {0x10: [], 0x11: [], 0x12: [], 0x13: []}
    pre_delta = {0x10: [], 0x11: [], 0x12: [], 0x13: []}
    power_values = {0x10: [], 0x11: [], 0x12: [], 0x13: []}
    elements = {
        0x10: (
            "power",
            "power_l",
            "power_r",
            "lr_balance",
            "power_16_simple",
            "cadence",
            "accumulated_power",
        ),
        0x11: ("power", "speed", "distance", "accumulated_power"),
        0x12: ("power", "cadence", "accumulated_power"),
        0x13: ("torque_eff", "pedal_sm"),
    }
    torque_time_base = 2048
    page_value_lengths = {0x10: 2, 0x11: 5, 0x12: 5, 0x13: 4}

    pickle_key = "ant+_pwr_values"
    metadata_pages = (0x50, 0x51, 0x52)
    battery_page = 0x52

    def init_value(self):
        self._calibration_waiter = None
        super().init_value()

    def add_struct_pattern(self):
        self.structPattern[self.name] = {
            # page, event count, balance, cadence, accumulated and instant power.
            0x10: struct.Struct("<xBBBHH"),
            # page, event count, wheel ticks, cadence, period and torque.
            0x11: struct.Struct("<xBBBHH"),
            # page, event count, crank ticks, cadence, period and torque.
            0x12: struct.Struct("<xBBBHH"),
            # page, x, torque effectiveness, pedal smoothness, x, x.
            0x13: struct.Struct("<xxBBBBxx"),
        }

    def set_null_value(self):
        for page in self.elements:
            self.values[page] = {}
        for page in self.elements:
            for element in self.elements[page]:
                self.values[page][element] = self.config.G_SENSOR_NULLVALUE
        self.init_common_page_status()
        self.values["calibration_status"] = "idle"
        self.values["calibration_data"] = self.config.G_SENSOR_NULLVALUE
        self.values["auto_zero_status"] = self.config.G_SENSOR_NULLVALUE

    def reset_value(self):
        self.set_message_interval()
        self.values[0x10]["accumulated_power"] = 0.0
        self.values[0x11]["distance"] = 0.0
        self.values[0x11]["distance_reset"] = True
        self.values[0x11]["accumulated_power"] = 0.0
        self.values[0x12]["accumulated_power"] = 0.0
        self.pre_values = {}
        self.pre_delta = {}
        self.power_values = {}
        for page in self.page_value_lengths:
            value_length = self.page_value_lengths[page]
            self.pre_values[page] = [-1] * value_length
            self.pre_delta[page] = [-1] * value_length
            self.power_values[page] = [-1] * value_length
            self.values[page]["on_data_timestamp"] = None
            self.values[page]["on_data_monotonic"] = None
            self.values[page]["last_event_timestamp"] = None
            self.values[page]["last_event_monotonic"] = None
            self.values[page]["timestamp_monotonic"] = None
            self.values[page]["last_event_interval"] = None
        super().reset_value()

    async def calibrate(self, timeout=30.0):
        if self._calibration_waiter is not None:
            raise RuntimeError("ANT+ power calibration is already in progress")
        if not self.is_transport_available() or self._closing:
            self.values["calibration_status"] = "unavailable"
            return False
        loop = asyncio.get_running_loop()
        waiter = self._calibration_waiter = loop.create_future()
        self.values["calibration_status"] = "pending"
        self.values["calibration_data"] = self.config.G_SENSOR_NULLVALUE
        try:
            async with asyncio.timeout(timeout):
                # ACK only confirms delivery; the result is a separate page 1.
                sent = await self.send_acknowledged(
                    array.array("B", [1, 0xAA, *([0xFF] * 6)])
                )
                if waiter.done():
                    return waiter.result()
                if not sent:
                    self.values["calibration_status"] = "send_failed"
                    return False
                return await waiter
        except TimeoutError:
            self.values["calibration_status"] = "timeout"
            return False
        except asyncio.CancelledError:
            self.values["calibration_status"] = "cancelled"
            raise
        finally:
            if not waiter.done():
                waiter.cancel()
            self._calibration_waiter = None

    def _finish_calibration(self, waiter, success, status):
        if self._calibration_waiter is waiter and not waiter.done():
            self.values["calibration_status"] = status
            waiter.set_result(success)

    def close_extra(self):
        self.values["calibration_status"] = "disconnected"
        waiter = self._calibration_waiter
        if waiter is not None:
            waiter.get_loop().call_soon_threadsafe(
                self._finish_calibration, waiter, False, "disconnected"
            )

    def prepare_page_state(self, page, power_values, pre_values, pre_delta, values):
        value_length = self.page_value_lengths[page]
        self.extend_list(power_values, value_length)
        self.extend_list(pre_values, value_length)
        self.extend_list(pre_delta, value_length)

    @staticmethod
    def set_page16_zero(values, t, received_at=None):
        values["power"] = 0
        values["power_16_simple"] = 0
        values["cadence"] = 0
        values["power_r"] = 0
        values["power_l"] = 0
        values["lr_balance"] = ":"
        values["timestamp"] = t
        if received_at is not None:
            values["timestamp_monotonic"] = received_at

    @staticmethod
    def set_torque_page_zero(values, t, cadence=False, speed=False, received_at=None):
        values["power"] = 0
        if cadence:
            values["cadence"] = 0
        if speed:
            values["speed"] = 0
        values["timestamp"] = t
        if received_at is not None:
            values["timestamp_monotonic"] = received_at

    def on_data(self, data):
        if data[0] == 1:
            if data[1] in (0xAC, 0xAF):
                self.values["auto_zero_status"] = (
                    bool(data[2])
                    if data[2] in (0, 1)
                    else self.config.G_SENSOR_NULLVALUE
                )
                self.values["calibration_data"] = struct.unpack("<h", data[6:8])[0]
                waiter = self._calibration_waiter
                if waiter is not None:
                    success = data[1] == 0xAC
                    waiter.get_loop().call_soon_threadsafe(
                        self._finish_calibration,
                        waiter,
                        success,
                        "success" if success else "failed",
                    )
        # standard power-only main data page (0x10)
        elif data[0] == 0x10:
            self.on_data_power_0x10(
                data,
                self.power_values[0x10],
                self.pre_values[0x10],
                self.pre_delta[0x10],
                self.values[0x10],
            )
        # Standard Wheel Torque Main Data Page (0x11) #not verified (not own)
        elif data[0] == 0x11:
            self.on_data_power_0x11(
                data,
                self.power_values[0x11],
                self.pre_values[0x11],
                self.pre_delta[0x11],
                self.values[0x11],
            )
        # standard crank power torque main data page (0x12)
        elif data[0] == 0x12:
            self.on_data_power_0x12(
                data,
                self.power_values[0x12],
                self.pre_values[0x12],
                self.pre_delta[0x12],
                self.values[0x12],
            )
        # Torque Effectiveness and Pedal Smoothness Main Data Page (0x13)
        elif data[0] == 0x13:

            def setValue(data, key, i):
                self.values[0x13][key] = ""
                if data[i] == 0xFF:
                    self.values[0x13][key] += "--%/"
                else:
                    self.values[0x13][key] += "{0:02d}%/".format(int(data[i] / 2))
                if data[i + 1] == 0xFF:
                    self.values[0x13][key] += "--%"
                else:
                    self.values[0x13][key] += "{0:02d}%".format(int(data[i + 1] / 2))

            setValue(data, "torque_eff", 2)
            setValue(data, "pedal_sm", 4)
        # Common Data Pages 80 and 81: Manufacturer and product information
        elif data[0] in (0x50, 0x51) and not self.values["stored_page"][data[0]]:
            self.set_common_info_page(data)
        # Common Data Page 82 (0x52): Battery Status
        elif data[0] == 0x52:
            self.set_battery_page(data, self.values)

    def on_data_power_0x10(self, data, power_values, pre_values, pre_delta, values):
        received_at = monotonic()
        self.prepare_page_state(0x10, power_values, pre_values, pre_delta, values)
        # page, event count, balance, cadence, accumulated and instant power.
        (
            power_values[0],
            lr_balance,
            cadence,
            power_values[1],
            power_16_simple,
        ) = self.structPattern[self.name][0x10].unpack(data[0:8])
        t = datetime.now()

        if pre_values[0] == -1:
            pre_values[0:2] = power_values[0:2]
            values["on_data_timestamp"] = t
            values["on_data_monotonic"] = received_at
            values["last_event_timestamp"] = t
            values["last_event_monotonic"] = received_at
            values["power"] = 0
            return

        delta = [
            counter_delta(power_values[0], pre_values[0], 256),
            counter_delta(power_values[1], pre_values[1], 65536),
        ]
        prev_mono = values.get("on_data_monotonic")
        delta_t = (
            received_at - prev_mono
            if prev_mono is not None
            else (t - values["on_data_timestamp"]).total_seconds()
        )

        if delta[0] > 0 and delta[1] >= 0 and delta_t < self.valid_time:
            pwr = delta[1] / delta[0]
            values["last_event_timestamp"] = t
            values["last_event_monotonic"] = received_at
            values["last_event_interval"] = delta_t / delta[0]
            # max value in .fit file is 65536 [w]
            if pwr <= MAX_POWER_WATTS and (
                pwr - values["power"] < self.spike_threshold["power"]
            ):
                values["power"] = pwr
                values["power_16_simple"] = power_16_simple
                if cadence != 0xFF:
                    values["cadence"] = cadence
                if (
                    self.config.G_STOPWATCH_STATUS == "START"
                    and values["on_data_timestamp"] is not None
                ):
                    # unit: J
                    values["accumulated_power"] += pwr * delta_t
                # lr_balance
                if lr_balance < 0xFF and lr_balance >> 7 == 1:
                    right_balance = lr_balance & 0b01111111
                    values["power_r"] = pwr * right_balance / 100
                    values["power_l"] = pwr - values["power_r"]
                    values["lr_balance"] = "{}:{}".format(
                        (100 - right_balance), right_balance
                    )
                # refresh timestamp called from sensor_core
                values["timestamp"] = t
                values["timestamp_monotonic"] = received_at
            else:
                self.print_spike("Power(16)", pwr, values["power"], delta, delta_t)
        elif delta[0] == 0 and delta[1] == 0:
            if self.is_stopped_by_event_age(
                received_at,
                values.get("last_event_monotonic"),
                values["last_event_interval"],
            ):
                self.set_page16_zero(values, t, received_at=received_at)
        else:
            app_logger.error(f"ANT+ Power(16) err: {delta}")

        pre_values[0:2] = power_values[0:2]
        # on_data timestamp
        values["on_data_timestamp"] = t
        values["on_data_monotonic"] = received_at
        pre_delta[0:2] = delta[0:2]

        # store raw power
        self.config.state.set_value("ant+_power_values_16", power_values[1])

    def on_data_power_0x11(
        self,
        data,
        power_values,
        pre_values,
        pre_delta,
        values,
        resume=True,
        *,
        device_id=None,
    ):
        received_at = monotonic()
        self.prepare_page_state(0x11, power_values, pre_values, pre_delta, values)
        # page, event count, wheel ticks, cadence, period and torque.
        (
            update_event_count,
            wheel_ticks,
            cadence,
            wheel_period,
            accumulated_torque,
        ) = self.structPattern[self.name][0x11].unpack(data[0:8])
        power_values[0:5] = [
            wheel_period,
            accumulated_torque,
            update_event_count,
            wheel_ticks,
            cadence,
        ]
        t = datetime.now()

        if pre_values[0] == -1:
            pre_values[0:5] = power_values[0:5]
            values["on_data_timestamp"] = t
            values["on_data_monotonic"] = received_at
            values["last_event_timestamp"] = t
            values["last_event_monotonic"] = received_at
            values["power"] = 0
            values["speed"] = 0
            self._record_wheel_event(
                received_at,
                "ant_power_wheel",
                wheel_period,
                wheel_ticks,
                False,
                0,
                device_id=device_id,
            )
            if device_id is None:
                self._emit_wheel_revolution(
                    received_at, 0, reset_baseline=True,
                    event_time_raw=wheel_period, event_time_hz=self.torque_time_base,
                )

            if not resume:
                return

            pre_pwr_value = self.config.state.get_value(
                "ant+_power_values_17", pre_values
            )
            pwr_diff = counter_delta(pre_values[1], pre_pwr_value[1], 65536)
            spd_diff = counter_delta(pre_values[3], pre_pwr_value[3], 256)
            if pwr_diff > 0:
                values["accumulated_power"] += (
                    128 * math.pi * pwr_diff / self.torque_time_base
                )
            if spd_diff > 0:
                values["distance"] += self.config.G_WHEEL_CIRCUMFERENCE * spd_diff
                # Consume only the wheel ticks, independently of torque recovery.
                saved = pre_pwr_value[:]
                saved[3] = pre_values[3]
                self.config.state.set_value("ant+_power_values_17", saved)
            return

        delta = [
            counter_delta(power_values[0], pre_values[0], 65536),
            counter_delta(power_values[1], pre_values[1], 65536),
            counter_delta(power_values[2], pre_values[2], 256),
            counter_delta(power_values[3], pre_values[3], 256),
            0,
        ]
        prev_mono = values.get("on_data_monotonic")
        delta_t = (
            received_at - prev_mono
            if prev_mono is not None
            else (t - values["on_data_timestamp"]).total_seconds()
        )
        speed = None
        revs_accepted = False

        if (
            delta[2] > 0
            and delta[0] > 0
            and delta[1] >= 0
            and delta_t < self.valid_time
        ):
            pwr = 128 * math.pi * delta[1] / delta[0]
            values["last_event_timestamp"] = t
            values["last_event_monotonic"] = received_at
            values["last_event_interval"] = delta[0] / (
                self.torque_time_base * delta[2]
            )
            # max value in .fit file is 65536 [w]
            if pwr <= MAX_POWER_WATTS and (
                pwr - values["power"] < self.spike_threshold["power"]
            ):
                values["power"] = pwr
                if self.config.G_STOPWATCH_STATUS == "START":
                    # unit: J
                    # delta[0] uses 1/2048s period ticks.
                    values["accumulated_power"] += (
                        128 * math.pi * delta[1] / self.torque_time_base
                    )
                # refresh timestamp called from sensor_core
                values["timestamp"] = t
                values["timestamp_monotonic"] = received_at
            else:
                self.print_spike("Power(17)", pwr, values["power"], delta, delta_t)

            circumference = self.config.G_WHEEL_CIRCUMFERENCE
            spd = circumference * delta[2] / (delta[0] / self.torque_time_base)
            # max value in .fit file is 65.536 [m/s]
            if spd <= MAX_SPEED_MPS and (
                spd - values["speed"] < self.spike_threshold["speed"]
            ):
                values["speed"] = speed = spd
                revs_accepted = True
                if self.config.G_STOPWATCH_STATUS == "START":
                    values["distance"] += circumference * delta[3]
                # refresh timestamp called from sensor_core
                values["timestamp"] = t
                values["timestamp_monotonic"] = received_at
            else:
                self.print_spike("Speed(17)", spd, values["speed"], delta, delta_t)
        elif delta[2] > 0 and delta[0] == 0 and delta[3] == 0:
            self.set_torque_page_zero(values, t, speed=True, received_at=received_at)
            speed = 0
            revs_accepted = True
        elif delta[0] == 0 and delta[1] == 0 and delta[2] == 0 and delta[3] == 0:
            revs_accepted = True
            if self.is_stopped_by_event_age(
                received_at,
                values.get("last_event_monotonic"),
                values["last_event_interval"],
            ):
                self.set_torque_page_zero(values, t, speed=True, received_at=received_at)
                speed = 0
        else:
            app_logger.error(f"ANT+ Power(17) err: {delta}")

        pre_values[0:5] = power_values[0:5]
        # on_data timestamp
        values["on_data_timestamp"] = t
        values["on_data_monotonic"] = received_at
        pre_delta[0:5] = delta[0:5]

        # store raw power
        self.config.state.set_value("ant+_power_values_17", power_values[:])
        if device_id is None:
            self._emit_wheel_revolution(
                received_at, delta[3] if revs_accepted else 0,
                reset_baseline=not revs_accepted,
                event_time_raw=wheel_period, event_time_hz=self.torque_time_base,
            )
        self._record_wheel_event(
            received_at,
            "ant_power_wheel",
            wheel_period,
            wheel_ticks,
            delta[3] > 0,
            speed,
            device_id=device_id,
        )

    def on_data_power_0x12(
        self, data, power_values, pre_values, pre_delta, values, resume=True
    ):
        received_at = monotonic()
        self.prepare_page_state(0x12, power_values, pre_values, pre_delta, values)
        # page, event count, crank ticks, cadence, period and torque.
        (
            update_event_count,
            crank_ticks,
            cadence,
            crank_period,
            accumulated_torque,
        ) = self.structPattern[self.name][0x12].unpack(data[0:8])
        power_values[0:5] = [
            crank_period,
            accumulated_torque,
            update_event_count,
            crank_ticks,
            cadence,
        ]
        t = datetime.now()

        if pre_values[0] == -1:
            pre_values[0:5] = power_values[0:5]
            values["on_data_timestamp"] = t
            values["on_data_monotonic"] = received_at
            values["last_event_timestamp"] = t
            values["last_event_monotonic"] = received_at
            values["power"] = 0

            if not resume:
                return
            # Exclude when not started. (Pioneer SGY-PM910Z only)
            if self.config.state.get_value("G_MANUAL_STATUS", None) is None:
                return

            pre_pwr_value = self.config.state.get_value(
                "ant+_power_values_18", pre_values
            )
            diff = counter_delta(pre_values[1], pre_pwr_value[1], 65536)
            if diff > 0:
                recovered_work = 128 * math.pi * diff / self.torque_time_base
                values["accumulated_power"] += recovered_work
                app_logger.info(
                    f"### resume pwr: diff:{diff} = "
                    f"{pre_values[1]} - {pre_pwr_value} ###"
                )
                app_logger.info(
                    f"### resume pwr: {int(values['accumulated_power'])} [J], "
                    f"+{int(recovered_work)} [J] ###"
                )
            return

        delta = [
            counter_delta(power_values[0], pre_values[0], 65536),
            counter_delta(power_values[1], pre_values[1], 65536),
            counter_delta(power_values[2], pre_values[2], 256),
            counter_delta(power_values[3], pre_values[3], 256),
            0,
        ]
        prev_mono = values.get("on_data_monotonic")
        delta_t = (
            received_at - prev_mono
            if prev_mono is not None
            else (t - values["on_data_timestamp"]).total_seconds()
        )

        if (
            delta[2] > 0
            and delta[0] > 0
            and delta[1] >= 0
            and delta_t < self.valid_time
        ):
            pwr = 128 * math.pi * delta[1] / delta[0]
            cad = 60 * delta[2] * self.torque_time_base / delta[0]
            values["last_event_timestamp"] = t
            values["last_event_monotonic"] = received_at
            values["last_event_interval"] = delta[0] / (
                self.torque_time_base * delta[2]
            )
            # max value in .fit file is 65536 [w]
            if pwr <= MAX_POWER_WATTS and (
                pwr - values["power"] < self.spike_threshold["power"]
            ):
                values["power"] = pwr
                if cad <= MAX_CADENCE_RPM:
                    values["cadence"] = cad
                elif cadence != 0xFF:
                    values["cadence"] = cadence
                if self.config.G_STOPWATCH_STATUS == "START":
                    # unit: J
                    # delta[0] uses 1/2048s period ticks.
                    values["accumulated_power"] += (
                        128 * math.pi * delta[1] / self.torque_time_base
                    )
                # refresh timestamp called from sensor_core
                values["timestamp"] = t
                values["timestamp_monotonic"] = received_at
            else:
                self.print_spike("Power(18)", pwr, values["power"], delta, delta_t)
        elif delta[2] > 0 and delta[0] == 0 and delta[3] == 0:
            self.set_torque_page_zero(values, t, cadence=True, received_at=received_at)
        elif delta[0] == 0 and delta[1] == 0 and delta[2] == 0 and delta[3] == 0:
            if self.is_stopped_by_event_age(
                received_at,
                values.get("last_event_monotonic"),
                values["last_event_interval"],
            ):
                self.set_torque_page_zero(
                    values, t, cadence=True, received_at=received_at
                )
        else:
            if self.values["manu_id"] == 48 and self.values["model_num"] == 910:
                # Pioneer SGY-PM910Z powermeter mode fix (not pedaling monitor mode)
                # It can keep increasing accumulated torque while stopped.
                pass
            else:
                app_logger.error(f"ANT+ Power(18) err: {delta}")

        pre_values[0:5] = power_values[0:5]
        # on_data timestamp
        values["on_data_timestamp"] = t
        values["on_data_monotonic"] = received_at
        pre_delta[0:5] = delta[0:5]

        # store raw power
        self.config.state.set_value("ant+_power_values_18", power_values[:])
