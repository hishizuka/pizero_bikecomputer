import struct
from datetime import datetime
from time import monotonic

from modules.app_logger import app_logger
from modules.utils.cycling_sensor import (
    MAX_CADENCE_RPM,
    MAX_SPEED_MPS,
    REVOLUTION_SPIKE_THRESHOLD,
    counter_delta,
    revolution_rate,
)

from . import ant_device


def _resume_wheel_distance(device, revolutions):
    state = device.config.state
    previous = state.get_value(device.pickle_key, revolutions)
    diff = counter_delta(revolutions, previous, 65536)
    if not diff:
        return
    distance = device.config.G_WHEEL_CIRCUMFERENCE * diff
    device.values["distance"] += distance
    # A receiver can be recreated before the next wheel revolution.
    state.set_value(device.pickle_key, revolutions)
    app_logger.info(f"### resume spd {revolutions}, {previous}, {diff} ###")
    app_logger.info(f"### resume spd {int(distance)} [m] ###")


class ANT_Device_Speed_Cadence(ant_device.ANT_Device):
    ant_config = {
        "interval": (8086, 16172, 32344),
        "type": 0x79,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Channel.Type.BIDIRECTIONAL_RECEIVE,
    }
    sc_values = []  # cad_time, cad, speed_time, speed
    pre_values = []  # cad_time, cad, speed_time, speed
    delta = []  # cad_time, cad, speed_time, speed
    pre_delta = []
    elements = ("speed", "cadence", "distance")
    stop_missing_events = 2

    pickle_key = "ant+_sc_values"

    def add_struct_pattern(self):
        self.structPattern[self.name] = struct.Struct("<HHHH")

    def reset_value(self):
        self.set_message_interval()
        self.values["distance"] = 0.0
        self.values["distance_reset"] = True
        self.sc_values = [-1, -1, -1, -1]
        self.pre_values = [-1, -1, -1, -1]
        self.delta = [-1, -1, -1, -1]
        self.values["on_data_timestamp"] = None
        self.values["on_data_monotonic"] = None
        self.values["timestamp_monotonic"] = None
        self.values["last_event_timestamp_spd"] = None
        self.values["last_event_timestamp_cdc"] = None
        self.values["last_event_monotonic_spd"] = None
        self.values["last_event_monotonic_cdc"] = None
        self.values["last_event_interval_spd"] = None
        self.values["last_event_interval_cdc"] = None
        super().reset_value()

    def on_data(self, data, *, received_at=None):
        if received_at is None:
            received_at = monotonic()
        self.sc_values = self.structPattern[self.name].unpack(data[0:8])
        t = datetime.now()
        circumference = self.config.G_WHEEL_CIRCUMFERENCE

        if self.pre_values[0] == -1:
            self.pre_values = list(self.sc_values)
            self.values["speed"] = 0
            self.values["cadence"] = 0
            self.values["on_data_timestamp"] = t
            self.values["on_data_monotonic"] = received_at
            self.values["last_event_timestamp_spd"] = t
            self.values["last_event_timestamp_cdc"] = t
            self.values["last_event_monotonic_spd"] = received_at
            self.values["last_event_monotonic_cdc"] = received_at

            _resume_wheel_distance(self, self.sc_values[3])
            self._record_wheel_event(
                received_at, "ant_speed_cadence", *self.sc_values[2:], False, 0
            )
            self._emit_wheel_revolution(
                received_at, 0, reset_baseline=True, event_time_raw=self.sc_values[2]
            )
            return

        # cad_time, cad, speed_time, speed
        self.delta = [
            counter_delta(value, pre_value, 65536)
            for value, pre_value in zip(self.sc_values, self.pre_values)
        ]

        # speed
        speed = None
        if self.delta[2] > 0 and 0 < self.delta[3] < REVOLUTION_SPIKE_THRESHOLD:
            # unit: m/s
            spd = circumference * revolution_rate(
                self.delta[3],
                self.delta[2],
                1024.0,
            )
            # max value in .fit file is 65.536 [m/s]
            if spd <= MAX_SPEED_MPS and (
                spd - self.values["speed"] < self.spike_threshold["speed"]
            ):
                self.values["speed"] = speed = spd
                self.values["last_event_timestamp_spd"] = t
                self.values["last_event_monotonic_spd"] = received_at
                self.values["last_event_interval_spd"] = self.delta[2] / (
                    1024 * self.delta[3]
                )
                if self.config.G_STOPWATCH_STATUS == "START":
                    # unit: m
                    self.values["distance"] += circumference * self.delta[3]
                # refresh timestamp called from sensor_core
                self.values["timestamp"] = t
                self.values["timestamp_monotonic"] = received_at
            else:
                self.print_spike(
                    "Speed(S&C)", spd, self.values["speed"], self.delta, []
                )
        elif self.delta[3] == 0:
            if self.is_stopped_by_event_age(
                received_at,
                self.values["last_event_monotonic_spd"],
                self.values["last_event_interval_spd"],
            ):
                self.values["speed"] = speed = 0
        else:
            app_logger.error(f"ANT+ S&C(speed) err: {self.delta}")
        # store raw speed
        self.config.state.set_value(self.pickle_key, self.sc_values[3])

        # cadence
        if self.delta[0] > 0 and 0 < self.delta[1] < REVOLUTION_SPIKE_THRESHOLD:
            cad = 60 * revolution_rate(self.delta[1], self.delta[0], 1024.0)
            if cad <= MAX_CADENCE_RPM:
                self.values["cadence"] = cad
                self.values["last_event_timestamp_cdc"] = t
                self.values["last_event_monotonic_cdc"] = received_at
                self.values["last_event_interval_cdc"] = self.delta[0] / (
                    1024 * self.delta[1]
                )
                # refresh timestamp called from sensor_core
                self.values["timestamp"] = t
                self.values["timestamp_monotonic"] = received_at
        elif self.delta[1] == 0:
            if self.is_stopped_by_event_age(
                received_at,
                self.values["last_event_monotonic_cdc"],
                self.values["last_event_interval_cdc"],
            ):
                self.values["cadence"] = 0
        else:
            app_logger.error(f"ANT+ S&C(cadence) err: {self.delta}")
        self.pre_values = list(self.sc_values)
        # on_data timestamp
        self.values["on_data_timestamp"] = t
        self.values["on_data_monotonic"] = received_at
        self.pre_delta = self.delta[:]
        revs_accepted = self.delta[3] == 0 or speed is not None
        self._emit_wheel_revolution(
            received_at, self.delta[3] if revs_accepted else 0,
            reset_baseline=not revs_accepted, event_time_raw=self.sc_values[2],
        )
        self._record_wheel_event(
            received_at,
            "ant_speed_cadence",
            *self.sc_values[2:],
            self.delta[3] > 0,
            speed,
        )


class ANT_Device_Cadence(ant_device.ANT_Device):
    ant_config = {
        "interval": (8102, 16204, 32408),
        "type": 0x7A,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Channel.Type.BIDIRECTIONAL_RECEIVE,
    }
    sc_values = []  # time, value
    pre_values = []
    delta = []
    pre_delta = []
    elements = ("cadence",)
    metadata_pages = (2, 3, 4)
    battery_page = 4
    const = 60
    fit_max = MAX_CADENCE_RPM
    stop_missing_events = 2

    pickle_key = "ant+_cdc_values"

    def add_struct_pattern(self):
        self.structPattern[self.name] = struct.Struct("<xxxxHH")

    def reset_value(self):
        self.set_message_interval()
        self.sc_values = [-1, -1]
        self.pre_values = [-1, -1]
        self.delta = [-1, -1]
        self.pre_delta = [-1, -1]
        self.values["on_data_timestamp"] = None
        self.values["on_data_monotonic"] = None
        self.values["timestamp_monotonic"] = None
        self.values["last_event_timestamp"] = None
        self.values["last_event_monotonic"] = None
        self.values["last_event_interval"] = None
        self.resetExtra()
        super().reset_value()

    def resetExtra(self):
        pass

    def on_data(self, data, *, received_at=None):
        if received_at is None:
            received_at = monotonic()
        self.sc_values = self.structPattern[self.name].unpack(data[0:8])
        t = datetime.now()
        page = data[0] & 0b01111111  # Bit7 is toggle, bits 0-6 are page number
        self.set_profile_background_page(data)
        if page == 4:
            self.setCommonPage82(data[2:4], self.values)

        if self.pre_values[0] == -1:
            self.pre_values = list(self.sc_values)
            self.values[self.elements[0]] = 0
            self.values["on_data_timestamp"] = t
            self.values["on_data_monotonic"] = received_at
            self.values["last_event_timestamp"] = t
            self.values["last_event_monotonic"] = received_at
            self.resumeAccumulatedValue()
            return 0

        # time, value
        self.delta = [
            counter_delta(value, pre_value, 65536)
            for value, pre_value in zip(self.sc_values, self.pre_values)
        ]

        value = None
        if self.delta[0] > 0 and 0 < self.delta[1] < REVOLUTION_SPIKE_THRESHOLD:
            coefficient = self.const
            val = coefficient * revolution_rate(
                self.delta[1],
                self.delta[0],
                1024.0,
            )
            # max value in .fit file is fit_max
            if val <= self.fit_max and (
                val - self.values[self.elements[0]]
                < self.spike_threshold[self.elements[0]]
            ):
                self.values[self.elements[0]] = value = val
                self.values["last_event_timestamp"] = t
                self.values["last_event_monotonic"] = received_at
                self.values["last_event_interval"] = self.delta[0] / (
                    1024 * self.delta[1]
                )
                self.accumulateValue(coefficient)
                # refresh timestamp called from sensor_core
                self.values["timestamp"] = t
                self.values["timestamp_monotonic"] = received_at
            else:
                self.print_spike(
                    self.elements[0], val, self.values[self.elements[0]], self.delta, []
                )
        elif self.delta[1] == 0:
            if self.is_stopped_by_event_age(
                received_at,
                self.values["last_event_monotonic"],
                self.values["last_event_interval"],
            ):
                self.values[self.elements[0]] = value = 0
        else:
            app_logger.error(f"ANT+ {self.elements[0]} err: {self.delta}")

        self.pre_values = list(self.sc_values)
        # on_data timestamp
        self.values["on_data_timestamp"] = t
        self.values["on_data_monotonic"] = received_at
        self.pre_delta = self.delta[:]
        return value

    def resumeAccumulatedValue(self):
        pass

    def accumulateValue(self, coefficient):
        pass


class ANT_Device_Speed(ANT_Device_Cadence):
    ant_config = {
        "interval": (8118, 16236, 32472),
        "type": 0x7B,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Channel.Type.BIDIRECTIONAL_RECEIVE,
    }
    elements = ("speed", "distance")
    fit_max = MAX_SPEED_MPS

    pickle_key = "ant+_spd_values"

    @property
    def const(self):
        return self.config.G_WHEEL_CIRCUMFERENCE

    def on_data(self, data, *, received_at=None):
        if received_at is None:
            received_at = monotonic()
        previous_revs = self.pre_values[1]
        speed = super().on_data(data, received_at=received_at)
        event_time, revs = self.sc_values
        revs_accepted = previous_revs != -1 and (self.delta[1] == 0 or speed is not None)
        self._emit_wheel_revolution(
            received_at, self.delta[1] if revs_accepted else 0,
            reset_baseline=not revs_accepted, event_time_raw=event_time,
        )
        self._record_wheel_event(
            received_at,
            "ant_speed",
            event_time,
            revs,
            previous_revs != -1 and revs != previous_revs,
            speed,
        )

    def resetExtra(self):
        self.values["distance"] = 0.0
        self.values["distance_reset"] = True

    def resumeAccumulatedValue(self):
        _resume_wheel_distance(self, self.sc_values[1])

    def accumulateValue(self, circumference):
        if self.config.G_STOPWATCH_STATUS == "START":
            # unit: m
            self.values["distance"] += circumference * self.delta[1]
        # store raw speed
        self.config.state.set_value(self.pickle_key, self.sc_values[1])
