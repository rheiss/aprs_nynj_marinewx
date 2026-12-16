// Satellite map for aprs_marinewx_rf_satdashboard.py. Reads the page's
// <script type="application/json" id="rf-map-data"> block and draws grid-square boxes,
// the NWS marine zones and the iGate on Esri or USGS imagery. Callsigns and grids came off
// the air, so they only ever go into the page as text (textContent), never as HTML.
// The page reloads every minute; the chosen imagery and view are kept in localStorage.
(function () {
  "use strict";
  var holder = document.getElementById("satmap");
  var source = document.getElementById("rf-map-data");
  if (!holder || !source || !window.L) return;
  var data = JSON.parse(source.textContent);
  var SAVED = "marinewx-rf-satmap";

  var esriAttr = "Imagery &copy; Esri, Maxar, Earthstar Geographics, and the GIS User Community";
  var usgsAttr = "Imagery: USGS The National Map";
  var base = {
    "Satellite · Esri": L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      {attribution: esriAttr, maxNativeZoom: 19, maxZoom: 18}),
    "Satellite · USGS": L.tileLayer(
      "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
      {attribution: usgsAttr, maxNativeZoom: 16, maxZoom: 18})
  };
  var names = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
    {maxZoom: 18, opacity: 0.85});
  var overlays = {"Place names": names};

  var saved = {};
  try { saved = JSON.parse(localStorage.getItem(SAVED) || "{}") || {}; } catch (err) { saved = {}; }

  var map = L.map(holder, {zoomSnap: 0.5, maxZoom: 18});
  (base[saved.layer] || base["Satellite · Esri"]).addTo(map);
  if (saved.names !== false) names.addTo(map);
  L.control.layers(base, overlays, {collapsed: false}).addTo(map);
  L.control.scale({imperial: true, metric: true}).addTo(map);

  function text(lines) {
    var el = document.createElement("div");
    lines.forEach(function (line, i) {
      if (i) el.appendChild(document.createElement("br"));
      var part = document.createElement(i === 0 ? "b" : "span");
      part.textContent = line;
      el.appendChild(part);
    });
    return el;
  }

  // Marine zones: dashed outlines with their zone ids.
  Object.keys(data.zones).forEach(function (zone) {
    var rings = data.zones[zone].map(function (ring) {
      return ring.map(function (p) { return [p[1], p[0]]; });
    });
    var outline = L.polygon(rings, {color: "#22D3EE", weight: 2, fill: false,
                                    dashArray: "6 4", interactive: false}).addTo(map);
    L.tooltip({permanent: true, direction: "center", className: "zone-label"})
      .setLatLng(outline.getBounds().getCenter()).setContent(text([zone])).addTo(map);
  });

  // Grid squares, colored by share of the busiest square in this period.
  var colors = ["#4ADE80", "#FACC15", "#F97316", "#DC2626"];
  var most = data.squares.reduce(function (m, s) { return Math.max(m, s.count); }, 0) || 1;
  function bucket(count) { return Math.min(3, Math.floor(4 * count / most - 1e-9)); }
  data.squares.forEach(function (s) {
    var color = colors[Math.max(0, bucket(s.count))];
    var lines = [s.grid + " · " + s.count + " packet" + (s.count === 1 ? "" : "s")];
    s.stations.forEach(function (st) { lines.push(st[0] + "  " + st[1]); });
    if (s.more) lines.push("+ " + s.more + " more");
    L.rectangle(s.box, {color: color, weight: 2, fillColor: color, fillOpacity: 0.45})
      .bindTooltip(text(lines), {sticky: true}).addTo(map);
  });

  if (data.igate) {
    L.circleMarker(data.igate.at, {radius: 8, color: "#fff", weight: 3,
                                   fillColor: "#1D4ED8", fillOpacity: 1})
      .bindTooltip(text(["iGate", data.igate.grid]), {permanent: true, direction: "right",
                                                      offset: [10, 0]})
      .addTo(map);
  }

  var legend = L.control({position: "bottomleft"});
  legend.onAdd = function () {
    var el = L.DomUtil.create("div", "legend");
    if (!data.squares.length) { el.textContent = "No located packets in this period"; return el; }
    var step = most / 4;
    for (var i = 3; i >= 0; i--) {
      var low = Math.floor(step * i) + 1, high = Math.floor(step * (i + 1));
      if (high < low) continue;
      var row = document.createElement("div");
      var swatch = document.createElement("i");
      swatch.style.background = colors[i];
      row.appendChild(swatch);
      row.appendChild(document.createTextNode(low === high ? String(low) : low + "–" + high));
      el.appendChild(row);
    }
    var foot = document.createElement("div");
    foot.textContent = "packets per grid square";
    el.appendChild(foot);
    return el;
  };
  legend.addTo(map);

  if (saved.center && saved.zoom != null) {
    map.setView(saved.center, saved.zoom);
  } else {
    var b = data.box;  // [west, south, east, north]
    map.fitBounds([[b[1], b[0]], [b[3], b[2]]]);
  }

  function save() {
    var layer = Object.keys(base).filter(function (k) { return map.hasLayer(base[k]); })[0];
    var c = map.getCenter();
    try {
      localStorage.setItem(SAVED, JSON.stringify({
        layer: layer, names: map.hasLayer(names),
        center: [c.lat, c.lng], zoom: map.getZoom()}));
    } catch (err) { /* private browsing: just don't remember */ }
  }
  map.on("moveend baselayerchange overlayadd overlayremove", save);
}());
