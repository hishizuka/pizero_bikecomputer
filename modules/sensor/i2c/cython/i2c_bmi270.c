#include "i2c_bmi270.h"

#ifdef USE_BMI270

#include "common.h"
#include "bmi270.h"

#include <math.h>
#include <stdbool.h>

#define BMI270_I2C_ADDR_PRIMARY 0x68
#define BMI270_I2C_ADDR_SECONDARY 0x69

#define FIFO_FRAME_BYTES 13U
#define FIFO_READ_MARGIN 48U
#define SENSOR_TICK_MASK UINT32_C(0xffffff)
#define SENSOR_TICKS_PER_SAMPLE 512U
#define SENSOR_SAMPLE_US (SENSOR_TICKS_PER_SAMPLE * 625U / 16U)
#define BMI270_ERROR_REG 0x02U
#define BMI270_TEMPERATURE_REG 0x22U
#define FIFO_GYRO_SATURATION_TAG 0x0300U

static struct bmi2_dev dev;
static int fd = -1;
static const float acc_scale = 2.0f / 32768.0f;
static const float gyro_scale = (2000.0f / 32768.0f) * (3.14159265358979323846f / 180.0f);
static bool have_previous_tick;
static uint32_t previous_tick;
static uint64_t sensor_end_us;
static struct gyro_window gyro_window;

int8_t i2c_bmi270_read_gyro_diagnostics(float *temperature, int16_t offsets[3])
{
    uint8_t raw[2];
    struct bmi2_sens_axes_data xyz;
    if (fd < 0 ||
        bmi2_get_regs(BMI270_TEMPERATURE_REG, raw, sizeof(raw), &dev) != BMI2_OK ||
        bmi2_read_gyro_offset_comp_axes(&xyz, &dev) != BMI2_OK)
        return -1;
    const int16_t raw_temperature = (int16_t)((uint16_t)raw[0] | (uint16_t)raw[1] << 8);
    *temperature = raw_temperature == INT16_MIN ? NAN : 23.0f + raw_temperature / 512.0f;
    offsets[0] = xyz.x;
    offsets[1] = xyz.y;
    offsets[2] = xyz.z;
    return BMI2_OK;
}

static int8_t discard_fifo(void)
{
    have_previous_tick = false;
    gyro_window = (struct gyro_window){0};
    bmi2_set_command_register(BMI2_FIFO_FLUSH_CMD, &dev);
    return -1;
}

int8_t i2c_bmi270_read_interval(struct gyro_interval *sample, struct bmi270_fifo_samples *samples)
{
    uint8_t raw[BMI270_FIFO_MAX_FRAMES * FIFO_FRAME_BYTES + FIFO_READ_MARGIN];
    struct bmi2_fifo_frame fifo = {0};
    uint16_t length = 0, used = 0, count = 0;
    uint32_t last_tick = 0;
    bool timed = false;

    if (samples)
        samples->count = 0;
    if (fd < 0)
        return -1;
    if (bmi2_get_fifo_length(&length, &dev) != BMI2_OK)
        return discard_fifo();
    if (length == 0)
        return 0;

    for (unsigned burst = 0; burst < 8 && !timed; burst++) {
        if (used + FIFO_READ_MARGIN > sizeof(raw) ||
            length > sizeof(raw) - used - FIFO_READ_MARGIN)
            return discard_fifo();

        fifo.data = raw + used;
        fifo.length = length + FIFO_READ_MARGIN;
        uint8_t errors = 0, saturation = 0;
        if (bmi2_read_fifo_data(&fifo, &dev) != BMI2_OK ||
            bmi2_get_regs(BMI270_ERROR_REG, &errors, 1, &dev) != BMI2_OK ||
            bmi2_get_saturation_status(&saturation, &dev) != BMI2_OK ||
            (errors & BMI2_FIFO_ERR_MASK) || (saturation & 0x38U))
            return discard_fifo();

        uint16_t limit = used + fifo.length;
        while (used < limit) {
            uint8_t tag = raw[used];
            uint8_t header = tag & BMI2_FIFO_TAG_INTR_MASK;
            uint16_t payload = used + 1U;
            uint16_t size;
            switch (header) {
                case BMI2_FIFO_HEADER_GYR_ACC_FRM: size = 12; break;
                case BMI2_FIFO_HEADER_SENS_TIME_FRM: size = 3; break;
                case BMI2_FIFO_HEADER_INPUT_CFG_FRM: size = 4; break;
                default: return discard_fifo();
            }

            /* A partial frame is presented again at the start of the next read. */
            if (payload + size > limit)
                break;
            used = payload + size;

            if (header == BMI2_FIFO_HEADER_GYR_ACC_FRM) {
                if (++count > BMI270_FIFO_MAX_FRAMES || (tag & 1U))
                    return discard_fifo();
            } else if (header == BMI2_FIFO_HEADER_SENS_TIME_FRM) {
                uint32_t ticks = raw[payload] | ((uint32_t)raw[payload + 1] << 8) |
                                 ((uint32_t)raw[payload + 2] << 16);
                /* The time frame describes the read, so align it to the 50 Hz grid. */
                last_tick = ticks & ~(SENSOR_TICKS_PER_SAMPLE - 1U);
                timed = true;
                break;
            } else if (raw[payload] != 0U) {
                return discard_fifo();
            }
        }

        if (!timed && bmi2_get_fifo_length(&length, &dev) != BMI2_OK)
            return discard_fifo();
    }

    if (!timed)
        return discard_fifo();
    if (!count)
        return 0;
    if (have_previous_tick &&
        ((last_tick - previous_tick) & SENSOR_TICK_MASK) != count * SENSOR_TICKS_PER_SAMPLE)
        return discard_fifo();

    struct bmi2_sens_axes_data accel[BMI270_FIFO_MAX_FRAMES], rates[BMI270_FIFO_MAX_FRAMES];
    uint16_t nacc = BMI270_FIFO_MAX_FRAMES, ngyro = BMI270_FIFO_MAX_FRAMES;
    fifo.data = raw;
    fifo.length = used;
    if (bmi2_extract_accel(accel, &nacc, &fifo, &dev) < 0 ||
        bmi2_extract_gyro(rates, &ngyro, &fifo, &dev) < 0 ||
        nacc != count || ngyro != count)
        return discard_fifo();

    // Keep the sample clock monotonic across the 24-bit sensor tick rollover.
    sensor_end_us = have_previous_tick
        ? sensor_end_us + count * SENSOR_SAMPLE_US
        : ((uint64_t)last_tick + SENSOR_TICK_MASK + 1U) * 625U / 16U;
    for (uint16_t i = 0; i < count; i++) {
        int16_t rate[] = {rates[i].x, rates[i].y, rates[i].z};
        float acceleration[] = {
            accel[i].x * acc_scale, accel[i].y * acc_scale, accel[i].z * acc_scale,
        };
        float velocity[3];
        for (unsigned axis = 0; axis < 3; axis++) {
            if (rate[axis] >= 32760 || rate[axis] <= -32760)
                return discard_fifo();
            velocity[axis] = rate[axis] * gyro_scale;
        }
        uint64_t timestamp_us = sensor_end_us - (count - 1U - i) * SENSOR_SAMPLE_US;
        gyro_window_push(&gyro_window, timestamp_us, acceleration, velocity);
        if (samples) {
            struct bmi270_fifo_sample *frame = &samples->samples[i];
            frame->timestamp_us = timestamp_us;
            for (unsigned axis = 0; axis < 3; axis++) {
                frame->acceleration[axis] = acceleration[axis];
                frame->angular_velocity[axis] = velocity[axis];
            }
        }
    }
    have_previous_tick = true;
    previous_tick = last_tick;
    if (samples)
        samples->count = count;
    return gyro_window_take(&gyro_window, sample);
}

static int8_t configure(void)
{
    dev = (struct bmi2_dev){
        .intf_ptr = &fd, .intf = BMI2_I2C_INTF, .read = i2c_read, .write = i2c_write,
        .delay_us = delay_us, .read_write_len = 128,
    };

    struct bmi2_sens_config config[] = {{.type = BMI2_ACCEL}, {.type = BMI2_GYRO}};
    const uint8_t sensors[] = {BMI2_ACCEL, BMI2_GYRO, BMI2_TEMP};
    if (bmi270_init(&dev) != BMI2_OK || bmi2_get_sensor_config(config, 2, &dev) != BMI2_OK)
        return -1;

    config[0].cfg.acc.odr = BMI2_ACC_ODR_50HZ;
    config[0].cfg.acc.range = BMI2_ACC_RANGE_2G;
    config[0].cfg.acc.bwp = BMI2_ACC_NORMAL_AVG4;
    config[0].cfg.acc.filter_perf = BMI2_PERF_OPT_MODE;
    config[1].cfg.gyr.odr = BMI2_GYR_ODR_50HZ;
    config[1].cfg.gyr.range = BMI2_GYR_RANGE_2000;
    config[1].cfg.gyr.ois_range = BMI2_GYR_OIS_2000;
    config[1].cfg.gyr.bwp = BMI2_GYR_NORMAL_MODE;
    config[1].cfg.gyr.noise_perf = BMI2_POWER_OPT_MODE;
    config[1].cfg.gyr.filter_perf = BMI2_PERF_OPT_MODE;
    if (bmi2_set_sensor_config(config, 2, &dev) != BMI2_OK ||
        bmi2_sensor_enable(sensors, sizeof(sensors), &dev) != BMI2_OK)
        return -1;

    /* Collect only filtered accel/gyro output, at the original 50 Hz. */
    delay_us(100000, NULL);
    uint8_t fifo_downs = 0x88;
    if (bmi2_set_adv_power_save(BMI2_DISABLE, &dev) != BMI2_OK ||
        bmi2_set_regs(BMI2_FIFO_DOWNS_ADDR, &fifo_downs, 1, &dev) != BMI2_OK ||
        bmi2_set_fifo_config(BMI2_FIFO_HEADER_EN | BMI2_FIFO_TIME_EN | BMI2_FIFO_STOP_ON_FULL |
                            BMI2_FIFO_ACC_EN | BMI2_FIFO_GYR_EN | FIFO_GYRO_SATURATION_TAG,
                            BMI2_ENABLE, &dev) != BMI2_OK ||
        bmi2_set_command_register(BMI2_FIFO_FLUSH_CMD, &dev) != BMI2_OK)
        return -1;

    have_previous_tick = false;
    gyro_window = (struct gyro_window){0};
    return 0;
}

int8_t i2c_bmi270_init(void)
{
    const uint8_t addresses[] = {BMI270_I2C_ADDR_PRIMARY, BMI270_I2C_ADDR_SECONDARY};
    return i2c_init_first(&fd, addresses, sizeof(addresses), configure);
}

void i2c_bmi270_close(void)
{
    i2c_close_device(&fd);
}

#endif
