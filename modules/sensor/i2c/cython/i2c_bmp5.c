#include "i2c_bmp5.h"


#ifdef USE_BMP5

#include "common.h"
#include "bmp5.h"

#define BMP5_I2C_ADDR_PRIMARY 0x46
#define BMP5_I2C_ADDR_SECONDARY 0x47
static struct bmp5_dev dev;
static struct bmp5_osr_odr_press_config osr_odr_press_cfg = { 0 };
static int fd = -1;

int8_t i2c_bmp5_read_data(float* value) {
    struct bmp5_sensor_data sensor_data;
    int8_t rslt = bmp5_get_sensor_data(&sensor_data, &osr_odr_press_cfg, &dev);
    if (rslt == BMP5_OK) {
        value[0] = sensor_data.pressure/100;
        value[1] = sensor_data.temperature;
    }
    return rslt;
}

static int8_t configure(void) {
    int8_t rslt;
    struct bmp5_iir_config set_iir_cfg = { 0 };

    dev.intf_ptr = &fd;
    dev.read = i2c_read;
    dev.write = i2c_write;
    dev.delay_us = delay_us;
    dev.intf = BMP5_I2C_INTF;

    rslt = bmp5_soft_reset(&dev);
    if (rslt != BMP5_OK) {
        return rslt;
    }

    rslt = bmp5_init(&dev);
    if (rslt != BMP5_OK) {
        return rslt;
    }

    rslt = bmp5_set_power_mode(BMP5_POWERMODE_STANDBY, &dev);
    if (rslt != BMP5_OK) return rslt;

    osr_odr_press_cfg.odr = BMP5_ODR_45_HZ;
    osr_odr_press_cfg.press_en = BMP5_ENABLE;
    osr_odr_press_cfg.osr_t = BMP5_OVERSAMPLING_2X;
    osr_odr_press_cfg.osr_p = BMP5_OVERSAMPLING_32X;

    rslt = bmp5_set_osr_odr_press_config(&osr_odr_press_cfg, &dev);
    if (rslt != BMP5_OK) return rslt;

    set_iir_cfg.set_iir_t = BMP5_IIR_FILTER_COEFF_1;
    set_iir_cfg.set_iir_p = BMP5_IIR_FILTER_COEFF_63;
    set_iir_cfg.shdw_set_iir_t = BMP5_ENABLE;
    set_iir_cfg.shdw_set_iir_p = BMP5_ENABLE;

    rslt = bmp5_set_iir_config(&set_iir_cfg, &dev);
    if (rslt != BMP5_OK) return rslt;

    rslt = bmp5_set_power_mode(BMP5_POWERMODE_NORMAL, &dev);
    if (rslt == BMP5_OK) {
        float warmup_value[2];

        dev.delay_us(100000, dev.intf_ptr);
        i2c_bmp5_read_data(&warmup_value[0]);
    }

    return rslt;
}

int8_t i2c_bmp5_init(void) {
    const uint8_t addresses[] = {
        BMP5_I2C_ADDR_PRIMARY,
        BMP5_I2C_ADDR_SECONDARY,
    };
    return i2c_init_first(&fd, addresses, sizeof(addresses), configure);
}

void i2c_bmp5_close(void) {
    i2c_close_device(&fd);
}

#endif
