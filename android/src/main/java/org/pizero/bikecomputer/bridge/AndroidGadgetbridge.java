package org.pizero.bikecomputer.bridge;

import android.Manifest;
import android.bluetooth.*;
import android.bluetooth.le.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Handler;
import android.os.ParcelUuid;
import android.os.SystemClock;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.UUID;
import org.json.JSONException;
import org.json.JSONObject;
import static org.pizero.bikecomputer.bridge.BridgeJson.json;

/** One application-owned Nordic UART peripheral on the built-in controller. */
final class AndroidGadgetbridge {
    static final UUID SERVICE = UUID.fromString("6e400001-b5a3-f393-e0a9-e50e24dcca9e");
    static final UUID RX = UUID.fromString("6e400002-b5a3-f393-e0a9-e50e24dcca9e");
    static final UUID TX = UUID.fromString("6e400003-b5a3-f393-e0a9-e50e24dcca9e");
    static final UUID CCCD = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb");
    private final Context context;
    private final BluetoothAdapter adapter;
    private final Handler handler;
    private final Runnable changed;
    private AndroidBLE.Session owner;
    private BluetoothGattServer server;
    private BluetoothLeAdvertiser advertiser;
    private AdvertiseCallback advertisement;
    private BluetoothGattCharacteristic tx;
    private BluetoothDevice device;
    private String connection, originalName, advertisedName;
    private byte[] product;
    private Object startId;
    private int generation, mtu = 23;
    private boolean serviceReady, advertising, subscribed;
    private final ArrayDeque<Send> queue = new ArrayDeque<>();
    private final Runnable timeout = () -> stop("gatt_timeout");
    private final BroadcastReceiver nameChanged = new BroadcastReceiver() {
        @Override public void onReceive(Context ignored, Intent intent) {
            post(() -> advertise());
        }
    };
    private boolean receiverRegistered;

    AndroidGadgetbridge(Context context, BluetoothAdapter adapter, Handler handler, Runnable changed) {
        this.context = context; this.adapter = adapter; this.handler = handler; this.changed = changed;
    }
    private void post(Runnable action) {
        handler.post(() -> {
            try { action.run(); }
            catch (SecurityException error) { stop("permission_denied"); }
        });
    }
    boolean active() { return owner != null; }

    void request(AndroidBLE.Session session, Object id, String operation, JSONObject params) {
        try {
            if (operation.equals("gb.start")) {
                if (owner != null) { session.reply(id, null, "server_busy"); return; }
                if (Build.VERSION.SDK_INT >= 31 && (context.checkSelfPermission(Manifest.permission.BLUETOOTH_ADVERTISE)
                        != PackageManager.PERMISSION_GRANTED || context.checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                        != PackageManager.PERMISSION_GRANTED)) {
                    session.reply(id, null, "permission_denied"); return;
                }
                if (adapter == null || !adapter.isEnabled() || !adapter.isMultipleAdvertisementSupported()) {
                    session.reply(id, null, "peripheral_unavailable"); return;
                }
                String product = params.getString("product");
                connection = params.getString("connection_id");
                if (product.isEmpty() || product.length() > 128 || connection.isEmpty() || connection.length() > 128)
                    throw new IllegalArgumentException();
                this.product = product.getBytes(StandardCharsets.UTF_8);
                originalName = adapter.getName();
                if (originalName == null) { session.reply(id, null, "adapter_not_ready"); return; }
                advertisedName = product.startsWith("Bangle.js") ? product : "Bangle.js " + product;
                while (advertisedName.getBytes(StandardCharsets.UTF_8).length > 29)
                    advertisedName = advertisedName.substring(0, advertisedName.offsetByCodePoints(advertisedName.length(), -1));
                owner = session; startId = id;
                IntentFilter filter = new IntentFilter(BluetoothAdapter.ACTION_LOCAL_NAME_CHANGED);
                if (Build.VERSION.SDK_INT >= 33) context.registerReceiver(nameChanged, filter, Context.RECEIVER_EXPORTED);
                else context.registerReceiver(nameChanged, filter);
                receiverRegistered = true;
                changed.run();
                handler.postDelayed(timeout, 15000);
                if (!advertisedName.equals(originalName) && !adapter.setName(advertisedName)) {
                    stop("name_change_failed"); return;
                }
                server = context.getSystemService(BluetoothManager.class).openGattServer(context, new Callback(++generation));
                if (server == null) { stop("gatt_server_unavailable"); return; }
                BluetoothGattService service = new BluetoothGattService(SERVICE, BluetoothGattService.SERVICE_TYPE_PRIMARY);
                service.addCharacteristic(new BluetoothGattCharacteristic(RX,
                    BluetoothGattCharacteristic.PROPERTY_WRITE | BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE,
                    BluetoothGattCharacteristic.PERMISSION_WRITE));
                tx = new BluetoothGattCharacteristic(TX, BluetoothGattCharacteristic.PROPERTY_NOTIFY
                    | BluetoothGattCharacteristic.PROPERTY_READ, BluetoothGattCharacteristic.PERMISSION_READ);
                tx.addDescriptor(new BluetoothGattDescriptor(CCCD,
                    BluetoothGattDescriptor.PERMISSION_READ | BluetoothGattDescriptor.PERMISSION_WRITE));
                service.addCharacteristic(tx);
                if (!server.addService(service)) stop("service_add_failed");
            } else if (operation.equals("gb.stop")) {
                if (owner == session && connection.equals(params.optString("connection_id"))) stop("released");
                session.reply(id, json(), null);
            } else if (owner != session || !connection.equals(params.optString("connection_id"))) session.reply(id, null, "server_not_owned");
            else if (operation.equals("gb.send")) {
                byte[] bytes = AndroidBLE.unhex(params.getString("payload"));
                if (device == null || !subscribed) { session.reply(id, null, "not_subscribed"); return; }
                if (queue.size() >= 64) { session.reply(id, null, "send_queue_full"); return; }
                queue.add(new Send(id, bytes));
                if (queue.size() == 1) sendNext();
            } else session.reply(id, null, "unsupported_operation");
        } catch (SecurityException error) {
            if (owner == session) {
                if (id.equals(startId)) startId = null;
                queue.removeIf(send -> send.id.equals(id));
                stop("permission_denied");
            }
            session.reply(id, null, "permission_denied");
        } catch (JSONException | IllegalArgumentException error) { session.reply(id, null, "invalid_gb_request"); }
    }

    private void advertise() {
        if (owner == null || !serviceReady || advertising || !advertisedName.equals(adapter.getName())) return;
        advertising = true;
        final int epoch = generation;
        advertiser = adapter.getBluetoothLeAdvertiser();
        if (advertiser == null) { stop("advertising_unavailable"); return; }
        advertisement = new AdvertiseCallback() {
            @Override public void onStartSuccess(AdvertiseSettings settings) {
                post(() -> {
                    if (epoch != generation || owner == null) return;
                    handler.removeCallbacks(timeout);
                    owner.reply(startId, json(), null); startId = null;
                });
            }
            @Override public void onStartFailure(int error) {
                post(() -> { if (epoch == generation) stop("advertising_failed"); });
            }
        };
        advertiser.startAdvertising(new AdvertiseSettings.Builder().setConnectable(true)
                .setAdvertiseMode(AdvertiseSettings.ADVERTISE_MODE_LOW_LATENCY).setTimeout(0).build(),
            new AdvertiseData.Builder().addServiceUuid(new ParcelUuid(SERVICE)).build(),
            new AdvertiseData.Builder().setIncludeDeviceName(true).build(), advertisement);
    }

    private final class Callback extends BluetoothGattServerCallback {
        final int epoch;
        Callback(int epoch) { this.epoch = epoch; }
        boolean current() { return epoch == generation && owner != null; }
        @Override public void onServiceAdded(int status, BluetoothGattService service) {
            post(() -> {
                if (!current()) return;
                if (status != BluetoothGatt.GATT_SUCCESS) { stop("service_add_failed"); return; }
                serviceReady = true; advertise();
            });
        }
        @Override public void onConnectionStateChange(BluetoothDevice peer, int status, int state) {
            post(() -> {
                if (!current()) return;
                if (status == BluetoothGatt.GATT_SUCCESS && state == BluetoothProfile.STATE_CONNECTED) {
                    if (device != null && !device.equals(peer)) { server.cancelConnection(peer); return; }
                    device = peer; mtu = 23; subscribed = false;
                    owner.event("gb.state", connection, json("state", "connected"), SystemClock.elapsedRealtimeNanos());
                } else if (peer.equals(device)) {
                    stop("disconnected");
                }
            });
        }
        @Override public void onMtuChanged(BluetoothDevice peer, int value) {
            post(() -> { if (current() && peer.equals(device)) mtu = Math.max(23, Math.min(517, value)); });
        }
        @Override public void onCharacteristicWriteRequest(BluetoothDevice peer, int id, BluetoothGattCharacteristic value,
                boolean prepared, boolean response, int offset, byte[] bytes) {
            final byte[] payload = bytes.clone();
            post(() -> {
                if (!current()) return;
                int status = !peer.equals(device) || !RX.equals(value.getUuid()) ? BluetoothGatt.GATT_WRITE_NOT_PERMITTED
                    : prepared ? BluetoothGatt.GATT_REQUEST_NOT_SUPPORTED : offset != 0 ? BluetoothGatt.GATT_INVALID_OFFSET
                    : payload.length > 512 ? BluetoothGatt.GATT_INVALID_ATTRIBUTE_LENGTH : BluetoothGatt.GATT_SUCCESS;
                if (response) server.sendResponse(peer, id, status, 0, null);
                if (status == BluetoothGatt.GATT_SUCCESS)
                    owner.event("gb.rx", connection, json("payload", AndroidBLE.hex(payload)), SystemClock.elapsedRealtimeNanos());
            });
        }
        @Override public void onCharacteristicReadRequest(BluetoothDevice peer, int id, int offset, BluetoothGattCharacteristic value) {
            post(() -> {
                if (!current()) return;
                int status = !peer.equals(device) || !TX.equals(value.getUuid()) ? BluetoothGatt.GATT_READ_NOT_PERMITTED
                    : offset < 0 || offset > product.length ? BluetoothGatt.GATT_INVALID_OFFSET : BluetoothGatt.GATT_SUCCESS;
                byte[] bytes = status == BluetoothGatt.GATT_SUCCESS
                    ? Arrays.copyOfRange(product, offset, Math.min(product.length, offset + mtu - 1)) : null;
                server.sendResponse(peer, id, status, offset, bytes);
            });
        }
        @Override public void onDescriptorReadRequest(BluetoothDevice peer, int id, int offset, BluetoothGattDescriptor descriptor) {
            post(() -> {
                if (!current()) return;
                int status = peer.equals(device) && CCCD.equals(descriptor.getUuid()) && TX.equals(descriptor.getCharacteristic().getUuid())
                    ? (offset == 0 ? BluetoothGatt.GATT_SUCCESS : BluetoothGatt.GATT_INVALID_OFFSET) : BluetoothGatt.GATT_READ_NOT_PERMITTED;
                server.sendResponse(peer, id, status, offset, subscribed ? BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                    : BluetoothGattDescriptor.DISABLE_NOTIFICATION_VALUE);
            });
        }
        @Override public void onDescriptorWriteRequest(BluetoothDevice peer, int id, BluetoothGattDescriptor descriptor,
                boolean prepared, boolean response, int offset, byte[] value) {
            final byte[] bytes = value.clone();
            post(() -> {
                if (!current()) return;
                int status = !peer.equals(device) || !CCCD.equals(descriptor.getUuid()) || !TX.equals(descriptor.getCharacteristic().getUuid())
                    ? BluetoothGatt.GATT_WRITE_NOT_PERMITTED : prepared ? BluetoothGatt.GATT_REQUEST_NOT_SUPPORTED
                    : offset != 0 ? BluetoothGatt.GATT_INVALID_OFFSET
                    : !Arrays.equals(bytes, BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE)
                        && !Arrays.equals(bytes, BluetoothGattDescriptor.DISABLE_NOTIFICATION_VALUE)
                    ? BluetoothGatt.GATT_REQUEST_NOT_SUPPORTED : BluetoothGatt.GATT_SUCCESS;
                if (response) server.sendResponse(peer, id, status, 0, null);
                if (status == BluetoothGatt.GATT_SUCCESS) {
                    subscribed = Arrays.equals(bytes, BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE);
                    if (!subscribed && !queue.isEmpty()) stop("unsubscribed");
                }
            });
        }
        @Override public void onExecuteWrite(BluetoothDevice peer, int id, boolean execute) {
            post(() -> { if (current()) server.sendResponse(peer, id, BluetoothGatt.GATT_REQUEST_NOT_SUPPORTED, 0, null); });
        }
        @Override public void onNotificationSent(BluetoothDevice peer, int status) {
            post(() -> {
                if (!current() || !peer.equals(device) || queue.isEmpty()) return;
                handler.removeCallbacks(timeout);
                if (status != BluetoothGatt.GATT_SUCCESS) { stop("notification_failed"); return; }
                Send send = queue.peek(); send.offset += send.inflight;
                if (send.offset == send.bytes.length) { queue.remove(); owner.reply(send.id, json(), null); }
                sendNext();
            });
        }
    }

    private static final class Send {
        final Object id; final byte[] bytes; int offset, inflight;
        Send(Object id, byte[] bytes) { this.id = id; this.bytes = bytes; }
    }
    private void sendNext() {
        if (queue.isEmpty()) return;
        Send send = queue.peek(); send.inflight = Math.min(mtu - 3, send.bytes.length - send.offset);
        tx.setValue(Arrays.copyOfRange(send.bytes, send.offset, send.offset + send.inflight));
        handler.postDelayed(timeout, 10000);
        if (!server.notifyCharacteristicChanged(device, tx, false)) stop("notification_failed");
    }
    private void failSends(String reason) {
        handler.removeCallbacks(timeout);
        while (!queue.isEmpty()) owner.reply(queue.remove().id, null, reason);
    }
    void release(AndroidBLE.Session session) { if (owner == session) stop("released"); }
    void close() { stop("shutdown"); }
    private void stop(String reason) {
        if (owner == null) return;
        generation++;
        owner.event("gb.state", connection, json("state", "stopped", "reason", reason), SystemClock.elapsedRealtimeNanos());
        if (startId != null) owner.reply(startId, null, reason);
        startId = null; failSends(reason);
        if (receiverRegistered) { context.unregisterReceiver(nameChanged); receiverRegistered = false; }
        try { if (advertiser != null && advertisement != null) advertiser.stopAdvertising(advertisement); }
        catch (SecurityException ignored) { }
        try { if (server != null) server.close(); }
        catch (SecurityException ignored) { }
        try { if (advertisedName.equals(adapter.getName())) adapter.setName(originalName); }
        catch (SecurityException ignored) { }
        owner = null; server = null; advertiser = null; advertisement = null; device = null;
        subscribed = false; serviceReady = false; advertising = false;
        changed.run();
    }
}
