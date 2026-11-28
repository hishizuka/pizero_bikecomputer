#include "i2c_bmm350.h"


#ifdef USE_BMM350

#include "common.h"
#include "bmm350.h"
static struct bmm350_dev dev;
static int fd = -1;

int8_t i2c_bmm350_read_mag(float* mag) {
    struct bmm350_mag_temp_data mag_temp_data;
    int8_t rslt = bmm350_get_compensated_mag_xyz_temp_data(&mag_temp_data, &dev);
    if (rslt == BMM350_OK) {
        mag[0] = mag_temp_data.x;
        mag[1] = mag_temp_data.y;
        mag[2] = mag_temp_data.z;
    }
    return rslt;
}

static int8_t configure(void) {
    int8_t rslt;
    uint8_t chip_id;

    dev.intf_ptr = &fd;
    dev.read = i2c_read;
    dev.write = i2c_write;
    dev.delay_us = delay_us;

    // Check the chip ID before the SDK sends a soft reset.
    rslt = bmm350_get_regs(BMM350_REG_CHIP_ID, &chip_id, 1, &dev);
    if (rslt != BMM350_OK) return rslt;
    if (chip_id != BMM350_CHIP_ID) return BMM350_E_DEV_NOT_FOUND;

    rslt = bmm350_init(&dev);
    if (rslt != BMM350_OK) return rslt;

    rslt = bmm350_set_odr_performance(BMM350_DATA_RATE_25HZ, BMM350_AVERAGING_8, &dev);
    if (rslt != BMM350_OK) return rslt;

    rslt = bmm350_enable_axes(BMM350_X_EN, BMM350_Y_EN, BMM350_Z_EN, &dev);
    if (rslt != BMM350_OK) return rslt;
    return bmm350_set_powermode(BMM350_NORMAL_MODE, &dev);
}

int8_t i2c_bmm350_init(void) {
    const uint8_t addresses[] = {
        BMM350_I2C_ADSEL_SET_LOW,
        BMM350_I2C_ADSEL_SET_HIGH,
    };
    return i2c_init_first(&fd, addresses, sizeof(addresses), configure);
}

void i2c_bmm350_close(void) {
    i2c_close_device(&fd);
}

#endif
