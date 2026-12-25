package com.hrone.hrms;

import android.Manifest;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.location.LocationManager;
import android.net.Uri;
import android.os.Build;
import android.os.PowerManager;
import android.provider.Settings;

import androidx.core.content.ContextCompat;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.google.firebase.FirebaseApp;
import com.google.firebase.messaging.FirebaseMessaging;

@CapacitorPlugin(name = "WfhBackgroundSettings")
public class WfhBackgroundSettingsPlugin extends Plugin {
    private String manufacturer() { return Build.MANUFACTURER == null ? "" : Build.MANUFACTURER.toLowerCase(); }

    // Native WFH GPS uploader (see WfhGpsUploader): keeps delivering readings
    // while the screen is off or HR One is closed.
    @PluginMethod
    public void configureGpsUploader(PluginCall call) {
        String apiBase = call.getString("apiBase", "");
        String accessToken = call.getString("accessToken", "");
        String employeeId = call.getString("employeeId", "");
        String sessionId = call.getString("sessionId", "");
        String deviceId = call.getString("deviceId", "");
        String deviceToken = call.getString("deviceToken", "");
        if (apiBase.isEmpty() || !apiBase.startsWith("http") || accessToken.isEmpty() || employeeId.isEmpty()
                || sessionId.isEmpty() || deviceId.isEmpty() || deviceToken.isEmpty()) {
            call.reject("Complete GPS uploader settings are required.");
            return;
        }
        WfhGpsUploader.configure(getContext(), apiBase, accessToken, employeeId, sessionId, deviceId, deviceToken);
        call.resolve();
    }

    @PluginMethod
    public void flushGpsUploads(PluginCall call) {
        WfhGpsUploader.flushAndReport(getContext(), result -> {
            JSObject response = new JSObject();
            response.put("status", result.optString("status", ""));
            response.put("sent", result.optInt("sent", 0));
            response.put("remaining", result.optInt("remaining", 0));
            if (result.has("http_status")) response.put("httpStatus", result.optInt("http_status"));
            call.resolve(response);
        });
    }

    @PluginMethod
    public void disableGpsUploader(PluginCall call) {
        WfhGpsUploader.disable(getContext());
        call.resolve();
    }

    // Firebase token for the server's "wake a silent phone" push. Resolves
    // { available: false } when the app was built without google-services.json.
    @PluginMethod
    public void getPushToken(PluginCall call) {
        JSObject result = new JSObject();
        Context context = getContext();
        try {
            if (FirebaseApp.getApps(context).isEmpty() && FirebaseApp.initializeApp(context) == null) {
                result.put("available", false);
                call.resolve(result);
                return;
            }
        } catch (Exception notConfigured) {
            result.put("available", false);
            call.resolve(result);
            return;
        }
        FirebaseMessaging.getInstance().getToken().addOnCompleteListener(task -> {
            String token = task.isSuccessful() ? task.getResult() : null;
            if (token == null) {
                token = context.getSharedPreferences(WfhWakeMessagingService.PREFS, Context.MODE_PRIVATE)
                        .getString(WfhWakeMessagingService.TOKEN_KEY, null);
            }
            result.put("available", token != null);
            if (token != null) result.put("token", token);
            call.resolve(result);
        });
    }

    // Opens a phone maker's background / battery screen for HR One.
    // target: "autostart", "battery_app" or "battery_saver".
    @PluginMethod
    public void openOemSetting(PluginCall call) {
        String target = call.getString("target", "battery_app");
        JSObject result = new JSObject();
        result.put("screen", OemBackgroundSettings.open(getContext(), target));
        result.put("group", OemBackgroundSettings.group());
        call.resolve(result);
    }

    @PluginMethod
    public void getDeviceInfo(PluginCall call) {
        JSObject result = new JSObject();
        result.put("manufacturer", Build.MANUFACTURER == null ? "" : Build.MANUFACTURER);
        result.put("model", Build.MODEL == null ? "" : Build.MODEL);
        try {
            android.os.BatteryManager manager = (android.os.BatteryManager) getContext().getSystemService(Context.BATTERY_SERVICE);
            int level = manager == null ? -1 : manager.getIntProperty(android.os.BatteryManager.BATTERY_PROPERTY_CAPACITY);
            if (level >= 0) result.put("batteryLevel", level);
        } catch (Exception ignored) { }
        call.resolve(result);
    }

    @PluginMethod
    public void getReadiness(PluginCall call) {
        Context context = getContext();
        boolean fine = ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
        boolean coarse = ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
        boolean background = Build.VERSION.SDK_INT < 29 || ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED;
        boolean locationEnabled = false;
        try {
            LocationManager manager = (LocationManager) context.getSystemService(Context.LOCATION_SERVICE);
            locationEnabled = manager != null && (Build.VERSION.SDK_INT >= 28 ? manager.isLocationEnabled() : manager.isProviderEnabled(LocationManager.GPS_PROVIDER));
        } catch (Exception ignored) { }
        PowerManager power = (PowerManager) context.getSystemService(Context.POWER_SERVICE);
        boolean batteryExempt = Build.VERSION.SDK_INT < 23 || (power != null && power.isIgnoringBatteryOptimizations(context.getPackageName()));
        boolean notifications = Build.VERSION.SDK_INT < 33 || ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED;
        JSObject result = new JSObject();
        result.put("fineLocation", fine);
        result.put("coarseLocation", coarse);
        result.put("backgroundLocation", background);
        result.put("locationEnabled", locationEnabled);
        result.put("batteryExempt", batteryExempt);
        result.put("notifications", notifications);
        result.put("manufacturer", Build.MANUFACTURER == null ? "" : Build.MANUFACTURER);
        result.put("model", Build.MODEL == null ? "" : Build.MODEL);
        result.put("oemGroup", OemBackgroundSettings.group());
        result.put("androidVersion", Build.VERSION.SDK_INT);
        result.put("ready", fine && background && locationEnabled && batteryExempt && notifications);
        call.resolve(result);
    }

    @PluginMethod
    public void requestBatteryOptimizationExemption(PluginCall call) {
        JSObject result = new JSObject();
        if (Build.VERSION.SDK_INT < 23) { result.put("supported", false); result.put("alreadyExempt", true); call.resolve(result); return; }
        PowerManager power = (PowerManager) getContext().getSystemService(Context.POWER_SERVICE);
        boolean exempt = power != null && power.isIgnoringBatteryOptimizations(getContext().getPackageName());
        result.put("supported", true); result.put("alreadyExempt", exempt);
        if (!exempt) {
            try {
                Intent intent = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
                intent.setData(Uri.parse("package:" + getContext().getPackageName()));
                getContext().startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                result.put("promptOpened", true);
            } catch (Exception e) { result.put("promptOpened", false); }
        }
        call.resolve(result);
    }

    @PluginMethod
    public void openAppSettings(PluginCall call) {
        try {
            Intent intent = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + getContext().getPackageName()));
            getContext().startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            JSObject result = new JSObject(); result.put("opened", true); call.resolve(result);
        } catch (Exception e) { call.reject("Unable to open HRMS application settings.", e); }
    }

    @PluginMethod
    public void openLocationSettings(PluginCall call) {
        // Location Services (the device GPS switch) cannot be enabled from an
        // app; open the system Location screen so the employee can turn it on.
        try {
            Intent intent = new Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS);
            getContext().startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            JSObject result = new JSObject(); result.put("opened", true); call.resolve(result);
        } catch (Exception e) {
            openAppSettings(call);
        }
    }

    @PluginMethod
    public void openManufacturerBackgroundSettings(PluginCall call) {
        String maker = manufacturer();
        String[] packages;
        if (maker.contains("oppo") || maker.contains("realme")) packages = new String[]{"com.coloros.safecenter", "com.oppo.safe", "com.coloros.oppoguardelf"};
        else if (maker.contains("xiaomi") || maker.contains("redmi") || maker.contains("poco")) packages = new String[]{"com.miui.securitycenter", "com.miui.powerkeeper"};
        else if (maker.contains("vivo") || maker.contains("iqoo")) packages = new String[]{"com.iqoo.secure", "com.vivo.permissionmanager"};
        else if (maker.contains("samsung")) packages = new String[]{"com.samsung.android.lool"};
        else packages = new String[]{};
        for (String packageName : packages) {
            try {
                Intent intent = getContext().getPackageManager().getLaunchIntentForPackage(packageName);
                if (intent != null) { getContext().startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); JSObject result = new JSObject(); result.put("opened", true); result.put("manufacturer", maker); call.resolve(result); return; }
            } catch (Exception ignored) { }
        }
        openAppSettings(call);
    }
}
