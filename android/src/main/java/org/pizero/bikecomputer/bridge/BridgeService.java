package org.pizero.bikecomputer.bridge;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.content.res.Configuration;
import android.os.Build;
import android.os.IBinder;
import android.os.Handler;
import android.os.Looper;
import java.io.IOException;

/** Owns acquisition, transport and their user-visible foreground lifetime. */
public final class BridgeService extends Service {
    static final String START_SESSION = "org.pizero.bikecomputer.bridge.START_SESSION";
    private static volatile BridgeService current;
    private static volatile boolean failed;
    private AndroidSources sources;
    private AndroidBLE ble;
    private AndroidAntUsb antUsb;
    private BridgeServer server;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private boolean launchModeSet;
    private volatile boolean managed;

    private void stopIfIdle() {
        if (managed && server != null && server.closeIfIdle()) stopSelf();
    }

    static String status(Context context) {
        BridgeService service = current;
        if (service == null) return context.getString(failed ? R.string.status_failed : R.string.status_stopped);
        return context.getString(R.string.status_running, service.server == null ? 0 : service.server.connections(),
            context.getString(service.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION)
                == PackageManager.PERMISSION_GRANTED ? R.string.location_allowed : R.string.location_denied));
    }

    @Override public void onCreate() {
        super.onCreate();
        showNotification();
        failed = false;
        try {
            sources = new AndroidSources(this);
            ble = new AndroidBLE(this);
            antUsb = new AndroidAntUsb(this);
            server = new BridgeServer(sources, ble, antUsb, BridgeAuth.token(this),
                () -> handler.post(this::stopIfIdle), () -> managed);
            current = this;
        } catch (IOException error) {
            failed = true;
            stopSelf();
        }
    }

    private void showNotification() {
        NotificationManager manager = getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel("bridge", getString(R.string.notification_channel_name), NotificationManager.IMPORTANCE_LOW));
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, BridgeActivity.class), PendingIntent.FLAG_IMMUTABLE);
        PendingIntent stop = PendingIntent.getService(this, 1, new Intent(this, BridgeService.class).setAction("stop"), PendingIntent.FLAG_IMMUTABLE);
        Notification notification = new Notification.Builder(this, "bridge")
            .setSmallIcon(android.R.drawable.ic_menu_compass).setContentTitle(getString(R.string.notification_title))
            .setContentText(getString(R.string.notification_text))
            .setContentIntent(open).setOngoing(true)
            .addAction(new Notification.Action.Builder(null, getString(R.string.stop), stop).build()).build();
        if (Build.VERSION.SDK_INT >= 29) {
            int type = Build.VERSION.SDK_INT >= 34 ? ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE : 0;
            if (Build.VERSION.SDK_INT >= 34
                    && checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED) {
                type |= ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE;
            }
            if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED) {
                type |= ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION;
            }
            startForeground(1, notification, type);
        } else startForeground(1, notification);
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && "stop".equals(intent.getAction())) stopSelf();
        else {
            boolean session = intent != null && START_SESSION.equals(intent.getAction());
            if (!launchModeSet) {
                managed = session;
                launchModeSet = true;
                // Abandoned launches must not leave a foreground service behind.
                if (managed) handler.postDelayed(this::stopIfIdle, 30000);
            } else if (!session) managed = false;
            showNotification();
            if (sources != null) sources.refreshPermissions();
        }
        // Restart only after an explicit action in the activity.
        return START_NOT_STICKY;
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onConfigurationChanged(Configuration configuration) {
        super.onConfigurationChanged(configuration);
        showNotification();
    }

    @Override public void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        current = null;
        if (server != null) server.close();
        if (antUsb != null) antUsb.close();
        if (sources != null) sources.close();
        if (ble != null) ble.close();
        stopForeground(STOP_FOREGROUND_REMOVE);
        super.onDestroy();
    }
}
