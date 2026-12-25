package com.hrone.hrms;

import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Phone makers add their own battery managers on top of Android, and these
 * close or freeze background apps (and cut their network) when the screen is
 * off unless the user allows HR One. Android offers no API to read or change
 * these settings, so HR One can only open the right screen. Screen names and
 * activities differ by OS version: each target lists known activities, newest
 * first, and falls back to the app's own settings page.
 *
 * Groups: coloros (OPPO, realme, OnePlus), miui (Xiaomi, Redmi, POCO),
 * funtouch (vivo, iQOO), samsung, emui (Huawei, Honor), transsion (Infinix,
 * Tecno, itel), stock (everything else: Android's own settings suffice).
 */
final class OemBackgroundSettings {
    private OemBackgroundSettings() { }

    static String group() {
        String maker = ((Build.MANUFACTURER == null ? "" : Build.MANUFACTURER) + " "
                + (Build.BRAND == null ? "" : Build.BRAND)).toLowerCase(Locale.ROOT);
        if (maker.contains("oppo") || maker.contains("realme") || maker.contains("oneplus")) return "coloros";
        if (maker.contains("xiaomi") || maker.contains("redmi") || maker.contains("poco")) return "miui";
        if (maker.contains("vivo") || maker.contains("iqoo")) return "funtouch";
        if (maker.contains("samsung")) return "samsung";
        if (maker.contains("huawei") || maker.contains("honor")) return "emui";
        if (maker.contains("infinix") || maker.contains("tecno") || maker.contains("itel")) return "transsion";
        return "stock";
    }

    /** Opens the screen for target ("autostart", "battery_app", "battery_saver"). Returns "oem", "android" or "app". */
    static String open(Context context, String target) {
        String pkg = context.getPackageName();
        for (Intent intent : candidates(group(), target, pkg)) {
            if (start(context, intent)) return "oem";
        }
        if ("battery_saver".equals(target) || "battery_app".equals(target)) {
            if (start(context, new Intent("android.intent.action.POWER_USAGE_SUMMARY"))) return "android";
        }
        Intent details = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + pkg));
        return start(context, details) ? "app" : "none";
    }

    private static boolean start(Context context, Intent intent) {
        try {
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            context.startActivity(intent);
            return true;
        } catch (Exception notOnThisPhone) {
            return false;
        }
    }

    private static Intent component(String pkg, String cls) {
        return new Intent().setComponent(new ComponentName(pkg, cls));
    }

    private static List<Intent> candidates(String group, String target, String appPackage) {
        List<Intent> list = new ArrayList<>();
        switch (group + ":" + target) {
            case "coloros:autostart":
                list.add(component("com.coloros.safecenter", "com.coloros.safecenter.startupapp.StartupAppListActivity"));
                list.add(component("com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity"));
                list.add(component("com.oppo.safe", "com.oppo.safe.permission.startup.StartupAppListActivity"));
                list.add(component("com.oplus.safecenter", "com.oplus.safecenter.startupapp.StartupAppListActivity"));
                break;
            case "coloros:battery_app":
                list.add(component("com.coloros.oppoguardelf", "com.coloros.powermanager.fuelgaue.PowerAppsBgSetting")
                        .putExtra("pkgName", appPackage));
                list.add(component("com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerAppsBgSetting")
                        .putExtra("pkgName", appPackage));
                list.add(component("com.coloros.oppoguardelf", "com.coloros.powermanager.fuelgaue.PowerUsageModelActivity"));
                break;
            case "coloros:battery_saver":
                list.add(component("com.coloros.oppoguardelf", "com.coloros.powermanager.fuelgaue.PowerConsumptionActivity"));
                list.add(component("com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerConsumptionActivity"));
                break;
            case "miui:autostart":
                list.add(component("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity"));
                break;
            case "miui:battery_app":
                list.add(component("com.miui.powerkeeper", "com.miui.powerkeeper.ui.HiddenAppsConfigActivity")
                        .putExtra("package_name", appPackage).putExtra("package_label", "HR One"));
                break;
            case "funtouch:autostart":
                list.add(component("com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity"));
                list.add(component("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.BgStartUpManager"));
                list.add(component("com.iqoo.secure", "com.iqoo.secure.safecenter.MainActivity"));
                break;
            case "funtouch:battery_app":
                list.add(component("com.iqoo.powersaving", "com.iqoo.powersaving.PowerSavingManagerActivity"));
                list.add(component("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.AddWhiteListActivity"));
                list.add(component("com.vivo.abe", "com.vivo.applicationbehaviorengine.ui.ExcessivePowerManagerActivity"));
                break;
            case "samsung:battery_saver":
            case "samsung:battery_app":
                list.add(component("com.samsung.android.lool", "com.samsung.android.sm.battery.ui.BatteryActivity"));
                list.add(component("com.samsung.android.sm", "com.samsung.android.sm.ui.battery.BatteryActivity"));
                break;
            case "emui:autostart":
                list.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"));
                list.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.appcontrol.activity.StartupAppControlActivity"));
                list.add(component("com.hihonor.systemmanager", "com.hihonor.systemmanager.startupmgr.ui.StartupNormalAppListActivity"));
                break;
            case "emui:battery_app":
                list.add(component("com.huawei.systemmanager", "com.huawei.systemmanager.optimize.process.ProtectActivity"));
                break;
            case "transsion:autostart":
                list.add(component("com.transsion.phonemaster", "com.cyin.himgr.autostart.AutoStartActivity"));
                break;
            default:
                break;
        }
        return list;
    }
}
