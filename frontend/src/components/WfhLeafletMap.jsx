// Employee live location map on OpenStreetMap (Leaflet).
//
// Draws, for each employee: the approved WFH area (dashed green circle), the
// day's route as a blue line with direction arrows, the parts of the route
// outside the approved area in red, a start marker, small dots with the time
// of each reading (hover / tap), and the latest position as a person marker
// coloured by status. Tiles come from tile.openstreetmap.org, which requires
// the attribution shown in the corner.
import { useEffect, useRef } from "react";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import "./WfhLeafletMap.css";
import {
  bearingBetweenWfhPoints,
  cleanWfhTrail,
  distanceBetweenWfhPoints,
  getOutsideApprovedAreaSegments,
  isValidWfhPoint,
} from "../services/wfhMap.js";

const OSM_TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const OSM_ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors';
const INDIA_CENTER = [20.5937, 78.9629];
const ROUTE_COLOR = "#2563eb";
const OUTSIDE_COLOR = "#dc2626";
const APPROVED_COLOR = "#16834a";
const NO_MARKERS = [];

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]);
}

function formatTime(value, timeZone) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return new Intl.DateTimeFormat("en-IN", { timeZone, hour: "2-digit", minute: "2-digit", hour12: true }).format(date);
}

function formatDistance(meters) {
  return meters >= 1000 ? `${(meters / 1000).toFixed(2)} km` : `${Math.round(meters)} m`;
}

function arrowIcon(bearing, color) {
  return L.divIcon({
    className: "wfh-map-arrow",
    html: `<span style="transform: rotate(${bearing.toFixed(1)}deg); border-bottom-color: ${color}"></span>`,
    iconSize: [14, 14],
    iconAnchor: [7, 7],
  });
}

function employeeIcon(color, selected) {
  return L.divIcon({
    className: `wfh-map-person${selected ? " is-selected" : ""}`,
    html: `<span class="wfh-map-person-ring" style="border-color: ${color}; color: ${color}"><i class="bi bi-person-fill" aria-hidden="true"></i></span>`,
    iconSize: [38, 38],
    iconAnchor: [19, 19],
  });
}

// Direction arrows spaced along the route, so long and short routes both
// show a readable number of arrows.
function addDirectionArrows(layer, points, isOutside) {
  let total = 0;
  for (let index = 1; index < points.length; index += 1) total += distanceBetweenWfhPoints(points[index - 1], points[index]);
  if (total <= 0) return;
  const spacing = Math.max(25, total / 30);
  let sinceLastArrow = spacing / 2;
  for (let index = 1; index < points.length; index += 1) {
    const from = points[index - 1];
    const to = points[index];
    const length = distanceBetweenWfhPoints(from, to);
    sinceLastArrow += length;
    if (sinceLastArrow < spacing && index !== points.length - 1) continue;
    sinceLastArrow = 0;
    const middle = [(from.latitude + to.latitude) / 2, (from.longitude + to.longitude) / 2];
    const color = isOutside(middle) ? OUTSIDE_COLOR : ROUTE_COLOR;
    L.marker(middle, { icon: arrowIcon(bearingBetweenWfhPoints(from, to), color), interactive: false, keyboard: false }).addTo(layer);
  }
}

export default function WfhLeafletMap({
  employees,
  selectedEmployeeId,
  onSelectEmployee,
  statusColor,
  statusLabel,
  sinceMs = null,
  fitKey,
  timeZone = "Asia/Kolkata",
  // Optional labelled points, e.g. verified check-in / check-out punches:
  // [{ key, latitude, longitude, text, color, tooltip }]
  extraMarkers = NO_MARKERS,
}) {
  const containerRef = useRef(null);
  const mapRef = useRef(null);
  const overlayRef = useRef(null);
  const fittedKeyRef = useRef(null);
  const onSelectRef = useRef(onSelectEmployee);
  onSelectRef.current = onSelectEmployee;

  useEffect(() => {
    const map = L.map(containerRef.current, {
      center: INDIA_CENTER,
      zoom: 5,
      preferCanvas: true,
      zoomControl: true,
      attributionControl: true,
    });
    L.tileLayer(OSM_TILES, { maxZoom: 19, attribution: OSM_ATTRIBUTION, crossOrigin: true }).addTo(map);
    L.control.scale({ imperial: false }).addTo(map);
    overlayRef.current = L.layerGroup().addTo(map);
    mapRef.current = map;
    // The map sits in a tab and a resizable card: re-measure when it changes.
    const observer = typeof ResizeObserver !== "undefined"
      ? new ResizeObserver(() => map.invalidateSize())
      : null;
    observer?.observe(containerRef.current);
    return () => {
      observer?.disconnect();
      map.remove();
      mapRef.current = null;
      overlayRef.current = null;
      fittedKeyRef.current = null;
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    const layer = overlayRef.current;
    if (!map || !layer) return;
    layer.clearLayers();
    const bounds = L.latLngBounds([]);

    employees.forEach((employee) => {
      const name = employee.employee_name || "Employee";
      const approved = { latitude: employee.approved_latitude, longitude: employee.approved_longitude };
      const hasApproved = isValidWfhPoint(approved);
      const radius = Number(employee.radius_m) || 0;
      const isOutside = ([latitude, longitude]) =>
        hasApproved && radius > 0 && distanceBetweenWfhPoints({ latitude, longitude }, approved) > radius;

      if (hasApproved) {
        const center = [approved.latitude, approved.longitude];
        if (radius > 0) {
          L.circle(center, { radius, color: APPROVED_COLOR, weight: 2, dashArray: "6 5", fillColor: APPROVED_COLOR, fillOpacity: 0.08, interactive: false }).addTo(layer);
          bounds.extend(L.latLng(center).toBounds(radius * 2));
        }
        L.circleMarker(center, { radius: 4, color: "#fff", weight: 2, fillColor: APPROVED_COLOR, fillOpacity: 1 })
          .bindTooltip(`${escapeHtml(name)} · approved WFH location${radius ? ` (${Math.round(radius)} m radius)` : ""}`)
          .addTo(layer);
        bounds.extend(center);
      }

      (Array.isArray(employee.movement_paths) ? employee.movement_paths : []).forEach((route) => {
        const points = cleanWfhTrail(route, { sinceMs });
        if (points.length < 2) return;
        const latLngs = points.map((point) => [point.latitude, point.longitude]);
        L.polyline(latLngs, { color: ROUTE_COLOR, weight: 3, opacity: 0.75, interactive: false }).addTo(layer);
        latLngs.forEach((latLng) => bounds.extend(latLng));
        if (hasApproved && radius > 0) {
          getOutsideApprovedAreaSegments(points, approved, radius).forEach((segment) => {
            L.polyline(
              [[segment.from.latitude, segment.from.longitude], [segment.to.latitude, segment.to.longitude]],
              { color: OUTSIDE_COLOR, weight: 5, opacity: 0.9 },
            ).bindTooltip(`${escapeHtml(name)} · outside the approved area · ${formatDistance(segment.distanceMeters)}`).addTo(layer);
          });
        }
        addDirectionArrows(layer, points, isOutside);
        points.forEach((point, index) => {
          const time = formatTime(point.captured_at, timeZone);
          const until = point.last_seen_at ? formatTime(point.last_seen_at, timeZone) : "";
          const where = point.status === "outside" ? "Outside approved area" : point.status === "within_radius" ? "Inside approved area" : "";
          const decisionNote = {
            borderline: "Near the boundary, within GPS error: not counted",
            low_accuracy: "Low GPS accuracy: not counted",
            implausible_jump: "GPS spike: ignored",
          }[point.decision] || "";
          const accuracy = Number(point.accuracy_m);
          const tooltip = [
            `<strong>${escapeHtml(name)}</strong>`,
            index === 0 ? "Start of route" : "",
            time ? `${time}${until && until !== time ? ` – ${until}` : ""}` : "",
            where,
            decisionNote,
            Number.isFinite(accuracy) && point.accuracy_m != null ? `GPS accuracy ±${Math.round(accuracy)} m` : "",
          ].filter(Boolean).join("<br>");
          L.circleMarker([point.latitude, point.longitude], index === 0
            ? { radius: 6, color: ROUTE_COLOR, weight: 3, fillColor: "#fff", fillOpacity: 1 }
            : { radius: 3, color: point.status === "outside" ? OUTSIDE_COLOR : ROUTE_COLOR, weight: 1, fillOpacity: 0.6 })
            .bindTooltip(tooltip)
            .addTo(layer);
        });
      });

      if (!employee.map_is_pending) {
        const position = [employee.latitude, employee.longitude];
        const selected = String(selectedEmployeeId) === String(employee.user_id);
        L.marker(position, {
          icon: employeeIcon(statusColor(employee), selected),
          title: `Open ${name} tracking details`,
          keyboard: true,
          zIndexOffset: selected ? 1000 : 500,
        })
          .bindTooltip(`<strong>${escapeHtml(name)}</strong><br>${escapeHtml(statusLabel(employee))}`, { direction: "top", offset: [0, -18] })
          .on("click", () => onSelectRef.current?.(String(employee.user_id)))
          .addTo(layer);
        bounds.extend(position);
      }
    });

    extraMarkers.forEach((item) => {
      if (!isValidWfhPoint(item)) return;
      const position = [Number(item.latitude), Number(item.longitude)];
      L.marker(position, {
        icon: L.divIcon({
          className: "wfh-map-punch",
          html: `<span style="background: ${item.color || "#64748b"}">${escapeHtml(item.text || "")}</span>`,
          iconSize: [30, 30],
          iconAnchor: [15, 15],
        }),
        keyboard: false,
        zIndexOffset: 300,
      }).bindTooltip(item.tooltip || "", { direction: "top", offset: [0, -14] }).addTo(layer);
      bounds.extend(position);
    });

    // Fit the view only when the set of employees changes or Reset is
    // pressed, so the 15-second refresh never undoes the viewer's zoom.
    if (bounds.isValid() && fittedKeyRef.current !== fitKey) {
      fittedKeyRef.current = fitKey;
      map.fitBounds(bounds, { padding: [40, 40], maxZoom: 18 });
    }
  }, [employees, selectedEmployeeId, statusColor, statusLabel, sinceMs, fitKey, timeZone, extraMarkers]);

  return <div ref={containerRef} className="wfh-leaflet-map" aria-label="Employee location map (OpenStreetMap)" />;
}
