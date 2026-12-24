package org.pizero.bikecomputer.bridge;

import java.util.Arrays;

/** Integrates angular velocity in radians per second on the sensor clock. */
final class GyroIntegral {
    private static final long MAX_GAP_NS = 100_000_000L;
    private long timestamp = -1;
    private long segment;
    private final double[] previousRate = new double[3];
    private final double[] angle = new double[3];

    void reset() {
        timestamp = -1;
        segment++;
        Arrays.fill(angle, 0.0);
    }

    boolean record(long measured, double x, double y, double z) {
        double[] rate = {x, y, z};
        for (double value : rate) {
            if (!Double.isFinite(value)) {
                reset();
                return false;
            }
        }
        long dt = measured - timestamp;
        if (timestamp >= 0 && dt > MAX_GAP_NS) reset();
        if (timestamp >= 0) {
            for (int axis = 0; axis < 3; axis++) {
                angle[axis] += (previousRate[axis] + rate[axis]) * 0.5 * dt / 1e9;
            }
        }
        System.arraycopy(rate, 0, previousRate, 0, 3);
        timestamp = measured;
        return true;
    }

    double angle(int axis) {
        return angle[axis];
    }

    long segment() {
        return segment;
    }
}
