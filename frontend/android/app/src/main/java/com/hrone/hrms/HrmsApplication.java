package com.hrone.hrms;

import android.app.Application;
import android.util.Log;

/**
 * Runs whenever Android starts the HR One process, including when the WFH
 * location service restarts after a phone reboot or after the system killed
 * the app. A WFH session that was active resumes its GPS uploads at once,
 * without waiting for the employee to open the app.
 */
public class HrmsApplication extends Application {
    @Override
    public void onCreate() {
        super.onCreate();
        try {
            WfhGpsUploader.onProcessStart(this);
            // A restarted location service comes back "stationary": switch it
            // to continuous readings while a WFH shift is being tracked.
            BackgroundGeolocationHeadlessTask.ensureMoving(this);
        } catch (Exception error) {
            // Never block app start-up; the next location event retries.
            Log.w("HrmsApplication", "WFH GPS uploader not resumed: " + error.getMessage());
        }
    }
}
