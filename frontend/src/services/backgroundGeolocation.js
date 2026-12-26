// Live WFH location tracking is not part of the mobile app: the background
// location plugin it used (Transistorsoft) needs a paid licence for release
// builds and was removed. WFH check-in/out still verifies the location with
// @capacitor/geolocation, and tracking in a web browser is unchanged.
//
// This stand-in keeps the tracking code compiling. liveTrackingSupported()
// keeps it from starting in the app, so only the "stop and clean up" calls
// below are ever reached.
//
// To bring app tracking back: npm install @transistorsoft/capacitor-background-geolocation
// (9.x), import it in WfhGpsContext.jsx and nativeGpsQueue.js instead of this
// file, make liveTrackingSupported() return true, and restore frontend/android
// from the commit "Add Android app project (with background GPS tracking)".
import { Capacitor } from "@capacitor/core";

export const liveTrackingSupported = () => !Capacitor.isNativePlatform();

export const LIVE_TRACKING_UNAVAILABLE_MESSAGE =
  "Live GPS tracking isn't available in this version of the HRMS app. Your WFH check-in and check-out still work normally.";

const unavailable = async () => { throw new Error(LIVE_TRACKING_UNAVAILABLE_MESSAGE); };

const BackgroundGeolocation = {
  DesiredAccuracy: {},
  PersistMode: {},
  LogLevel: {},
  AuthorizationStatus: {},
  getState: async () => ({ enabled: false, isMoving: false }),
  getProviderState: async () => null,
  getLocations: async () => [],
  getCount: async () => 0,
  stop: async () => {},
  sync: async () => [],
  destroyLocation: async () => {},
  destroyLocations: async () => {},
  removeWatcher: async () => {},
  ready: unavailable,
  setConfig: unavailable,
  start: unavailable,
  changePace: unavailable,
  getCurrentPosition: unavailable,
  addWatcher: unavailable,
};

export default BackgroundGeolocation;
