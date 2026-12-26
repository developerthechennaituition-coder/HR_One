# HRMS Android screen-off GPS tracking (Transistorsoft)

## What this change does

- Uses `@transistorsoft/capacitor-background-geolocation` 9.x with the existing Capacitor 8 app.
- Starts the native location engine only after the existing WFH tracking-device ownership API approves the active session.
- Stops native tracking on the WFH check-out event.
- Uses the SDK's native motion engine, foreground service and SQLite persistence; the SDK uploads batches directly to FastAPI while the WebView is suspended.
- Keeps the existing `/api/attendance/wfh/tracking/update` flow for geofence/session decisions. The new `/api/v1/tracking/locations` route stores native telemetry.

## Install / sync

Run from `frontend/`:

```bash
npm install
npx cap sync android
npm run build
npx cap open android
```

If using a clean checkout and npm ci, run `npm install` once first to refresh `package-lock.json` for the new native dependency, then commit the regenerated lockfile. The build environment needs access to npm and Maven Central.

## Transistorsoft licensing

The plugin works in Android debug builds without a license. A Transistorsoft v9 JWT license is required for release builds. Replace `YOUR_TRANSISTORSOFT_V9_LICENSE_JWT` in `android/app/src/main/AndroidManifest.xml` with the license issued for this app. Do not commit a production license to a public repository; inject it from your private release configuration where possible. v8 license keys are not valid for v9.

## Android permissions

`android/app/src/main/AndroidManifest.xml` already declares:

- `ACCESS_FINE_LOCATION`, `ACCESS_COARSE_LOCATION`
- `ACCESS_BACKGROUND_LOCATION`
- `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_LOCATION`
- `WAKE_LOCK`, `RECEIVE_BOOT_COMPLETED`
- `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`
- `POST_NOTIFICATIONS`

Android 10+ requires background location permission to be requested separately from foreground permission. Android 13+ requires notification permission for the persistent foreground-service notification. The app requests foreground location and notification permission in the WFH start flow; Android may require the user to grant “Allow all the time” from the app's system settings.

## OEM battery controls

Android does not expose one portable API to force-enable OEM autostart. HRMS identifies the device manufacturer using the existing native `WfhBackgroundSettings` bridge and prompts the employee to review battery/background activity settings. The employee must approve changes manually. Menu names vary by OS version and OEM.

Suggested user actions:
- OPPO / realme: allow background activity and Auto Launch; set battery use to unrestricted.
- Xiaomi / Redmi / POCO: enable Autostart and set battery saver to No restrictions.
- vivo / iQOO: allow background high-power use and Autostart where available.
- Samsung: set HRMS battery to Unrestricted and remove it from Sleeping / Deep sleeping apps.

Battery exemption and OEM settings improve reliability but cannot guarantee tracking if the user force-stops the app, revokes permissions, disables location, powers off the device, or the OEM kills the process.

## Data contract

The SDK sends a batch to `POST /api/v1/tracking/locations`:

```json
{
  "employee_id": "authenticated-employee-id",
  "locations": [
    {
      "lat": 12.9,
      "lng": 80.1,
      "timestamp": "2026-12-21T10:30:00Z",
      "battery": 82,
      "is_moving": true,
      "accuracy": 12.5,
      "event_id": "native-location-uuid"
    }
  ]
}
```

The endpoint derives the employee identity from the Bearer token and rejects mismatched `employee_id`. Event IDs are unique per employee so retrying an offline batch does not create duplicate rows.

## Important validation

The uploaded project ZIPs contain an existing Android project and an existing authenticated GPS telemetry endpoint. This patch wires the Transistorsoft SDK into the current WFH session lifecycle; it does not claim that every OEM model has been physically tested. Validate on a real Android 10+ device with screen off, app backgrounded, network disabled/re-enabled, and check-in/check-out. Also verify a signed release build with the real v9 license.

## Session boundaries and stopping while the app is closed (2026-12-23)

- On checkout the app stops the native service first, then uploads the remaining queue, so no reading is recorded under a finished session after the last upload.
- A native upload batch may mix readings from an earlier session of the day (a break checkout while offline) and the current session. The backend authorises each session group on its own; a checked-out session is authorised by its own tracking record (same device id and credential hash) even after a new check-in replaced the device lock. Readings after the stop time are acknowledged and not stored. A group with wrong credentials still rejects the whole batch (403).
- Every `/api/v1/tracking/locations` response carries `tracking_active`. `BackgroundGeolocationHeadlessTask` (in `com.hrone.hrms`, with a `com.hrone.hrms.local` alias for debug builds) stops the service when it is `false` while the app UI is closed. With the app open, the WebView re-checks the WFH session and stops tracking the same way.
- If the employee grants only "While using the app", the WFH Attendance page shows a warning with an "Open app settings" button, because Android pauses location updates once the screen is off.
