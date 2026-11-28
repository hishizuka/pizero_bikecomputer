#ifndef BHI3_RECOVERY_H
#define BHI3_RECOVERY_H

#include <stdbool.h>
#include <stdint.h>

#define BHI3_RECOVERY_MAX_ATTEMPTS 3U
#define BHI3_CLOCK_FAILURE_LIMIT 8U
#define BHI3_CLOCK_FAILURE_NS UINT64_C(2000000000)
#define BHI3_RECOVERY_STREAM_TIMEOUT_NS UINT64_C(15000000000)
#define BHI3_RECOVERY_EVENT_CAPACITY 32U

enum bhi3_recovery_reason {
    BHI3_REASON_RESET = 1,
    BHI3_REASON_CLOCK,
    BHI3_REASON_FIFO,
    BHI3_REASON_STREAM_TIMEOUT,
};

enum bhi3_recovery_event_kind {
    BHI3_EVENT_RESET = 1,
    BHI3_EVENT_RECOVERY_STARTED,
    BHI3_EVENT_RECOVERED,
    BHI3_EVENT_RECOVERY_FAILED,
    BHI3_EVENT_RECOVERY_EXHAUSTED,
};

struct bhi3_s_recovery_event {
    uint64_t monotonic_ns;
    uint64_t duration_ns;
    uint32_t attempt;
    uint8_t kind;
    uint8_t reason;
    int8_t error;
};

/* Owned by the device worker once it starts. */
struct bhi3_recovery {
    bool monitoring;
    bool pending;
    bool awaiting_data;
    uint8_t reason;
    int8_t error;
    uint32_t attempts;
    uint32_t clock_failures;
    uint64_t clock_failed_since_ns;
    uint64_t started_ns;
    uint64_t booted_ns;
};

static inline bool bhi3_recovery_request(struct bhi3_recovery *state, uint8_t reason, int8_t error)
{
    if (!state->monitoring || state->pending)
        return false;
    state->pending = true;
    state->reason = reason;
    state->error = error;
    return true;
}

static inline bool bhi3_recovery_begin(struct bhi3_recovery *state, uint64_t now_ns)
{
    if (!state->pending || state->attempts >= BHI3_RECOVERY_MAX_ATTEMPTS)
        return false;
    state->pending = false;
    state->monitoring = false;
    state->awaiting_data = true;
    state->attempts++;
    state->started_ns = now_ns;
    state->clock_failures = 0U;
    state->clock_failed_since_ns = 0U;
    return true;
}

static inline bool bhi3_recovery_clock_failed(struct bhi3_recovery *state, uint64_t now_ns)
{
    if (state->clock_failures++ == 0U)
        state->clock_failed_since_ns = now_ns;
    return state->clock_failures >= BHI3_CLOCK_FAILURE_LIMIT &&
           now_ns - state->clock_failed_since_ns >= BHI3_CLOCK_FAILURE_NS;
}

static inline void bhi3_recovery_clock_ok(struct bhi3_recovery *state)
{
    state->clock_failures = 0U;
    state->clock_failed_since_ns = 0U;
}

static inline bool bhi3_recovery_stream_timed_out(const struct bhi3_recovery *state, uint64_t now_ns)
{
    return state->awaiting_data && !state->pending &&
           now_ns - state->booted_ns >= BHI3_RECOVERY_STREAM_TIMEOUT_NS;
}

#endif
