package org.pizero.bikecomputer.bridge;

import android.Manifest;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothGatt;
import android.bluetooth.BluetoothGattCallback;
import android.bluetooth.BluetoothGattCharacteristic;
import android.bluetooth.BluetoothGattDescriptor;
import android.bluetooth.BluetoothGattService;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothProfile;
import android.bluetooth.le.ScanCallback;
import android.bluetooth.le.ScanRecord;
import android.bluetooth.le.ScanResult;
import android.bluetooth.le.ScanSettings;
import android.content.Context;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.ParcelUuid;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.SparseArray;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;
import java.util.function.Consumer;
import static org.pizero.bikecomputer.bridge.BridgeJson.json;
import static org.pizero.bikecomputer.bridge.BridgeJson.put;

/** Standard GATT I/O only. Profile decoding and reconnection belong to Python. */
final class AndroidBLE implements AutoCloseable {
    private static final UUID CCCD = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb");
    private final Context context;
    private final BluetoothAdapter adapter;
    private final HandlerThread thread = new HandlerThread("bridge-ble");
    private final Handler handler;
    private final PowerManager.WakeLock wake;
    private final ArrayList<Session> sessions = new ArrayList<>();
    private final ArrayList<Scan> scans = new ArrayList<>();
    private android.bluetooth.le.BluetoothLeScanner scanner;
    private boolean closed;
    final AndroidGadgetbridge gadgetbridge;
    final AndroidBluetooth bluetooth;

    AndroidBLE(Context context) {
        this.context = context;
        BluetoothManager manager = context.getSystemService(BluetoothManager.class);
        adapter = manager == null ? null : manager.getAdapter();
        wake = context.getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "pizero:ble");
        thread.start();
        handler = new Handler(thread.getLooper());
        gadgetbridge = new AndroidGadgetbridge(context, adapter, handler, this::updateWake);
        bluetooth = new AndroidBluetooth(context, adapter);
    }

    JSONObject capabilities() {
        boolean permitted = permitted();
        boolean enabled = false;
        try { enabled = permitted && adapter != null && adapter.isEnabled(); }
        catch (SecurityException ignored) { permitted = false; }
        return json("present", adapter != null, "implemented", true,
            "permission", permitted ? "granted" : "denied",
            "state", enabled ? "running" : "unavailable", "read", true,
            "write_response", true, "uuid128", true, "indicate", true, "release", true, "server", true);
    }

    private boolean permitted() {
        if (Build.VERSION.SDK_INT >= 31) return context.checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED
            && context.checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED;
        return context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    Session session(String sessionId, Consumer<JSONObject> output, Runnable fail) {
        Session session = new Session(sessionId, output, fail);
        handler.post(() -> { if (!closed) sessions.add(session); });
        return session;
    }

    private void updateWake() {
        boolean active = !scans.isEmpty() || gadgetbridge.active();
        for (Session session : sessions) active |= !session.links.isEmpty();
        if (active && !wake.isHeld()) wake.acquire();
        if (!active && wake.isHeld()) wake.release();
    }

    private final class Scan {
        final Session owner;
        final Object id;
        final String target;
        final Map<String, JSONObject> results = new LinkedHashMap<>();
        final Runnable finish;
        Scan(Session owner, Object id, String target) {
            this.owner = owner; this.id = id; this.target = target;
            finish = () -> endScan(this, null);
        }
    }

    private void endScan(Scan scan, String error) {
        if (!scans.remove(scan)) return;
        handler.removeCallbacks(scan.finish);
        scan.owner.reply(scan.id, new JSONArray(scan.results.values()), error);
        if (scans.isEmpty() && scanner != null) {
            try { scanner.stopScan(scanCallback); } catch (SecurityException ignored) { }
            scanner = null;
        }
        updateWake();
    }

    private final ScanCallback scanCallback = new ScanCallback() {
        @Override public void onScanResult(int type, ScanResult result) {
            handler.post(() -> {
                ScanRecord record = result.getScanRecord();
                if (record == null) return;
                String identifier = result.getDevice().getAddress();
                JSONArray services = new JSONArray();
                if (record.getServiceUuids() != null) for (ParcelUuid uuid : record.getServiceUuids()) services.put(uuid.toString());
                JSONObject manufacturer = new JSONObject();
                SparseArray<byte[]> data = record.getManufacturerSpecificData();
                for (int i = 0; i < data.size(); i++) put(manufacturer, Integer.toString(data.keyAt(i)), hex(data.valueAt(i)));
                JSONObject item = json("identifier", identifier, "name", record.getDeviceName(), "rssi", result.getRssi(),
                    "services", services, "manufacturer_data", manufacturer);
                for (Scan scan : new ArrayList<>(scans)) {
                    scan.results.put(identifier, item);
                    if (!scan.owner.devices.containsKey(identifier) && scan.owner.devices.size() >= 256) {
                        scan.owner.devices.remove(scan.owner.devices.keySet().iterator().next());
                    }
                    scan.owner.devices.put(identifier, result.getDevice());
                    if (identifier.equalsIgnoreCase(scan.target)) endScan(scan, null);
                }
            });
        }
        @Override public void onScanFailed(int error) {
            handler.post(() -> { for (Scan scan : new ArrayList<>(scans)) endScan(scan, "scan_failed"); });
        }
    };

    final class Session implements AutoCloseable {
        final String sessionId;
        final Consumer<JSONObject> output;
        final Runnable fail;
        final Map<String, BluetoothDevice> devices = new LinkedHashMap<>();
        final Map<String, Link> links = new HashMap<>();
        boolean ended;
        long seq;
        Session(String id, Consumer<JSONObject> output, Runnable fail) {
            this.sessionId = id; this.output = output; this.fail = fail;
        }
        void reply(Object id, Object result, String error) {
            if (!ended) output.accept(error == null ? json("type", "response", "id", id, "result", result)
                : json("type", "response", "id", id, "error", json("code", error)));
        }
        void event(String feature, String connection, JSONObject data, long measured) {
            long sent = SystemClock.elapsedRealtimeNanos();
            if (sent - measured > 3_000_000_000L) { fail.run(); return; }
            put(data, "session_id", sessionId); put(data, "connection_id", connection);
            put(data, "seq", ++seq); put(data, "clock_id", "android_elapsed_realtime");
            put(data, "measured_at_ns", measured); put(data, "source_sent_at_ns", sent);
            output.accept(json("type", "event", "feature", feature, "data", data));
        }
        void request(Object id, String operation, JSONObject params) {
            handler.post(() -> {
                if (ended || closed) return;
                if (operation.startsWith("gb.")) { gadgetbridge.request(this, id, operation, params); return; }
                if (operation.startsWith("bt.")) { bluetooth.request(this, id, operation); return; }
                try {
                    if (operation.equals("ble.release")) { release(); reply(id, json(), null); return; }
                    if (!permitted()) { reply(id, null, "permission_denied"); return; }
                    if (adapter == null || !adapter.isEnabled()) { release(); reply(id, null, "bluetooth_unavailable"); return; }
                    if (operation.equals("ble.scan")) {
                        double seconds = params.getDouble("seconds");
                        if (!Double.isFinite(seconds) || seconds <= 0 || seconds > 30 || scans.size() >= 8) throw new IllegalArgumentException();
                        Scan scan = new Scan(this, id, params.optString("identifier", ""));
                        scans.add(scan);
                        try {
                            if (scanner == null) {
                                scanner = adapter.getBluetoothLeScanner();
                                if (scanner == null) throw new IllegalStateException();
                                scanner.startScan(null, new ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build(), scanCallback);
                            }
                            handler.postDelayed(scan.finish, (long)(seconds * 1000));
                            updateWake();
                        } catch (SecurityException error) { endScan(scan, "permission_denied"); release(); }
                        catch (IllegalStateException | IllegalArgumentException error) { endScan(scan, "scan_failed"); }
                        return;
                    }
                    String connection = params.getString("connection_id");
                    if (connection.isEmpty() || connection.length() > 128) throw new IllegalArgumentException();
                    if (operation.equals("ble.connect")) {
                        String identifier = params.getString("identifier");
                        BluetoothDevice device = devices.get(identifier);
                        if (device == null) { reply(id, null, "scan_required"); return; }
                        if (links.containsKey(connection) || links.size() >= 8) throw new IllegalArgumentException();
                        for (Link link : links.values()) if (link.device.getAddress().equals(identifier)) {
                            reply(id, null, "already_connected"); return;
                        }
                        Link link = new Link(this, connection, device, id);
                        links.put(connection, link);
                        link.start();
                        updateWake();
                    } else if (operation.equals("ble.disconnect")) {
                        Link link = links.get(connection);
                        if (link != null) link.close("released");
                        reply(id, json(), null);
                    } else {
                        Link link = links.get(connection);
                        if (link == null || !link.ready) { reply(id, null, "not_connected"); return; }
                        link.enqueue(id, operation, params);
                    }
                } catch (SecurityException error) { release(); reply(id, null, "permission_denied"); }
                catch (JSONException | IllegalArgumentException error) { reply(id, null, "invalid_ble_request"); }
            });
        }
        private void release() {
            for (Scan scan : new ArrayList<>(scans)) if (scan.owner == this) endScan(scan, "cancelled");
            for (Link link : new ArrayList<>(links.values())) link.close("released");
            devices.clear();
        }
        @Override public void close() {
            handler.post(() -> { gadgetbridge.release(this); ended = true; release(); sessions.remove(this); updateWake(); });
        }
    }

    private static final class Operation {
        final Object id;
        final String kind;
        final UUID characteristic;
        final byte[] payload;
        final boolean response, enabled;

        Operation(Object id, String kind, JSONObject params) throws JSONException {
            this.id = id;
            this.kind = kind;
            characteristic = UUID.fromString(params.getString("characteristic"));
            payload = kind.equals("ble.write") ? unhex(params.getString("payload")) : null;
            response = kind.equals("ble.write") && params.getBoolean("response");
            enabled = kind.equals("ble.notify") && params.getBoolean("enabled");
        }
    }

    private final class Link {
        final Session owner;
        final String connection;
        final BluetoothDevice device;
        final Object connectId;
        final ArrayDeque<Operation> pending = new ArrayDeque<>();
        BluetoothGatt gatt;
        Operation current;
        boolean ready, ended;
        final Runnable timeout = () -> close("gatt_timeout");
        Link(Session owner, String connection, BluetoothDevice device, Object id) {
            this.owner = owner; this.connection = connection; this.device = device; connectId = id;
        }
        void start() {
            try {
                gatt = device.connectGatt(context, false, callback, BluetoothDevice.TRANSPORT_LE);
                if (gatt == null) { close("connect_failed"); return; }
                handler.postDelayed(timeout, 20000);
            } catch (SecurityException error) { close("permission_denied"); }
        }
        final BluetoothGattCallback callback = new BluetoothGattCallback() {
            @Override public void onConnectionStateChange(BluetoothGatt source, int status, int state) {
                handler.post(() -> {
                    if (ended || source != gatt) return;
                    try {
                        if (status == BluetoothGatt.GATT_SUCCESS && state == BluetoothProfile.STATE_CONNECTED) {
                            if (!gatt.discoverServices()) close("discovery_failed");
                        } else if (state == BluetoothProfile.STATE_DISCONNECTED || status != BluetoothGatt.GATT_SUCCESS) close("disconnected");
                    } catch (SecurityException error) { close("permission_denied"); }
                });
            }
            @Override public void onServicesDiscovered(BluetoothGatt source, int status) {
                handler.post(() -> {
                    if (ended || source != gatt) return;
                    if (status != BluetoothGatt.GATT_SUCCESS) { close("discovery_failed"); return; }
                    handler.removeCallbacks(timeout);
                    JSONArray services = new JSONArray();
                    for (BluetoothGattService service : gatt.getServices()) {
                        JSONArray chars = new JSONArray();
                        for (BluetoothGattCharacteristic value : service.getCharacteristics()) chars.put(json("uuid", value.getUuid().toString(), "properties", value.getProperties()));
                        services.put(json("uuid", service.getUuid().toString(), "characteristics", chars));
                    }
                    ready = true;
                    owner.reply(connectId, json("services", services), null);
                });
            }
            @Override public void onCharacteristicRead(BluetoothGatt source, BluetoothGattCharacteristic value, int status) {
                read(source, value, value.getValue(), status);
            }
            @Override public void onCharacteristicRead(BluetoothGatt source, BluetoothGattCharacteristic value, byte[] bytes, int status) {
                read(source, value, bytes, status);
            }
            private void read(BluetoothGatt source, BluetoothGattCharacteristic value, byte[] bytes, int status) {
                byte[] copy = bytes == null ? new byte[0] : bytes.clone();
                handler.post(() -> complete(source, "ble.read", value.getUuid(), status, json("payload", hex(copy))));
            }
            @Override public void onCharacteristicWrite(BluetoothGatt source, BluetoothGattCharacteristic value, int status) {
                handler.post(() -> complete(source, "ble.write", value.getUuid(), status, json()));
            }
            @Override public void onDescriptorWrite(BluetoothGatt source, BluetoothGattDescriptor value, int status) {
                handler.post(() -> complete(source, "ble.notify", value.getCharacteristic().getUuid(), status, json()));
            }
            @Override public void onCharacteristicChanged(BluetoothGatt source, BluetoothGattCharacteristic value) {
                changed(source, value, value.getValue());
            }
            @Override public void onCharacteristicChanged(BluetoothGatt source, BluetoothGattCharacteristic value, byte[] bytes) {
                changed(source, value, bytes);
            }
            private void changed(BluetoothGatt source, BluetoothGattCharacteristic value, byte[] bytes) {
                byte[] copy = bytes == null ? new byte[0] : bytes.clone();
                long measured = SystemClock.elapsedRealtimeNanos();
                handler.post(() -> {
                    if (!ended && source == gatt) owner.event("ble.notification", connection,
                        json("characteristic", value.getUuid().toString(), "payload", hex(copy)), measured);
                });
            }
        };
        void enqueue(Object id, String kind, JSONObject params) throws JSONException {
            if (!kind.equals("ble.read") && !kind.equals("ble.write") && !kind.equals("ble.notify")) {
                owner.reply(id, null, "unsupported_operation"); return;
            }
            if (pending.size() >= 32) { owner.reply(id, null, "busy"); return; }
            pending.add(new Operation(id, kind, params));
            next();
        }
        void next() {
            if (ended || current != null || pending.isEmpty()) return;
            current = pending.remove();
            try {
                BluetoothGattCharacteristic characteristic = null;
                for (BluetoothGattService service : gatt.getServices()) {
                    BluetoothGattCharacteristic found = service.getCharacteristic(current.characteristic);
                    if (found != null) {
                        if (characteristic != null) throw new IllegalArgumentException();
                        characteristic = found;
                    }
                }
                if (characteristic == null) throw new IllegalArgumentException();
                boolean accepted;
                if (current.kind.equals("ble.read")) accepted = gatt.readCharacteristic(characteristic);
                else if (current.kind.equals("ble.write")) {
                    int property = current.response ? BluetoothGattCharacteristic.PROPERTY_WRITE : BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE;
                    if ((characteristic.getProperties() & property) == 0) throw new IllegalArgumentException();
                    characteristic.setWriteType(current.response ? BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT : BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE);
                    characteristic.setValue(current.payload);
                    accepted = gatt.writeCharacteristic(characteristic);
                } else {
                    boolean notify = (characteristic.getProperties() & BluetoothGattCharacteristic.PROPERTY_NOTIFY) != 0;
                    boolean indicate = (characteristic.getProperties() & BluetoothGattCharacteristic.PROPERTY_INDICATE) != 0;
                    BluetoothGattDescriptor descriptor = characteristic.getDescriptor(CCCD);
                    if (descriptor == null || (!notify && !indicate)) throw new IllegalArgumentException();
                    if (!gatt.setCharacteristicNotification(characteristic, current.enabled)) throw new IllegalStateException();
                    descriptor.setValue(!current.enabled ? BluetoothGattDescriptor.DISABLE_NOTIFICATION_VALUE
                        : notify ? BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE : BluetoothGattDescriptor.ENABLE_INDICATION_VALUE);
                    accepted = gatt.writeDescriptor(descriptor);
                }
                if (!accepted) throw new IllegalStateException();
                handler.postDelayed(timeout, 8000);
            } catch (SecurityException error) { close("permission_denied"); }
            catch (IllegalArgumentException | IllegalStateException error) { finish(null, "gatt_request_failed"); }
        }
        void complete(BluetoothGatt source, String kind, UUID uuid, int status, JSONObject result) {
            if (ended || source != gatt || current == null || !current.kind.equals(kind)
                    || !uuid.equals(current.characteristic)) return;
            finish(result, status == BluetoothGatt.GATT_SUCCESS ? null : "gatt_status_failed");
        }
        void finish(JSONObject result, String error) {
            handler.removeCallbacks(timeout);
            Operation operation = current; current = null;
            owner.reply(operation.id, result, error);
            next();
        }
        void close(String reason) {
            if (ended) return;
            ended = true;
            handler.removeCallbacks(timeout);
            owner.links.remove(connection);
            if (!ready) owner.reply(connectId, null, reason);
            if (current != null) owner.reply(current.id, null, reason);
            for (Operation operation : pending) owner.reply(operation.id, null, reason);
            pending.clear(); current = null;
            if (gatt != null) {
                try { gatt.disconnect(); } catch (SecurityException ignored) { }
                gatt.close(); gatt = null;
            }
            if (ready && !owner.ended) owner.event("ble.state", connection, json("state", "disconnected"), SystemClock.elapsedRealtimeNanos());
            updateWake();
        }
    }

    static String hex(byte[] bytes) {
        StringBuilder out = new StringBuilder(bytes.length * 2);
        for (byte value : bytes) out.append(String.format("%02x", value & 255));
        return out.toString();
    }
    static byte[] unhex(String value) {
        if (value.length() % 2 != 0 || value.length() > 1024) throw new IllegalArgumentException();
        byte[] bytes = new byte[value.length() / 2];
        for (int i = 0; i < bytes.length; i++) {
            int high = Character.digit(value.charAt(i * 2), 16), low = Character.digit(value.charAt(i * 2 + 1), 16);
            if (high < 0 || low < 0) throw new IllegalArgumentException();
            bytes[i] = (byte)(high * 16 + low);
        }
        return bytes;
    }
    @Override public void close() {
        handler.post(() -> {
            closed = true;
            gadgetbridge.close();
            for (Session session : new ArrayList<>(sessions)) { session.ended = true; session.release(); }
            sessions.clear();
            updateWake(); thread.quitSafely();
        });
    }
}
