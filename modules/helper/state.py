import os
import pickle
import tempfile
from datetime import datetime, timezone
from threading import Lock

WHEEL_CIRCUMFERENCE_AUTO_STATUS = "wheel_circumference_auto_status"
RIDING_ROLL_AUTO_STATUS = "riding_roll_auto_status"

# store temporary values. unreadable and uneditable.
class AppState:
    interval = 20  # [s]

    pickle_file = "state.pickle"

    def __init__(self):
        self._write_lock = Lock()
        self.last_write_time = datetime.now(timezone.utc)
        try:
            with open(self.pickle_file, "rb") as f:
                self.values = pickle.load(f)
        except (
            EOFError,
            OSError,
            pickle.UnpicklingError,
            AttributeError,
            ValueError,
            TypeError,
        ) as error:
            self.values = {}
            if not isinstance(error, FileNotFoundError):
                self._backup_corrupted_state_file()

    def write(self, *, updates=None, remove=()):
        with self._write_lock:
            self._write_locked(updates=updates, remove=remove)

    def _write_locked(self, *, updates=None, remove=()):
        values = self.values.copy()
        if updates is not None:
            values.update(updates)
        for key in remove:
            values.pop(key, None)
        directory = os.path.dirname(self.pickle_file) or "."
        fd, tmp_path = tempfile.mkstemp(
            prefix=".state.",
            suffix=".tmp",
            dir=directory,
        )
        try:
            with os.fdopen(fd, "wb") as f:
                pickle.dump(values, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.pickle_file)
            if updates is not None:
                self.values.update(updates)
            for key in remove:
                self.values.pop(key, None)
            if updates is not None or remove:
                self.last_write_time = datetime.now(timezone.utc)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def _backup_corrupted_state_file(self):
        if not os.path.exists(self.pickle_file):
            return

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_path = f"{self.pickle_file}.corrupt-{timestamp}"
        suffix = 1
        while os.path.exists(backup_path):
            backup_path = f"{self.pickle_file}.corrupt-{timestamp}-{suffix}"
            suffix += 1

        try:
            os.replace(self.pickle_file, backup_path)
        except OSError:
            return

    def set_value(self, key, value, force_apply=False):
        with self._write_lock:
            self.values[key] = value

            now = datetime.now(timezone.utc)

            if (
                not force_apply
                and (now - self.last_write_time).total_seconds() < self.interval
            ):
                return

            self._write_locked()
            self.last_write_time = now

    def get_value(self, key, default_value):
        return self.values.get(key, default_value)

    # stored variables:
    #  G_MANUAL_STATUS
    #  mag_min, mag_max, sealevel_pa, sealevel_temp, magnetic_heading_correction
    #  pos_lon, pos_lat, wind_accumulated_values
    #  ant+_sc_values, ant+_spd_values, ant+_power_values_16, ant+_power_values_17, ant+_power_values_18

    # reset
    def reset(self):
        with self._write_lock:
            self.values.pop(WHEEL_CIRCUMFERENCE_AUTO_STATUS, None)
            for key in list(self.values):
                if key == "magnetic_heading_correction" or key.startswith(
                    ("G_MANUAL_STATUS", "sealevel_", "ant+_", "wind_", "gyro_stationary_bias_")
                ):
                    self.values.pop(key, None)
            self._write_locked()

    # quit (power_off)
    def delete(self):
        with self._write_lock:
            for key in list(self.values):
                if key.startswith("ant+_"):
                    self.values.pop(key, None)
            self._write_locked()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--delete")
    parser.add_argument("-r", "--reset", action="store_true", default=False)
    args = parser.parse_args()

    s = AppState()

    if args.delete:
        del_key = args.delete
    else:
        del_key = None
    if args.reset:
        s.reset()
    elif del_key is not None and del_key in s.values:
        print(f"delete {del_key}")
        del s.values[del_key]
        s.write()

    print(s.values)
