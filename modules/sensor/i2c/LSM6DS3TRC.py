import math
import struct
import threading
import time

# https://www.st.com/resource/en/datasheet/lsm6ds3tr-c.pdf
WHO_AM_I = 0x0F
FIFO_CTRL2 = 0x07
FIFO_CTRL3 = 0x08
FIFO_CTRL4 = 0x09
FIFO_CTRL5 = 0x0A
CTRL1_XL = 0x10
CTRL2_G = 0x11
CTRL3_C = 0x12
CTRL10_C = 0x19
OUT_TEMP_L = 0x20
OUTX_L_G = 0x22
OUTX_L_XL = 0x28
FIFO_STATUS1 = 0x3A
FIFO_DATA_OUT_L = 0x3E
WAKE_UP_DUR = 0x5C
FIFO_MODE = 0x1E  # 52 Hz, continuous mode.
ACC_SCALE = 0.000061
GYRO_SCALE = math.radians(0.004375)
TIMESTAMP_MASK = 0xFFFFFF


class LSM6DS3TRC:
    """Read acceleration in g and angular velocity in rad/s over I2C."""

    SENSOR_ADDRESS = 0x6A
    CHIP_ID = 0x6A

    def __init__(self, bus=1, address=0x6A):
        import smbus2

        self.address = address
        self.bus = smbus2.SMBus(bus)
        self._lock = threading.Lock()
        self._previous = None
        self._end_us = 0
        self._continuous = False
        self._needs_flush = False
        self._discard = 2
        try:
            chip_id = self.bus.read_byte_data(self.address, WHO_AM_I)
            if chip_id != self.CHIP_ID:
                raise ValueError(f"Unexpected LSM6DS3TR-C chip ID: 0x{chip_id:02x}")
            self.bus.write_byte_data(self.address, CTRL3_C, 0x01)
            for _ in range(20):
                time.sleep(0.01)
                if not self.bus.read_byte_data(self.address, CTRL3_C) & 0x01:
                    break
            else:
                raise TimeoutError("LSM6DS3TR-C reset timed out")
            # Block data update, address increment, little-endian output.
            self.bus.write_byte_data(self.address, CTRL3_C, 0x44)
            # 52 Hz, accelerometer +/-2 g, gyroscope +/-125 dps.
            self.bus.write_byte_data(self.address, CTRL1_XL, 0x30)
            self.bus.write_byte_data(self.address, CTRL2_G, 0x32)
            # Timestamp and pedometer form the fourth FIFO data set (AN5130 8.8).
            self.bus.write_byte_data(self.address, WAKE_UP_DUR, 0x10)
            self.bus.write_byte_data(self.address, CTRL10_C, 0x34)
            self.bus.write_byte_data(self.address, FIFO_CTRL2, 0x80)
            self.bus.write_byte_data(self.address, FIFO_CTRL3, 0x09)
            self.bus.write_byte_data(self.address, FIFO_CTRL4, 0x08)
            # Allow gyro startup, then discard the first two FIFO patterns.
            time.sleep(0.07)
            self.bus.write_byte_data(self.address, FIFO_CTRL5, FIFO_MODE)
        except Exception:
            self.bus.close()
            raise

    def _read_vector(self, register, scale):
        data = self.bus.read_i2c_block_data(self.address, register, 6)
        return tuple(value * scale for value in struct.unpack("<hhh", bytes(data)))

    @property
    def acceleration(self):
        # +/-2 g sensitivity: 0.061 mg/LSB.
        return self._read_vector(OUTX_L_XL, ACC_SCALE)

    @property
    def gyro(self):
        # +/-125 dps sensitivity: 4.375 mdps/LSB.
        return self._read_vector(OUTX_L_G, GYRO_SCALE)

    @property
    def temperature(self):
        with self._lock:
            data = self.bus.read_i2c_block_data(self.address, OUT_TEMP_L, 2)
        (raw,) = struct.unpack("<h", bytes(data))
        return 25.0 + raw / 256.0

    def read_gyro_interval(self, samples=None):
        """Return acceleration, mean rad/s, duration/us, endpoint/us and continuity."""
        with self._lock:
            try:
                return self._read_gyro_interval(samples)
            except OSError:
                # A failed read may have consumed only part of a FIFO pattern.
                self._previous = None
                self._continuous = False
                self._needs_flush = True
                raise

    def _read_gyro_interval(self, samples):
        if self._needs_flush:
            self.bus.write_byte_data(self.address, FIFO_CTRL5, 0x00)
            self.bus.write_byte_data(self.address, FIFO_CTRL5, FIFO_MODE)
            self._discard = 1
            self._needs_flush = False
        status = self.bus.read_i2c_block_data(self.address, FIFO_STATUS1, 4)
        if len(status) != 4:
            raise OSError("Incomplete LSM6DS3TR-C FIFO status")
        words = status[0] | ((status[1] & 0x07) << 8)
        pattern = status[2] | ((status[3] & 0x03) << 8)
        if status[1] & 0x60 or pattern != 0:
            raise OSError("LSM6DS3TR-C FIFO overflow or misalignment")
        duration = 0
        area = [0.0, 0.0, 0.0]
        acceleration = None
        frames = [] if samples is not None else None
        # A complete pattern has gyro, acceleration and timestamp, nine words.
        for _ in range(words // 9):
            data = self.bus.read_i2c_block_data(self.address, FIFO_DATA_OUT_L, 18)
            if len(data) != 18:
                raise OSError("Incomplete LSM6DS3TR-C FIFO pattern")
            if self._discard:
                self._discard -= 1
                continue
            raw = struct.unpack("<6h", bytes(data[:12]))
            if any(value >= 32765 or value <= -32768 for value in raw):
                raise OSError("LSM6DS3TR-C saturated or unsettled sample")
            tick = data[15] | (data[12] << 8) | (data[13] << 16)
            rate = tuple(value * GYRO_SCALE for value in raw[:3])
            acceleration = tuple(value * ACC_SCALE for value in raw[3:])
            if self._previous is None:
                self._end_us = tick * 25
            else:
                previous_tick, previous_rate = self._previous
                dt_us = ((tick - previous_tick) & TIMESTAMP_MASK) * 25
                # Reject duplicates, missing samples and unexpected clock resets.
                if not 9_000 <= dt_us <= 29_000:
                    raise OSError("Discontinuous LSM6DS3TR-C FIFO timestamp")
                for axis in range(3):
                    area[axis] += (previous_rate[axis] + rate[axis]) * 0.5 * dt_us
                duration += dt_us
                self._end_us += dt_us
            self._previous = (tick, rate)
            if frames is not None:
                frames.append((self._end_us, acceleration, rate))
        # A concurrent overwrite invalidates the batch as well as its next boundary.
        status = self.bus.read_i2c_block_data(self.address, FIFO_STATUS1, 2)
        if len(status) != 2 or status[1] & 0x60:
            raise OSError("LSM6DS3TR-C FIFO overflow during read")
        if samples is not None:
            samples.extend(frames)
        if not duration:
            return None
        continuous = self._continuous
        self._continuous = True
        return (
            acceleration,
            tuple(value / duration for value in area),
            duration,
            self._end_us,
            continuous,
        )

    def close(self):
        with self._lock:
            try:
                self.bus.write_byte_data(self.address, CTRL1_XL, 0x00)
                self.bus.write_byte_data(self.address, CTRL2_G, 0x00)
            finally:
                self.bus.close()
