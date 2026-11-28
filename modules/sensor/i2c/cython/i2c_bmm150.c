#include "i2c_bmm150.h"


#ifdef USE_BMM150

#include "common.h"
#include "bmm150.h"

#define BMM150_I2C_ADDR_PRIMARY 0x10
#define BMM150_I2C_ADDR_SECONDARY_1 0x11
#define BMM150_I2C_ADDR_SECONDARY_2 0x12
#define BMM150_I2C_ADDR_SECONDARY_3 0x13
static struct bmm150_dev dev;
static int fd = -1;

int8_t i2c_bmm150_read_mag(float* mag) {
    struct bmm150_mag_data mag_data;
    int8_t rslt = bmm150_read_mag_data(&mag_data, &dev);
    if (rslt == BMM150_OK) {
        mag[0] = mag_data.x;
        mag[1] = mag_data.y;
        mag[2] = mag_data.z;
    }
    return rslt;
}

static int8_t configure(void) {
    int8_t rslt;
    struct bmm150_settings settings = { 0 };

    dev.intf_ptr = &fd;
    dev.read = i2c_read;
    dev.write = i2c_write;
    dev.delay_us = delay_us;
    dev.intf = BMM150_I2C_INTF;

    rslt = bmm150_init(&dev);
    if (rslt != BMM150_OK) {
        return rslt;
    }

    settings.pwr_mode = BMM150_POWERMODE_NORMAL;
    rslt = bmm150_set_op_mode(&settings, &dev);
    if (rslt != BMM150_OK) {
        return rslt;
    }

    settings.preset_mode = BMM150_PRESETMODE_LOWPOWER;
    rslt = bmm150_set_presetmode(&settings, &dev);
    if (rslt != BMM150_OK) {
        return rslt;
    }

    float warmup_mag[3];
    dev.delay_us(100000, dev.intf_ptr);
    i2c_bmm150_read_mag(warmup_mag);
    return BMM150_OK;
}

int8_t i2c_bmm150_init(void) {
    const uint8_t addresses[] = {
        BMM150_I2C_ADDR_PRIMARY,
        BMM150_I2C_ADDR_SECONDARY_1,
        BMM150_I2C_ADDR_SECONDARY_2,
        BMM150_I2C_ADDR_SECONDARY_3,
    };
    return i2c_init_first(&fd, addresses, sizeof(addresses), configure);
}

void i2c_bmm150_close(void) {
    i2c_close_device(&fd);
}

#endif
