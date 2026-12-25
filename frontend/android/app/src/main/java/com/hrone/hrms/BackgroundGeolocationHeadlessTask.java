package com.hrone.hrms;

import android.content.Context;
import android.util.Log;

import com.transistorsoft.locationmanager.adapter.BackgroundGeolocation;
import com.transistorsoft.locationmanager.adapter.callback.TSLocationCallback;
import com.transistorsoft.locationmanager.config.TSConfig;
import com.transistorsoft.locationmanager.event.LocationEvent;
import com.transistorsoft.locationmanager.location.TSCurrentPositionRequest;
import com.transistorsoft.locationmanager.event.EventName;
import com.transistorsoft.locationmanager.event.HeadlessEvent;
import com.transistorsoft.locationmanager.http.HttpResponse;

import org.greenrobot.eventbus.Subscribe;
import org.json.JSONObject;

/**
 * Runs only while the HR One UI is closed and the WFH location service keeps
 * running (stopOnTerminate=false). The SDK looks this class up as
 * "<applicationId>.BackgroundGeolocationHeadlessTask".
 *
 * Every GPS upload response from HRMS carries "tracking_active". When it is
 * false the employee's WFH session ended elsewhere (check-out on another
 * device, automatic absence, or HR revoked this device), so the service is
 * stopped instead of tracking and showing the notification until the app is
 * next opened. Readings still queued stay on the phone and upload later.
 */
public class BackgroundGeolocationHeadlessTask {
    private static final String TAG = "HRMSHeadlessTask";
    // Tracking asks for a reading every minute. The heartbeat only takes its
    // own fix when no reading has arrived for this long (a fallback).
    private static final long HEARTBEAT_FIX_AFTER_MS = 90_000L;
    private static volatile long lastLocationAtMs = 0L;

    @Subscribe
    public void onHeadlessTask(HeadlessEvent event) {
        String name = event.getName();
        if (EventName.HEARTBEAT.equals(name) || EventName.BOOT.equals(name)) {
            // Continuous readings come only in the "moving" state; after a
            // reboot or a restart the plugin is back in "stationary".
            ensureMoving(event.getContext());
        }
        if (EventName.HEARTBEAT.equals(name)) {
            if (System.currentTimeMillis() - lastLocationAtMs > HEARTBEAT_FIX_AFTER_MS) {
                // No reading for a while: take one, then upload it.
                captureHeartbeatFix(event.getContext());
            } else {
                WfhGpsUploader.requestFlush(event.getContext());
            }
            return;
        }
        if (EventName.LOCATION.equals(name)) lastLocationAtMs = System.currentTimeMillis();
        // HR One is closed: the native uploader delivers the queue on every
        // new reading, heartbeat, reconnection or restart.
        if (EventName.LOCATION.equals(name)
                || EventName.CONNECTIVITYCHANGE.equals(name) || EventName.BOOT.equals(name)
                || EventName.MOTIONCHANGE.equals(name) || EventName.TERMINATE.equals(name)) {
            WfhGpsUploader.requestFlush(event.getContext());
            return;
        }
        if (!EventName.HTTP.equals(name)) return;
        HttpResponse response = event.getHttpEvent();
        if (response == null || !Boolean.TRUE.equals(response.isSuccess())) return;
        String body = response.getResponseText();
        if (body == null || body.isEmpty()) return;
        try {
            JSONObject json = new JSONObject(body);
            // null means "unknown" (the batch held only leftover readings):
            // keep tracking. Stop only on an explicit false.
            if (json.has("tracking_active") && !json.isNull("tracking_active")
                    && !json.getBoolean("tracking_active")) {
                Log.i(TAG, "WFH session is no longer active for this device; stopping location service.");
                WfhGpsUploader.disable(event.getContext());
                BackgroundGeolocation.getInstance(event.getContext()).stop();
            }
        } catch (Exception error) {
            // Not an HRMS tracking response; leave the service running.
        }
    }

    static void captureHeartbeatFix(final Context context) {
        try {
            TSCurrentPositionRequest.Builder builder = new TSCurrentPositionRequest.Builder(context);
            builder.setSamples(1);
            builder.setPersist(true);
            builder.setTimeout(30);
            builder.setCallback(new TSLocationCallback() {
                @Override public void onLocation(LocationEvent location) { WfhGpsUploader.requestFlush(context); }
                @Override public void onError(Integer error) {
                    Log.w(TAG, "Heartbeat GPS fix failed: " + error);
                    WfhGpsUploader.requestFlush(context);
                }
            });
            BackgroundGeolocation.getInstance(context).getCurrentPosition(builder.build());
        } catch (Exception error) {
            Log.w(TAG, "Heartbeat GPS fix unavailable", error);
            WfhGpsUploader.requestFlush(context);
        }
    }

    /** Switch to the "moving" state while WFH tracking is on (see WfhGpsContext forceContinuousTracking). */
    static void ensureMoving(Context context) {
        try {
            TSConfig config = TSConfig.getInstance(context);
            if (config.getEnabled() && !config.getIsMoving()) {
                Log.i(TAG, "Tracking was stationary: switching to continuous readings.");
                BackgroundGeolocation.getInstance(context).changePace(true);
            }
        } catch (Exception error) {
            Log.w(TAG, "Could not switch tracking to continuous readings", error);
        }
    }
}
