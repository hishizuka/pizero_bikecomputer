#ifndef I2C_BMM350_H
#define I2C_BMM350_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#ifdef USE_BMM350
int8_t i2c_bmm350_init(void);
int8_t i2c_bmm350_read_mag(float *mag);
void i2c_bmm350_close(void);
#else
static inline int8_t i2c_bmm350_init(void) { return -1; }
static inline int8_t i2c_bmm350_read_mag(float *mag) {
    (void)mag;
    return -1;
}
static inline void i2c_bmm350_close(void) {}
#endif

#ifdef __cplusplus
}
#endif

#endif
