package org.pizero.bikecomputer.bridge;

import org.json.JSONException;
import org.json.JSONObject;

/** JSON values shared by the bridge's IPC producers. */
final class BridgeJson {
    private BridgeJson() { }

    static JSONObject json(Object... items) {
        JSONObject result = new JSONObject();
        for (int index = 0; index < items.length; index += 2)
            put(result, (String) items[index], items[index + 1]);
        return result;
    }

    static void put(JSONObject object, String key, Object value) {
        try {
            if (value instanceof Number && !Double.isFinite(((Number) value).doubleValue())) value = null;
            object.put(key, value == null ? JSONObject.NULL : value);
        } catch (JSONException error) {
            throw new IllegalArgumentException("Invalid JSON value", error);
        }
    }
}
