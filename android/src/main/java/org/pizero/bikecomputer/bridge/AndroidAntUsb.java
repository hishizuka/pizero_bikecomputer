package org.pizero.bikecomputer.bridge;

import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.hardware.usb.UsbConstants;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbDeviceConnection;
import android.hardware.usb.UsbEndpoint;
import android.hardware.usb.UsbInterface;
import android.hardware.usb.UsbManager;
import android.os.Build;
import android.os.PowerManager;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import java.util.Arrays;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.function.Consumer;
import static org.pizero.bikecomputer.bridge.BridgeJson.json;

/** Transfers raw ANT USB bytes; channels and profiles belong to OpenANT. */
final class AndroidAntUsb implements AutoCloseable {
    private static final String PERMISSION = "org.pizero.bikecomputer.bridge.USB_PERMISSION";
    private static final int MAX_TRANSFER = 4096;
    private final Context context;
    private final UsbManager manager;
    private final PowerManager.WakeLock wake;
    private final ThreadPoolExecutor worker = new ThreadPoolExecutor(1, 1, 0,
        TimeUnit.MILLISECONDS, new ArrayBlockingQueue<>(32), r -> new Thread(r, "ant-usb-control"));
    private volatile boolean closed;
    private Link owner;
    private final BroadcastReceiver receiver = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            if (!UsbManager.ACTION_USB_DEVICE_DETACHED.equals(intent.getAction())) return;
            UsbDevice device = intent.getParcelableExtra(UsbManager.EXTRA_DEVICE);
            Link link;
            synchronized (AndroidAntUsb.this) { link = owner; }
            if (device != null && link != null && link.device.equals(device)) link.disconnect("device_detached");
        }
    };

    AndroidAntUsb(Context context) {
        this.context = context.getApplicationContext();
        manager = this.context.getSystemService(UsbManager.class);
        wake = this.context.getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,
            "pizero:ant-usb");
        IntentFilter filter = new IntentFilter(UsbManager.ACTION_USB_DEVICE_DETACHED);
        filter.addAction(PERMISSION);
        if (Build.VERSION.SDK_INT >= 33) this.context.registerReceiver(receiver, filter, Context.RECEIVER_NOT_EXPORTED);
        else this.context.registerReceiver(receiver, filter);
    }

    static boolean supported(UsbDevice device) {
        return device.getVendorId() == 0x0fcf
            && (device.getProductId() == 0x1008 || device.getProductId() == 0x1009);
    }

    static String requestPermission(Context context) {
        UsbManager manager = context.getSystemService(UsbManager.class);
        if (manager == null) return context.getString(R.string.usb_host_unavailable);
        int found = 0;
        for (UsbDevice device : manager.getDeviceList().values()) {
            if (!supported(device)) continue;
            found++;
            if (!manager.hasPermission(device)) {
                Intent intent = new Intent(PERMISSION).setPackage(context.getPackageName());
                PendingIntent callback = PendingIntent.getBroadcast(context, device.getDeviceId(), intent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
                manager.requestPermission(device, callback);
                return context.getString(R.string.usb_ant_permission_requested);
            }
        }
        return context.getString(found == 0 ? R.string.usb_ant_not_found : R.string.usb_ant_allowed);
    }

    JSONObject capabilities() { return json("implemented", manager != null, "protocol_version", 1); }
    Session session(Consumer<JSONObject> output) { return new Session(output); }

    private JSONArray devices() {
        JSONArray result = new JSONArray();
        if (manager == null) return result;
        for (UsbDevice device : manager.getDeviceList().values()) {
            if (!supported(device)) continue;
            JSONArray interfaces = new JSONArray();
            for (int i = 0; i < device.getInterfaceCount(); i++) {
                UsbInterface intf = device.getInterface(i);
                JSONArray endpoints = new JSONArray();
                for (int j = 0; j < intf.getEndpointCount(); j++) {
                    UsbEndpoint ep = intf.getEndpoint(j);
                    endpoints.put(json("address", ep.getAddress(), "type", ep.getType(),
                        "max_packet_size", ep.getMaxPacketSize()));
                }
                interfaces.put(json("id", intf.getId(), "alternate", intf.getAlternateSetting(), "endpoints", endpoints));
            }
            result.put(json("identifier", device.getDeviceName(), "vendor_id", device.getVendorId(),
                "product_id", device.getProductId(), "permission", manager.hasPermission(device), "interfaces", interfaces));
        }
        return result;
    }

    final class Session implements AutoCloseable {
        private final Consumer<JSONObject> output;
        private volatile boolean ended;
        Session(Consumer<JSONObject> output) { this.output = output; }
        private void reply(Object id, Object result, String error) {
            if (!ended) output.accept(error == null ? json("type", "response", "id", id, "result", result)
                : json("type", "response", "id", id, "error", json("code", error)));
        }
        void request(Object id, String operation, JSONObject params) {
            // Copy and validate parameters before handing them to another thread.
            String device = null, connection = null;
            byte[] payload = null;
            try {
                if (operation.equals("ant.usb.open")) {
                    device = text(params, "identifier");
                    connection = text(params, "connection_id");
                } else if (operation.equals("ant.usb.write")) payload = decode(text(params, "payload"));
                else if (!operation.equals("ant.usb.list") && !operation.equals("ant.usb.close")) {
                    reply(id, null, "unsupported_operation"); return;
                }
            } catch (JSONException | IllegalArgumentException error) { reply(id, null, "invalid_usb_request"); return; }
            final String name = device, identity = connection;
            final byte[] bytes = payload;
            try {
                worker.execute(() -> {
                    if (ended || closed) return;
                    try {
                        if (operation.equals("ant.usb.list")) { reply(id, devices(), null); return; }
                        if (operation.equals("ant.usb.open")) { open(id, name, identity); return; }
                        Link link;
                        synchronized (AndroidAntUsb.this) { link = owner; }
                        if (operation.equals("ant.usb.close")) {
                            if (link != null && link.session == this) link.close();
                            reply(id, json(), null);
                        } else if (link == null || link.session != this || !link.active) reply(id, null, "not_open");
                        else {
                            int sent = link.connection.bulkTransfer(link.out, bytes, bytes.length, 1000);
                            // Never retry a partial command: its execution status is unknown.
                            if (sent != bytes.length) { link.disconnect("write_failed"); reply(id, null, "usb_disconnected"); }
                            else reply(id, json("written", sent), null);
                        }
                    } catch (SecurityException error) { closeLink(); reply(id, null, "permission_denied"); }
                });
            } catch (RejectedExecutionException error) { reply(id, null, "busy"); }
        }
        private void open(Object id, String name, String identity) {
            synchronized (AndroidAntUsb.this) {
                if (ended || closed) return;
                if (owner != null) { reply(id, null, "busy"); return; }
                UsbDevice device = manager == null ? null : manager.getDeviceList().get(name);
                if (device == null || !supported(device)) { reply(id, null, "device_not_found"); return; }
                if (!manager.hasPermission(device)) { reply(id, null, "permission_denied"); return; }
                for (int i = 0; i < device.getInterfaceCount(); i++) {
                    UsbInterface intf = device.getInterface(i);
                    if (intf.getAlternateSetting() != 0) continue;
                    UsbEndpoint in = null, out = null;
                    for (int j = 0; j < intf.getEndpointCount(); j++) {
                        UsbEndpoint ep = intf.getEndpoint(j);
                        if (ep.getType() != UsbConstants.USB_ENDPOINT_XFER_BULK) continue;
                        if (ep.getDirection() == UsbConstants.USB_DIR_IN) in = ep; else out = ep;
                    }
                    if (in == null || out == null) continue;
                    UsbDeviceConnection connection = manager.openDevice(device);
                    if (connection == null) { reply(id, null, "open_failed"); return; }
                    if (!connection.claimInterface(intf, true)) {
                        connection.close(); reply(id, null, "claim_failed"); return;
                    }
                    owner = new Link(this, identity, device, intf, connection, in, out);
                    wake.acquire();
                    reply(id, json("connection_id", identity), null);
                    owner.reader.start();
                    return;
                }
                reply(id, null, "unsupported_endpoints");
            }
        }
        private void closeLink() {
            Link link;
            synchronized (AndroidAntUsb.this) { link = owner; }
            if (link != null && link.session == this) link.close();
        }
        @Override public void close() { ended = true; closeLink(); }
    }

    private final class Link implements AutoCloseable {
        final Session session;
        final String identity;
        final UsbDevice device;
        final UsbInterface intf;
        final UsbDeviceConnection connection;
        final UsbEndpoint in, out;
        final Thread reader;
        volatile boolean active = true;
        long seq;
        Link(Session session, String identity, UsbDevice device, UsbInterface intf,
                UsbDeviceConnection connection, UsbEndpoint in, UsbEndpoint out) {
            this.session = session; this.identity = identity; this.device = device; this.intf = intf;
            this.connection = connection; this.in = in; this.out = out;
            reader = new Thread(this::read, "ant-usb-read");
        }
        private void read() {
            byte[] buffer = new byte[MAX_TRANSFER];
            try {
                while (active) {
                    int count = connection.bulkTransfer(in, buffer, buffer.length, 200);
                    if (!active) break;
                    if (count > 0) session.output.accept(json("type", "event", "feature", "ant.usb.data",
                        "data", json("connection_id", identity, "seq", ++seq, "payload", encode(Arrays.copyOf(buffer, count)))));
                    else if (!manager.getDeviceList().containsKey(device.getDeviceName()) || !manager.hasPermission(device)) {
                        disconnect("device_detached"); break;
                    }
                }
            } catch (SecurityException error) { disconnect("permission_denied"); }
            finally { close(); }
        }
        void disconnect(String reason) {
            if (closeDevice()) session.output.accept(json("type", "event", "feature", "ant.usb.disconnected",
                "data", json("connection_id", identity, "reason", reason)));
            close();
        }
        private boolean closeDevice() {
            synchronized (AndroidAntUsb.this) {
                if (!active) return false;
                active = false;
                try { connection.releaseInterface(intf); }
                finally {
                    connection.close();
                    if (owner == this) { owner = null; if (wake.isHeld()) wake.release(); }
                }
                return true;
            }
        }
        @Override public void close() {
            closeDevice();
            if (Thread.currentThread() != reader) {
                try { reader.join(1500); } catch (InterruptedException error) { Thread.currentThread().interrupt(); }
            }
        }
    }

    private static String text(JSONObject params, String key) throws JSONException {
        Object value = params.get(key);
        if (!(value instanceof String) || ((String) value).isEmpty() || ((String) value).length() > MAX_TRANSFER * 2) {
            throw new IllegalArgumentException();
        }
        return (String) value;
    }
    private static byte[] decode(String value) {
        if (value.length() % 2 != 0 || value.length() > MAX_TRANSFER * 2) throw new IllegalArgumentException();
        byte[] bytes = new byte[value.length() / 2];
        for (int i = 0; i < bytes.length; i++) {
            int high = Character.digit(value.charAt(i * 2), 16), low = Character.digit(value.charAt(i * 2 + 1), 16);
            if (high < 0 || low < 0) throw new IllegalArgumentException();
            bytes[i] = (byte) ((high << 4) | low);
        }
        return bytes;
    }
    private static String encode(byte[] bytes) {
        char[] chars = new char[bytes.length * 2];
        char[] digits = "0123456789abcdef".toCharArray();
        for (int i = 0; i < bytes.length; i++) { chars[i * 2] = digits[(bytes[i] & 255) >>> 4]; chars[i * 2 + 1] = digits[bytes[i] & 15]; }
        return new String(chars);
    }
    @Override public void close() {
        closed = true;
        context.unregisterReceiver(receiver);
        Link link;
        synchronized (this) { link = owner; }
        if (link != null) link.close();
        worker.shutdownNow();
    }
}
