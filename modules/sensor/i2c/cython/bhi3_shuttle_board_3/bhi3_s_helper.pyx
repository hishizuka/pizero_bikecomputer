# cython: language_level=3

import logging
import time


from libc.math cimport NAN, isfinite
from libc.stdint cimport int8_t, uint16_t, uint32_t, uint64_t

cdef extern from "../gyro_window.h":
  cdef struct gyro_interval:
    float acceleration[3]
    float angular_velocity[3]
    uint64_t end_us
    uint32_t dt_us
    bint continuous

cdef extern from "bhi3_s.h":
  enum:
    BHI3_DEFAULT_FIFO_LATENCY_MS
    BHI3_DIAGNOSTIC_CAPACITY
    BHI3_DIAGNOSTIC_BSX
    BHI3_DIAGNOSTIC_ACCURACY_UNKNOWN
    BHI3_RECOVERY_EVENT_CAPACITY
    BHI3_RECOVERY_MAX_ATTEMPTS
  cdef struct bhi3_s_recovery_event:
    uint64_t monotonic_ns
    uint64_t duration_ns
    uint32_t attempt
    unsigned char kind
    unsigned char reason
    int8_t error
  cdef struct bhi3_s_debug_counts:
    uint64_t bias_callbacks
    uint64_t bias_max_callback_gap_ns
    uint64_t bias_valid
    uint64_t bias_timestamped
    uint64_t bias_queued
    uint64_t bias_taken
    uint64_t clock_errors
    uint64_t clock_rejected
    uint64_t dropped
  cdef struct bhi3_s_diagnostic:
    uint64_t timestamp_ns
    float offset[3]
    unsigned char kind
    unsigned char sensor_id
    unsigned char accuracy
  cdef struct bhi3_s_game_rotation:
    uint64_t timestamp_ns
    float quaternion[4]
    float accuracy_rad
  cdef struct bhi3_s_data:
    float acceleration[3]
    uint64_t acc_unix_ns
    float angular_velocity[3]
    uint64_t gyro_unix_ns
    float gyro_bias[3]
    uint64_t gyro_bias_unix_ns
    unsigned char gyro_bias_accuracy
    float magnetic[3]
    uint64_t mag_unix_ns
    uint64_t pressure_unix_ns
    float pressure_raw
    float pressure
    float temperature
    uint64_t temperature_unix_ns
    float humidity
  int8_t bhi3_s_init(uint32_t fifo_latency_ms, const char* gpiochip_path,
                    unsigned int irq_offset)
  void bhi3_s_read_data(bhi3_s_data *data)
  int8_t bhi3_s_read_gyro_interval(gyro_interval *sample) noexcept nogil
  bint bhi3_s_take_game_rotation(bhi3_s_game_rotation* sample) noexcept nogil
  uint16_t bhi3_s_take_diagnostics(bhi3_s_diagnostic* records) noexcept nogil
  uint16_t bhi3_s_take_recovery_events(bhi3_s_recovery_event* events) noexcept nogil
  void bhi3_s_read_debug_counts(bhi3_s_debug_counts* counts) noexcept nogil
  int8_t bhi3_s_read_physical_sensors(uint64_t* mask)
  bint bhi3_s_ready()
  int8_t bhi3_s_last_error()
  bint bhi3_s_is_bhi385()
  void bhi3_s_close() noexcept nogil


cdef class BHI3_S:
  cdef public bhi3_s_data datas
  cdef public bint status
  cdef bint _reported_physical_sensors
  cdef double _last_debug_counts_at

  def __cinit__(self, int bus, uint32_t fifo_latency_ms=BHI3_DEFAULT_FIFO_LATENCY_MS,
                interrupt_gpio=None):
    cdef bytes path
    cdef const char* gpiochip_path = NULL
    cdef unsigned int irq_offset = 0
    if interrupt_gpio is not None:
      path = interrupt_gpio[0].encode()
      gpiochip_path = path
      irq_offset = interrupt_gpio[1]
    self.status = bhi3_s_init(fifo_latency_ms, gpiochip_path, irq_offset) == 0

  def __dealloc__(self):
    self.close()

  cpdef bint read_data(self):
    cdef uint64_t mask
    if not self.status:
      return 0
    bhi3_s_read_data(&self.datas)
    if not bhi3_s_ready():
      return 0
    if not self._reported_physical_sensors:
      self._reported_physical_sensors = True
      logger = logging.getLogger("pizero_bikecomputer")
      if bhi3_s_read_physical_sensors(&mask) == 0:
        sensors = [sensor_id for sensor_id in range(64) if mask & (<uint64_t>1 << sensor_id)]
        logger.info("[BHI3] Physical Sensors Present (0x0120): %s (7: Temperature Gyroscope, 17: Temperature)",
                    sensors)
      else:
        logger.warning("[BHI3] Physical Sensors Present (0x0120) read failed")
    return 1

  cpdef read_gyro_interval(self):
    cdef gyro_interval sample
    cdef int8_t result
    if not self.status:
      return None
    with nogil:
      result = bhi3_s_read_gyro_interval(&sample)
    if result < 0:
      raise OSError("BHI3 gyro interval is invalid")
    if result == 0:
      return None
    return (tuple(sample.acceleration), tuple(sample.angular_velocity), sample.dt_us,
            sample.end_us, bool(sample.continuous))

  @property
  def temperature_sample(self):
    if not self.read_data():
      return None, 0
    return self.datas.temperature, self.datas.temperature_unix_ns

  @property
  def gyro_bias_sample(self):
    self.read_data()
    accuracy = self.datas.gyro_bias_accuracy
    return (tuple(self.datas.gyro_bias), self.datas.gyro_bias_unix_ns,
            accuracy if accuracy != BHI3_DIAGNOSTIC_ACCURACY_UNKNOWN else None)

  def take_game_rotation(self):
    cdef bhi3_s_game_rotation sample
    cdef bint available
    if not self.status:
      return None
    with nogil:
      available = bhi3_s_take_game_rotation(&sample)
    if available:
      return (sample.timestamp_ns, tuple(sample.quaternion),
              sample.accuracy_rad if isfinite(sample.accuracy_rad) else None)
    return None

  def take_diagnostics(self):
    cdef bhi3_s_diagnostic records[BHI3_DIAGNOSTIC_CAPACITY]
    cdef uint16_t count, index
    cdef bhi3_s_diagnostic* record
    result = []
    self._log_debug_counts()
    if not self.status:
      return result
    with nogil:
      count = bhi3_s_take_diagnostics(records)
    for index in range(count):
      record = &records[index]
      accuracy = record.accuracy if record.accuracy != BHI3_DIAGNOSTIC_ACCURACY_UNKNOWN else None
      kind = "bhi3_bsx" if record.kind == BHI3_DIAGNOSTIC_BSX else "bhi3_accuracy"
      result.append((record.timestamp_ns, kind, int(record.sensor_id), accuracy, tuple(record.offset)))
    return result

  def take_recovery_events(self):
    """Host monotonic events remain usable when the sensor clock has stopped."""
    cdef bhi3_s_recovery_event events[BHI3_RECOVERY_EVENT_CAPACITY]
    cdef uint16_t count, index
    cdef bhi3_s_recovery_event* event
    kinds = (None, "bhi3_reset", "bhi3_recovery_started", "bhi3_recovered",
             "bhi3_recovery_failed", "bhi3_recovery_exhausted")
    reasons = (None, "reset", "clock_errors", "fifo_error", "stream_timeout")
    result = []
    with nogil:
      count = bhi3_s_take_recovery_events(events)
    logger = logging.getLogger("pizero_bikecomputer")
    for index in range(count):
      event = &events[index]
      kind = kinds[event.kind]
      details = dict(attempt=event.attempt, limit=BHI3_RECOVERY_MAX_ATTEMPTS,
                     reason=reasons[event.reason], error=event.error,
                     duration_s=event.duration_ns / 1e9)
      logger.warning("[BHI3] %s at monotonic=%.6f: %s",
                     kind, event.monotonic_ns / 1e9, details)
      result.append((event.monotonic_ns / 1e9, kind, details))
    return result

  cdef void _log_debug_counts(self):
    cdef bhi3_s_debug_counts counts
    logger = logging.getLogger("pizero_bikecomputer")
    if not self.status or not logger.isEnabledFor(logging.DEBUG):
      return
    now = time.monotonic()
    if now - self._last_debug_counts_at < 10.0:
      return
    self._last_debug_counts_at = now
    with nogil:
      bhi3_s_read_debug_counts(&counts)
    logger.debug(
      "[BHI3] ID14 totals: callbacks=%d valid=%d timestamped=%d queued=%d taken=%d "
      "clock_errors=%d clock_rejected=%d dropped=%d max_callback_gap_s=%.6f",
      counts.bias_callbacks, counts.bias_valid, counts.bias_timestamped,
      counts.bias_queued, counts.bias_taken, counts.clock_errors,
      counts.clock_rejected, counts.dropped, counts.bias_max_callback_gap_ns / 1e9)


  @property
  def motion_samples(self):
    if not self.read_data():
      return (None, 0), (None, 0)
    return self._motion_samples()

  cdef _motion_samples(self):
    return (
      (tuple(self.datas.acceleration), self.datas.acc_unix_ns),
      (tuple(self.datas.magnetic), self.datas.mag_unix_ns),
    )

  @property
  def calibration_samples(self):
    if not self.read_data():
      return None
    return (*self._motion_samples(),
      (tuple(self.datas.angular_velocity), self.datas.gyro_unix_ns),
      ((self.datas.pressure_raw, None, None), self.datas.pressure_unix_ns),
    )

  @property
  def pressure(self):
    self.read_data()
    return self.datas.pressure

  @property
  def pressure_raw(self):
    self.read_data()
    return self.datas.pressure_raw

  @property
  def temperature(self):
    self.read_data()
    return self.datas.temperature

  @property
  def humidity(self):
    self.read_data()
    if self.status and isfinite(self.datas.humidity):
      return int(self.datas.humidity)
    return NAN

  @property
  def ready(self):
    return bhi3_s_ready()

  @property
  def last_error(self):
    return bhi3_s_last_error()

  @property
  def is_bhi385(self):
    return bhi3_s_is_bhi385()

  cpdef close(self):
    """Stop worker thread and mark instance inactive."""
    if self.status:
      self.status = 0
      with nogil:
        bhi3_s_close()
