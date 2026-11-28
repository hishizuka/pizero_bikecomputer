#ifndef BOSCH_GYRO_WINDOW_H
#define BOSCH_GYRO_WINDOW_H

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

struct gyro_interval {
    float acceleration[3];
    float angular_velocity[3];
    uint64_t end_us;
    uint32_t dt_us;
    bool continuous;
};

struct gyro_window {
    float previous[3];
    float acceleration[3];
    double angle[3];
    uint64_t previous_us;
    uint64_t end_us;
    uint64_t dt_us;
    bool have_previous;
    bool delivered;
    bool invalid;
};

static inline void gyro_window_invalidate(struct gyro_window *window)
{
    window->have_previous = false;
    window->delivered = false;
    window->invalid = true;
    window->dt_us = 0;
    memset(window->angle, 0, sizeof(window->angle));
}

static inline void gyro_window_push(struct gyro_window *window, uint64_t timestamp_us,
                                    const float acceleration[3], const float velocity[3])
{
    for (unsigned axis = 0; axis < 3; axis++) {
        if (!isfinite(acceleration[axis]) || !isfinite(velocity[axis])) {
            gyro_window_invalidate(window);
            return;
        }
    }
    if (window->have_previous &&
        (timestamp_us <= window->previous_us ||
         timestamp_us - window->previous_us < 10000U ||
         timestamp_us - window->previous_us > 30000U))
        gyro_window_invalidate(window);

    if (window->have_previous) {
        uint64_t dt_us = timestamp_us - window->previous_us;
        for (unsigned axis = 0; axis < 3; axis++) {
            window->angle[axis] += 0.5 * (window->previous[axis] + velocity[axis]) *
                                   (double)dt_us / 1000000.0;
        }
        window->dt_us += dt_us;
        window->end_us = timestamp_us;
        memcpy(window->acceleration, acceleration, sizeof(window->acceleration));
    }
    memcpy(window->previous, velocity, sizeof(window->previous));
    window->previous_us = timestamp_us;
    window->have_previous = true;
}

static inline int8_t gyro_window_take(struct gyro_window *window, struct gyro_interval *sample)
{
    int8_t result = 0;
    if (window->invalid || window->dt_us > UINT32_MAX) {
        window->delivered = false;
        result = -1;
    } else if (window->dt_us) {
        memcpy(sample->acceleration, window->acceleration, sizeof(sample->acceleration));
        for (unsigned axis = 0; axis < 3; axis++) {
            sample->angular_velocity[axis] = window->angle[axis] * 1000000.0 / window->dt_us;
        }
        sample->end_us = window->end_us;
        sample->dt_us = window->dt_us;
        sample->continuous = window->delivered;
        window->delivered = window->have_previous && window->previous_us == window->end_us;
        result = 1;
    }
    memset(window->angle, 0, sizeof(window->angle));
    window->dt_us = 0;
    window->invalid = false;
    return result;
}

#endif
