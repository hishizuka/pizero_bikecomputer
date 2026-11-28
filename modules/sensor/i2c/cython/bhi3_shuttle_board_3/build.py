import time

from _build_target import (
    prepare_target, remove_helper_extensions, remove_stale_helper_extensions, write_target_marker,
)


def format_sample(sample):
    vector, stamp = sample
    return "[" + ", ".join(f"{axis:.3f}" for axis in vector) + "]" if stamp else "unavailable"


def main():
    target = prepare_target()
    remove_stale_helper_extensions()
    try:
        from bhi3_s_helper import BHI3_S
    except ImportError:
        import pyximport

        remove_helper_extensions()
        pyximport.install(inplace=True, language_level=3)
        from bhi3_s_helper import BHI3_S

    sensor = BHI3_S(1)
    try:
        while sensor.status and not sensor.last_error:
            acc, mag = sensor.motion_samples
            try:
                interval = sensor.read_gyro_interval()
            except OSError as error:
                print(error)
                interval = None
            gyro = format_sample((interval[1], interval[3])) if interval else "unavailable"
            print(
                f"acc={format_sample(acc)} gyro={gyro} mag={format_sample(mag)} "
                f"pressure={sensor.pressure:.3f} temperature={sensor.temperature:.2f}"
            )
            if target and sensor.ready:
                write_target_marker(target)
                target = ""
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        sensor.close()


if __name__ == "__main__":
    main()
