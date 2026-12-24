package org.pizero.bikecomputer.bridge;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;

/** User-controlled service lifetime, permissions and pairing-file export. */
public final class BridgeActivity extends Activity {
    private static final int PERMISSIONS = 1;
    private static final int EXPORT_AUTH = 2;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private TextView status;
    private boolean sessionLaunch;
    private boolean pendingLaunch;
    private final Runnable refresh = new Runnable() {
        @Override public void run() {
            status.setText(BridgeService.status(BridgeActivity.this));
            handler.postDelayed(this, 1000);
        }
    };

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        int padding = (int) (24 * getResources().getDisplayMetrics().density);
        layout.setPadding(padding, padding, padding, padding);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(layout);
        scroll.setOnApplyWindowInsetsListener((view, insets) -> {
            view.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            return insets;
        });
        TextView title = new TextView(this);
        title.setText(R.string.bridge_title);
        title.setTextSize(24);
        layout.addView(title);
        TextView description = new TextView(this);
        description.setText(R.string.bridge_description);
        layout.addView(description);
        status = new TextView(this);
        status.setTextSize(16);
        layout.addView(status);
        button(layout, R.string.start_permissions, () -> { sessionLaunch = false; requestAndStart(); });
        button(layout, R.string.stop, () -> stopService(new Intent(this, BridgeService.class)));
        button(layout, R.string.bluetooth_settings, () -> startActivity(new Intent(android.provider.Settings.ACTION_BLUETOOTH_SETTINGS)));
        button(layout, R.string.usb_ant_permission, () -> {
            startBridge();
            android.widget.Toast.makeText(this, AndroidAntUsb.requestPermission(this), android.widget.Toast.LENGTH_LONG).show();
        });
        button(layout, R.string.save_auth, () -> {
            Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            intent.setType("application/octet-stream");
            intent.putExtra(Intent.EXTRA_TITLE, "android_bridge.auth");
            startActivityForResult(intent, EXPORT_AUTH);
        });
        setContentView(scroll);
        acceptIntent(getIntent());
    }

    private void acceptIntent(Intent intent) {
        sessionLaunch = BridgeService.START_SESSION.equals(intent.getAction());
        pendingLaunch = sessionLaunch;
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        acceptIntent(intent);
    }

    private void button(LinearLayout layout, int label, Runnable action) {
        Button button = new Button(this);
        button.setText(label);
        button.setOnClickListener(view -> action.run());
        layout.addView(button);
    }

    private void requestAndStart() {
        if (sessionLaunch && getPreferences(MODE_PRIVATE).getBoolean("permissions_requested", false)) {
            startBridge();
            return;
        }
        getPreferences(MODE_PRIVATE).edit().putBoolean("permissions_requested", true).apply();
        ArrayList<String> missing = new ArrayList<>();
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.ACCESS_COARSE_LOCATION);
            missing.add(Manifest.permission.ACCESS_FINE_LOCATION);
        }
        if (Build.VERSION.SDK_INT >= 31) {
            for (String permission : new String[]{Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.BLUETOOTH_CONNECT,
                    Manifest.permission.BLUETOOTH_ADVERTISE}) {
                if (checkSelfPermission(permission) != PackageManager.PERMISSION_GRANTED) missing.add(permission);
            }
        }
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (missing.isEmpty()) startBridge();
        else requestPermissions(missing.toArray(new String[0]), PERMISSIONS);
    }

    private void startBridge() {
        Intent intent = new Intent(this, BridgeService.class);
        if (sessionLaunch) intent.setAction(BridgeService.START_SESSION);
        startForegroundService(intent);
        if (sessionLaunch) finish();
    }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] grants) {
        super.onRequestPermissionsResult(request, permissions, grants);
        if (request == PERMISSIONS) startBridge();
    }

    @Override public void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != EXPORT_AUTH || result != RESULT_OK || data == null || data.getData() == null) return;
        try (OutputStream output = getContentResolver().openOutputStream(data.getData(), "wt")) {
            if (output == null) throw new IOException("Document unavailable");
            output.write(BridgeAuth.token(this).getBytes(StandardCharsets.UTF_8));
            android.widget.Toast.makeText(this, R.string.auth_saved, android.widget.Toast.LENGTH_LONG).show();
        } catch (IOException error) {
            android.widget.Toast.makeText(this, R.string.auth_save_failed, android.widget.Toast.LENGTH_LONG).show();
        }
    }

    @Override public void onResume() {
        super.onResume();
        handler.post(refresh);
        if (pendingLaunch) {
            pendingLaunch = false;
            handler.post(this::requestAndStart);
        }
    }

    @Override public void onPause() {
        handler.removeCallbacks(refresh);
        super.onPause();
    }
}
