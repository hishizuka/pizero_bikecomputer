package org.pizero.bikecomputer.bridge;

import android.Manifest;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothProfile;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.provider.Settings;
import org.json.JSONObject;
import static org.pizero.bikecomputer.bridge.BridgeJson.json;
import static org.pizero.bikecomputer.bridge.BridgeJson.put;

/** Public SDK access to the built-in controller, independent of sensor selection. */
final class AndroidBluetooth {
    private static final int PAN_PROFILE = 5;
    private final Context context;
    private final BluetoothAdapter adapter;
    AndroidBluetooth(Context context, BluetoothAdapter adapter) {
        this.context = context; this.adapter = adapter;
    }
    JSONObject capabilities() {
        return json("implemented", true, "paired_devices", true, "pairing_ui", true,
            "automatic_pan", false);
    }
    void request(AndroidBLE.Session owner, Object id, String operation) {
        try {
            if (adapter == null || !adapter.isEnabled()) { owner.reply(id, null, "bluetooth_unavailable"); return; }
            if (Build.VERSION.SDK_INT >= 31 && context.checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                    != PackageManager.PERMISSION_GRANTED) { owner.reply(id, null, "permission_denied"); return; }
            if (operation.equals("bt.devices")) {
                JSONObject devices = json();
                for (BluetoothDevice device : adapter.getBondedDevices()) {
                    String name = device.getName();
                    if (name == null || name.isEmpty()) name = device.getAddress();
                    if (devices.has(name)) name += " (" + device.getAddress() + ")";
                    put(devices, name, device.getAddress());
                }
                owner.reply(id, devices, null);
            } else if (operation.equals("bt.pan.state")) {
                owner.reply(id, json("connected", adapter.getProfileConnectionState(PAN_PROFILE)
                    == BluetoothProfile.STATE_CONNECTED), null);
            } else if (operation.equals("bt.settings")) {
                context.startActivity(new Intent(Settings.ACTION_BLUETOOTH_SETTINGS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                owner.reply(id, json(), null);
            } else owner.reply(id, null, "unsupported_operation");
        } catch (SecurityException error) { owner.reply(id, null, "permission_denied"); }
    }
}
