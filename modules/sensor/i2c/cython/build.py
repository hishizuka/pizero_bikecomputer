import time

# Prefer a prebuilt extension if present, otherwise build in-place.
try:
    from i2c_helper import BMI270_C, BMM150_C, BMM350_C, BMP3_C, BMP5_C
except Exception:
    import pyximport
    pyximport.install(inplace=True, language_level=3)
    from i2c_helper import BMI270_C, BMM150_C, BMM350_C, BMP3_C, BMP5_C

sensors = (
    (BMM150_C(1), ("magnetic",)),
    (BMM350_C(1), ("magnetic",)),
    (BMI270_C(1), ("acceleration", "gyro")),
    (BMP5_C(1), ("pressure", "temperature")),
    (BMP3_C(1), ("pressure", "temperature")),
)

for sensor, _ in sensors:
    print(f"{type(sensor).__name__}: {sensor.status=}")

try:
    while True:
        for sensor, fields in sensors:
            if not sensor.status:
                continue
            try:
                if isinstance(sensor, BMP3_C):
                    sensor.read()
                readings = [getattr(sensor, field) for field in fields]
                print(type(sensor).__name__, *readings)
            except OSError as error:
                print(f"{type(sensor).__name__}: {error}")
        print()
        time.sleep(1)
except KeyboardInterrupt:
    print()
