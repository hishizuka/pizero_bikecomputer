"""Rotation-vector observations and native-frame attitude conversion."""

from dataclasses import dataclass, replace
import math

ROTATION_VECTOR_FRAMES = {
    "rotation_vector": "magnetic_enu",
    "game_rotation_vector": "relative_gravity",
}


@dataclass(frozen=True)
class RotationVectorObservation:
    quaternion_wxyz: tuple[float, float, float, float] = (math.nan,) * 4
    azimuth_deg: float = math.nan
    pitch_deg: float = math.nan
    roll_deg: float = math.nan
    heading_accuracy_deg: float = math.nan
    state: str = "not_implemented"
    reference_frame: str = "unknown"
    measured_at_ns: int | None = None
    seq: int | None = None
    stream_epoch: int | None = None
    source_id: str | None = None
    session_id: str | None = None
    clock_id: str | None = None

    def with_quaternion(self, quaternion, heading_accuracy_rad=math.nan):
        norm = math.sqrt(sum(component * component for component in quaternion))
        if not 0.99 <= norm <= 1.01:
            return replace(self, state="invalid")
        w, x, y, z = (component / norm for component in quaternion)
        # Use the same Z-X-Y angle convention as Android's SensorManager.
        r01 = 2 * (x * y - z * w)
        r11 = 1 - 2 * (x * x + z * z)
        r20 = 2 * (x * z - y * w)
        r21 = 2 * (y * z + x * w)
        r22 = 1 - 2 * (x * x + y * y)
        accuracy = math.nan
        if 0 <= heading_accuracy_rad < math.inf:
            accuracy = math.degrees(heading_accuracy_rad)
        return replace(
            self,
            quaternion_wxyz=tuple(quaternion),
            azimuth_deg=(
                math.degrees(math.atan2(r01, r11)) % 360
                if math.hypot(r01, r11) > 1e-6
                else math.nan
            ),
            pitch_deg=math.degrees(math.asin(max(-1.0, min(1.0, -r21)))),
            roll_deg=math.degrees(math.atan2(-r20, r22)),
            heading_accuracy_deg=accuracy,
        )
