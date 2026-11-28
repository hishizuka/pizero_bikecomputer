#include "bhi3_s.h"

#ifdef USE_BHI3_S

#ifdef USE_BHI385
#define BHI3_FIRMWARE "bhi385/Bosch_Shuttle3_BHI385_BMM350_BMP58X_BME688_bsxsam_ndof.fw.h"
#include BHI3_FIRMWARE
#else
#define BHI3_FIRMWARE "bhi360/Bosch_Shuttle3_BHI360_BMM350_BMP58X_BME688_bsxsam_ndof.fw.h"
#include BHI3_FIRMWARE
#endif

#include <limits.h>
#include <math.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define WORK_BUFFER_SIZE 2048
#define BHI3_MAX_FIFO_LATENCY_MS 500U
#define BHI3_FIFO_DRAIN_LIMIT 8U
#define BHI3_STARTUP_FIFO_DELAY_US 500000U
#define BHI3_TIMESTAMP_TICK_NS UINT64_C(15625)
#define BHI360_META_EVENT_INTERNAL_STATUS 20U
#define BHI3_MOTION_RATE_HZ 50.0f
#define BHI3_ACCEL_ALIGNMENT_NS UINT64_C(40000000) /* Two periods at 50 Hz. */
#define BHI3_PRESSURE_PRIMARY_RATE_HZ 45.0f
#define BHI3_PRESSURE_FALLBACK_RATE_HZ 40.0f
#define BHI3_PRESSURE_MAX_GAP_NS UINT64_C(60000000) /* Between one and two periods at 25 Hz. */
#define BHI3_GAME_ROTATION_RATE_HZ 5.0f
#define BHI3_MAG_RANGE_UT 2000.0f
#define NS_PER_SEC UINT64_C(1000000000)
#define DEG_TO_RAD 0.01745329251994329577f
#define BHI3_SENSOR_ID_PRESSURE BHI360_SENSOR_ID_PRESSURE
#ifdef USE_BHI385
#define BHI3_TARGET_IS_BHI385 1
#define BHI3_ACC_RANGE_G BHI360_ACCEL_8G
#define BHI3_POLL_FIFO_WITHOUT_INTERRUPT 1
#else
#define BHI3_TARGET_IS_BHI385 0
#define BHI3_ACC_RANGE_G BHI360_ACCEL_16G
#define BHI3_POLL_FIFO_WITHOUT_INTERRUPT 0
#endif

static void parse_acc_data(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_gyro_data(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_mag_data(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_gyro_bias(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_game_rotation(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_temperature(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_pressure(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_humidity(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);
static void parse_meta_event(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref);

static void bhi3_s_log(FILE *stream, const char *level, const char *fmt, va_list args);
static void bhi3_s_log_info(const char *fmt, ...);
static void bhi3_s_log_warning(const char *fmt, ...);
static void bhi3_s_log_error(const char *fmt, ...);
static int8_t upload_firmware(uint8_t boot_stat, struct bhi360_dev *dev);
static int8_t bhi3_s_device_bootstrap(void);
static void bhi3_s_report_api_error(int8_t rslt, struct bhi360_dev *dev);
static void bhi3_s_log_interrupt_ctrl(uint8_t hintr_ctrl);
static void bhi3_s_mark_error(int8_t rslt);
static bool bhi3_s_should_continue(void);
static void bhi3_s_reset_local_data(void);
static void bhi3_s_publish_latest_data(void);
static void bhi3_s_invalidate_gyro_interval(void);
static void bhi3_s_request_recovery(uint8_t reason, int8_t error);
static bool bhi3_s_recover(void);
static void *bhi3_s_worker(void *arg);
static uint64_t bhi3_s_time_ns(clockid_t clock_id);
static uint64_t bhi3_s_sensor_timestamp(const struct bhi360_fifo_parse_data_info *callback_info);
static int8_t bhi3_s_set_sensor_rate_with_fallback(uint8_t sensor_id,
                                                   struct bhi360_virtual_sensor_conf_param_conf *sensor_conf,
                                                   float primary_rate,
                                                   float fallback_rate);

enum bhi360_intf intf;
static struct bhi360_dev bhy;
static uint8_t work_buffer[WORK_BUFFER_SIZE];
static struct bhi3_s_data bhi3_s_datas;
static struct gyro_window gyro_window;
static struct bhi3_diagnostics diagnostics;
static struct bhi3_recovery recovery;
static uint64_t ts_acc_sensor_ns = 0U;
static uint64_t ts_mag_sensor_ns = 0U;
static uint64_t ts_gyro_sensor_ns = 0U;
static uint64_t ts_baro_sensor_ns = 0U;
static uint64_t ts_temperature_sensor_ns;
static uint64_t ts_gyro_bias_sensor_ns;
static struct bhi3_s_game_rotation pending_game_rotation;

struct bhi3_s_pressure_window
{
    double sum_hpa;
    uint32_t count;
    bool started_at_boundary;
};

static struct bhi3_s_pressure_window pressure_window;

typedef struct bhi3_s_context
{
    pthread_t thread;
    pthread_mutex_t lock;
    bool lock_initialized;
    bool running;
    bool thread_started;
    bool ready;
    bool data_valid;
    int8_t last_error;
    uint32_t fifo_latency_ms;
    char gpiochip_path[PATH_MAX];
    unsigned int irq_offset;
    struct bhi3_s_data latest_data;
    uint64_t physical_sensors;
    bool physical_sensors_valid;
    struct bhi3_s_game_rotation game_rotation;
    struct bhi3_s_diagnostic diagnostics[BHI3_DIAGNOSTIC_CAPACITY];
    uint16_t diagnostic_count;
    struct bhi3_s_debug_counts debug_counts;
    uint64_t last_bias_callback_ns;
    struct bhi3_s_recovery_event recovery_events[BHI3_RECOVERY_EVENT_CAPACITY];
    uint16_t recovery_event_count;
} bhi3_s_context;

static bhi3_s_context ctx = {
    .lock_initialized = false,
    .running = false,
    .thread_started = false,
    .ready = false,
    .data_valid = false,
    .last_error = BHI360_OK,
};

static void bhi3_s_log(FILE *stream, const char *level, const char *fmt, va_list args)
{
    time_t now = time(NULL);
    struct tm tm_info;
    char timestamp[20] = "0000-00-00 00:00:00";

    if (localtime_r(&now, &tm_info) != NULL)
    {
        strftime(timestamp, sizeof(timestamp), "%Y-%m-%d %H:%M:%S", &tm_info);
    }

    fprintf(stream, "%s %s: ", timestamp, level);
    vfprintf(stream, fmt, args);
    fflush(stream);
}

static void bhi3_s_log_info(const char *fmt, ...)
{
    va_list args;

    va_start(args, fmt);
    bhi3_s_log(stdout, "INFO", fmt, args);
    va_end(args);
}

static void bhi3_s_log_warning(const char *fmt, ...)
{
    va_list args;

    va_start(args, fmt);
    bhi3_s_log(stderr, "WARNING", fmt, args);
    va_end(args);
}

static void bhi3_s_log_error(const char *fmt, ...)
{
    va_list args;

    va_start(args, fmt);
    bhi3_s_log(stderr, "ERROR", fmt, args);
    va_end(args);
}

int8_t bhi3_s_init(uint32_t fifo_latency_ms, const char *gpiochip_path, unsigned int irq_offset)
{
    int rc;

    if (fifo_latency_ms == 0U || fifo_latency_ms > BHI3_MAX_FIFO_LATENCY_MS)
    {
        bhi3_s_log_error("[BHI3] FIFO report latency must be between 1 and %u ms.\n", BHI3_MAX_FIFO_LATENCY_MS);
        return -1;
    }
    if (gpiochip_path && strlen(gpiochip_path) >= sizeof(ctx.gpiochip_path))
    {
        bhi3_s_log_error("[BHI3] GPIO chip path is too long.\n");
        return -1;
    }

    if (!ctx.lock_initialized)
    {
        rc = pthread_mutex_init(&ctx.lock, NULL);
        if (rc != 0)
        {
            bhi3_s_log_error("[BHI3] Failed to init mutex (%d)\n", rc);
            return -1;
        }
        ctx.lock_initialized = true;
    }

    pthread_mutex_lock(&ctx.lock);
    if (ctx.thread_started)
    {
        pthread_mutex_unlock(&ctx.lock);
        return 0;
    }

    ctx.running = true;
    ctx.thread_started = true;
    ctx.ready = false;
    ctx.data_valid = false;
    ctx.last_error = BHI360_OK;
    ctx.fifo_latency_ms = fifo_latency_ms;
    /* The worker reopens the chip during recovery after the caller returns. */
    snprintf(ctx.gpiochip_path, sizeof(ctx.gpiochip_path), "%s",
             gpiochip_path ? gpiochip_path : "");
    ctx.irq_offset = irq_offset;
    memset(&ctx.latest_data, 0, sizeof(ctx.latest_data));
    ctx.latest_data.pressure_raw = NAN;
    ctx.latest_data.pressure = NAN;
    ctx.latest_data.temperature = NAN;
    ctx.latest_data.humidity = NAN;
    ctx.physical_sensors_valid = false;
    ctx.game_rotation.timestamp_ns = 0U;
    ctx.diagnostic_count = 0U;
    ctx.recovery_event_count = 0U;
    recovery = (struct bhi3_recovery){0};
    memset(&ctx.debug_counts, 0, sizeof(ctx.debug_counts));
    ctx.last_bias_callback_ns = 0U;
    bhi3_s_reset_local_data();
    pthread_mutex_unlock(&ctx.lock);

    rc = pthread_create(&ctx.thread, NULL, bhi3_s_worker, NULL);
    if (rc != 0)
    {
        bhi3_s_log_error("[BHI3] Failed to start worker thread (%d)\n", rc);
        pthread_mutex_lock(&ctx.lock);
        ctx.thread_started = false;
        ctx.running = false;
        ctx.last_error = -1;
        pthread_mutex_unlock(&ctx.lock);
        return -1;
    }

    return 0;
}

void bhi3_s_read_data(bhi3_s_data *data)
{
    if (!data || !ctx.lock_initialized)
    {
        return;
    }

    pthread_mutex_lock(&ctx.lock);
    *data = ctx.latest_data;
    pthread_mutex_unlock(&ctx.lock);
}

int8_t bhi3_s_read_gyro_interval(struct gyro_interval *sample)
{
    if (!ctx.lock_initialized)
        return 0;
    pthread_mutex_lock(&ctx.lock);
    int8_t result = ctx.last_error ? -1 : gyro_window_take(&gyro_window, sample);
    pthread_mutex_unlock(&ctx.lock);
    return result;
}

int8_t bhi3_s_read_physical_sensors(uint64_t *mask)
{
    if (!ctx.lock_initialized)
        return -1;
    pthread_mutex_lock(&ctx.lock);
    *mask = ctx.physical_sensors;
    const int8_t result = ctx.physical_sensors_valid ? 0 : -1;
    pthread_mutex_unlock(&ctx.lock);
    return result;
}

bool bhi3_s_take_game_rotation(struct bhi3_s_game_rotation *sample)
{
    if (!ctx.lock_initialized)
        return false;
    pthread_mutex_lock(&ctx.lock);
    *sample = ctx.game_rotation;
    ctx.game_rotation.timestamp_ns = 0U;
    pthread_mutex_unlock(&ctx.lock);
    return sample->timestamp_ns != 0U;
}

void bhi3_s_read_debug_counts(struct bhi3_s_debug_counts *counts)
{
    *counts = (struct bhi3_s_debug_counts){0};
    if (!ctx.lock_initialized)
        return;
    pthread_mutex_lock(&ctx.lock);
    *counts = ctx.debug_counts;
    pthread_mutex_unlock(&ctx.lock);
}

uint16_t bhi3_s_take_diagnostics(struct bhi3_s_diagnostic *records)
{
    if (!ctx.lock_initialized)
        return 0U;
    pthread_mutex_lock(&ctx.lock);
    const uint16_t count = ctx.diagnostic_count;
    memcpy(records, ctx.diagnostics, count * sizeof(*records));
    for (uint16_t i = 0; i < count; i++)
        if (records[i].kind == BHI3_DIAGNOSTIC_BSX)
            ctx.debug_counts.bias_taken++;
    ctx.diagnostic_count = 0U;
    pthread_mutex_unlock(&ctx.lock);
    return count;
}

uint16_t bhi3_s_take_recovery_events(struct bhi3_s_recovery_event *events)
{
    if (!ctx.lock_initialized)
        return 0U;
    pthread_mutex_lock(&ctx.lock);
    const uint16_t count = ctx.recovery_event_count;
    memcpy(events, ctx.recovery_events, count * sizeof(*events));
    ctx.recovery_event_count = 0U;
    pthread_mutex_unlock(&ctx.lock);
    return count;
}

static void bhi3_s_invalidate_gyro_interval(void)
{
    pthread_mutex_lock(&ctx.lock);
    gyro_window_invalidate(&gyro_window);
    pthread_mutex_unlock(&ctx.lock);
}

bool bhi3_s_ready(void)
{
    bool ready = false;

    if (!ctx.lock_initialized)
    {
        return false;
    }

    pthread_mutex_lock(&ctx.lock);
    ready = ctx.ready && ctx.data_valid && (ctx.last_error == BHI360_OK);
    pthread_mutex_unlock(&ctx.lock);

    return ready;
}

int8_t bhi3_s_last_error(void)
{
    int8_t err = -1;

    if (!ctx.lock_initialized)
    {
        return err;
    }

    pthread_mutex_lock(&ctx.lock);
    err = ctx.last_error;
    pthread_mutex_unlock(&ctx.lock);

    return err;
}

bool bhi3_s_is_bhi385(void)
{
    return BHI3_TARGET_IS_BHI385 != 0;
}

void bhi3_s_close(void)
{
    if (!ctx.lock_initialized)
    {
        return;
    }

    pthread_mutex_lock(&ctx.lock);
    if (!ctx.thread_started)
    {
        pthread_mutex_unlock(&ctx.lock);
        return;
    }

    ctx.running = false;
    pthread_mutex_unlock(&ctx.lock);

    pthread_join(ctx.thread, NULL);

    pthread_mutex_lock(&ctx.lock);
    ctx.thread_started = false;
    ctx.ready = false;
    ctx.data_valid = false;
    pthread_mutex_unlock(&ctx.lock);
}

static int8_t bhi3_s_start_stream(void)
{
    struct bhi360_system_param_fifo_control capacity = { 0 };
    int8_t result = bhi360_system_param_get_fifo_control(&capacity, &bhy);
    bhi3_s_log_info("[BHI3] Startup: stage=fifo_capacity result=%d wake=%u nonwake=%u\n",
                    result, capacity.wakeup_fifo_size, capacity.non_wakeup_fifo_size);
    if (result != BHI360_OK)
        return result;

    const uint8_t gyro_ids[] = {
        BHI360_SENSOR_ID_GYRO_RAW, BHI360_SENSOR_ID_GYRO_BIAS,
    };
    for (size_t i = 0; i < sizeof(gyro_ids) / sizeof(gyro_ids[0]); i++)
    {
        struct bhi360_virtual_sensor_conf_param_conf config = { 0 };
        result = bhi360_virtual_sensor_conf_param_get_cfg(gyro_ids[i], &config, &bhy);
        bhi3_s_log_info("[BHI3] Gyro configuration: id=%u result=%d rate=%.4f latency=%u event_size=%u\n",
                        gyro_ids[i], result, config.sample_rate,
                        (unsigned)config.latency, bhy.event_size[gyro_ids[i]]);
        if (result != BHI360_OK && gyro_ids[i] == BHI360_SENSOR_ID_GYRO_RAW)
            return result;
    }
    bhi3_s_log_info("[BHI3] Startup: stage=gyro_readback_done\n");

    /* Start with the probe's fixed 500 ms poll, independent of the interrupt pin. */
    bhi360_delay_us(BHI3_STARTUP_FIFO_DELAY_US, NULL);
    result = bhi360_get_and_process_fifo(work_buffer, WORK_BUFFER_SIZE, &bhy);
    struct bhi3_s_debug_counts counts;
    bhi3_s_read_debug_counts(&counts);
    bhi3_s_log_info("[BHI3] Startup: stage=first_poll_done result=%d id14_callbacks=%" PRIu64
                    " id14_valid=%" PRIu64 "\n", result, counts.bias_callbacks, counts.bias_valid);
    return result;
}

static void bhi3_s_recovery_event(uint8_t kind, uint8_t reason, int8_t error)
{
    const uint64_t now_ns = bhi3_s_time_ns(CLOCK_MONOTONIC);
    struct bhi3_s_recovery_event event = {
        .monotonic_ns = now_ns,
        .duration_ns = recovery.attempts && kind != BHI3_EVENT_RESET
                       ? now_ns - recovery.started_ns : 0U,
        .attempt = recovery.attempts,
        .kind = kind,
        .reason = reason,
        .error = error,
    };
    bhi3_s_log_warning("[BHI3] Recovery event: kind=%u reason=%u attempt=%u/%u error=%d duration=%.3fs\n",
                      kind, reason, (unsigned)event.attempt, BHI3_RECOVERY_MAX_ATTEMPTS,
                      error, (double)event.duration_ns / NS_PER_SEC);
    pthread_mutex_lock(&ctx.lock);
    if (ctx.recovery_event_count < BHI3_RECOVERY_EVENT_CAPACITY)
        ctx.recovery_events[ctx.recovery_event_count++] = event;
    pthread_mutex_unlock(&ctx.lock);
}

static void bhi3_s_request_recovery(uint8_t reason, int8_t error)
{
    if (!bhi3_recovery_request(&recovery, reason, error))
        return;
    if (reason == BHI3_REASON_RESET)
        bhi3_s_recovery_event(BHI3_EVENT_RESET, reason, error);
    pthread_mutex_lock(&ctx.lock);
    ctx.ready = ctx.data_valid = false;
    ctx.last_error = error;
    pthread_mutex_unlock(&ctx.lock);
}

/* Called only outside FIFO parsing, with exclusive ownership of the device. */
static bool bhi3_s_recover(void)
{
    if (!bhi3_recovery_begin(&recovery, bhi3_s_time_ns(CLOCK_MONOTONIC)))
    {
        bhi3_s_recovery_event(BHI3_EVENT_RECOVERY_EXHAUSTED, recovery.reason, recovery.error);
        bhi3_s_mark_error(recovery.error);
        return false;
    }
    bhi3_s_recovery_event(BHI3_EVENT_RECOVERY_STARTED, recovery.reason, recovery.error);
    close_interfaces(intf);
    pthread_mutex_lock(&ctx.lock);
    bhi3_s_reset_local_data();
    ctx.latest_data = bhi3_s_datas;
    ctx.physical_sensors_valid = false;
    ctx.game_rotation.timestamp_ns = 0U;
    ctx.diagnostic_count = 0U;
    pthread_mutex_unlock(&ctx.lock);

    const int8_t result = bhi3_s_device_bootstrap();
    recovery.monitoring = true;
    recovery.booted_ns = bhi3_s_time_ns(CLOCK_MONOTONIC);
    if (result != BHI360_OK)
    {
        bhi3_s_recovery_event(BHI3_EVENT_RECOVERY_FAILED, recovery.reason, result);
        bhi3_s_request_recovery(recovery.reason, result);
        return true;
    }
    pthread_mutex_lock(&ctx.lock);
    ctx.ready = true;
    pthread_mutex_unlock(&ctx.lock);
    /* Success is reported only after timestamped acceleration and gyro resume. */
    bhi3_s_publish_latest_data();
    return true;
}

static void *bhi3_s_worker(void *arg)
{
    (void)arg;
    int8_t rslt;

    rslt = bhi3_s_device_bootstrap();
    recovery.monitoring = rslt == BHI360_OK;
    if (rslt != BHI360_OK)
    {
        bhi3_s_mark_error(rslt);
        return NULL;
    }

    pthread_mutex_lock(&ctx.lock);
    ctx.ready = true;
    pthread_mutex_unlock(&ctx.lock);
    /* Publish the first poll before waiting for the next FIFO notification. */
    bhi3_s_publish_latest_data();

    while (bhi3_s_should_continue())
    {
        const bool interrupted = bhi3_wait_for_interrupt(ctx.fifo_latency_ms);
        const uint64_t now = bhi3_s_time_ns(CLOCK_MONOTONIC);
        if (bhi3_recovery_stream_timed_out(&recovery, now))
            bhi3_s_request_recovery(BHI3_REASON_STREAM_TIMEOUT, BHI360_E_TIMEOUT);
        if (recovery.pending)
        {
            const bool retry = bhi3_s_recover();
            if (!retry)
                break;
            continue;
        }
        if (!interrupted && !BHI3_POLL_FIFO_WITHOUT_INTERRUPT)
        {
            continue;
        }
        /* An asserted interrupt must not starve clock checks or recovery. */
        for (unsigned batch = 0; batch < BHI3_FIFO_DRAIN_LIMIT; batch++)
        {
            rslt = bhi360_get_and_process_fifo(work_buffer, WORK_BUFFER_SIZE, &bhy);
            if (rslt != BHI360_OK)
            {
                bhi3_s_report_api_error(rslt, &bhy);
                bhi3_s_request_recovery(BHI3_REASON_FIFO, rslt);
                break;
            }
            if (recovery.pending || !bhi3_s_should_continue() || !get_interrupt_status())
                break;
        }

        if (recovery.pending)
        {
            continue;
        }

        bhi3_s_publish_latest_data();
    }

    close_interfaces(intf);

    pthread_mutex_lock(&ctx.lock);
    ctx.ready = false;
    pthread_mutex_unlock(&ctx.lock);

    return NULL;
}

static int8_t bhi3_s_device_bootstrap(void)
{
    uint8_t chip_id = 0;
    uint16_t version = 0;
    int8_t rslt;
    uint8_t hintr_ctrl;
    uint8_t hif_ctrl;
    uint8_t boot_status;
    struct bhi360_virtual_sensor_conf_param_conf sensor_conf_pressure = { 0 };
    bhi360_phy_sensor_ctrl_param_baro_type_2 baro_config = { 0 };

    bhi3_s_log_info("[BHI3] Startup: stage=begin attempt=%u latency=%u\n",
                    (unsigned)recovery.attempts, (unsigned)ctx.fifo_latency_ms);

#ifdef BHI3_USE_I2C
    intf = BHI360_I2C_INTERFACE;
#else
    intf = BHI360_SPI_INTERFACE;
#endif

    setup_interfaces(true, intf, ctx.gpiochip_path, ctx.irq_offset);

#ifdef BHI3_USE_I2C
    rslt = bhi360_init(BHI360_I2C_INTERFACE, bhi360_i2c_read, bhi360_i2c_write, bhi360_delay_us, BHI360_RD_WR_LEN, NULL, &bhy);
#else
    rslt = bhi360_init(BHI360_SPI_INTERFACE, bhi360_spi_read, bhi360_spi_write, bhi360_delay_us, BHI360_RD_WR_LEN, NULL, &bhy);
#endif
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi360_soft_reset(&bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi360_get_chip_id(&chip_id, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    if (chip_id == BHI360_CHIP_ID)
    {
        bhi3_s_log_info("Chip ID read 0x%X\r\n", chip_id);
    }
    else
    {
        bhi3_s_log_error("Device not found. Chip ID read 0x%X\r\n", chip_id);
        close_interfaces(intf);
        return BHI360_E_IO;
    }

    hif_ctrl = BHI360_HIF_CTRL_ASYNC_STATUS_CHANNEL;
    rslt = bhi360_set_host_intf_ctrl(hif_ctrl, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    hintr_ctrl = BHI360_ICTL_DISABLE_STATUS_FIFO | BHI360_ICTL_DISABLE_DEBUG;
    rslt = bhi360_set_host_interrupt_ctrl(hintr_ctrl, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi360_get_host_interrupt_ctrl(&hintr_ctrl, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    bhi3_s_log_interrupt_ctrl(hintr_ctrl);

    hif_ctrl = 0;
    rslt = bhi360_set_host_intf_ctrl(hif_ctrl, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi360_get_boot_status(&boot_status, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    if (!(boot_status & BHI360_BST_HOST_INTERFACE_READY))
    {
        bhi3_s_log_error("Host interface not ready. Exiting\r\n");
        close_interfaces(intf);
        return BHI360_E_TIMEOUT;
    }

    rslt = upload_firmware(boot_status, &bhy);
    if (rslt != BHI360_OK)
    {
        close_interfaces(intf);
        return rslt;
    }
    bhi3_s_log_info("[BHI3] Startup: stage=firmware_booted\n");

    rslt = bhi360_get_kernel_version(&version, &bhy);
    if (rslt == BHI360_OK && version != 0)
    {
        bhi3_s_log_info("Boot successful. Kernel version %u.\r\n", version);
    }
    else
    {
        bhi3_s_report_api_error(rslt, &bhy);
    }

    struct bhi360_bsx_algo_param_version bsx_version = { 0 };
    rslt = bhi360_bsx_algo_param_get_bsx_version(&bsx_version, &bhy);
    if (rslt == BHI360_OK)
    {
        bhi3_s_log_info("BSX version %u.%u.%u.%u\r\n",
                       bsx_version.major_version, bsx_version.minor_version,
                       bsx_version.major_bug_fix_version, bsx_version.minor_bug_fix_version);
    }
    else
    {
        bhi3_s_report_api_error(rslt, &bhy);
    }

    rslt = bhi360_register_fifo_parse_callback(BHI360_SYS_ID_META_EVENT, parse_meta_event, NULL, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi360_register_fifo_parse_callback(BHI360_SYS_ID_META_EVENT_WU, parse_meta_event, NULL, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi360_register_fifo_parse_callback(BHI360_SENSOR_ID_ACC_RAW, parse_acc_data, NULL, &bhy);
    if (rslt == BHI360_OK)
        rslt = bhi360_register_fifo_parse_callback(BHI360_SENSOR_ID_GYRO_RAW, parse_gyro_data, NULL, &bhy);
    if (rslt == BHI360_OK)
        rslt = bhi360_register_fifo_parse_callback(BHI3_SENSOR_ID_PRESSURE, parse_pressure, NULL, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    bhi3_s_log_info("[BHI3] Startup: stage=callbacks_registered\n");
    rslt = bhi360_get_and_process_fifo(work_buffer, WORK_BUFFER_SIZE, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }
    bhi3_s_log_info("[BHI3] Startup: stage=boot_fifo_drained\n");

    rslt = bhi360_update_virtual_sensor_list(&bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }
    bhi3_s_log_info("[BHI3] Startup: stage=virtual_sensor_list_ready\n");

    if (bhi360_system_param_get_physical_sensor_present(&bhy) == BHI360_OK)
    {
        uint64_t mask = 0U;
        for (unsigned byte = 0; byte < sizeof(bhy.phy_present_buff); byte++)
            mask |= (uint64_t)bhy.phy_present_buff[byte] << (8U * byte);
        pthread_mutex_lock(&ctx.lock);
        ctx.physical_sensors = mask;
        ctx.physical_sensors_valid = true;
        pthread_mutex_unlock(&ctx.lock);
    }

    const uint8_t meta_ids[] = {BHI360_META_EVENT_MAG_DISTORTION, BHI360_META_EVENT_FIFO_OVERFLOW};
    for (uint16_t param = BHI360_SYSTEM_PARAM_META_EVENT_CONTROL_NON_WAKE_UP_FIFO;
         param <= BHI360_SYSTEM_PARAM_META_EVENT_CONTROL_WAKE_UP_FIFO; param++)
    {
        bhi360_system_param_multi_meta_event_ctrl_t meta_events = { 0 };
        rslt = bhi360_system_param_get_meta_event_control(param, &meta_events, &bhy);
        if (rslt == BHI360_OK)
        {
            for (size_t i = 0; i < sizeof(meta_ids); i++)
            {
                const uint8_t index = (meta_ids[i] - 1U) / 4U;
                const uint8_t shift = 2U * ((meta_ids[i] - 1U) % 4U);
                /* Enable reporting and keep the existing overflow interrupt policy. */
                const uint8_t flags = meta_ids[i] == BHI360_META_EVENT_FIFO_OVERFLOW ? 1U : 3U;
                meta_events.group[index].as_uint8 |= (uint8_t)(flags << shift);
            }
            rslt = bhi360_system_param_set_meta_event_control(param, &meta_events, &bhy);
        }
        if (rslt != BHI360_OK)
        {
            bhi3_s_report_api_error(rslt, &bhy);
            close_interfaces(intf);
            return rslt;
        }
    }
    bhi3_s_log_info("Enable magnetic distortion events (wake-up and non-wake-up).\r\n");

    const struct {
        uint8_t id;
        float range;
    } motion_sensors[] = {
        { BHI360_SENSOR_ID_ACC_RAW, BHI3_ACC_RANGE_G },
        { BHI360_SENSOR_ID_GYRO_RAW, BHI360_GYRO_2000DPS },
    };
    for (size_t i = 0; i < sizeof(motion_sensors) / sizeof(motion_sensors[0]); i++)
    {
        const uint8_t id = motion_sensors[i].id;
        struct bhi360_virtual_sensor_conf_param_conf config = {
            .sample_rate = BHI3_MOTION_RATE_HZ,
            .latency = ctx.fifo_latency_ms,
        };
        rslt = bhi360_virtual_sensor_conf_param_set_cfg(id, &config, &bhy);
        if (rslt == BHI360_OK)
            rslt = bhi360_set_virt_sensor_range(id, motion_sensors[i].range, &bhy);
        if (rslt != BHI360_OK)
        {
            bhi3_s_report_api_error(rslt, &bhy);
            close_interfaces(intf);
            return rslt;
        }
    }

    const uint8_t mag_id = BHI360_SENSOR_ID_MAG_RAW;
    const bool mag_available = bhi360_is_sensor_available(mag_id, &bhy);
    struct bhi360_virtual_sensor_conf_param_conf mag_config = {
        .sample_rate = BHI3_MOTION_RATE_HZ,
        .latency = ctx.fifo_latency_ms,
    };
    int8_t mag_result = mag_available
        ? bhi360_register_fifo_parse_callback(mag_id, parse_mag_data, NULL, &bhy)
        : BHI360_E_INVALID_PARAM;
    if (mag_result == BHI360_OK)
        mag_result = bhi360_virtual_sensor_conf_param_set_cfg(mag_id, &mag_config, &bhy);

    baro_config.osr_p = 5;
    baro_config.osr_t = 1;
    baro_config.iir_filter_p = 6;
    baro_config.iir_filter_t = 1;
    baro_config.dsp_config = 0x2B; /* Compensated, IIR-filtered data registers. */
    rslt = bhi360_phy_sensor_ctrl_param_baro_set_press_type_2_cfg(&baro_config, &bhy);
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }

    rslt = bhi3_s_set_sensor_rate_with_fallback(BHI3_SENSOR_ID_PRESSURE, &sensor_conf_pressure,
                                                BHI3_PRESSURE_PRIMARY_RATE_HZ, BHI3_PRESSURE_FALLBACK_RATE_HZ);
    if (rslt != BHI360_OK)
    {
        close_interfaces(intf);
        return rslt;
    }

    const struct {
        uint8_t sensor_id;
        float rate_hz;
        bhi360_fifo_parse_callback_t callback;
    } diagnostic_sensors[] = {
        { BHI360_SENSOR_ID_TEMP, 1.0f, parse_temperature },
        /* The BHI3 firmware exposes this virtual sensor at a fixed rate. */
        { BHI360_SENSOR_ID_GYRO_BIAS, 1.5625f, parse_gyro_bias },
        { BHI360_SENSOR_ID_GAMERV, BHI3_GAME_ROTATION_RATE_HZ, parse_game_rotation },
    };
    for (size_t i = 0; i < sizeof(diagnostic_sensors) / sizeof(diagnostic_sensors[0]); i++)
    {
        const uint8_t sensor_id = diagnostic_sensors[i].sensor_id;
        struct bhi360_virtual_sensor_conf_param_conf config = {
            .sample_rate = diagnostic_sensors[i].rate_hz,
            .latency = ctx.fifo_latency_ms,
        };
        if (!bhi360_is_sensor_available(sensor_id, &bhy) ||
            bhi360_register_fifo_parse_callback(sensor_id, diagnostic_sensors[i].callback, NULL, &bhy) != BHI360_OK ||
            bhi360_virtual_sensor_conf_param_set_cfg(sensor_id, &config, &bhy) != BHI360_OK)
            bhi3_s_log_warning("[BHI3] Diagnostic virtual sensor %u unavailable.\n", sensor_id);
        else
            bhi3_s_log_info("[BHI3] Enabled diagnostic virtual sensor %u at %.4f Hz.\n", sensor_id, config.sample_rate);
    }

    bhi3_s_log_info("[BHI3] Temperature source: virtual sensor %u.\n", BHI360_SENSOR_ID_TEMP);

    struct bhi360_virtual_sensor_conf_param_conf humidity_config = {
        .sample_rate = 1.0f,
        .latency = ctx.fifo_latency_ms,
    };
    int8_t humidity_result = bhi360_register_fifo_parse_callback(BHI360_SENSOR_ID_HUM, parse_humidity, NULL, &bhy);
    if (humidity_result == BHI360_OK)
        humidity_result = bhi360_virtual_sensor_conf_param_set_cfg(BHI360_SENSOR_ID_HUM, &humidity_config, &bhy);
    if (humidity_result == BHI360_OK)
        bhi3_s_log_info("[BHI3] Enabled humidity at %.2f Hz.\n", humidity_config.sample_rate);
    else
        bhi3_s_log_warning("[BHI3] Humidity setup failed: %d.\n", humidity_result);

    bhi3_s_log_info("FIFO report latency: %" PRIu32 " ms.\r\n", ctx.fifo_latency_ms);
    bhi3_s_log_info("[BHI3] Startup: stage=virtual_sensors_enabled\n");
    rslt = bhi3_s_start_stream();
    if (rslt != BHI360_OK)
    {
        bhi3_s_report_api_error(rslt, &bhy);
        close_interfaces(intf);
        return rslt;
    }
    bhi3_s_log_info("[BHI3] Startup: stage=complete attempt=%u\n", (unsigned)recovery.attempts);
    return rslt;
}

static void bhi3_s_publish_latest_data(void)
{
    if (recovery.pending)
        return;
    const bool bias_needs_timestamp = ts_gyro_bias_sensor_ns != 0U &&
                                     bhi3_s_datas.gyro_bias_unix_ns == 0U;
    const uint64_t source_times[] = {
        ts_acc_sensor_ns, ts_mag_sensor_ns,
        ts_gyro_sensor_ns, ts_baro_sensor_ns, ts_temperature_sensor_ns,
        ts_gyro_bias_sensor_ns,
    };
    uint64_t *host_times[] = {
        &bhi3_s_datas.acc_unix_ns, &bhi3_s_datas.mag_unix_ns,
        &bhi3_s_datas.gyro_unix_ns, &bhi3_s_datas.pressure_unix_ns,
        &bhi3_s_datas.temperature_unix_ns, &bhi3_s_datas.gyro_bias_unix_ns,
    };
    const unsigned int count = sizeof(source_times) / sizeof(source_times[0]);
    bool need_clock = pending_game_rotation.timestamp_ns != 0U || diagnostics.count != 0U;
    for (unsigned int i = 0; i < count; i++)
        need_clock |= source_times[i] != 0U && *host_times[i] == 0U;
    if (need_clock)
    {
        /* Pair the FIFO clock with the host clock once per new batch. */
        struct bhi360_system_param_timestamp clocks = { 0 };
        uint64_t before_mono = bhi3_s_time_ns(CLOCK_MONOTONIC);
        uint64_t before_ns = bhi3_s_time_ns(CLOCK_REALTIME);
        int8_t result = bhi360_system_param_get_timestamps(&clocks, &bhy);
        uint64_t after_ns = bhi3_s_time_ns(CLOCK_REALTIME);
        uint64_t after_mono = bhi3_s_time_ns(CLOCK_MONOTONIC);
        uint64_t sensor_now_ns = clocks.cur_ts * BHI3_TIMESTAMP_TICK_NS;
        const bool have_mono = result == BHI360_OK && before_mono && after_mono >= before_mono;
        const bool have_utc = before_ns && after_ns >= before_ns;
        const uint64_t host_now_ns = have_utc ? before_ns + (after_ns - before_ns) / 2U : 0;
        if (have_mono && have_utc)
        {
            bhi3_recovery_clock_ok(&recovery);
            for (unsigned int i = 0; i < count; i++)
            {
                if (source_times[i] != 0U && *host_times[i] == 0U && sensor_now_ns >= source_times[i])
                {
                    uint64_t age_ns = sensor_now_ns - source_times[i];
                    if (age_ns < host_now_ns)
                        *host_times[i] = host_now_ns - age_ns;
                }
            }
            pthread_mutex_lock(&ctx.lock);
            if (bias_needs_timestamp && bhi3_s_datas.gyro_bias_unix_ns != 0U)
                ctx.debug_counts.bias_timestamped++;
            for (uint16_t i = 0; i < diagnostics.count; i++)
            {
                struct bhi3_s_diagnostic record = diagnostics.records[i];
                const uint64_t ts_ns = record.timestamp_ns;
                if (ts_ns > sensor_now_ns || sensor_now_ns - ts_ns >= host_now_ns)
                {
                    ctx.debug_counts.clock_rejected++;
                    diagnostics.dropped++;
                    continue;
                }
                record.timestamp_ns = host_now_ns - (sensor_now_ns - ts_ns);
                if (ctx.diagnostic_count < BHI3_DIAGNOSTIC_CAPACITY)
                {
                    ctx.diagnostics[ctx.diagnostic_count++] = record;
                    if (record.kind == BHI3_DIAGNOSTIC_BSX)
                        ctx.debug_counts.bias_queued++;
                }
                else
                    diagnostics.dropped++;
            }
            diagnostics.count = 0U;
            const uint64_t game_ts_ns = pending_game_rotation.timestamp_ns;
            if (game_ts_ns)
            {
                if (game_ts_ns <= sensor_now_ns && sensor_now_ns - game_ts_ns < host_now_ns)
                {
                    ctx.game_rotation = pending_game_rotation;
                    ctx.game_rotation.timestamp_ns = host_now_ns - (sensor_now_ns - game_ts_ns);
                }
                else
                {
                    ctx.debug_counts.clock_rejected++;
                    diagnostics.dropped++;
                }
                pending_game_rotation.timestamp_ns = 0U;
            }
            pthread_mutex_unlock(&ctx.lock);

        }
        else
        {
            pthread_mutex_lock(&ctx.lock);
            ctx.debug_counts.clock_errors++;
            pthread_mutex_unlock(&ctx.lock);
            if (bhi3_recovery_clock_failed(&recovery, bhi3_s_time_ns(CLOCK_MONOTONIC)))
                bhi3_s_request_recovery(BHI3_REASON_CLOCK,
                                       result == BHI360_OK ? BHI360_E_TIMEOUT : result);
            return;
        }
    }

    if (diagnostics.dropped)
    {
        pthread_mutex_lock(&ctx.lock);
        ctx.debug_counts.dropped += diagnostics.dropped;
        pthread_mutex_unlock(&ctx.lock);
        bhi3_s_log_warning("[BHI3] Dropped %u diagnostic records/samples.\n", diagnostics.dropped);
        diagnostics.dropped = 0U;
    }
    pthread_mutex_lock(&ctx.lock);
    ctx.latest_data = bhi3_s_datas;
    ctx.data_valid = bhi3_s_datas.acc_unix_ns != 0U && bhi3_s_datas.gyro_unix_ns != 0U;
    if (ctx.data_valid)
        ctx.last_error = BHI360_OK;
    const bool recovered = ctx.ready && ctx.data_valid && recovery.awaiting_data;
    pthread_mutex_unlock(&ctx.lock);
    if (recovered)
    {
        recovery.awaiting_data = false;
        bhi3_s_recovery_event(BHI3_EVENT_RECOVERED, recovery.reason, BHI360_OK);
    }
}

static void bhi3_s_report_api_error(int8_t rslt, struct bhi360_dev *dev)
{
    if (rslt != BHI360_OK)
    {
        bhi3_s_log_error("%s\r\n", get_api_error(rslt));
        if ((rslt == BHI360_E_IO) && (dev != NULL))
        {
            bhi3_s_log_error("%s\r\n", get_intf_error(dev->hif.intf_rslt));
            dev->hif.intf_rslt = BHI360_INTF_RET_SUCCESS;
        }
    }
}

static void bhi3_s_log_interrupt_ctrl(uint8_t hintr_ctrl)
{
    bhi3_s_log_info("Host interrupt control\r\n");
    bhi3_s_log_info("    Wake up FIFO %s.\r\n", (hintr_ctrl & BHI360_ICTL_DISABLE_FIFO_W) ? "disabled" : "enabled");
    bhi3_s_log_info("    Non wake up FIFO %s.\r\n", (hintr_ctrl & BHI360_ICTL_DISABLE_FIFO_NW) ? "disabled" : "enabled");
    bhi3_s_log_info("    Status FIFO %s.\r\n", (hintr_ctrl & BHI360_ICTL_DISABLE_STATUS_FIFO) ? "disabled" : "enabled");
    bhi3_s_log_info("    Debugging %s.\r\n", (hintr_ctrl & BHI360_ICTL_DISABLE_DEBUG) ? "disabled" : "enabled");
    bhi3_s_log_info("    Fault %s.\r\n", (hintr_ctrl & BHI360_ICTL_DISABLE_FAULT) ? "disabled" : "enabled");
    bhi3_s_log_info("    Interrupt is %s.\r\n", (hintr_ctrl & BHI360_ICTL_ACTIVE_LOW) ? "active low" : "active high");
    bhi3_s_log_info("    Interrupt is %s triggered.\r\n", (hintr_ctrl & BHI360_ICTL_EDGE) ? "pulse" : "level");
    bhi3_s_log_info("    Interrupt pin drive is %s.\r\n", (hintr_ctrl & BHI360_ICTL_OPEN_DRAIN) ? "open drain" : "push-pull");
}

static void bhi3_s_mark_error(int8_t rslt)
{
    pthread_mutex_lock(&ctx.lock);
    ctx.last_error = rslt;
    ctx.running = false;
    pthread_mutex_unlock(&ctx.lock);
}

static bool bhi3_s_should_continue(void)
{
    bool running;

    pthread_mutex_lock(&ctx.lock);
    running = ctx.running;
    pthread_mutex_unlock(&ctx.lock);

    return running;
}

static uint64_t bhi3_s_time_ns(clockid_t clock_id)
{
    struct timespec ts;

    if (clock_gettime(clock_id, &ts) != 0)
    {
        return 0U;
    }

    return ((uint64_t)ts.tv_sec * NS_PER_SEC) + (uint64_t)ts.tv_nsec;
}

static uint64_t bhi3_s_sensor_timestamp(const struct bhi360_fifo_parse_data_info *callback_info)
{
    if ((callback_info == NULL) || (callback_info->time_stamp == NULL))
    {
        return 0U;
    }

    return (*callback_info->time_stamp) * BHI3_TIMESTAMP_TICK_NS;
}

static int8_t bhi3_s_set_sensor_rate_with_fallback(uint8_t sensor_id,
                                                   struct bhi360_virtual_sensor_conf_param_conf *sensor_conf,
                                                   float primary_rate,
                                                   float fallback_rate)
{
    int8_t rslt;

    if (sensor_conf == NULL)
    {
        return BHI360_E_NULL_PTR;
    }

    sensor_conf->latency = ctx.fifo_latency_ms;
    sensor_conf->sample_rate = primary_rate;
    rslt = bhi360_virtual_sensor_conf_param_set_cfg(sensor_id, sensor_conf, &bhy);
    if (rslt == BHI360_OK)
    {
        bhi3_s_log_info("Enable %s at %.2fHz.\r\n", get_sensor_name(sensor_id), sensor_conf->sample_rate);
        return rslt;
    }

    bhi3_s_report_api_error(rslt, &bhy);
    bhi3_s_log_warning(
        "[BHI3] Failed to set %s at %.2fHz. Retrying %.2fHz.\n",
        get_sensor_name(sensor_id),
        (double)primary_rate,
        (double)fallback_rate);

    sensor_conf->sample_rate = fallback_rate;
    rslt = bhi360_virtual_sensor_conf_param_set_cfg(sensor_id, sensor_conf, &bhy);
    if (rslt == BHI360_OK)
    {
        bhi3_s_log_info("Enable %s at %.2fHz (fallback).\r\n", get_sensor_name(sensor_id), sensor_conf->sample_rate);
    }
    else
    {
        bhi3_s_report_api_error(rslt, &bhy);
    }

    return rslt;
}

static void bhi3_s_reset_local_data(void)
{
    ts_acc_sensor_ns = 0U;
    ts_mag_sensor_ns = 0U;
    ts_gyro_sensor_ns = 0U;
    ts_baro_sensor_ns = 0U;
    ts_temperature_sensor_ns = ts_gyro_bias_sensor_ns = 0U;
    pending_game_rotation.timestamp_ns = 0U;
    memset(&diagnostics, 0, sizeof(diagnostics));
    pressure_window = (struct bhi3_s_pressure_window){ 0 };

    memset(&bhi3_s_datas, 0, sizeof(bhi3_s_datas));
    bhi3_s_datas.pressure_raw = NAN;
    bhi3_s_datas.pressure = NAN;
    bhi3_s_datas.temperature = NAN;
    bhi3_s_datas.humidity = NAN;
    memset(&gyro_window, 0, sizeof(gyro_window));
}

static int8_t upload_firmware(uint8_t boot_stat, struct bhi360_dev *dev)
{
    uint8_t sensor_error = 0;
    int8_t temp_rslt;
    int8_t rslt = BHI360_OK;

    bhi3_s_log_info("Loading firmware into RAM.\r\n");
    rslt = bhi360_upload_firmware_to_ram(bhi360_firmware_image, sizeof(bhi360_firmware_image), dev);
    bhi3_s_report_api_error(rslt, dev);

    temp_rslt = bhi360_get_error_value(&sensor_error, dev);
    if (sensor_error != 0)
    {
        bhi3_s_log_error("%s\r\n", get_sensor_error_text(sensor_error));
    }
    bhi3_s_report_api_error(temp_rslt, dev);

    if (rslt != BHI360_OK)
    {
        return rslt;
    }

    bhi3_s_log_info("Booting from RAM.\r\n");
    rslt = bhi360_boot_from_ram(dev);
    bhi3_s_report_api_error(rslt, dev);

    temp_rslt = bhi360_get_error_value(&sensor_error, dev);
    if (sensor_error != 0)
    {
        bhi3_s_log_error("%s\r\n", get_sensor_error_text(sensor_error));
    }
    bhi3_s_report_api_error(temp_rslt, dev);

    if (rslt != BHI360_OK)
    {
        return rslt;
    }

    (void)boot_stat;
    return BHI360_OK;
}

static void parse_acc_data(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    if (!callback_info || callback_info->data_size != 7U)
        return;
    const uint64_t timestamp_ns = bhi3_s_sensor_timestamp(callback_info);
    if (!timestamp_ns || timestamp_ns == ts_acc_sensor_ns)
        return;
    struct bhi360_event_data_xyz data;
    bhi360_event_data_parse_xyz(callback_info->data_ptr, &data);
    const float scale = get_sensor_dynamic_range_scaling(BHI360_SENSOR_ID_ACC_RAW, BHI3_ACC_RANGE_G);
    const float acceleration[] = {data.x * scale, data.y * scale, data.z * scale};
    memcpy(bhi3_s_datas.acceleration, acceleration, sizeof(acceleration));
    ts_acc_sensor_ns = timestamp_ns;
    bhi3_s_datas.acc_unix_ns = 0U;
}

static void parse_gyro_data(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    if (!callback_info || callback_info->data_size != 7U)
        return;
    const uint64_t timestamp_ns = bhi3_s_sensor_timestamp(callback_info);
    struct bhi360_event_data_xyz data;
    bhi360_event_data_parse_xyz(callback_info->data_ptr, &data);
    if (!timestamp_ns || abs(data.x) >= 32760 || abs(data.y) >= 32760 || abs(data.z) >= 32760)
    {
        bhi3_s_invalidate_gyro_interval();
        return;
    }

    const float scale = get_sensor_dynamic_range_scaling(BHI360_SENSOR_ID_GYRO_RAW,
                                                         BHI360_GYRO_2000DPS) * DEG_TO_RAD;
    const float velocity[] = {data.x * scale, data.y * scale, data.z * scale};
    memcpy(bhi3_s_datas.angular_velocity, velocity, sizeof(velocity));
    if (ts_gyro_sensor_ns != timestamp_ns)
        bhi3_s_datas.gyro_unix_ns = 0U;
    ts_gyro_sensor_ns = timestamp_ns;
    if (!ts_acc_sensor_ns)
        return;
    if (timestamp_ns > ts_acc_sensor_ns + BHI3_ACCEL_ALIGNMENT_NS ||
        ts_acc_sensor_ns > timestamp_ns + BHI3_ACCEL_ALIGNMENT_NS)
    {
        bhi3_s_invalidate_gyro_interval();
        return;
    }

    pthread_mutex_lock(&ctx.lock);
    gyro_window_push(&gyro_window, timestamp_ns / 1000U, bhi3_s_datas.acceleration, velocity);
    pthread_mutex_unlock(&ctx.lock);
}

static void parse_mag_data(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    if (!callback_info || callback_info->data_size != 7U)
        return;
    const uint64_t timestamp_ns = bhi3_s_sensor_timestamp(callback_info);
    if (!timestamp_ns || timestamp_ns == ts_mag_sensor_ns)
        return;
    struct bhi360_event_data_xyz data;
    bhi360_event_data_parse_xyz(callback_info->data_ptr, &data);
    const float scale = get_sensor_dynamic_range_scaling(BHI360_SENSOR_ID_MAG_RAW, BHI3_MAG_RANGE_UT);
    const float magnetic[] = {data.x * scale, data.y * scale, data.z * scale};
    memcpy(bhi3_s_datas.magnetic, magnetic, sizeof(magnetic));
    ts_mag_sensor_ns = timestamp_ns;
    bhi3_s_datas.mag_unix_ns = 0U;
}

static void parse_pressure(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    float pressure_hpa;

    if (!callback_info)
    {
        bhi3_s_log_error("Null reference\r\n");
        return;
    }
    if (callback_info->data_size != 4U)
    {
        return;
    }

    /* 1 LSB = 1/128 Pa; convert to hPa. */
    const uint32_t pressure_counts = BHI360_LE2U24(callback_info->data_ptr);
    pressure_hpa = (float)pressure_counts / 12800.0f;

    const uint64_t sample_ns = bhi3_s_sensor_timestamp(callback_info);
    bhi3_s_datas.pressure_raw = pressure_hpa == 0.0f ? NAN : pressure_hpa;
    if (sample_ns == 0U || pressure_hpa == 0.0f)
    {
        bhi3_s_datas.pressure = NAN;
        pressure_window = (struct bhi3_s_pressure_window){ 0 };
        ts_baro_sensor_ns = 0U;
        bhi3_s_datas.pressure_unix_ns = 0U;
        return;
    }
    if (sample_ns == ts_baro_sensor_ns)
    {
        return;
    }
    if (ts_baro_sensor_ns == 0U || sample_ns < ts_baro_sensor_ns ||
        sample_ns - ts_baro_sensor_ns > BHI3_PRESSURE_MAX_GAP_NS)
    {
        bhi3_s_datas.pressure = NAN;
        pressure_window = (struct bhi3_s_pressure_window){ 0 };
    }
    else if (sample_ns / NS_PER_SEC != ts_baro_sensor_ns / NS_PER_SEC)
    {
        /* The crossing sample closes the old window and belongs to the new one. */
        bhi3_s_datas.pressure = pressure_window.started_at_boundary ?
            (float)(pressure_window.sum_hpa / pressure_window.count) : NAN;
        pressure_window = (struct bhi3_s_pressure_window){ .started_at_boundary = true };
    }
    pressure_window.sum_hpa += pressure_hpa;
    pressure_window.count++;
    ts_baro_sensor_ns = sample_ns;
    bhi3_s_datas.pressure_unix_ns = 0U;
}

static void parse_humidity(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    if (!callback_info || callback_info->data_size != 2U)
        return;

    /* 1 LSB = 1 percent relative humidity. */
    bhi3_s_datas.humidity = (float)callback_info->data_ptr[0];
}

static void parse_gyro_bias(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    pthread_mutex_lock(&ctx.lock);
    ctx.debug_counts.bias_callbacks++;
    if (callback_info && callback_info->data_size == 7U)
    {
        ctx.debug_counts.bias_valid++;
        const uint64_t now = bhi3_s_time_ns(CLOCK_MONOTONIC);
        if (ctx.last_bias_callback_ns && now >= ctx.last_bias_callback_ns)
        {
            const uint64_t gap = now - ctx.last_bias_callback_ns;
            if (gap > ctx.debug_counts.bias_max_callback_gap_ns)
                ctx.debug_counts.bias_max_callback_gap_ns = gap;
        }
        ctx.last_bias_callback_ns = now;
    }
    pthread_mutex_unlock(&ctx.lock);
    if (!callback_info || callback_info->data_size != 7U)
        return;
    struct bhi360_event_data_xyz data;
    bhi360_event_data_parse_xyz(callback_info->data_ptr, &data);
    const float scale = get_sensor_dynamic_range_scaling(BHI360_SENSOR_ID_GYRO_BIAS,
                                                        (float)BHI360_GYRO_2000DPS) * DEG_TO_RAD;
    bhi3_s_datas.gyro_bias[0] = data.x * scale;
    bhi3_s_datas.gyro_bias[1] = data.y * scale;
    bhi3_s_datas.gyro_bias[2] = data.z * scale;
    uint8_t status_id = BHI360_SENSOR_ID_GYRO_BIAS;
    if (!diagnostics.accuracy_seen[status_id])
        status_id = BHI360_SENSOR_ID_GYRO;
    bhi3_s_datas.gyro_bias_accuracy = diagnostics.accuracy_seen[status_id]
        ? diagnostics.accuracy[status_id] : BHI3_DIAGNOSTIC_ACCURACY_UNKNOWN;
    ts_gyro_bias_sensor_ns = bhi3_s_sensor_timestamp(callback_info);
    bhi3_s_datas.gyro_bias_unix_ns = 0U;
    struct bhi3_s_diagnostic record = {
        .timestamp_ns = ts_gyro_bias_sensor_ns, .kind = BHI3_DIAGNOSTIC_BSX,
        .sensor_id = BHI360_SENSOR_ID_GYRO_BIAS,
        .accuracy = bhi3_s_datas.gyro_bias_accuracy,
    };
    memcpy(record.offset, bhi3_s_datas.gyro_bias, sizeof(record.offset));
    bhi3_diagnostics_record(&diagnostics, record);
}

static void parse_game_rotation(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    if (!callback_info || callback_info->data_size != 11U)
        return;
    const uint64_t ts_ns = bhi3_s_sensor_timestamp(callback_info);
    struct bhi360_event_data_quaternion data;
    bhi360_event_data_parse_quaternion(callback_info->data_ptr, &data);
    if (!ts_ns)
        return;
    const float scale = 1.0f / 16384.0f;
    pending_game_rotation = (struct bhi3_s_game_rotation){
        .timestamp_ns = ts_ns,
        .quaternion = { data.w * scale, data.x * scale, data.y * scale, data.z * scale },
        .accuracy_rad = data.accuracy == 0U ? NAN : data.accuracy * scale,
    };
}

static void parse_temperature(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    if (!callback_info || callback_info->data_size != 3U)
        return;
    bhi3_s_datas.temperature = (float)BHI360_LE2S16(callback_info->data_ptr) / 100.0f;
    ts_temperature_sensor_ns = bhi3_s_sensor_timestamp(callback_info);
    bhi3_s_datas.temperature_unix_ns = 0U;
}

static const char *bhi3_s_accuracy_name(uint8_t accuracy)
{
    switch (accuracy)
    {
        case 0:
            return "Unreliable";
        case 1:
            return "Accuracy Low";
        case 2:
            return "Accuracy Medium";
        case 3:
            return "Accuracy High";
        default:
            return "Unknown";
    }
}

static void parse_meta_event(const struct bhi360_fifo_parse_data_info *callback_info, void *callback_ref)
{
    (void)callback_ref;
    uint8_t meta_event_type;
    uint8_t byte1;
    uint8_t byte2;
    const char *event_text;

    if ((callback_info == NULL) || (callback_info->data_ptr == NULL) || (callback_info->data_size < 3U))
        return;

    meta_event_type = callback_info->data_ptr[0];
    byte1 = callback_info->data_ptr[1];
    byte2 = callback_info->data_ptr[2];

    if (callback_info->sensor_id == BHI360_SYS_ID_META_EVENT)
    {
        event_text = "[META EVENT]";
    }
    else if (callback_info->sensor_id == BHI360_SYS_ID_META_EVENT_WU)
    {
        event_text = "[META EVENT WAKE UP]";
    }
    else
    {
        return;
    }

    switch (meta_event_type)
    {
        case BHI360_META_EVENT_FLUSH_COMPLETE:
            bhi3_s_log_info("%s Flush complete for sensor id %u (%s)\r\n", event_text, byte1, get_sensor_name(byte1));
            break;
        case BHI360_META_EVENT_SAMPLE_RATE_CHANGED:
            bhi3_s_log_info("%s Sample rate changed for sensor id %u (%s)\r\n", event_text, byte1, get_sensor_name(byte1));
            break;
        case BHI360_META_EVENT_POWER_MODE_CHANGED:
            bhi3_s_log_info("%s Power mode changed for sensor id %u (%s)\r\n", event_text, byte1, get_sensor_name(byte1));
            break;
        case BHI360_META_EVENT_SENSOR_STATUS:
        {
            bhi3_diagnostics_accuracy(&diagnostics, bhi3_s_sensor_timestamp(callback_info), byte1, byte2);
            bhi3_s_log_info("%s Accuracy for sensor id %u (%s) changed to %u (%s)\r\n",
                            event_text,
                            byte1,
                            get_sensor_name(byte1),
                            byte2,
                            bhi3_s_accuracy_name(byte2));
            break;
        }
        case BHI360_META_EVENT_SENSOR_ERROR:
            bhi3_s_log_error("%s Sensor id %u (%s) reported error 0x%02X\r\n", event_text, byte1, get_sensor_name(byte1), byte2);
            break;
        case BHI360_META_EVENT_SYSTEM_ERROR:
            bhi3_s_log_error("%s System error register 0x%02X, interrupt state 0x%02X\r\n", event_text, byte1, byte2);
            break;
        case BHI360_META_EVENT_MAG_DISTORTION:
            bhi3_s_log_info("%s Magnetic distortion for sensor id %u changed to %u\r\n", event_text, byte1, byte2);
            break;
        case BHI360_META_EVENT_IMU_SATURATION:
            bhi3_s_log_warning("%s IMU saturation for sensor id %u\r\n", event_text, byte1);
            bhi3_s_invalidate_gyro_interval();
            break;
        case BHI360_META_EVENT_FIFO_OVERFLOW:
            bhi3_s_log_warning("%s FIFO overflow\r\n", event_text);
            bhi3_s_invalidate_gyro_interval();
            break;
        case BHI360_META_EVENT_DYNAMIC_RANGE_CHANGED:
            bhi3_s_log_info("%s Dynamic range changed for sensor id %u (%s)\r\n", event_text, byte1, get_sensor_name(byte1));
            break;
        case BHI360_META_EVENT_FIFO_WATERMARK:
            bhi3_s_log_info("%s FIFO watermark reached\r\n", event_text);
            break;
        case BHI360_META_EVENT_INITIALIZED:
            bhi3_s_log_info("%s Firmware initialized. Firmware version %u\r\n", event_text, ((uint16_t)byte2 << 8) | byte1);
            break;
        case BHI360_META_EVENT_RESET:
            bhi3_s_log_warning("%s Reset event\r\n", event_text);
            bhi3_s_request_recovery(BHI3_REASON_RESET, BHI360_E_IO);
            break;
        case BHI360_META_EVENT_INTERNAL_STATUS:
            /* Ignore repetitive internal status event to avoid noisy logging. */
            break;
        default:
            bhi3_s_log_warning("%s Unknown meta event with id: %u\r\n", event_text, meta_event_type);
            break;
    }
}

#ifndef NOUSE_MAIN
int main(int argc, char **argv)
{
    if (argc != 3)
    {
        fprintf(stderr, "Usage: %s GPIOCHIP GPIO_OFFSET\n", argv[0]);
        return 1;
    }
    return bhi3_s_init(BHI3_DEFAULT_FIFO_LATENCY_MS, argv[1],
                      (unsigned int)strtoul(argv[2], NULL, 10)) != 0;
}
#endif

#else

#ifndef NOUSE_MAIN
int main(void)
{
    return 0;
}
#endif

#endif
