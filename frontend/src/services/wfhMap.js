const EARTH_RADIUS_METERS = 6371000;

export function isValidWfhPoint(point) {
  if (!point) return false;
  if (point.latitude == null || point.longitude == null ||
    String(point.latitude).trim() === "" || String(point.longitude).trim() === "") return false;
  const latitude = Number(point.latitude);
  const longitude = Number(point.longitude);
  return Number.isFinite(latitude) && Number.isFinite(longitude) &&
    Math.abs(latitude) <= 90 && Math.abs(longitude) <= 180;
}

export function distanceBetweenWfhPoints(first, second) {
  const radians = Math.PI / 180;
  const latitude1 = Number(first.latitude) * radians;
  const latitude2 = Number(second.latitude) * radians;
  const latitudeDelta = (Number(second.latitude) - Number(first.latitude)) * radians;
  const longitudeDelta = (Number(second.longitude) - Number(first.longitude)) * radians;
  const haversine = Math.sin(latitudeDelta / 2) ** 2 +
    Math.cos(latitude1) * Math.cos(latitude2) * Math.sin(longitudeDelta / 2) ** 2;
  const boundedHaversine = Math.min(1, Math.max(0, haversine));
  return EARTH_RADIUS_METERS * 2 * Math.atan2(Math.sqrt(boundedHaversine), Math.sqrt(1 - boundedHaversine));
}

function interpolatePoint(start, end, fraction) {
  return {
    latitude: Number(start.latitude) + (Number(end.latitude) - Number(start.latitude)) * fraction,
    longitude: Number(start.longitude) + (Number(end.longitude) - Number(start.longitude)) * fraction,
  };
}

function boundaryIntersection(start, end, center, radiusMeters, startOutside) {
  let low = 0;
  let high = 1;
  for (let iteration = 0; iteration < 40; iteration += 1) {
    const middle = (low + high) / 2;
    const point = interpolatePoint(start, end, middle);
    const outside = distanceBetweenWfhPoints(point, center) > radiusMeters;
    if (outside === startOutside) low = middle;
    else high = middle;
  }
  return interpolatePoint(start, end, (low + high) / 2);
}

export function getOutsideApprovedAreaSegments(points, approvedLocation, radiusMeters) {
  if (!Array.isArray(points) || !isValidWfhPoint(approvedLocation) || !(Number(radiusMeters) > 0)) return [];
  const segments = [];
  let previous = null;
  const centerCosine = Math.max(0.05, Math.cos(Number(approvedLocation.latitude) * Math.PI / 180));
  const localPoint = (point) => ({
    x: (Number(point.longitude) - Number(approvedLocation.longitude)) * Math.PI / 180 * EARTH_RADIUS_METERS * centerCosine,
    y: (Number(point.latitude) - Number(approvedLocation.latitude)) * Math.PI / 180 * EARTH_RADIUS_METERS,
  });

  points.forEach((point) => {
    if (!isValidWfhPoint(point)) {
      previous = null;
      return;
    }

    const current = { ...point, latitude: Number(point.latitude), longitude: Number(point.longitude) };
    if (previous) {
      const start = localPoint(previous);
      const end = localPoint(current);
      const deltaX = end.x - start.x;
      const deltaY = end.y - start.y;
      const lengthSquared = deltaX * deltaX + deltaY * deltaY;
      const closestFraction = lengthSquared
        ? Math.max(0, Math.min(1, -(start.x * deltaX + start.y * deltaY) / lengthSquared))
        : 0;
      const fractions = [...new Set([0, closestFraction, 1])].sort((a, b) => a - b);
      const pointAt = (fraction) => interpolatePoint(previous, current, fraction);
      for (let index = 0; index < fractions.length - 1; index += 1) {
        const fromFraction = fractions[index];
        const toFraction = fractions[index + 1];
        const fromPoint = pointAt(fromFraction);
        const toPoint = pointAt(toFraction);
        const fromOutside = distanceBetweenWfhPoints(fromPoint, approvedLocation) > radiusMeters;
        const toOutside = distanceBetweenWfhPoints(toPoint, approvedLocation) > radiusMeters;
        if (!fromOutside && !toOutside) continue;

        const from = fromOutside
          ? fromPoint
          : boundaryIntersection(fromPoint, toPoint, approvedLocation, radiusMeters, false);
        const to = toOutside
          ? toPoint
          : boundaryIntersection(fromPoint, toPoint, approvedLocation, radiusMeters, true);
        const distanceMeters = distanceBetweenWfhPoints(from, to);
        if (distanceMeters > 0) segments.push({ from, to, distanceMeters });
      }
    }
    previous = current;
  });

  return segments;
}

// Readings whose GPS accuracy is worse than this never draw the route: they
// make a stationary employee look as if they were walking around.
export const WFH_TRAIL_MAX_ACCURACY_M = 50;

// Clean one session's GPS route for display: drop invalid and low-accuracy
// readings and readings before `sinceMs`, and merge readings that moved less
// than the GPS uncertainty (jitter) into the previous point.
export function cleanWfhTrail(points, { maxAccuracyM = WFH_TRAIL_MAX_ACCURACY_M, sinceMs = null } = {}) {
  const kept = [];
  (Array.isArray(points) ? points : []).forEach((raw) => {
    if (!isValidWfhPoint(raw)) return;
    const accuracy = Number(raw.accuracy_m);
    const hasAccuracy = raw.accuracy_m != null && Number.isFinite(accuracy);
    if (hasAccuracy && accuracy > maxAccuracyM) return;
    if (sinceMs != null) {
      const capturedMs = Date.parse(raw.captured_at);
      if (Number.isFinite(capturedMs) && capturedMs < sinceMs) return;
    }
    const point = { ...raw, latitude: Number(raw.latitude), longitude: Number(raw.longitude) };
    const last = kept[kept.length - 1];
    if (last) {
      const moved = distanceBetweenWfhPoints(last, point);
      const lastAccuracy = Number(last.accuracy_m);
      const noise = Math.max(8, hasAccuracy ? accuracy : 0, Number.isFinite(lastAccuracy) ? lastAccuracy : 0);
      if (moved < noise) {
        // Standing still: keep the first position, remember the latest time.
        kept[kept.length - 1] = { ...last, last_seen_at: point.captured_at };
        return;
      }
    }
    kept.push(point);
  });
  return kept;
}

// Compass bearing in degrees (0 = north, clockwise) from one point to another.
export function bearingBetweenWfhPoints(from, to) {
  const radians = Math.PI / 180;
  const lat1 = Number(from.latitude) * radians;
  const lat2 = Number(to.latitude) * radians;
  const deltaLon = (Number(to.longitude) - Number(from.longitude)) * radians;
  const y = Math.sin(deltaLon) * Math.cos(lat2);
  const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(deltaLon);
  return (Math.atan2(y, x) / radians + 360) % 360;
}
