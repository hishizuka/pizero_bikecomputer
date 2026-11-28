#ifndef I2C_BMM150_H
#define I2C_BMM150_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#ifdef USE_BMM150
int8_t i2c_bmm150_init(void);
int8_t i2c_bmm150_read_mag(float *mag);
void i2c_bmm150_close(void);
#else
static inline int8_t i2c_bmm150_init(void) { return -1; }
static inline int8_t i2c_bmm150_read_mag(float *mag) {
    (void)mag;
    return -1;
}
static inline void i2c_bmm150_close(void) {}
#endif

#ifdef __cplusplus
}
#endif

#endif
