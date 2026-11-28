#ifndef BOSCH_I2C_COMMON_H
#define BOSCH_I2C_COMMON_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

int8_t i2c_init_first(int *fd, const uint8_t *addresses, size_t count,
                      int8_t (*configure)(void));
void i2c_close_device(int *fd);
int8_t i2c_read(uint8_t reg_addr, uint8_t *data, uint32_t len, void *intf_ptr);
int8_t i2c_write(uint8_t reg_addr, const uint8_t *data, uint32_t len, void *intf_ptr);
void delay_us(uint32_t period, void *intf_ptr);

#ifdef __cplusplus
}
#endif

#endif
