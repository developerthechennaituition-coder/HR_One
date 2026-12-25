package com.hrone.hrms;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import com.transistorsoft.locationmanager.adapter.BackgroundGeolocation;
import com.transistorsoft.locationmanager.adapter.callback.TSConnectivityChangeCallback;
import com.transistorsoft.locationmanager.adapter.callback.TSHeartbeatCallback;
import com.transistorsoft.locationmanager.adapter.callback.TSLocationCallback;
import com.transistorsoft.locationmanager.event.ConnectivityChangeEvent;
import com.transistorsoft.locationmanager.event.HeartbeatEvent;
import com.transistorsoft.locationmanager.event.LocationEvent;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Uploads the WFH location queue from native code, so GPS reaches HRMS at all
 * times: screen off, during a phone call, while another app is in front,
 * after HR One is swiped away and after the phone restarts.
 *
 * The location SDK records every reading in its on-phone queue. This class
 * reads that queue and posts it to /api/v1/tracking/locations with a plain
 * HttpURLConnection (the same network stack as the app's check-in requests),
 * then deletes only the readings the server accepted. It runs in the location
 * service's process and never needs the WebView. The SDK's own uploader keeps
 * running too; the server keeps one copy per reading (uuid), so whichever
 * delivers first wins.
 *
 * It is triggered by each recorded location, the SDK heartbeat (every 60 s,
 * also while the phone sleeps), network reconnection, process start (boot) and
 * the headless task. Failed uploads are retried with backoff; readings stay on
 * the phone until the server has them.
 */
public final class WfhGpsUploader {
    private static final String TAG = "HRMSGpsUploader";
    private static final String PREFS = "hrms_wfh_gps_uploader";
    private static final int BATCH_SIZE = 100;
    private static final long MAX_RETRY_MS = 5 * 60 * 1000L;

    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();
    private static final Handler RETRY_HANDLER = new Handler(Looper.getMainLooper());
    private static final AtomicBoolean FLUSH_QUEUED = new AtomicBoolean(false);
    private static final List<AutoCloseable> LISTENERS = new ArrayList<>();
    private static int consecutiveFailures = 0;
    private static Runnable pendingRetry;

    private WfhGpsUploader() { }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    public static boolean isActive(Context context) {
        SharedPreferences p = prefs(context);
        return p.getBoolean("active", false) && !p.getString("api_base", "").isEmpty();
    }

    /** Called by the app after check-in / resume with the current WFH session. */
    public static void configure(Context context, String apiBase, String accessToken, String employeeId,
                                 String sessionId, String deviceId, String deviceToken) {
        Context app = context.getApplicationContext();
        prefs(app).edit()
                .putBoolean("active", true)
                .putString("api_base", apiBase.replaceAll("/+$", ""))
                .putString("access_token", accessToken)
                .putString("employee_id", employeeId)
                .putString("session_id", sessionId)
                .putString("device_id", deviceId)
                .putString("device_token", deviceToken)
                .commit();
        consecutiveFailures = 0;
        // The location plugin clears every SDK listener each time the HR One
        // screen loads, so they are registered again on every configure.
        EXECUTOR.execute(() -> registerListeners(app));
        requestFlush(app);
    }

    /** Check-out, logout or session ended: stop uploading under these credentials. */
    public static void disable(Context context) {
        prefs(context).edit()
                .putBoolean("active", false)
                .remove("access_token")
                .remove("device_token")
                .commit();
        cancelRetry();
    }

    /** Process start (including after a phone restart): resume if a session was active. */
    public static void onProcessStart(Context context) {
        Context app = context.getApplicationContext();
        if (!isActive(app)) return;
        EXECUTOR.execute(() -> registerListeners(app));
        requestFlush(app);
    }

    private static synchronized void registerListeners(Context app) {
        if (!isActive(app)) return;
        for (AutoCloseable listener : LISTENERS) {
            try { listener.close(); } catch (Exception ignored) { }
        }
        LISTENERS.clear();
        try {
            BackgroundGeolocation geo = BackgroundGeolocation.getInstance(app);
            LISTENERS.add(geo.onLocation(new TSLocationCallback() {
                @Override public void onLocation(LocationEvent event) { requestFlush(app); }
                @Override public void onError(Integer code) { }
            }));
            LISTENERS.add(geo.onHeartbeat(new TSHeartbeatCallback() {
                @Override public void onHeartbeat(HeartbeatEvent event) { requestFlush(app); }
            }));
            LISTENERS.add(geo.onConnectivityChange(new TSConnectivityChangeCallback() {
                @Override public void onConnectivityChange(ConnectivityChangeEvent event) {
                    if (event != null && event.hasConnection()) {
                        consecutiveFailures = 0;
                        requestFlush(app);
                    }
                }
            }));
        } catch (Exception error) {
            Log.w(TAG, "Could not register location listeners: " + error.getMessage());
        }
    }

    /** Coalesces triggers: at most one flush queued at a time. */
    public static void requestFlush(Context context) {
        Context app = context.getApplicationContext();
        if (!isActive(app) || !FLUSH_QUEUED.compareAndSet(false, true)) return;
        EXECUTOR.execute(() -> {
            FLUSH_QUEUED.set(false);
            flushNow(app);
        });
    }

    /** Runs a flush on the uploader thread and reports the result. */
    public interface ResultCallback { void onResult(JSONObject result); }

    public static void flushAndReport(Context context, ResultCallback callback) {
        Context app = context.getApplicationContext();
        EXECUTOR.execute(() -> callback.onResult(flushNow(app)));
    }

    private static void cancelRetry() {
        if (pendingRetry != null) RETRY_HANDLER.removeCallbacks(pendingRetry);
        pendingRetry = null;
    }

    private static void scheduleRetry(Context app) {
        cancelRetry();
        consecutiveFailures = Math.min(consecutiveFailures + 1, 10);
        long delay = Math.min(MAX_RETRY_MS, 15000L * (1L << Math.min(consecutiveFailures - 1, 5)));
        pendingRetry = () -> requestFlush(app);
        RETRY_HANDLER.postDelayed(pendingRetry, delay);
    }

    /** Sends up to BATCH_SIZE queued readings. Runs on EXECUTOR only. */
    private static JSONObject flushNow(Context app) {
        JSONObject result = new JSONObject();
        try {
            result.put("sent", 0);
            result.put("remaining", 0);
            if (!isActive(app)) { result.put("status", "inactive"); return result; }
            BackgroundGeolocation geo = BackgroundGeolocation.getInstance(app);
            JSONArray queued = geo.getLocations();
            int total = queued == null ? 0 : queued.length();
            result.put("remaining", total);
            if (total == 0) { consecutiveFailures = 0; result.put("status", "empty"); return result; }

            JSONArray batch = new JSONArray();
            List<String> uuids = new ArrayList<>();
            for (int index = 0; index < total && batch.length() < BATCH_SIZE; index++) {
                Object item = queued.get(index);
                JSONObject record = item instanceof JSONObject ? (JSONObject) item : new JSONObject(String.valueOf(item));
                batch.put(record);
                uuids.add(record.optString("uuid", record.optString("event_id", "")));
            }

            HttpResult response = postBatch(app, batch);
            if (response.code == 401 && refreshAccessToken(app)) response = postBatch(app, batch);
            result.put("http_status", response.code);

            if (response.code >= 200 && response.code < 300) {
                for (String uuid : uuids) {
                    if (!uuid.isEmpty()) geo.destroyLocation(uuid);
                }
                consecutiveFailures = 0;
                cancelRetry();
                result.put("sent", batch.length());
                result.put("remaining", Math.max(0, total - batch.length()));
                result.put("status", "uploaded");
                Log.i(TAG, "Uploaded " + batch.length() + " WFH GPS readings; " + (total - batch.length()) + " left.");
                JSONObject body = parse(response.body);
                if (body != null && body.has("tracking_active") && !body.isNull("tracking_active")
                        && !body.optBoolean("tracking_active", true)) {
                    // The WFH session ended elsewhere (check-out, absence, HR revocation).
                    Log.i(TAG, "WFH session is no longer active for this device; stopping location service.");
                    disable(app);
                    geo.stop();
                    result.put("status", "session_inactive");
                } else if (total > batch.length()) {
                    requestFlush(app);
                }
                return result;
            }

            if (response.code == 422) {
                // Remove only the readings the server names as invalid, so one
                // malformed reading cannot block the queue forever.
                Set<Integer> invalid = invalidIndexes(response.body);
                for (Integer index : invalid) {
                    if (index >= 0 && index < uuids.size() && !uuids.get(index).isEmpty()) {
                        geo.destroyLocation(uuids.get(index));
                    }
                }
                Log.w(TAG, "Server rejected " + invalid.size() + " invalid GPS readings (HTTP 422).");
                if (!invalid.isEmpty()) { requestFlush(app); result.put("status", "invalid_removed"); return result; }
            } else {
                Log.w(TAG, "WFH GPS upload failed (HTTP " + response.code + "); readings kept for retry.");
            }
            result.put("status", "retry");
            scheduleRetry(app);
        } catch (Exception error) {
            // Offline, DNS failure, timeout: keep everything and retry later.
            Log.w(TAG, "WFH GPS upload deferred: " + error.getClass().getSimpleName() + " " + error.getMessage());
            try { result.put("status", "offline"); } catch (Exception ignored) { }
            scheduleRetry(app);
        }
        return result;
    }

    private static final class HttpResult {
        final int code;
        final String body;
        HttpResult(int code, String body) { this.code = code; this.body = body; }
    }

    private static HttpResult postBatch(Context app, JSONArray batch) throws Exception {
        SharedPreferences p = prefs(app);
        JSONObject payload = new JSONObject();
        payload.put("locations", batch);
        // Fallback credentials for readings without extras; readings carrying
        // their own extras are verified against those.
        payload.put("employee_id", p.getString("employee_id", ""));
        payload.put("session_id", p.getString("session_id", ""));
        payload.put("device_id", p.getString("device_id", ""));
        payload.put("device_token", p.getString("device_token", ""));
        return send(p.getString("api_base", "") + "/api/v1/tracking/locations", "application/json",
                payload.toString(), p.getString("access_token", ""));
    }

    /** Gets a new access token with the registered device token (same endpoint the SDK uses). */
    private static boolean refreshAccessToken(Context app) {
        SharedPreferences p = prefs(app);
        try {
            String form = "refresh_token=" + URLEncoder.encode(p.getString("device_token", ""), "UTF-8")
                    + "&session_id=" + URLEncoder.encode(p.getString("session_id", ""), "UTF-8")
                    + "&device_id=" + URLEncoder.encode(p.getString("device_id", ""), "UTF-8");
            HttpResult response = send(p.getString("api_base", "") + "/api/v1/tracking/authorization/refresh",
                    "application/x-www-form-urlencoded", form, null);
            JSONObject body = parse(response.body);
            String token = body == null ? "" : body.optString("accessToken", "");
            if (response.code == 200 && !token.isEmpty()) {
                p.edit().putString("access_token", token).commit();
                return true;
            }
            Log.w(TAG, "GPS access token refresh failed (HTTP " + response.code + ").");
        } catch (Exception error) {
            Log.w(TAG, "GPS access token refresh deferred: " + error.getMessage());
        }
        return false;
    }

    private static HttpResult send(String url, String contentType, String body, String bearer) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(url).openConnection();
        try {
            connection.setConnectTimeout(20000);
            connection.setReadTimeout(30000);
            connection.setRequestMethod("POST");
            connection.setDoOutput(true);
            connection.setRequestProperty("Content-Type", contentType);
            connection.setRequestProperty("Accept", "application/json");
            connection.setRequestProperty("X-GPS-Source", "android_native_uploader");
            if (bearer != null && !bearer.isEmpty()) connection.setRequestProperty("Authorization", "Bearer " + bearer);
            byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
            connection.setFixedLengthStreamingMode(bytes.length);
            try (OutputStream output = connection.getOutputStream()) { output.write(bytes); }
            int code = connection.getResponseCode();
            InputStream stream = code >= 400 ? connection.getErrorStream() : connection.getInputStream();
            return new HttpResult(code, read(stream));
        } finally {
            connection.disconnect();
        }
    }

    private static String read(InputStream stream) throws Exception {
        if (stream == null) return "";
        try (InputStream input = stream) {
            ByteArrayOutputStream buffer = new ByteArrayOutputStream();
            byte[] chunk = new byte[8192];
            int count;
            while ((count = input.read(chunk)) != -1 && buffer.size() < 1024 * 1024) buffer.write(chunk, 0, count);
            return buffer.toString("UTF-8");
        }
    }

    private static JSONObject parse(String body) {
        try { return body == null || body.isEmpty() ? null : new JSONObject(body); } catch (Exception error) { return null; }
    }

    private static Set<Integer> invalidIndexes(String body) {
        Set<Integer> indexes = new HashSet<>();
        JSONObject json = parse(body);
        JSONObject detail = json == null ? null : json.optJSONObject("detail");
        JSONArray errors = detail == null ? null : detail.optJSONArray("errors");
        if (errors == null) return indexes;
        for (int i = 0; i < errors.length(); i++) {
            JSONObject error = errors.optJSONObject(i);
            String field = error == null ? "" : error.optString("field", "");
            java.util.regex.Matcher matcher = java.util.regex.Pattern.compile("^locations\\.(\\d+)").matcher(field);
            if (matcher.find()) indexes.add(Integer.parseInt(matcher.group(1)));
        }
        return indexes;
    }
}
