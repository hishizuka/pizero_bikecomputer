#ifndef __BHI3_S
#define __BHI3_S

#ifdef __cplusplus
extern "C" {
#endif

#include <stdlib.h>
#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <inttypes.h>
#include "../gyro_window.h"
#include "bhi3_diagnostics.h"
#include "bhi3_recovery.h"

#define BHI3_DEFAULT_FIFO_LATENCY_MS 500U

/* C-layer totals for distinguishing reception, clock mapping and host draining. */
struct bhi3_s_debug_counts
{
    uint64_t bias_callbacks;
    uint64_t bias_max_callback_gap_ns;
    uint64_t bias_valid;
    uint64_t bias_timestamped;
    uint64_t bias_queued;
    uint64_t bias_taken;
    uint64_t clock_errors;
    uint64_t clock_rejected;
    uint64_t dropped;
};


struct bhi3_s_game_rotation
{
    uint64_t timestamp_ns;
    float quaternion[4];
    float accuracy_rad;
};

typedef struct bhi3_s_data
{
    float acceleration[3];
    uint64_t acc_unix_ns;
    float angular_velocity[3];
    uint64_t gyro_unix_ns;
    float gyro_bias[3];
    uint64_t gyro_bias_unix_ns;
    uint8_t gyro_bias_accuracy;
    float magnetic[3];
    uint64_t mag_unix_ns;

    /* Environment */
    uint64_t pressure_unix_ns;
    float pressure_raw;
    float pressure;
    float temperature;
    uint64_t temperature_unix_ns;
    float humidity;
} bhi3_s_data;

#ifdef USE_BHI3_S

#include "common.h"

int8_t bhi3_s_init(uint32_t fifo_latency_ms, const char *gpiochip_path, unsigned int irq_offset);
bool bhi3_s_take_game_rotation(struct bhi3_s_game_rotation *sample);
uint16_t bhi3_s_take_diagnostics(struct bhi3_s_diagnostic *records);
uint16_t bhi3_s_take_recovery_events(struct bhi3_s_recovery_event *events);
void bhi3_s_read_debug_counts(struct bhi3_s_debug_counts *counts);
int8_t bhi3_s_read_physical_sensors(uint64_t *mask);
void bhi3_s_read_data(bhi3_s_data *data);
int8_t bhi3_s_read_gyro_interval(struct gyro_interval *sample);
bool bhi3_s_ready();
int8_t bhi3_s_last_error();
bool bhi3_s_is_bhi385(void);
void bhi3_s_close();

#else
uint16_t bhi3_s_take_recovery_events(struct bhi3_s_recovery_event *events) { (void)events; return 0; }
void bhi3_s_read_debug_counts(struct bhi3_s_debug_counts *counts) { *counts = (struct bhi3_s_debug_counts){0}; }
bool bhi3_s_take_game_rotation(struct bhi3_s_game_rotation *sample) { (void)sample; return false; }
uint16_t bhi3_s_take_diagnostics(struct bhi3_s_diagnostic *records) { (void)records; return 0; }
int8_t bhi3_s_read_physical_sensors(uint64_t *mask) { (void)mask; return -1; }
int8_t bhi3_s_init(uint32_t fifo_latency_ms, const char *gpiochip_path, unsigned int irq_offset) {
    (void)fifo_latency_ms;
    (void)gpiochip_path;
    (void)irq_offset;
    //printf("no sensor bhi3_s\n");
    return -1;
}
void bhi3_s_read_data(bhi3_s_data *data) {};
int8_t bhi3_s_read_gyro_interval(struct gyro_interval *sample) { (void)sample; return -1; }
bool bhi3_s_ready() { return false; }
int8_t bhi3_s_last_error() { return -1; }
bool bhi3_s_is_bhi385(void) { return false; }
void bhi3_s_close() {};

#endif

#ifdef __cplusplus
}
#endif

#endif
