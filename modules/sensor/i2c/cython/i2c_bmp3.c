#include "i2c_bmp3.h"

#ifdef USE_BMP3

#include "common.h"
#include "bmp3.h"
static struct bmp3_dev dev;
static int fd = -1;

int8_t i2c_bmp3_read_data(float* value) {
    struct bmp3_data data;
    int8_t rslt = bmp3_get_sensor_data(BMP3_PRESS_TEMP, &data, &dev);
    if (rslt == BMP3_OK) {
        value[0] = data.pressure / 100.0;
        value[1] = data.temperature;
    }
    return rslt;
}

static int8_t configure(void) {
    int8_t rslt;
    struct bmp3_settings settings = { 0 };
    const uint32_t settings_masks[] = {
        BMP3_SEL_PRESS_EN | BMP3_SEL_TEMP_EN,
        BMP3_SEL_PRESS_OS | BMP3_SEL_TEMP_OS,
        BMP3_SEL_ODR,
        BMP3_SEL_IIR_FILTER,
    };

    dev.read = i2c_read;
    dev.write = i2c_write;
    dev.intf = BMP3_I2C_INTF;
    dev.intf_ptr = &fd;
    dev.delay_us = delay_us;

    rslt = bmp3_init(&dev);
    if (rslt != BMP3_OK) {
        return rslt;
    }

    settings.press_en = BMP3_ENABLE;
    settings.temp_en = BMP3_ENABLE;
    settings.odr_filter.press_os = BMP3_OVERSAMPLING_32X;
    settings.odr_filter.temp_os = BMP3_OVERSAMPLING_2X;
    settings.odr_filter.odr = BMP3_ODR_12_5_HZ;
    settings.odr_filter.iir_filter = BMP3_IIR_FILTER_COEFF_15;
    // The SDK's multi-register write includes an extra uninitialized byte.
    for (size_t i = 0; i < sizeof(settings_masks) / sizeof(settings_masks[0]); i++) {
        rslt = bmp3_set_sensor_settings(settings_masks[i], &settings, &dev);
        if (rslt != BMP3_OK) {
            return rslt;
        }
    }

    settings.op_mode = BMP3_MODE_NORMAL;
    return bmp3_set_op_mode(&settings, &dev);
}

int8_t i2c_bmp3_init(void) {
    const uint8_t addresses[] = {
        BMP3_ADDR_I2C_SEC,
        BMP3_ADDR_I2C_PRIM,
    };
    return i2c_init_first(&fd, addresses, sizeof(addresses), configure);
}

void i2c_bmp3_close(void) {
    i2c_close_device(&fd);
}

#endif
