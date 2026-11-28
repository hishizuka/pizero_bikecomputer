#ifndef BHI3_DIAGNOSTICS_H
#define BHI3_DIAGNOSTICS_H

#include <stdbool.h>
#include <stdint.h>

#define BHI3_DIAGNOSTIC_CAPACITY 128U
#define BHI3_DIAGNOSTIC_BSX 0U
#define BHI3_DIAGNOSTIC_ACCURACY 1U
#define BHI3_DIAGNOSTIC_ACCURACY_UNKNOWN UINT8_MAX

struct bhi3_s_diagnostic
{
    uint64_t timestamp_ns;
    float offset[3];
    uint8_t kind;
    uint8_t sensor_id;
    uint8_t accuracy;
};

struct bhi3_diagnostics
{
    bool accuracy_seen[256];
    uint8_t accuracy[256];
    struct bhi3_s_diagnostic records[BHI3_DIAGNOSTIC_CAPACITY];
    uint16_t count;
    uint32_t dropped;
};

static inline void bhi3_diagnostics_record(struct bhi3_diagnostics *state,
                                          struct bhi3_s_diagnostic record)
{
    if (state->count == BHI3_DIAGNOSTIC_CAPACITY)
    {
        state->dropped++;
        return;
    }
    state->records[state->count++] = record;
}

static inline void bhi3_diagnostics_accuracy(struct bhi3_diagnostics *state,
                                            uint64_t timestamp_ns, uint8_t sensor_id,
                                            uint8_t accuracy)
{
    if (state->accuracy_seen[sensor_id] && state->accuracy[sensor_id] == accuracy)
        return;
    state->accuracy_seen[sensor_id] = true;
    state->accuracy[sensor_id] = accuracy;
    bhi3_diagnostics_record(state, (struct bhi3_s_diagnostic){
        .timestamp_ns = timestamp_ns, .kind = BHI3_DIAGNOSTIC_ACCURACY,
        .sensor_id = sensor_id, .accuracy = accuracy,
    });
}

#endif
