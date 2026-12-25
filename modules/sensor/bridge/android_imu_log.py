"""Record Android gyroscope bias and magnetic observations."""

from time import monotonic
from typing import TYPE_CHECKING

from .android_sensor_values import (
    G_SAMPLE_MAX_AGE,
    sample_vector,
)
from .bridge_android import AndroidBridge

if TYPE_CHECKING:
    from .sensor_android import SensorAndroid


class AndroidImuLog:
    MOTION_KINDS = (
        AndroidBridge.UNCALIBRATED_GYROSCOPE,
        AndroidBridge.UNCALIBRATED_MAGNETIC_FIELD,
        "magnetic_field",
    )

    def __init__(self, sensor: "SensorAndroid"):
        self._sensor = sensor

    def start(self):
        if self._sensor.imu_db is not None:
            self._sensor.bridge.listeners.add(self._record_motion_sample)

    def stop(self):
        self._sensor.bridge.listeners.discard(self._record_motion_sample)

    def _record_motion_sample(self, feature, sample):
        db = self._sensor.imu_db
        bridge = self._sensor.bridge
        if (
            feature != "sample"
            or sample.kind not in self.MOTION_KINDS
            or not db.active
            or bridge.latest(sample.kind, G_SAMPLE_MAX_AGE) is not sample
        ):
            return
        bias = None
        if sample.kind != "magnetic_field":
            bias = sample_vector(sample, bias=True)
        if sample.kind == AndroidBridge.UNCALIBRATED_GYROSCOPE:
            if bias is not None:
                self._sensor._record_gyro_offset(
                    "android_reported",
                    monotonic() - max(0.0, sample.age()),
                    bias,
                    only_changed=True,
                )
            return

        vector = sample_vector(sample)
        if vector is None:
            return
        db.put(
            "android_magnetic",
            sample.kind,
            sample.measured_at_ns,
            sample.clock_id,
            sample.source_id,
            bridge.session_id,
            sample.stream_epoch,
            sample.seq,
            *vector,
            *(bias if bias is not None else (None, None, None)),
        )
