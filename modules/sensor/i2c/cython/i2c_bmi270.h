#ifndef I2C_BMI270_H
#define I2C_BMI270_H

#include <stdbool.h>
#include <stdint.h>
#include "gyro_window.h"

#ifdef __cplusplus
extern "C" {
#endif

#define BMI270_FIFO_MAX_FRAMES 64U

struct bmi270_fifo_sample {
    uint64_t timestamp_us;
    float acceleration[3];
    float angular_velocity[3];
};

struct bmi270_fifo_samples {
    uint16_t count;
    struct bmi270_fifo_sample samples[BMI270_FIFO_MAX_FRAMES];
};

/* 1: valid interval, 0: no complete interval, -1: discontinuity or I/O error. */
#ifdef USE_BMI270
int8_t i2c_bmi270_init(void);
int8_t i2c_bmi270_read_interval(struct gyro_interval *sample, struct bmi270_fifo_samples *samples);
int8_t i2c_bmi270_read_gyro_diagnostics(float *temperature, int16_t offsets[3]);
void i2c_bmi270_close(void);
#else
static inline int8_t i2c_bmi270_init(void) { return -1; }
static inline int8_t i2c_bmi270_read_interval(struct gyro_interval *sample, struct bmi270_fifo_samples *samples) {
    (void)sample;
    (void)samples;
    return -1;
}
static inline int8_t i2c_bmi270_read_gyro_diagnostics(float *temperature, int16_t offsets[3]) {
    (void)temperature;
    (void)offsets;
    return -1;
}
static inline void i2c_bmi270_close(void) {}
#endif

#ifdef __cplusplus
}
#endif

#endif
