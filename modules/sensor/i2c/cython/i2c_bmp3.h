#ifndef I2C_BMP3_H
#define I2C_BMP3_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#ifdef USE_BMP3
int8_t i2c_bmp3_init(void);
int8_t i2c_bmp3_read_data(float *value);
void i2c_bmp3_close(void);
#else
static inline int8_t i2c_bmp3_init(void) { return -1; }
static inline int8_t i2c_bmp3_read_data(float *value) {
    (void)value;
    return -1;
}
static inline void i2c_bmp3_close(void) {}
#endif

#ifdef __cplusplus
}
#endif

#endif
