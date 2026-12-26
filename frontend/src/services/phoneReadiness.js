// Which phone settings WFH GPS tracking needs, per Android phone maker.
//
// Android's own settings (location "Allow all the time", battery
// "Unrestricted", notifications) are read from the phone and ticked
// automatically. Phone makers add battery managers of their own that close
// or freeze background apps and cut their network when the screen is off;
// Android cannot read those, so the employee opens the screen (button) and
// confirms each one (tick box). The group comes from the native plugin
// (OemBackgroundSettings.java).

export const OEM_GROUP_NAMES = {
  coloros: "OPPO / realme / OnePlus",
  miui: "Xiaomi / Redmi / POCO",
  funtouch: "vivo / iQOO",
  samsung: "Samsung",
  emui: "Huawei / Honor",
  transsion: "Infinix / Tecno / itel",
  stock: "",
};

const LOCK_IN_RECENTS = {
  key: "lock_recents",
  label: "HR One locked in Recent apps",
  hint: "Open Recent apps, then pull the HR One card down (or tap its menu) and choose Lock. Clearing recent apps then leaves HR One running.",
};

// Steps per group: target = screen opened by OemBackgroundSettings.open().
const OEM_STEPS = {
  coloros: [
    { key: "bg_activity", target: "battery_app", label: "Battery: \"Allow background activity\" on (and \"Allow foreground activity\")",
      hint: "Settings > Battery > App battery management (or Apps > HR One > Battery usage)." },
    { key: "autostart", target: "autostart", label: "Auto launch / Auto startup on for HR One",
      hint: "Settings > App management > Auto launch (or Privacy permissions > Startup manager)." },
    { key: "sleep_standby", target: "battery_saver", label: "\"Sleep standby optimisation\" off",
      hint: "Settings > Battery > More settings. When on, ColorOS cuts the network while the screen is off, so GPS readings wait on the phone." },
    LOCK_IN_RECENTS,
  ],
  miui: [
    { key: "autostart", target: "autostart", label: "Autostart on for HR One",
      hint: "Security app > Permissions > Autostart (or Apps > HR One > Autostart)." },
    { key: "battery_saver", target: "battery_app", label: "Battery saver: \"No restrictions\" for HR One",
      hint: "Apps > HR One > Battery saver > No restrictions." },
    LOCK_IN_RECENTS,
  ],
  funtouch: [
    { key: "bg_power", target: "battery_app", label: "\"Allow high background power consumption\" on for HR One",
      hint: "Settings > Battery > Background power consumption management > HR One." },
    { key: "autostart", target: "autostart", label: "Auto-start allowed for HR One",
      hint: "i Manager > App manager > Autostart manager (or Settings > Apps > Autostart)." },
    LOCK_IN_RECENTS,
  ],
  samsung: [
    { key: "never_sleeping", target: "battery_app", label: "HR One in \"Never sleeping apps\" (not in Sleeping or Deep sleeping apps)",
      hint: "Settings > Battery (and device care) > Background usage limits > Never sleeping apps > add HR One." },
  ],
  emui: [
    { key: "app_launch", target: "autostart", label: "App launch: HR One \"Manage manually\" with all three switches on",
      hint: "Settings > Battery > App launch > HR One: Auto-launch, Secondary launch and Run in background." },
    LOCK_IN_RECENTS,
  ],
  transsion: [
    { key: "autostart", target: "autostart", label: "Auto-start on for HR One",
      hint: "Phone Master > App management > Auto-start." },
    LOCK_IN_RECENTS,
  ],
  stock: [],
};

export function oemConfirmationKey(group, stepKey) {
  return `hrms_wfh_oem_${group}_${stepKey}`;
}

export function buildReadinessItems(readiness, { trackingRequired, confirmed = {} }) {
  if (!readiness) return [];
  const items = [
    { key: "precise", label: "Precise location allowed for HR One", ok: Boolean(readiness.fineLocation), fix: "permission" },
    { key: "gps", label: "Phone Location (GPS) turned on", ok: Boolean(readiness.locationEnabled), fix: "location" },
  ];
  if (!trackingRequired) return items;
  items.push(
    { key: "always", label: "Location set to \"Allow all the time\"", hint: "Needed while the screen is off, during calls and while another app is open.", ok: Boolean(readiness.backgroundLocation), fix: "app" },
    { key: "battery", label: "Battery use \"Unrestricted\" / \"Don't optimise\"", hint: "Stops Android from pausing tracking and its network while the screen is off.", ok: Boolean(readiness.batteryExempt), fix: "battery" },
    { key: "notifications", label: "Notifications allowed", hint: "Android requires the visible tracking notice.", ok: Boolean(readiness.notifications), fix: "notifications" },
  );
  const group = OEM_STEPS[readiness.oemGroup] ? readiness.oemGroup : "stock";
  OEM_STEPS[group].forEach((step) => {
    const storageKey = oemConfirmationKey(group, step.key);
    items.push({
      key: step.key,
      label: step.label,
      hint: step.hint,
      ok: Boolean(confirmed[storageKey]),
      fix: step.target ? "oem" : null,
      target: step.target || null,
      manual: true,
      storageKey,
    });
  });
  return items;
}
