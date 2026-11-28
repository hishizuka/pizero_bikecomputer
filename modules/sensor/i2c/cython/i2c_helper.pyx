# cython: language_level=3

from libc.math cimport NAN
from libc.stdint cimport int8_t, int16_t, uint8_t, uint16_t, uint32_t, uint64_t


ctypedef int8_t (*SampleReader)(float*) noexcept nogil

cdef extern from "gyro_window.h":
  cdef struct gyro_interval:
    float acceleration[3]
    float angular_velocity[3]
    uint64_t end_us
    uint32_t dt_us
    bint continuous

cdef extern from "i2c_bmm150.h":
  int8_t i2c_bmm150_init()
  int8_t i2c_bmm150_read_mag(float* mag) noexcept nogil
  void i2c_bmm150_close()

cdef extern from "i2c_bmm350.h":
  int8_t i2c_bmm350_init()
  int8_t i2c_bmm350_read_mag(float* mag) noexcept nogil
  void i2c_bmm350_close()

cdef extern from "i2c_bmi270.h":
  enum:
    BMI270_FIFO_MAX_FRAMES
  cdef struct bmi270_fifo_sample:
    uint64_t timestamp_us
    float acceleration[3]
    float angular_velocity[3]
  cdef struct bmi270_fifo_samples:
    uint16_t count
    bmi270_fifo_sample samples[BMI270_FIFO_MAX_FRAMES]
  int8_t i2c_bmi270_init()
  int8_t i2c_bmi270_read_interval(gyro_interval* sample,
                                bmi270_fifo_samples* samples) noexcept nogil
  int8_t i2c_bmi270_read_gyro_diagnostics(float* temperature, int16_t* offsets) noexcept nogil
  void i2c_bmi270_close()

cdef extern from "i2c_bmp5.h":
  int8_t i2c_bmp5_init()
  int8_t i2c_bmp5_read_data(float* value) noexcept nogil
  void i2c_bmp5_close()

cdef extern from "i2c_bmp3.h":
  int8_t i2c_bmp3_init()
  int8_t i2c_bmp3_read_data(float* value) noexcept nogil
  void i2c_bmp3_close()


cdef class _Magnetometer:
  cdef SampleReader _reader
  cdef float mag[3]
  cdef public bint status

  cpdef read_mag(self):
    if self.status and self._reader(self.mag) != 0:
      raise OSError("Bosch magnetometer read failed")

  @property
  def magnetic(self):
    self.read_mag()
    return [self.mag[0], self.mag[1], self.mag[2]]


cdef class BMM150_C(_Magnetometer):

  def __cinit__(self, int bus):
    self._reader = i2c_bmm150_read_mag
    self.status = i2c_bmm150_init() == 0

  def __dealloc__(self):
    i2c_bmm150_close()


cdef class BMM350_C(_Magnetometer):

  def __cinit__(self, int bus):
    self._reader = i2c_bmm350_read_mag
    self.status = i2c_bmm350_init() == 0

  def __dealloc__(self):
    i2c_bmm350_close()


cdef class BMI270_C:
  cdef float acc[3]
  cdef float gyro[3]
  cdef public bint status

  def __cinit__(self, int bus):
    self.status = i2c_bmi270_init() == 0

  def __dealloc__(self):
    i2c_bmi270_close()

  cpdef read_gyro_interval(self, samples=None):
    cdef gyro_interval sample
    cdef bmi270_fifo_samples frames
    cdef bmi270_fifo_samples* capture = NULL
    cdef bmi270_fifo_sample* frame
    if samples is not None:
      capture = &frames
    cdef int8_t result
    if not self.status:
      return None
    with nogil:
      result = i2c_bmi270_read_interval(&sample, capture)
    if result < 0:
      raise OSError("BMI270 FIFO interval is invalid")
    if capture != NULL:
      for i in range(frames.count):
        frame = &frames.samples[i]
        samples.append((frame.timestamp_us, tuple(frame.acceleration),
                        tuple(frame.angular_velocity)))
    if result == 0:
      return None
    self.acc = sample.acceleration
    self.gyro = sample.angular_velocity
    return (tuple(self.acc), tuple(self.gyro), sample.dt_us, sample.end_us,
            bool(sample.continuous))

  def read_gyro_diagnostics(self):
    cdef float temperature
    cdef int16_t offsets[3]
    cdef int8_t result
    with nogil:
      result = i2c_bmi270_read_gyro_diagnostics(&temperature, offsets)
    if result != 0:
      raise OSError("BMI270 gyro diagnostics read failed")
    return temperature, tuple(offsets)

  @property
  def acceleration(self):
    self.read_gyro_interval()
    return [self.acc[0], self.acc[1], self.acc[2]]

  @property
  def gyro(self):
    return [self.gyro[0], self.gyro[1], self.gyro[2]]


cdef class _Barometer:
  cdef SampleReader _reader
  cdef float value[2]
  cdef public bint status

  cpdef read_value(self):
    if self.status and self._reader(self.value) != 0:
      raise OSError("Bosch barometer read failed")

  @property
  def temperature(self):
    return self.value[1]


cdef class BMP5_C(_Barometer):

  def __cinit__(self, int bus):
    self._reader = i2c_bmp5_read_data
    self.status = i2c_bmp5_init() == 0

  def __dealloc__(self):
    i2c_bmp5_close()

  @property
  def pressure(self):
    self.read_value()
    return self.value[0]


cdef class BMP3_C(_Barometer):

  def __cinit__(self, int bus):
    self._reader = i2c_bmp3_read_data
    self.status = i2c_bmp3_init() == 0

  def __dealloc__(self):
    i2c_bmp3_close()

  def read(self):
    self.read_value()

  @property
  def pressure(self):
    return self.value[0]
