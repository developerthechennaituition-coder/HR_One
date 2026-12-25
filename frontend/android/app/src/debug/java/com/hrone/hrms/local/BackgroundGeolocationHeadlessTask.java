package com.hrone.hrms.local;

/**
 * Debug builds use the applicationId "com.hrone.hrms.local", and the location
 * SDK resolves the headless task as "<applicationId>.BackgroundGeolocationHeadlessTask".
 * This alias gives local test builds the same behaviour as the release app.
 */
public class BackgroundGeolocationHeadlessTask extends com.hrone.hrms.BackgroundGeolocationHeadlessTask {
}
