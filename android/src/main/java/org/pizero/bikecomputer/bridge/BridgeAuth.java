package org.pizero.bikecomputer.bridge;

import android.content.Context;
import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.SecureRandom;

/** Private, persistent pairing material, shared only by explicit document export. */
final class BridgeAuth {
    static synchronized String token(Context context) throws IOException {
        File file = new File(context.getFilesDir(), "android_bridge.auth");
        if (!file.exists()) {
            byte[] bytes = new byte[32];
            new SecureRandom().nextBytes(bytes);
            StringBuilder value = new StringBuilder();
            for (byte part : bytes) value.append(String.format("%02x", part & 0xff));
            try (java.io.FileOutputStream output = context.openFileOutput(file.getName(), Context.MODE_PRIVATE)) {
                output.write(value.toString().getBytes(StandardCharsets.UTF_8));
            }
        }
        return new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8).trim();
    }

    private BridgeAuth() { }
}
