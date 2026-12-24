package org.pizero.bikecomputer.bridge;

import android.os.SystemClock;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.function.BooleanSupplier;
import static org.pizero.bikecomputer.bridge.BridgeJson.json;
import static org.pizero.bikecomputer.bridge.BridgeJson.put;

/** Bounded loopback transport; slow clients cannot block sensor callbacks. */
final class BridgeServer implements AutoCloseable {
    static final int PORT = 8765;
    private static final int MAX_CLIENTS = 4;
    private static final int MAX_FRAME_BYTES = 64 * 1024;
    private final AndroidSources sources;
    private final AndroidBLE ble;
    private final AndroidAntUsb antUsb;
    private final byte[] token;
    private final ServerSocket server;
    private final Set<Client> clients = new HashSet<>();
    private final ExecutorService workers = Executors.newFixedThreadPool(MAX_CLIENTS);
    private final Thread acceptThread;
    private volatile boolean closed;
    private final Runnable clientsChanged;
    private final BooleanSupplier managed;

    BridgeServer(AndroidSources sources, AndroidBLE ble, AndroidAntUsb antUsb, String token, Runnable clientsChanged,
            BooleanSupplier managed) throws IOException {
        this.sources = sources;
        this.ble = ble;
        this.antUsb = antUsb;
        this.clientsChanged = clientsChanged;
        this.managed = managed;
        this.token = token.getBytes(StandardCharsets.UTF_8);
        server = new ServerSocket(PORT, MAX_CLIENTS, InetAddress.getByName("127.0.0.1"));
        acceptThread = new Thread(this::accept, "bridge-accept");
        acceptThread.start();
    }

    private void accept() {
        while (!closed) {
            try {
                Socket socket = server.accept();
                socket.setTcpNoDelay(true);
                synchronized (clients) {
                    if (closed || clients.size() >= MAX_CLIENTS) { socket.close(); continue; }
                    Client client = new Client(socket);
                    clients.add(client);
                    workers.execute(client);
                }
            } catch (IOException error) {
                if (!closed) close();
            }
        }
    }

    int connections() {
        synchronized (clients) {
            int count = 0;
            for (Client client : clients) if (client.authenticated) count++;
            return count;
        }
    }

    boolean closeIfIdle() {
        synchronized (clients) {
            // Acceptance and closing use the same lock, including unauthenticated peers.
            if (!clients.isEmpty()) return false;
            close();
            return true;
        }
    }

    private JSONObject capabilities() {
        JSONObject value = sources.capabilities();
        put(value, "ble", ble.capabilities());
        put(value, "bt", ble.bluetooth.capabilities());
        put(value, "ant_usb", antUsb.capabilities());
        return value;
    }

    private void updateSubscriptions() {
        synchronized (clients) {
            Set<String> union = new HashSet<>();
            for (Client client : clients) union.addAll(client.kinds);
            sources.subscribe(union);
        }
    }

    private static String validateSubscription(JSONArray requested, Object period, Set<String> selected)
            throws JSONException {
        if (requested == null || !(period instanceof Integer) || (Integer) period < 100 || (Integer) period > 60000)
            return "invalid_subscription";

        for (int index = 0; index < requested.length(); index++) {
            Object value = requested.get(index);
            if (!(value instanceof String) || !Arrays.asList(AndroidSources.KINDS).contains(value))
                return "invalid_kind";
            selected.add((String) value);
        }
        return null;
    }

    private final class Client implements Runnable {
        private final Socket socket;
        private final ByteArrayOutputStream frame = new ByteArrayOutputStream();
        private final Set<String> kinds = new HashSet<>();
        private volatile boolean authenticated;
        private AndroidBLE.Session bleSession;
        private AndroidAntUsb.Session antUsbSession;
        private final ArrayBlockingQueue<JSONObject> outgoing = new ArrayBlockingQueue<>(256);

        private void fail() {
            try { socket.close(); } catch (IOException ignored) { }
        }

        private void enqueue(JSONObject message) {
            if (!outgoing.offer(message)) fail();
        }
        private int periodMs = 1000;

        Client(Socket socket) { this.socket = socket; }

        private JSONObject read(BufferedInputStream input, long deadline) throws IOException, JSONException {
            try {
                while (true) {
                    if (SystemClock.elapsedRealtime() >= deadline) throw new IOException("Authentication timeout");
                    int value = input.read();
                    if (value == -1) throw new EOFException();
                    if (value == '\n') {
                        String line = new String(frame.toByteArray(), StandardCharsets.UTF_8);
                        frame.reset();
                        return new JSONObject(line);
                    }
                    if (frame.size() >= MAX_FRAME_BYTES) throw new IOException("Frame too large");
                    frame.write(value);
                }
            } catch (SocketTimeoutException timeout) { return null; }
        }

        private void send(OutputStream output, JSONObject message) throws IOException {
            output.write((message.toString() + "\n").getBytes(StandardCharsets.UTF_8));
            output.flush();
        }

        @Override public void run() {
            try (Socket connection = socket;
                    BufferedInputStream input = new BufferedInputStream(connection.getInputStream());
                    OutputStream output = connection.getOutputStream()) {
                connection.setSoTimeout(100);
                long deadline = SystemClock.elapsedRealtime() + 5000;
                JSONObject hello = null;
                while (hello == null && SystemClock.elapsedRealtime() < deadline) hello = read(input, deadline);
                if (hello == null || !hello.optString("type").equals("hello")
                        || !(hello.opt("protocol_version") instanceof Integer) || hello.getInt("protocol_version") != 1
                        || !MessageDigest.isEqual(token, hello.optString("token").getBytes(StandardCharsets.UTF_8))) return;
                authenticated = true;
                bleSession = ble.session(sources.session(), this::enqueue, this::fail);
                antUsbSession = antUsb.session(this::enqueue);
                JSONObject initial = capabilities();
                String version = initial.toString();
                send(output, json("type", "hello", "protocol_version", 1,
                    "session_id", sources.session(), "capabilities", initial));
                long nextSample = 0;
                while (!closed && !connection.isClosed()) {
                    JSONObject message = read(input, Long.MAX_VALUE);
                    if (message != null) {
                        if (!handle(output, message)) break;
                        nextSample = 0;
                    }
                    for (int count = 0; count < 64; count++) {
                        JSONObject queued = outgoing.poll();
                        if (queued == null) break;
                        send(output, queued);
                    }
                    JSONObject current = capabilities();
                    String updated = current.toString();
                    if (!updated.equals(version)) {
                        send(output, json("type", "event", "feature", "capabilities", "data", current));
                        version = updated;
                    }
                    long now = SystemClock.elapsedRealtime();
                    if (now < nextSample) continue;
                    nextSample = now + periodMs;
                    for (String kind : kinds) {
                        JSONObject sample = sources.sample(kind);
                        if (sample == null) continue;
                        long sent = SystemClock.elapsedRealtimeNanos();
                        if (sent < sample.getLong("measured_at_ns")) continue;
                        put(sample, "source_sent_at_ns", sent);
                        send(output, json("type", "event", "feature", "sample", "data", sample));
                    }
                }
            } catch (IOException | JSONException error) {
                // Neither frames nor exception messages may expose tokens or location data.
            } finally {
                if (antUsbSession != null) antUsbSession.close();
                if (bleSession != null) bleSession.close();
                synchronized (clients) { clients.remove(this); }
                updateSubscriptions();
                clientsChanged.run();
            }
        }

        private boolean handle(OutputStream output, JSONObject request) throws IOException, JSONException {
            Object id = request.opt("id");
            if (!request.optString("type").equals("request") || !(id instanceof Integer || id instanceof Long)) {
                throw new IOException("Invalid request envelope");
            }
            String operation = request.optString("operation");
            if (operation.startsWith("ant.usb.")) {
                JSONObject params = request.optJSONObject("params");
                antUsbSession.request(id, operation, params == null ? json() : params);
                return true;
            }
            if (operation.equals("runtime.acquire") || operation.equals("runtime.release")) {
                send(output, json("type", "response", "id", id, "result",
                    json("lifecycle_version", 1, "managed", managed.getAsBoolean())));
                return !operation.equals("runtime.release");
            }
            if (operation.startsWith("ble.") || operation.startsWith("gb.") || operation.startsWith("bt.")) {
                JSONObject params = request.optJSONObject("params");
                bleSession.request(id, operation, params == null ? json() : params);
                return true;
            }
            JSONObject params = request.optJSONObject("params");
            JSONArray requested = params == null ? null : params.optJSONArray("kinds");
            Object period = params == null ? null : params.opt("period_ms");
            Set<String> selected = new HashSet<>();
            String error = operation.equals("subscribe")
                ? validateSubscription(requested, period, selected) : "unsupported_operation";
            if (error != null) {
                send(output, json("type", "response", "id", id, "error", json("code", error)));
                return true;
            }
            synchronized (clients) {
                kinds.clear();
                kinds.addAll(selected);
            }
            periodMs = (Integer) period;
            send(output, json("type", "response", "id", id, "result", json("kinds", new JSONArray(selected), "period_ms", periodMs)));
            updateSubscriptions();
            return true;
        }
    }

    @Override public void close() {
        closed = true;
        try { server.close(); } catch (IOException ignored) { }
        synchronized (clients) {
            for (Client client : clients) {
                try { client.socket.close(); } catch (IOException ignored) { }
            }
        }
        workers.shutdownNow();
    }
}
