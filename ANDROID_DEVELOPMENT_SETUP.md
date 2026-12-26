# HR One Android Development Setup (Windows)

## What is present in this upload

The frontend contains `capacitor.config.json` and Capacitor Android dependencies in
`package.json`, but this supplied frontend ZIP does **not** contain an `android/`
native platform directory. After installing the Android toolchain and installing
frontend dependencies, create the native Android project once with `npx cap add android`.

## 1. Check the computer

Open PowerShell and run:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\tools\check-android-toolchain.ps1
```

The script checks Java, Android Studio, Android SDK environment variables, `adb`,
`sdkmanager`, and Gradle. It does not change the computer.

## 2. Install Android Studio

Download Android Studio from https://developer.android.com/studio and install it.
In the Setup Wizard, choose the Standard installation and allow it to install the
Android SDK and platform tools.

Alternatively, if Windows Package Manager (`winget`) is available:

```powershell
winget install --id Google.AndroidStudio --exact
```

## 3. Install JDK 21 if it is missing

Android Studio includes a JetBrains Runtime for running the IDE. For command-line
Gradle builds, install a JDK 21 distribution if `java -version` does not report 21:

```powershell
winget install --id EclipseAdoptium.Temurin.21.JDK --exact
```

Close and reopen PowerShell after installation, then run `java -version`.

## 4. Install Android SDK components

Open Android Studio > More Actions > SDK Manager.

Under **SDK Platforms**, install Android API 36 (Android 16) if the project targets
that API. Under **SDK Tools**, install:
- Android SDK Build-Tools (the version required by the Gradle project; latest stable is fine)
- Android SDK Platform-Tools
- Android SDK Command-line Tools (latest)

The current supplied frontend has no `android/` Gradle project, so its exact
`compileSdk` and `targetSdk` values cannot be confirmed from this upload. Do not
assume API 36 is required until the Android project is generated and its Gradle
configuration is checked.

## 5. Configure environment variables

The usual SDK location is `%LOCALAPPDATA%\Android\Sdk`. Android Studio can show
the actual path in SDK Manager. Set `ANDROID_HOME` to that path and add these to
your user PATH:
- `%ANDROID_HOME%\platform-tools`
- `%ANDROID_HOME%\cmdline-tools\latest\bin`

Restart PowerShell and verify:

```powershell
adb version
sdkmanager --list
```

Accept SDK licences if using command-line tools:

```powershell
sdkmanager --licenses
```

## 6. Create and build the Android platform

From the extracted HRMS project:

```powershell
cd frontend
npm ci
npx cap add android
npm run build
npx cap sync android
npx cap open android
```

If `android/` already exists in your working copy, do not run `npx cap add android`
again; run `npx cap sync android` instead.

In Android Studio, wait for Gradle sync. For a local debug install, connect an
Android phone with USB debugging enabled and run:

```powershell
cd android
.\gradlew.bat assembleDebug
```

Debug APK output:
`android\app\build\outputs\apk\debug\app-debug.apk`

For a production release, use Android Studio > Build > Generate Signed Bundle / APK
> APK. Create and securely back up a release keystore. Never commit the keystore or
passwords to Git. Keep the same signing key for future in-place app updates.

## 7. Important release checks

Before publishing, confirm the production API URL, package ID, app version,
permissions (especially location/background location), privacy policy, and
notification behaviour. Test on physical devices. A release APK was not generated
as part of this source-code change.
