package com.hrone.hrms;

import android.content.Context;
import android.util.Log;

import com.google.firebase.messaging.FirebaseMessagingService;
import com.google.firebase.messaging.RemoteMessage;
import com.transistorsoft.locationmanager.adapter.BackgroundGeolocation;
import com.transistorsoft.locationmanager.adapter.callback.TSCallback;
import com.transistorsoft.locationmanager.config.TSConfig;

/**
 * Receives the HRMS "wfh_gps_wake" push (backend app/wfh_wake_push.py).
 *
 * The server sends it when a checked-in WFH session has had no contact from
 * this phone for 5 minutes, usually because the phone's battery manager
 * closed HR One. A high-priority push may start a foreground service from
 * the background, so this restarts the location service, takes one GPS fix
 * and uploads the queue.
 *
 * Tracking is restarted only if it was meant to be running: after check-out
 * or logout the location service is stopped (TSConfig enabled = false) and a
 * late push changes nothing.
 */
public class WfhWakeMessagingService extends FirebaseMessagingService {
    private static final String TAG = "HRMSWakePush";
    static final String PREFS = "hrms_wfh_push";
    static final String TOKEN_KEY = "token";

    @Override
    public void onMessageReceived(RemoteMessage message) {
        if (!"wfh_gps_wake".equals(message.getData().get("type"))) return;
        final Context context = getApplicationContext();
        if (!TSConfig.getInstance(context).getEnabled()) {
            Log.i(TAG, "Wake push ignored: WFH tracking is not active on this phone.");
            return;
        }
        Log.i(TAG, "Wake push received: restarting WFH location tracking.");
        BackgroundGeolocation.getInstance(context).start(new TSCallback() {
            @Override public void onSuccess() {
                BackgroundGeolocationHeadlessTask.ensureMoving(context);
                BackgroundGeolocationHeadlessTask.captureHeartbeatFix(context);
            }
            @Override public void onFailure(String error) {
                Log.w(TAG, "Could not restart location tracking: " + error);
                WfhGpsUploader.requestFlush(context);
            }
        });
    }

    @Override
    public void onNewToken(String token) {
        // The app sends it to HRMS with the next tracking start (getPushToken).
        getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit().putString(TOKEN_KEY, token).apply();
    }
}
