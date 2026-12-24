package org.pizero.bikecomputer.bridge;

import android.Manifest;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.location.GnssStatus;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.PowerManager;
import android.os.SystemClock;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import static org.pizero.bikecomputer.bridge.BridgeJson.json;
import static org.pizero.bikecomputer.bridge.BridgeJson.put;

/** Standard SDK acquisition; no board-specific APIs or attitude calculations. */
final class AndroidSources implements SensorEventListener, LocationListener, AutoCloseable {
    private static final String UNCALIBRATED_MAGNETIC_FIELD = "magnetic_field_uncalibrated";
    static final String[] KINDS = {"gnss", "acceleration", "gyroscope", "gyroscope_uncalibrated",
        "rotation_vector", "game_rotation_vector", "magnetic_field", UNCALIBRATED_MAGNETIC_FIELD,
        "pressure", "ambient_temperature", "light", "battery"};
    private static final Map<String, Integer> SENSOR_TYPES = new LinkedHashMap<>();
    static {
        SENSOR_TYPES.put("acceleration", Sensor.TYPE_ACCELEROMETER);
        SENSOR_TYPES.put("gyroscope", Sensor.TYPE_GYROSCOPE);
        SENSOR_TYPES.put("gyroscope_uncalibrated", Sensor.TYPE_GYROSCOPE_UNCALIBRATED);
        SENSOR_TYPES.put("rotation_vector", Sensor.TYPE_ROTATION_VECTOR);
        SENSOR_TYPES.put("game_rotation_vector", Sensor.TYPE_GAME_ROTATION_VECTOR);
        SENSOR_TYPES.put("magnetic_field", Sensor.TYPE_MAGNETIC_FIELD);
        SENSOR_TYPES.put(UNCALIBRATED_MAGNETIC_FIELD, Sensor.TYPE_MAGNETIC_FIELD_UNCALIBRATED);
        SENSOR_TYPES.put("pressure", Sensor.TYPE_PRESSURE);
        SENSOR_TYPES.put("ambient_temperature", Sensor.TYPE_AMBIENT_TEMPERATURE);
        SENSOR_TYPES.put("light", Sensor.TYPE_LIGHT);
    }

    private final Context context;
    private final SensorManager sensorManager;
    private final LocationManager locationManager;
    private final BatteryManager batteryManager;
    private final PowerManager.WakeLock wake;
    private final HandlerThread thread = new HandlerThread("bridge-sensors");
    private final Handler handler;
    private final Map<String, Sensor> sensors = new HashMap<>();
    private final Map<String, JSONObject> capabilities = new LinkedHashMap<>();
    private final Map<String, JSONObject> samples = new HashMap<>();
    private final Map<String, Long> sequences = new HashMap<>();
    private final Map<String, Long> epochs = new HashMap<>();
    private final Set<String> active = new HashSet<>();
    private final String session = UUID.randomUUID().toString();
    private Integer satellitesUsed;
    private Integer satellitesTotal;
    private boolean closed;
    private boolean gpsRegistered;
    private final Map<String, GyroIntegral> gyroIntegrals = new HashMap<>();

    AndroidSources(Context context) {
        this.context = context;
        sensorManager = context.getSystemService(SensorManager.class);
        locationManager = context.getSystemService(LocationManager.class);
        batteryManager = context.getSystemService(BatteryManager.class);
        wake = context.getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "pizero:bridge");
        String installation = context.getSharedPreferences("bridge", Context.MODE_PRIVATE).getString("installation", null);
        if (installation == null) {
            installation = UUID.randomUUID().toString();
            context.getSharedPreferences("bridge", Context.MODE_PRIVATE).edit().putString("installation", installation).apply();
        }
        for (String kind : KINDS) {
            sequences.put(kind, 0L);
            epochs.put(kind, 0L);
            Sensor sensor = SENSOR_TYPES.containsKey(kind) ? sensorManager.getDefaultSensor(SENSOR_TYPES.get(kind)) : null;
            if (sensor != null) sensors.put(kind, sensor);
            boolean present = kind.equals("battery") || (kind.equals("gnss")
                ? locationManager.getAllProviders().contains(LocationManager.GPS_PROVIDER) : sensor != null);
            JSONObject capability = json("present", present, "implemented", true,
                "permission", kind.equals("gnss") ? locationPermission() : "not_required",
                "state", "stopped", "source_id", installation + ":" + kind);
            if (sensor != null) put(capability, "reporting_mode",
                sensor.getReportingMode() == Sensor.REPORTING_MODE_ON_CHANGE ? "on_change" : "continuous");
            if (kind.equals("gyroscope") || kind.equals("gyroscope_uncalibrated")) {
                gyroIntegrals.put(kind, new GyroIntegral());
                put(capability, "gyro_integral", true);
            }
            capabilities.put(kind, capability);
        }
        thread.start();
        handler = new Handler(thread.getLooper());
        handler.postDelayed(refreshOnChange, 1000);
    }

    String session() { return session; }
    synchronized JSONObject capabilities() { return copy(new JSONObject(capabilities)); }

    private String locationPermission() {
        return context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
            ? "granted" : "denied";
    }

    void subscribe(Set<String> kinds) {
        Set<String> requested = new HashSet<>(kinds);
        handler.post(() -> applySubscriptions(requested));
    }

    void refreshPermissions() {
        handler.post(() -> {
            synchronized (this) {
                if (closed) return;
                put(capabilities.get("gnss"), "permission", locationPermission());
                if (active.contains("gnss")) {
                    stopGps();
                    samples.remove("gnss");
                    epochs.put("gnss", epochs.get("gnss") + 1);
                    startGps();
                }
            }
        });
    }

    private final Runnable refreshOnChange = new Runnable() {
        @Override public void run() {
            synchronized (AndroidSources.this) {
                if (closed) return;
                for (String kind : active) {
                    Sensor sensor = sensors.get(kind);
                    if (sensor == null || sensor.getReportingMode() != Sensor.REPORTING_MODE_ON_CHANGE) continue;
                    JSONObject sample = samples.get(kind);
                    if (sample == null || SystemClock.elapsedRealtimeNanos() - sample.optLong("measured_at_ns") < 1000000000L) continue;
                    // Request a new activation observation, retaining the timestamp supplied by the driver.
                    samples.remove(kind);
                    sensorManager.unregisterListener(AndroidSources.this, sensor);
                    boolean registered = sensorManager.registerListener(AndroidSources.this, sensor, 20000, handler);
                    state(kind, registered ? "running" : "unavailable", registered ? null : "registration_failed");
                }
            }
            handler.postDelayed(this, 1000);
        }
    };

    private synchronized void applySubscriptions(Set<String> requested) {
        if (closed) return;
        for (String kind : KINDS) {
            if (requested.contains(kind) == active.contains(kind)) continue;
            samples.remove(kind);
            GyroIntegral gyro = gyroIntegrals.get(kind);
            if (gyro != null) gyro.reset();
            if (!requested.contains(kind)) {
                active.remove(kind);
                if (sensors.containsKey(kind)) sensorManager.unregisterListener(this, sensors.get(kind));
                if (kind.equals("gnss")) stopGps();
                state(kind, "stopped", null);
                continue;
            }
            active.add(kind);
            epochs.put(kind, epochs.get(kind) + 1);
            if (!capabilities.get(kind).optBoolean("present")) continue;
            if (kind.equals("gnss")) startGps();
            else if (kind.equals("battery")) state(kind, "running", null);
            else {
                boolean registered = sensorManager.registerListener(this, sensors.get(kind), 20000, handler);
                state(kind, registered ? "running" : "unavailable", registered ? null : "registration_failed");
            }
        }
        if (!active.isEmpty() && !wake.isHeld()) wake.acquire();
        else if (active.isEmpty() && wake.isHeld()) wake.release();
    }

    private void startGps() {
        put(capabilities.get("gnss"), "permission", locationPermission());
        if (!locationPermission().equals("granted")) {
            state("gnss", "unavailable", "fine_location_required");
            return;
        }
        try {
            locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1000, 0, this, thread.getLooper());
            gpsRegistered = true;
            locationManager.registerGnssStatusCallback(gnss, handler);
            state("gnss", locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER) ? "running" : "unavailable", null);
        } catch (SecurityException error) {
            stopGps();
            put(capabilities.get("gnss"), "permission", "denied");
            state("gnss", "unavailable", "permission_denied");
        } catch (IllegalArgumentException error) {
            stopGps();
            state("gnss", "unavailable", "provider_unavailable");
        }
    }

    private void stopGps() {
        if (gpsRegistered) {
            locationManager.removeUpdates(this);
            locationManager.unregisterGnssStatusCallback(gnss);
            gpsRegistered = false;
        }
        satellitesUsed = null;
        satellitesTotal = null;
    }

    private final GnssStatus.Callback gnss = new GnssStatus.Callback() {
        @Override public void onSatelliteStatusChanged(GnssStatus status) {
            synchronized (AndroidSources.this) {
                satellitesTotal = status.getSatelliteCount();
                int used = 0;
                for (int index = 0; index < status.getSatelliteCount(); index++) if (status.usedInFix(index)) used++;
                satellitesUsed = used;
            }
        }
        @Override public void onStopped() {
            synchronized (AndroidSources.this) {
                samples.remove("gnss");
                satellitesUsed = null;
                satellitesTotal = null;
                if (active.contains("gnss")) state("gnss", "unavailable", "provider_stopped");
            }
        }
        @Override public void onStarted() {
            synchronized (AndroidSources.this) {
                if (active.contains("gnss")) state("gnss", "running", null);
            }
        }
    };

    private void state(String kind, String value, String reason) {
        JSONObject capability = capabilities.get(kind);
        put(capability, "state", value);
        put(capability, "reason", reason);
    }

    @Override public synchronized void onSensorChanged(SensorEvent event) {
        for (Map.Entry<String, Sensor> entry : sensors.entrySet()) {
            String kind = entry.getKey();
            if (entry.getValue() != event.sensor || !active.contains(kind)) continue;
            JSONObject values;
            if (kind.equals("pressure")) values = json("pressure_pa", event.values[0] * 100.0);
            else if (kind.equals("ambient_temperature")) values = json("temperature_c", event.values[0]);
            else if (kind.equals("light")) values = json("illuminance_lux", event.values[0]);
            else if (kind.equals("rotation_vector") || kind.equals("game_rotation_vector")) {
                float[] quaternion = new float[4];
                SensorManager.getQuaternionFromVector(quaternion, event.values);
                values = json("w", quaternion[0], "x", quaternion[1], "y", quaternion[2], "z", quaternion[3]);
            } else {
                if (event.values.length < 3) return;
                values = json("x", event.values[0], "y", event.values[1], "z", event.values[2]);
                if ((kind.equals("gyroscope_uncalibrated") || kind.equals(UNCALIBRATED_MAGNETIC_FIELD))
                        && event.values.length >= 6) {
                    put(values, "bias_x", event.values[3]);
                    put(values, "bias_y", event.values[4]);
                    put(values, "bias_z", event.values[5]);
                }
            }
            JSONObject quality = json("valid", true, "accuracy", event.accuracy,
                "coordinate_frame", "android_device", "reporting_mode", capabilities.get(kind).optString("reporting_mode"));
            if (kind.equals("acceleration")) put(quality, "includes_gravity", true);
            if (kind.equals("rotation_vector") || kind.equals("game_rotation_vector")) {
                put(quality, "reference_frame", kind.equals("rotation_vector") ? "magnetic_enu" : "relative_gravity");
                if (kind.equals("rotation_vector") && event.values.length > 4 && event.values[4] >= 0) {
                    put(quality, "heading_accuracy_rad", event.values[4]);
                }
            }
            record(kind, event.timestamp, values, quality);
            return;
        }
    }

    @Override public void onAccuracyChanged(Sensor sensor, int accuracy) { }

    @Override public synchronized void onLocationChanged(Location location) {
        if (!active.contains("gnss")) return;
        Integer used = satellitesUsed;
        Bundle extras = location.getExtras();
        if (used == null && extras != null && extras.containsKey("satellites")) {
            int count = extras.getInt("satellites", -1);
            if (count >= 0) used = count;
        }
        Double mslAltitude = Build.VERSION.SDK_INT >= 34 && location.hasMslAltitude()
            ? location.getMslAltitudeMeters() : null;
        JSONObject values = json("latitude_deg", location.getLatitude(), "longitude_deg", location.getLongitude(),
            "altitude_m", location.hasAltitude() ? location.getAltitude() : null,
            "msl_altitude_m", mslAltitude,
            "speed_m_s", location.hasSpeed() ? location.getSpeed() : null,
            "bearing_deg", location.hasBearing() ? location.getBearing() : null,
            "utc_time_ms", location.getTime(), "horizontal_accuracy_m", location.hasAccuracy() ? location.getAccuracy() : null,
            "vertical_accuracy_m", location.hasVerticalAccuracy() ? location.getVerticalAccuracyMeters() : null,
            "speed_accuracy_m_s", location.hasSpeedAccuracy() ? location.getSpeedAccuracyMetersPerSecond() : null,
            "bearing_accuracy_deg", location.hasBearingAccuracy() ? location.getBearingAccuracyDegrees() : null,
            "used_satellites", used, "total_satellites", satellitesTotal);
        // Android Location does not expose fix dimension or DOP; leave them absent.
        record("gnss", location.getElapsedRealtimeNanos(), values, json("valid", true, "fix_valid", true,
            "is_mock", Build.VERSION.SDK_INT >= 31 ? location.isMock() : location.isFromMockProvider()));
        state("gnss", "running", null);
    }

    @Override public synchronized void onProviderDisabled(String provider) {
        if (!active.contains("gnss")) return;
        samples.remove("gnss");
        state("gnss", "unavailable", "location_disabled");
    }
    @Override public synchronized void onProviderEnabled(String provider) {
        if (active.contains("gnss")) state("gnss", "running", null);
    }
    @Override public void onStatusChanged(String provider, int status, Bundle extras) { }

    private void record(String kind, long measured, JSONObject values, JSONObject quality) {
        JSONObject previous = samples.get(kind);
        if (previous != null && measured <= previous.optLong("measured_at_ns")) return;
        GyroIntegral gyro = gyroIntegrals.get(kind);
        if (gyro != null && gyro.record(measured, values.optDouble("x"), values.optDouble("y"), values.optDouble("z"))) {
            // Cumulative radians retain all events across independent client read periods.
            put(values, "integral", json("x", gyro.angle(0), "y", gyro.angle(1), "z", gyro.angle(2),
                "segment", gyro.segment()));
        }
        long seq = sequences.get(kind) + 1;
        sequences.put(kind, seq);
        samples.put(kind, json("session_id", session, "source_id", capabilities.get(kind).optString("source_id"),
            "backend", "android_standard", "kind", kind, "stream_epoch", epochs.get(kind), "seq", seq,
            "clock_id", "android_elapsed_realtime", "measured_at_ns", measured, "values", values, "quality", quality));
    }

    synchronized JSONObject sample(String kind) {
        if (!active.contains(kind)) return null;
        if (kind.equals("battery")) readBattery();
        JSONObject sample = samples.get(kind);
        // Copy the envelope: each client's send timestamp is independent of acquisition.
        return sample == null ? null : copy(sample);
    }

    private void readBattery() {
        Intent status = context.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        if (status == null) {
            samples.remove("battery");
            state("battery", "unavailable", "battery_status_unavailable");
            return;
        }
        int level = status.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
        int scale = status.getIntExtra(BatteryManager.EXTRA_SCALE, -1);
        boolean hasPlugged = status.hasExtra(BatteryManager.EXTRA_PLUGGED);
        int plugged = status.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
        JSONArray sources = new JSONArray();
        if ((plugged & BatteryManager.BATTERY_PLUGGED_AC) != 0) sources.put("ac");
        if ((plugged & BatteryManager.BATTERY_PLUGGED_USB) != 0) sources.put("usb");
        if ((plugged & BatteryManager.BATTERY_PLUGGED_WIRELESS) != 0) sources.put("wireless");
        if (Build.VERSION.SDK_INT >= 33 && (plugged & BatteryManager.BATTERY_PLUGGED_DOCK) != 0) sources.put("dock");
        int rawStatus = status.getIntExtra(BatteryManager.EXTRA_STATUS, BatteryManager.BATTERY_STATUS_UNKNOWN);
        long remaining = Build.VERSION.SDK_INT >= 28 ? batteryManager.computeChargeTimeRemaining() : -1;
        JSONObject values = json("battery_percentage", level >= 0 && scale > 0 ? 100.0 * level / scale : null,
            "charge_state", chargeState(rawStatus), "external_power_connected", hasPlugged ? plugged != 0 : null,
            "power_sources", hasPlugged ? sources : null,
            "battery_voltage_v", extra(status, BatteryManager.EXTRA_VOLTAGE, 1000),
            "battery_temperature_c", extra(status, BatteryManager.EXTRA_TEMPERATURE, 10),
            "battery_current_a", property(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW, 1000000),
            "battery_average_current_a", property(BatteryManager.BATTERY_PROPERTY_CURRENT_AVERAGE, 1000000),
            "remaining_charge_ah", property(BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER, 1000000),
            "charge_time_remaining_s", remaining >= 0 ? remaining / 1000.0 : null,
            "health", health(status.getIntExtra(BatteryManager.EXTRA_HEALTH, BatteryManager.BATTERY_HEALTH_UNKNOWN)),
            "cycle_count", Build.VERSION.SDK_INT >= 34 ? extra(status, BatteryManager.EXTRA_CYCLE_COUNT, 1) : null,
            "charge_rate_class", "unknown");
        // Sticky state and fresh properties have different update cadences; preserve provenance.
        record("battery", SystemClock.elapsedRealtimeNanos(), values,
            json("valid", true, "is_charging", batteryManager.isCharging(),
                "state_source", "sticky_battery_changed", "properties_source", "battery_manager"));
        if (!capabilities.get("battery").optString("state").equals("running")) state("battery", "running", null);
    }

    private Object property(int id, double divisor) {
        int value = batteryManager.getIntProperty(id);
        return value == Integer.MIN_VALUE ? null : value / divisor;
    }

    private static Object extra(Intent intent, String key, double divisor) {
        return intent.hasExtra(key) ? intent.getIntExtra(key, 0) / divisor : null;
    }

    private static String chargeState(int status) {
        switch (status) {
            case BatteryManager.BATTERY_STATUS_CHARGING: return "charging";
            case BatteryManager.BATTERY_STATUS_DISCHARGING: return "discharging";
            case BatteryManager.BATTERY_STATUS_NOT_CHARGING: return "not_charging";
            case BatteryManager.BATTERY_STATUS_FULL: return "full";
            default: return "unknown";
        }
    }

    private static String health(int health) {
        switch (health) {
            case BatteryManager.BATTERY_HEALTH_GOOD: return "good";
            case BatteryManager.BATTERY_HEALTH_OVERHEAT: return "overheat";
            case BatteryManager.BATTERY_HEALTH_DEAD: return "dead";
            case BatteryManager.BATTERY_HEALTH_OVER_VOLTAGE: return "over_voltage";
            case BatteryManager.BATTERY_HEALTH_UNSPECIFIED_FAILURE: return "unspecified_failure";
            case BatteryManager.BATTERY_HEALTH_COLD: return "cold";
            default: return "unknown";
        }
    }

    private static JSONObject copy(JSONObject object) {
        try { return new JSONObject(object.toString()); }
        catch (JSONException error) { throw new IllegalStateException(error); }
    }

    @Override public void close() {
        synchronized (this) {
            closed = true;
            sensorManager.unregisterListener(this);
            stopGps();
            active.clear();
            samples.clear();
            if (wake.isHeld()) wake.release();
        }
        handler.removeCallbacksAndMessages(null);
        thread.quitSafely();
    }
}
