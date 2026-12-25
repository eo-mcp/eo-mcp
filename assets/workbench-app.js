/* eo-mcp Spatial Workbench core app controller (zero generative AI, zero em dashes). */
(function () {
  'use strict';

  const LAYER_COLORS = ['#16a34a', '#0284c7', '#ea580c', '#7c3aed', '#dc2626', '#0d9488', '#d97706', '#2563eb'];
  const TILE_PROVIDERS = {
    satellite: {
      url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
      attribution: '&copy; Esri, Earthstar Geographics, GIS User Community',
      maxZoom: 19
    },
    dark: {
      url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}',
      referenceUrl: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}',
      attribution: '&copy; Esri, HERE, Garmin, OpenStreetMap contributors',
      maxZoom: 16
    },
    light: {
      url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}',
      referenceUrl: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Reference/MapServer/tile/{z}/{y}/{x}',
      attribution: '&copy; Esri, HERE, Garmin, OpenStreetMap contributors',
      maxZoom: 16
    },
    osm: {
      url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
      attribution: '&copy; OpenStreetMap contributors',
      maxZoom: 19
    },
    topo: {
      url: 'https://tile.opentopomap.org/{z}/{x}/{y}.png',
      attribution: 'Map data: &copy; OSM contributors, SRTM | OpenTopoMap',
      maxZoom: 17
    }
  };

  const SUPPORTED_COLLECTIONS = [
    { id: 'sentinel-2-l2a', title: 'Sentinel-2 Level-2A (10m)', source: 'AWS Earth Search STAC', bands: 'B01-B12, SCL' },
    { id: 'landsat-c2-l2', title: 'Landsat 8/9 Collection 2 L2 (30m)', source: 'AWS Earth Search STAC', bands: 'OLI + TIRS B10' },
    { id: 'cop-dem-glo-30', title: 'Copernicus DEM GLO-30 (30m)', source: 'AWS Earth Search STAC', bands: 'Elevation DSM' },
    { id: 'sentinel-1-grd', title: 'Sentinel-1 C-Band SAR GRD (10m)', source: 'CDSE / Planetary Computer', bands: 'VV / VH' },
    { id: 'sentinel-5p', title: 'Sentinel-5P TROPOMI (5.5km)', source: 'CDSE / Planetary Computer', bands: 'NO2, CH4, SO2, CO' },
    { id: 'firms-viirs', title: 'NASA FIRMS / EONET Active Fires', source: 'NASA Open Feeds', bands: 'FRP, Brightness T' }
  ];

  const BROWSER_TOOLS = new Set([
    'eo_geocode',
    'stac_search',
    'detect_active_wildfires',
    'get_elevation_profile',
    'query_spectral_indices',
    'list_supported_collections',
    'discover_eo_tools'
  ]);

  const DEFAULT_BRIDGE_URL = (
    window.location.protocol === 'http:' &&
    (window.location.hostname === '127.0.0.1' || window.location.hostname === 'localhost')
  ) ? window.location.origin : 'http://127.0.0.1:8765';

  const state = {
    mode: 'browser',
    theme: localStorage.getItem('eomcp-theme') || 'light',
    bridgeUrl: DEFAULT_BRIDGE_URL,
    bridgeToken: sessionStorage.getItem('eomcp_bridge_token') || '',
    bridgeConnected: false,
    layers: [],
    activeLayerHandle: null,
    layerSeq: 0,
    drawMode: 'pan',
    drawPoints: [],
    drawPreview: null,
    selectedToolName: 'stac_search',
    lastElevationProfile: null,
    activeShareMission: '',
    lastDrawnHandle: null,
    quickBannerDismissed: false,
    bandValues: { B: 0.08, G: 0.12, R: 0.11, N: 0.47, N2: 0.45, RE1: 0.22, RE2: 0.34, RE3: 0.41, S1: 0.24, S2: 0.14, A: 0.05 },
    selectedSpectral: 'NDVI',
    tsFrames: [],
    tsIndex: 0,
    tsTimer: null,
    tsDismissed: false
  };

  let map;
  let baseTileLayer;
  let drawGuideGroup;
  const leafletGroups = new Map();

  function escapeHtml(val) {
    return String(val ?? '').replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function showToast(msg, isError) {
    const el = document.getElementById('mission-status-toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.toggle('error', Boolean(isError));
    el.style.display = 'block';
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(function () { el.style.display = 'none'; }, 3800);
  }

  function appendLog(kind, msg) {
    const box = document.getElementById('agent-stream-log');
    if (!box) return;
    const cls = kind === 'TOOL' ? 'b-tool' : (kind === 'THOUGHT' ? 'b-thought' : (kind === 'ERROR' ? 'b-error' : 'b-success'));
    const el = document.createElement('div');
    el.className = 'log-item';
    el.innerHTML = `<span class="log-badge ${cls}">${escapeHtml(kind)}</span><span>${escapeHtml(msg)}</span>`;
    box.appendChild(el);
    box.scrollTop = box.scrollHeight;
  }

  function appendToolCard(opts) {
    const box = document.getElementById('agent-stream-log');
    if (!box) return;
    const details = document.createElement('details');
    details.className = 'tool-call-card';
    const isOk = opts.ok !== false;
    const msBadge = Number.isFinite(opts.ms) ? `<span class="badge-pill">${Math.round(opts.ms)} ms</span>` : '';
    const tags = (opts.tags || []).filter(Boolean).map(function (t) {
      return `<span class="badge-pill">${escapeHtml(t)}</span>`;
    }).join('');
    const argsStr = typeof opts.args === 'string' ? opts.args : JSON.stringify(opts.args || {}, null, 2);
    const resStr = String(opts.resultPreview || '').trim();
    details.innerHTML =
      `<summary>` +
      `<span class="log-badge ${isOk ? 'b-success' : 'b-error'}">${isOk ? 'OK' : 'ERR'}</span>` +
      `<span class="tool-card-name">${escapeHtml(opts.tool || 'tool')}</span>` +
      `<span class="tool-card-meta">${tags}${msBadge}</span>` +
      `</summary>` +
      `<div class="tool-card-body">` +
      `<div class="tool-card-label">Arguments</div>` +
      `<pre class="tool-card-pre">${escapeHtml(argsStr)}</pre>` +
      (resStr ? `<div class="tool-card-label">Result</div><pre class="tool-card-pre">${escapeHtml(resStr)}</pre>` : '') +
      `</div>`;
    box.appendChild(details);
    box.scrollTop = box.scrollHeight;
  }

  function copyText(text, btn) {
    const done = function () {
      if (!btn) return;
      const orig = btn.textContent;
      btn.textContent = 'Copied!';
      setTimeout(function () { btn.textContent = orig; }, 1600);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(String(text || '')).then(done).catch(done);
    } else {
      const ta = document.createElement('textarea');
      ta.value = String(text || '');
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); } catch (_e) {}
      document.body.removeChild(ta);
      done();
    }
  }

  function utmEpsgFor(lat, lon) {
    const zone = Math.max(1, Math.min(60, Math.floor((lon + 180) / 6) + 1));
    return (lat >= 0 ? 32600 : 32700) + zone;
  }

  function haversineKm(lat1, lon1, lat2, lon2) {
    const R = 6371.0088;
    const toRad = function (d) { return d * Math.PI / 180; };
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lon2 - lon1);
    const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
    return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  function computeBboxFromGeojson(fc) {
    let minLon = Infinity, minLat = Infinity, maxLon = -Infinity, maxLat = -Infinity;
    function walk(node) {
      if (!Array.isArray(node) || !node.length) return;
      if (typeof node[0] === 'number' && typeof node[1] === 'number') {
        if (node[0] < minLon) minLon = node[0];
        if (node[0] > maxLon) maxLon = node[0];
        if (node[1] < minLat) minLat = node[1];
        if (node[1] > maxLat) maxLat = node[1];
      } else {
        node.forEach(walk);
      }
    }
    (fc.features || []).forEach(function (f) {
      if (f && f.geometry && f.geometry.coordinates) walk(f.geometry.coordinates);
    });
    if (!Number.isFinite(minLon)) return null;
    return [
      Number(minLon.toFixed(5)),
      Number(minLat.toFixed(5)),
      Number(maxLon.toFixed(5)),
      Number(maxLat.toFixed(5))
    ];
  }

  function getActiveBbox() {
    const active = getActiveLayer();
    if (active && active.bbox) return active.bbox;
    if (map) {
      const b = map.getBounds();
      return [
        Number(b.getWest().toFixed(4)),
        Number(b.getSouth().toFixed(4)),
        Number(b.getEast().toFixed(4)),
        Number(b.getNorth().toFixed(4))
      ];
    }
    return [-0.42, 39.38, -0.31, 39.52];
  }

  function getActiveLayer() {
    return state.layers.find(function (l) { return l.handle === state.activeLayerHandle; }) || null;
  }

  function normalizeHandle(raw) {
    const clean = String(raw || '').trim().replace(/^@+/, '').replace(/[^A-Za-z0-9_-]/g, '_');
    return '@' + (clean || 'layer');
  }

  function flattenFeatures(fc) {
    if (!fc || typeof fc !== 'object') return [];
    if (fc.type === 'FeatureCollection' && Array.isArray(fc.features)) {
      return fc.features.filter(function (f) { return f && f.geometry; });
    }
    if (fc.type === 'Feature' && fc.geometry) return [fc];
    if (fc.type && fc.coordinates) return [{ type: 'Feature', geometry: fc, properties: {} }];
    return [];
  }

  /* Theme & Basemaps */
  function applyTheme(theme) {
    state.theme = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', state.theme);
    localStorage.setItem('eomcp-theme', state.theme);
  }

  function toggleTheme() {
    applyTheme(state.theme === 'dark' ? 'light' : 'dark');
  }

  function createBaseTileLayer(key) {
    const cfg = TILE_PROVIDERS[key] || TILE_PROVIDERS.satellite;
    const base = L.tileLayer(cfg.url, { attribution: cfg.attribution, maxZoom: cfg.maxZoom || 19 });
    if (cfg.referenceUrl) {
      return L.layerGroup([base, L.tileLayer(cfg.referenceUrl, { maxZoom: cfg.maxZoom || 16 })]);
    }
    return base;
  }

  function switchBaseLayer(key) {
    if (!map) return;
    if (baseTileLayer) map.removeLayer(baseTileLayer);
    baseTileLayer = createBaseTileLayer(key).addTo(map);
    const sel = document.getElementById('basemap-select');
    if (sel) sel.value = key;
  }

  /* Panels & Mobile */
  const COMPACT_MQ = window.matchMedia('(max-width: 1080px)');
  const MOBILE_MQ = window.matchMedia('(max-width: 640px)');

  function syncMobileNav() {
    const lOpen = !document.getElementById('layers-panel')?.classList.contains('collapsed');
    const cOpen = !document.getElementById('copilot-panel')?.classList.contains('collapsed');
    const dOpen = !document.getElementById('bottom-drawer')?.classList.contains('collapsed');
    document.getElementById('mnav-layers')?.classList.toggle('active', lOpen);
    document.getElementById('mnav-copilot')?.classList.toggle('active', cOpen);
    document.getElementById('mnav-inspector')?.classList.toggle('active', dOpen);
    document.getElementById('mnav-map')?.classList.toggle('active', !lOpen && !cOpen && !dOpen);
  }

  function setPanelCollapsed(id, btnId, collapse) {
    const p = document.getElementById(id);
    if (p) p.classList.toggle('collapsed', collapse);
    const b = btnId ? document.getElementById(btnId) : null;
    if (b) b.classList.toggle('active', !collapse);
    syncMobileNav();
  }

  function showMobileMap() {
    setPanelCollapsed('layers-panel', 'toggle-left-btn', true);
    setPanelCollapsed('copilot-panel', 'toggle-right-btn', true);
    setPanelCollapsed('bottom-drawer', 'toggle-bottom-btn', true);
    setTimeout(function () { if (map) map.invalidateSize(); }, 220);
  }

  function togglePanel(id, btn) {
    const panel = document.getElementById(id);
    if (!panel) return;
    const collapsed = panel.classList.toggle('collapsed');
    if (btn) btn.classList.toggle('active', !collapsed);
    if (COMPACT_MQ.matches && !collapsed) {
      if (id === 'layers-panel') {
        setPanelCollapsed('copilot-panel', 'toggle-right-btn', true);
        if (MOBILE_MQ.matches) setPanelCollapsed('bottom-drawer', 'toggle-bottom-btn', true);
      } else if (id === 'copilot-panel') {
        setPanelCollapsed('layers-panel', 'toggle-left-btn', true);
        if (MOBILE_MQ.matches) setPanelCollapsed('bottom-drawer', 'toggle-bottom-btn', true);
      } else if (id === 'bottom-drawer' && MOBILE_MQ.matches) {
        setPanelCollapsed('layers-panel', 'toggle-left-btn', true);
        setPanelCollapsed('copilot-panel', 'toggle-right-btn', true);
      }
    }
    syncMobileNav();
    setTimeout(function () { if (map) map.invalidateSize(); }, 220);
  }

  function switchRightTab(tab) {
    const isCopilot = tab === 'copilot';
    document.getElementById('tab-copilot-btn')?.classList.toggle('active', isCopilot);
    document.getElementById('tab-runner-btn')?.classList.toggle('active', !isCopilot);
    document.getElementById('pane-copilot')?.classList.toggle('active', isCopilot);
    document.getElementById('pane-runner')?.classList.toggle('active', !isCopilot);
  }

  function switchDrawerTab(paneId, btn) {
    document.querySelectorAll('.drawer-tab').forEach(function (el) { el.classList.remove('active'); });
    document.querySelectorAll('.drawer-pane').forEach(function (el) { el.classList.remove('active'); });
    if (btn) btn.classList.add('active');
    else {
      const targetBtn = document.querySelector(`.drawer-tab[data-pane="${paneId}"]`);
      if (targetBtn) targetBtn.classList.add('active');
    }
    document.getElementById(paneId)?.classList.add('active');
    if (paneId === 'pane-spectral') renderSpectralExplorer();
  }

  function setMode(mode) {
    state.mode = mode;
    ['browser', 'llm', 'local'].forEach(function (m) {
      document.getElementById(`mode-${m}`)?.classList.toggle('active', m === mode);
    });
    const llmBox = document.getElementById('llm-config-box');
    const localBox = document.getElementById('local-config-box');
    if (llmBox) llmBox.style.display = mode === 'llm' ? 'block' : 'none';
    if (localBox) localBox.style.display = mode === 'local' ? 'block' : 'none';
    if (mode === 'local') pingLocalBridge(false);
  }

  /* Layers & Raster Overlays */
  function removeLeafletGroup(handle) {
    const g = leafletGroups.get(handle);
    if (g && map) map.removeLayer(g);
    leafletGroups.delete(handle);
  }

  function addOrUpdateLayer(rawName, geojson, sourceTool, options) {
    const opts = options || {};
    const features = flattenFeatures(geojson);
    if (!features.length) {
      appendLog('ERROR', `Layer "${rawName}" has 0 mappable GeoJSON features.`);
      return null;
    }
    const fc = { type: 'FeatureCollection', features: features, properties: (geojson && geojson.properties) || { source_tool: sourceTool } };
    const handle = normalizeHandle(rawName);
    const idx = state.layers.findIndex(function (l) { return l.handle === handle; });
    let color;
    if (idx >= 0) {
      color = state.layers[idx].color;
      removeLeafletGroup(handle);
      state.layers.splice(idx, 1);
    } else {
      color = LAYER_COLORS[state.layerSeq % LAYER_COLORS.length];
      state.layerSeq += 1;
    }
    const geomTypes = Array.from(new Set(features.map(function (f) { return f.geometry && f.geometry.type; }).filter(Boolean)));
    const bbox = computeBboxFromGeojson(fc);
    const layerObj = {
      kind: 'vector',
      handle: handle,
      sourceTool: sourceTool || 'workbench',
      color: color,
      visible: true,
      opacity: 0.9,
      geojson: fc,
      geomTypes: geomTypes,
      featureCount: features.length,
      bbox: bbox,
      syncedToBridge: Boolean(opts.syncedToBridge)
    };
    state.layers.push(layerObj);
    state.activeLayerHandle = handle;
    dismissQuickBanner();
    renderLayerOnMap(layerObj);
    renderLayerStack();
    renderInspector();
    if (opts.fit !== false) zoomToLayer(handle);
    return layerObj;
  }

  function addOrUpdateRasterLayer(rawName, dataUrl, bounds, sourceTool, options) {
    const opts = options || {};
    const handle = normalizeHandle(rawName);
    const idx = state.layers.findIndex(function (l) { return l.handle === handle; });
    if (idx >= 0) {
      removeLeafletGroup(handle);
      state.layers.splice(idx, 1);
    }
    const bbox = bounds ? [bounds[0][1], bounds[0][0], bounds[1][1], bounds[1][0]] : null;
    const layerObj = {
      kind: 'raster',
      handle: handle,
      sourceTool: sourceTool || 'raster',
      color: '#16a34a',
      visible: opts.visible !== false,
      opacity: opts.opacity !== undefined ? Number(opts.opacity) : 0.88,
      dataUrl: dataUrl,
      bounds: bounds,
      bbox: bbox,
      featureCount: 1,
      geomTypes: ['Raster PNG'],
      month: opts.month || null,
      label: opts.label || handle,
      sceneId: opts.sceneId || null,
      sceneDate: opts.sceneDate || null,
      cloudCover: opts.cloudCover !== undefined ? opts.cloudCover : null,
      statistics: opts.statistics || null
    };
    state.layers.push(layerObj);
    if (layerObj.visible) state.activeLayerHandle = handle;
    dismissQuickBanner();
    renderLayerOnMap(layerObj);
    if (!opts.deferRender) {
      renderLayerStack();
      syncTimeBar();
    }
    if (opts.fit !== false && bounds && map) map.fitBounds(bounds, { padding: [36, 36] });
    return layerObj;
  }

  function loadRasterStack(frames, sourceTool) {
    if (!Array.isArray(frames) || !frames.length) return;
    stopTimePlay();
    state.tsDismissed = false;
    let firstBounds = null;
    frames.forEach(function (fr, i) {
      if (!fr || !fr.data_url || !fr.bounds) return;
      if (!firstBounds) firstBounds = fr.bounds;
      addOrUpdateRasterLayer(fr.handle || ('frame_' + (i + 1)), fr.data_url, fr.bounds, sourceTool || 'timeseries', {
        visible: i === 0,
        fit: false,
        deferRender: true,
        month: fr.month,
        label: fr.label,
        sceneId: fr.scene_id,
        sceneDate: fr.scene_date,
        cloudCover: fr.cloud_cover,
        statistics: fr.statistics
      });
    });
    renderLayerStack();
    syncTimeBar(0);
    if (firstBounds && map) map.fitBounds(firstBounds, { padding: [44, 44] });
  }

  function getRasterTimeLayers() {
    return state.layers
      .filter(function (l) { return l.kind === 'raster'; })
      .sort(function (a, b) {
        const ka = a.sceneDate || a.month || a.handle;
        const kb = b.sceneDate || b.month || b.handle;
        return ka.localeCompare(kb);
      });
  }

  function syncTimeBar(forcedIdx) {
    const bar = document.getElementById('timeseries-bar');
    const slider = document.getElementById('ts-scrubber');
    const lbl = document.getElementById('ts-label');
    const tel = document.getElementById('ts-telemetry');
    const frames = getRasterTimeLayers();
    state.tsFrames = frames;
    if (!bar || frames.length < 2 || state.tsDismissed) {
      if (bar) bar.classList.remove('visible');
      stopTimePlay();
      return;
    }
    bar.classList.add('visible');
    if (slider) {
      slider.min = '0';
      slider.max = String(frames.length - 1);
    }
    const idx = forcedIdx !== undefined ? Math.max(0, Math.min(frames.length - 1, forcedIdx)) : Math.max(0, Math.min(frames.length - 1, state.tsIndex));
    state.tsIndex = idx;
    if (slider) slider.value = String(idx);
    const cur = frames[idx];
    if (lbl) lbl.textContent = `${cur.month || cur.label || cur.handle} (${idx + 1}/${frames.length})`;
    if (tel) {
      const parts = [];
      if (cur.cloudCover !== null && cur.cloudCover !== undefined) parts.push(`Cloud ${Number(cur.cloudCover).toFixed(1)}%`);
      if (cur.statistics && cur.statistics.water_pct !== undefined) parts.push(`Water ${Number(cur.statistics.water_pct).toFixed(1)}%`);
      else if (cur.statistics && cur.statistics.mean !== undefined) parts.push(`Mean ${Number(cur.statistics.mean).toFixed(3)}`);
      if (cur.sceneDate) parts.push(String(cur.sceneDate));
      tel.textContent = parts.join(' | ');
    }
  }

  function setTimeFrame(idx) {
    const frames = getRasterTimeLayers();
    if (!frames.length) return;
    const clamped = ((idx % frames.length) + frames.length) % frames.length;
    state.tsIndex = clamped;
    const targetHandle = frames[clamped].handle;
    frames.forEach(function (l) {
      const shouldShow = l.handle === targetHandle;
      if (l.visible !== shouldShow) {
        l.visible = shouldShow;
        renderLayerOnMap(l);
      }
    });
    state.activeLayerHandle = targetHandle;
    renderLayerStack();
    syncTimeBar(clamped);
  }

  function stepTimeFrame(delta) {
    setTimeFrame(state.tsIndex + Number(delta || 1));
  }

  function stopTimePlay() {
    if (state.tsTimer) {
      clearInterval(state.tsTimer);
      state.tsTimer = null;
    }
    const btn = document.getElementById('ts-play-btn');
    if (btn) btn.textContent = 'Play';
  }

  function toggleTimePlay() {
    if (state.tsTimer) {
      stopTimePlay();
      return;
    }
    const frames = getRasterTimeLayers();
    if (frames.length < 2) return;
    state.tsDismissed = false;
    const btn = document.getElementById('ts-play-btn');
    if (btn) btn.textContent = 'Pause';
    state.tsTimer = setInterval(function () {
      stepTimeFrame(1);
    }, 950);
  }

  function hideTimeBar() {
    stopTimePlay();
    state.tsDismissed = true;
    document.getElementById('timeseries-bar')?.classList.remove('visible');
  }

  function renderLayerOnMap(layerObj) {
    removeLeafletGroup(layerObj.handle);
    if (!layerObj.visible || !map) return;
    if (layerObj.kind === 'raster') {
      const overlay = L.imageOverlay(layerObj.dataUrl, layerObj.bounds, { opacity: layerObj.opacity, interactive: false }).addTo(map);
      leafletGroups.set(layerObj.handle, overlay);
      return;
    }
    const sublayers = [];
    const geoLayer = L.geoJSON(layerObj.geojson, {
      pointToLayer: function (feat, latlng) {
        return L.circleMarker(latlng, {
          radius: feat.properties && feat.properties.category === 'Wildfires' ? 7 : 6,
          color: '#ffffff',
          weight: 1.5,
          fillColor: layerObj.color,
          fillOpacity: 0.88
        });
      },
      style: function () {
        return { color: layerObj.color, weight: 2.2, fillColor: layerObj.color, fillOpacity: 0.16 };
      },
      onEachFeature: function (feat, lyr) {
        const i = sublayers.length;
        sublayers.push(lyr);
        const props = feat.properties || {};
        const rows = Object.entries(props).slice(0, 8).map(function (pair) {
          const val = typeof pair[1] === 'object' ? JSON.stringify(pair[1]) : pair[1];
          return `<tr><td style="font-weight:700;padding:2px 6px 2px 0;">${escapeHtml(pair[0])}</td><td>${escapeHtml(val)}</td></tr>`;
        }).join('');
        lyr.bindPopup(
          `<div style="max-width:260px;font-size:12px;"><div style="font-weight:800;margin-bottom:4px;color:${layerObj.color};">${escapeHtml(layerObj.handle)} #${i + 1}</div><table>${rows || '<tr><td>No properties</td></tr>'}</table></div>`
        );
      }
    }).addTo(map);
    geoLayer._eoSublayers = sublayers;
    leafletGroups.set(layerObj.handle, geoLayer);
  }

  function renderLayerStack() {
    const list = document.getElementById('layer-stack-list');
    document.getElementById('layer-count').textContent = String(state.layers.length);
    document.getElementById('active-layer-badge').textContent = state.activeLayerHandle || 'none';
    if (!state.layers.length) {
      list.innerHTML = '<div style="padding:14px; text-align:center; color:var(--text-muted); font-size:0.75rem;">Run a live mission, draw an AOI box, or drop GeoJSON/KML/CSV files onto the map to build your @layer stack.</div>';
      return;
    }
    list.innerHTML = state.layers.slice().reverse().map(function (l) {
      const isActive = l.handle === state.activeLayerHandle;
      const opRow = l.kind === 'raster'
        ? `<div class="opacity-row"><span>Opacity</span><input type="range" min="0.1" max="1" step="0.05" value="${l.opacity}" oninput="EOWB.setLayerOpacity('${escapeHtml(l.handle)}', this.value)"></div>`
        : '';
      return `<div class="layer-card ${isActive ? 'active' : ''}" onclick="EOWB.selectActiveLayer('${escapeHtml(l.handle)}')">
        <div class="layer-row-top">
          <input type="checkbox" ${l.visible ? 'checked' : ''} aria-label="Toggle ${escapeHtml(l.handle)}" onclick="event.stopPropagation(); EOWB.toggleLayerVisibility('${escapeHtml(l.handle)}')">
          <span class="layer-swatch" style="background:${l.color};"></span>
          <span class="layer-name" title="${escapeHtml(l.handle)}">${escapeHtml(l.handle)}</span>
        </div>
        <div class="layer-meta">
          <span>${escapeHtml(l.geomTypes.join(', '))}</span>
          <span>${l.kind === 'raster' ? 'PNG' : l.featureCount + ' feat'}</span>
        </div>
        ${opRow}
        <div class="layer-actions">
          <button class="mini-btn" type="button" onclick="event.stopPropagation(); EOWB.zoomToLayer('${escapeHtml(l.handle)}')">Zoom</button>
          <button class="mini-btn danger" type="button" onclick="event.stopPropagation(); EOWB.removeLayer('${escapeHtml(l.handle)}')">Remove</button>
        </div>
      </div>`;
    }).join('');
  }

  function selectActiveLayer(handle) {
    state.activeLayerHandle = handle;
    renderLayerStack();
    renderInspector();
  }

  function toggleLayerVisibility(handle) {
    const l = state.layers.find(function (x) { return x.handle === handle; });
    if (!l) return;
    l.visible = !l.visible;
    renderLayerOnMap(l);
  }

  function setLayerOpacity(handle, val) {
    const l = state.layers.find(function (x) { return x.handle === handle; });
    if (!l) return;
    l.opacity = Number(val);
    const grp = leafletGroups.get(handle);
    if (grp && grp.setOpacity) grp.setOpacity(l.opacity);
  }

  function zoomToLayer(handle) {
    const grp = leafletGroups.get(handle);
    if (!grp || !map) return;
    try {
      const bounds = grp.getBounds();
      if (bounds && bounds.isValid()) map.fitBounds(bounds, { padding: [40, 40], maxZoom: 14 });
    } catch (_e) {}
  }

  function removeLayer(handle) {
    removeLeafletGroup(handle);
    state.layers = state.layers.filter(function (l) { return l.handle !== handle; });
    if (state.activeLayerHandle === handle) {
      state.activeLayerHandle = state.layers.length ? state.layers[state.layers.length - 1].handle : null;
    }
    renderLayerStack();
    renderInspector();
    syncTimeBar();
  }

  function clearAllLayers() {
    state.layers.forEach(function (l) { removeLeafletGroup(l.handle); });
    state.layers = [];
    state.activeLayerHandle = null;
    state.lastElevationProfile = null;
    state.tsDismissed = false;
    stopTimePlay();
    renderLayerStack();
    renderInspector();
    syncTimeBar();
  }

  function fitAllVisibleLayers() {
    const visible = state.layers.filter(function (l) { return l.visible && leafletGroups.has(l.handle); });
    if (!visible.length || !map) return;
    let combined = null;
    visible.forEach(function (l) {
      try {
        const b = leafletGroups.get(l.handle).getBounds();
        if (b && b.isValid()) combined = combined ? combined.extend(b) : b;
      } catch (_e) {}
    });
    if (combined && combined.isValid()) map.fitBounds(combined, { padding: [40, 40] });
  }

  function highlightFeatureOnMap(handle, index) {
    const grp = leafletGroups.get(handle);
    if (!grp || !grp._eoSublayers || !grp._eoSublayers[index]) return;
    const lyr = grp._eoSublayers[index];
    if (lyr.getBounds) map.fitBounds(lyr.getBounds(), { padding: [50, 50], maxZoom: 14 });
    else if (lyr.getLatLng) map.setView(lyr.getLatLng(), Math.max(map.getZoom(), 9));
    if (lyr.openPopup) lyr.openPopup();
  }

  /* Inspector & SVG Elevation Profile */
  function renderInspector() {
    const tablePane = document.getElementById('pane-table');
    const jsonPre = document.getElementById('inspector-json-pre');
    const statsWrap = document.getElementById('inspector-stats-wrap');
    const active = getActiveLayer();

    if (!active || active.kind === 'raster') {
      if (tablePane) {
        tablePane.innerHTML = active
          ? `<div style="padding:12px;font-size:0.75rem;">Deterministic raster overlay <code>${escapeHtml(active.handle)}</code> rendered with bounds <code>${escapeHtml(JSON.stringify(active.bbox))}</code>.</div>`
          : '<div style="color:var(--text-muted); font-size:0.76rem; padding:12px;">Select a layer in the left stack to inspect its attributes, STAC metadata, or wildfire telemetry.</div>';
      }
      if (jsonPre) jsonPre.textContent = active ? JSON.stringify({ handle: active.handle, bounds: active.bounds, source: active.sourceTool }, null, 2) : '{}';
      renderStatsPane(active);
      return;
    }

    if (jsonPre) jsonPre.textContent = JSON.stringify(active.geojson, null, 2);
    const filterVal = (document.getElementById('attr-filter')?.value || '').trim().toLowerCase();
    const feats = active.geojson.features;
    const keys = [];
    const seen = new Set();
    feats.slice(0, 50).forEach(function (f) {
      Object.keys(f.properties || {}).forEach(function (k) {
        if (!seen.has(k) && keys.length < 10) { seen.add(k); keys.push(k); }
      });
    });

    const rows = [];
    feats.forEach(function (f, i) {
      const props = f.properties || {};
      const flat = JSON.stringify(props).toLowerCase();
      if (filterVal && !flat.includes(filterVal)) return;
      const cells = keys.map(function (k) {
        const v = props[k];
        const txt = typeof v === 'object' ? JSON.stringify(v) : (v ?? '');
        return `<td title="${escapeHtml(txt)}">${escapeHtml(txt)}</td>`;
      }).join('');
      rows.push(`<tr onclick="EOWB.highlightFeatureOnMap('${escapeHtml(active.handle)}', ${i})"><td>${i + 1}</td>${cells}</tr>`);
    });

    if (tablePane) {
      tablePane.innerHTML = `<table class="attr-table"><thead><tr><th>#</th>${keys.map(function (k) { return `<th>${escapeHtml(k)}</th>`; }).join('')}</tr></thead><tbody>${rows.join('') || '<tr><td colspan="11">No matching features</td></tr>'}</tbody></table>`;
    }
    renderStatsPane(active);
  }

  function renderStatsPane(active) {
    const wrap = document.getElementById('inspector-stats-wrap');
    if (!wrap) return;
    let html = '';
    if (active) {
      const b = active.bbox || [];
      const utm = b.length === 4 ? `EPSG:${utmEpsgFor((b[1] + b[3]) / 2, (b[0] + b[2]) / 2)}` : 'n/a';
      html += `<div class="stats-grid">
        <div class="stat-box"><div class="stat-label">Active Layer</div><div class="stat-val">${escapeHtml(active.handle)}</div></div>
        <div class="stat-box"><div class="stat-label">Features</div><div class="stat-val">${active.featureCount}</div></div>
        <div class="stat-box"><div class="stat-label">Optimal UTM</div><div class="stat-val">${utm}</div></div>
        <div class="stat-box"><div class="stat-label">BBox (WGS84)</div><div class="stat-val" style="font-size:0.7rem;">${b.length === 4 ? b.join(', ') : 'n/a'}</div></div>
      </div>`;
    }
    if (state.lastElevationProfile && state.lastElevationProfile.elevations.length >= 2) {
      const p = state.lastElevationProfile;
      const vals = p.elevations;
      const minE = Math.min.apply(null, vals);
      const maxE = Math.max.apply(null, vals);
      const span = Math.max(1, maxE - minE);
      const W = 560, H = 96, pad = 12;
      const pts = vals.map(function (v, idx) {
        const x = pad + (idx / (vals.length - 1)) * (W - pad * 2);
        const y = H - pad - ((v - minE) / span) * (H - pad * 2);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      }).join(' ');
      const areaPts = `${pad},${H - pad} ${pts} ${W - pad},${H - pad}`;
      html += `<div style="border:1px solid var(--border-color);border-radius:8px;padding:8px 10px;background:var(--bg-canvas);">
        <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:0.68rem;margin-bottom:4px;">
          <strong>${escapeHtml(p.title)}</strong>
          <span>Min ${Math.round(minE)} m | Max ${Math.round(maxE)} m | Dist ${p.distanceKm.toFixed(1)} km</span>
        </div>
        <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:96px;display:block;">
          <polygon points="${areaPts}" fill="rgba(22,163,74,0.18)" />
          <polyline points="${pts}" fill="none" stroke="#16a34a" stroke-width="2.2" />
        </svg>
      </div>`;
    }
    wrap.innerHTML = html || '<div style="color:var(--text-muted);font-size:0.76rem;padding:8px;">No layer or elevation profile loaded yet.</div>';
  }

  /* Export Helpers */
  function exportActiveLayer(format) {
    const active = getActiveLayer();
    if (!active) { showToast('No active layer to export.', true); return; }
    if (format === 'mcp') {
      const snippet = JSON.stringify({
        tool: 'stac_search',
        arguments: {
          bbox: active.bbox || getActiveBbox(),
          datetime_range: '2024-06-01/2024-08-31',
          collections: ['sentinel-2-l2a'],
          max_cloud_cover: 20
        }
      }, null, 2);
      copyText(snippet);
      showToast('Copied eo-mcp tool call JSON to clipboard.');
      return;
    }
    if (active.kind !== 'vector') { showToast('Raster overlay export uses local artifacts dir.', true); return; }
    let content = '', mime = 'application/json', ext = 'geojson';
    if (format === 'geojson') {
      content = JSON.stringify(active.geojson, null, 2);
    } else if (format === 'csv') {
      mime = 'text/csv'; ext = 'csv';
      const keys = new Set();
      active.geojson.features.forEach(function (f) { Object.keys(f.properties || {}).forEach(function (k) { keys.add(k); }); });
      const cols = Array.from(keys);
      const lines = [cols.join(',')];
      active.geojson.features.forEach(function (f) {
        const row = cols.map(function (c) {
          const v = (f.properties || {})[c];
          const s = typeof v === 'object' ? JSON.stringify(v) : String(v ?? '');
          return `"${s.replace(/"/g, '""')}"`;
        });
        lines.push(row.join(','));
      });
      content = lines.join('\n');
    }
    const blob = new Blob([content], { type: mime });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `${active.handle.replace(/^@/, '')}.${ext}`;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  /* Spectral Band Math Explorer (280 Indices) */
  function safeEvalSpectral(formula, vars) {
    // Reject anything outside math identifiers, digits, operators, parentheses, spaces
    const expr = String(formula || '').replace(/\^/g, '**');
    if (!expr || !/^[A-Za-z0-9_+\-*/().,\s]+$/.test(expr)) return NaN;
    const names = Object.keys(vars);
    try {
      const fn = new Function(names.join(','), `return (${expr});`);
      const out = Number(fn.apply(null, names.map(function (k) { return vars[k]; })));
      return Number.isFinite(out) ? out : NaN;
    } catch (_e) {
      return NaN;
    }
  }

  function renderSpectralExplorer() {
    const cat = window.EO_MCP_SPECTRAL_INDICES;
    const listEl = document.getElementById('spectral-list');
    if (!cat || !listEl) return;
    const q = (document.getElementById('spectral-search')?.value || '').trim().toLowerCase();
    const dom = (document.getElementById('spectral-domain')?.value || '').trim();
    const filtered = (cat.indices || []).filter(function (item) {
      if (dom && item.domain !== dom) return false;
      if (!q) return true;
      return item.short_name.toLowerCase().includes(q) ||
        item.long_name.toLowerCase().includes(q) ||
        item.formula.toLowerCase().includes(q);
    }).slice(0, 60);

    listEl.innerHTML = filtered.map(function (item) {
      const activeCls = item.short_name === state.selectedSpectral ? 'active' : '';
      return `<div class="spectral-row ${activeCls}" onclick="EOWB.selectSpectral('${escapeHtml(item.short_name)}')">
        <span style="font-family:var(--font-mono);font-weight:700;">${escapeHtml(item.short_name)}</span>
        <span style="color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;">${escapeHtml(item.long_name)}</span>
        <span class="badge-pill">${escapeHtml(item.domain)}</span>
      </div>`;
    }).join('') || '<div style="padding:8px;color:var(--text-muted);font-size:0.72rem;">No matching spectral indices.</div>';
    updateSpectralCalc();
  }

  function selectSpectral(shortName) {
    state.selectedSpectral = shortName;
    renderSpectralExplorer();
  }

  function updateBandVal(band, val) {
    state.bandValues[band] = Number(val);
    const lbl = document.getElementById(`val-${band}`);
    if (lbl) lbl.textContent = Number(val).toFixed(2);
    updateSpectralCalc();
  }

  function updateSpectralCalc() {
    const cat = window.EO_MCP_SPECTRAL_INDICES;
    if (!cat) return;
    const entry = (cat.indices || []).find(function (x) { return x.short_name === state.selectedSpectral; });
    if (!entry) return;
    document.getElementById('spec-name').textContent = entry.short_name;
    document.getElementById('spec-long').textContent = entry.long_name;
    document.getElementById('spec-formula').textContent = entry.formula;
    const res = safeEvalSpectral(entry.formula, Object.assign({
      L: 0.5, g: 2.5, C1: 6.0, C2: 7.5, gamma: 1.0, alpha: 0.5, beta: 0.5, sla: 1.0, slb: 0.0
    }, state.bandValues));
    document.getElementById('spec-result').textContent = Number.isFinite(res) ? res.toFixed(3) : 'n/a';
  }

  /* Drawing Tools */
  function clearDrawPreview() {
    if (drawGuideGroup) drawGuideGroup.clearLayers();
    state.drawPoints = [];
    state.drawPreview = null;
  }

  function setDrawMode(mode) {
    clearDrawPreview();
    state.drawMode = mode;
    ['pan', 'bbox', 'point', 'line', 'polygon', 'measure'].forEach(function (m) {
      document.getElementById(`tool-${m}`)?.classList.toggle('active', m === mode);
    });
    const banner = document.getElementById('draw-banner');
    const txt = document.getElementById('draw-banner-text');
    if (mode === 'pan') {
      banner?.classList.remove('visible');
      if (map) {
        map.getContainer().style.cursor = '';
        map.getContainer().classList.remove('drawing-active');
      }
      return;
    }
    if (map) {
      map.getContainer().style.cursor = 'crosshair';
      map.getContainer().classList.add('drawing-active');
    }
    const labels = {
      bbox: 'Draw AOI: click corner 1, then click opposite corner',
      point: 'Click map to place a Point feature',
      line: 'Click vertices for LineString, then press Finish',
      polygon: 'Click vertices for Polygon, then press Finish',
      measure: 'Click 2+ points to measure great-circle distance'
    };
    if (txt) txt.textContent = labels[mode] || 'Drawing mode active';
    banner?.classList.add('visible');
  }

  function cancelActiveDrawing() {
    setDrawMode('pan');
  }

  function finishActiveDrawing() {
    const mode = state.drawMode;
    const pts = state.drawPoints.slice();
    if (mode === 'line' && pts.length >= 2) {
      const fc = {
        type: 'FeatureCollection',
        features: [{ type: 'Feature', geometry: { type: 'LineString', coordinates: pts.map(function (p) { return [p.lng, p.lat]; }) }, properties: { source: 'drawn_line' } }]
      };
      const layer = addOrUpdateLayer(`drawn_line_${state.layerSeq + 1}`, fc, 'draw_line', { fit: false });
      showDrawNextBar(layer);
    } else if (mode === 'polygon' && pts.length >= 3) {
      const ring = pts.map(function (p) { return [p.lng, p.lat]; });
      ring.push(ring[0]);
      const fc = {
        type: 'FeatureCollection',
        features: [{ type: 'Feature', geometry: { type: 'Polygon', coordinates: [ring] }, properties: { source: 'drawn_polygon' } }]
      };
      const layer = addOrUpdateLayer(`drawn_aoi_${state.layerSeq + 1}`, fc, 'draw_polygon', { fit: false });
      showDrawNextBar(layer);
    } else if (mode === 'measure' && pts.length >= 2) {
      let total = 0;
      for (let i = 1; i < pts.length; i++) total += haversineKm(pts[i - 1].lat, pts[i - 1].lng, pts[i].lat, pts[i].lng);
      showToast(`Measured distance: ${total.toFixed(2)} km`);
      appendLog('SUCCESS', `Geodesic measurement across ${pts.length} vertices: ${total.toFixed(2)} km.`);
    }
    setDrawMode('pan');
  }

  function onMapClick(ev) {
    if (state.drawMode === 'pan') return;
    const pt = ev.latlng;
    if (state.drawMode === 'point') {
      const fc = {
        type: 'FeatureCollection',
        features: [{ type: 'Feature', geometry: { type: 'Point', coordinates: [pt.lng, pt.lat] }, properties: { lat: Number(pt.lat.toFixed(5)), lon: Number(pt.lng.toFixed(5)) } }]
      };
      const lyr = addOrUpdateLayer(`drawn_pt_${state.layerSeq + 1}`, fc, 'draw_point', { fit: false });
      showDrawNextBar(lyr);
      setDrawMode('pan');
      return;
    }
    state.drawPoints.push(pt);
    L.circleMarker(pt, { radius: 4, color: '#ffffff', fillColor: '#16a34a', fillOpacity: 1, weight: 1.5 }).addTo(drawGuideGroup);

    if (state.drawMode === 'bbox' && state.drawPoints.length === 2) {
      const p1 = state.drawPoints[0], p2 = state.drawPoints[1];
      const minLon = Number(Math.min(p1.lng, p2.lng).toFixed(5));
      const maxLon = Number(Math.max(p1.lng, p2.lng).toFixed(5));
      const minLat = Number(Math.min(p1.lat, p2.lat).toFixed(5));
      const maxLat = Number(Math.max(p1.lat, p2.lat).toFixed(5));
      const fc = {
        type: 'FeatureCollection',
        features: [{
          type: 'Feature',
          geometry: { type: 'Polygon', coordinates: [[[minLon, minLat], [maxLon, minLat], [maxLon, maxLat], [minLon, maxLat], [minLon, minLat]]] },
          properties: { name: 'Drawn AOI Box', bbox: `${minLon}, ${minLat}, ${maxLon}, ${maxLat}` }
        }]
      };
      const lyr = addOrUpdateLayer(`aoi_${state.layerSeq + 1}`, fc, 'draw_aoi', { fit: false });
      showDrawNextBar(lyr);
      setDrawMode('pan');
      return;
    }
    if (state.drawPoints.length >= 2) {
      if (state.drawPreview) drawGuideGroup.removeLayer(state.drawPreview);
      if (state.drawMode === 'polygon') {
        state.drawPreview = L.polygon(state.drawPoints, { color: '#16a34a', weight: 2, dashArray: '4 4' }).addTo(drawGuideGroup);
      } else if (state.drawMode === 'line' || state.drawMode === 'measure') {
        state.drawPreview = L.polyline(state.drawPoints, { color: '#16a34a', weight: 2, dashArray: '4 4' }).addTo(drawGuideGroup);
      }
    }
  }

  function dismissQuickBanner() {
    state.quickBannerDismissed = true;
    document.getElementById('quick-mission-banner')?.classList.add('hidden');
  }

  function showDrawNextBar(layerObj) {
    if (!layerObj) return;
    state.lastDrawnHandle = layerObj.handle;
    const title = document.getElementById('draw-next-title');
    if (title) title.textContent = `Next for ${layerObj.handle}`;
    document.getElementById('draw-next-bar')?.classList.add('visible');
  }

  function hideDrawNextBar() {
    document.getElementById('draw-next-bar')?.classList.remove('visible');
  }

  function runDrawNext(action) {
    hideDrawNextBar();
    if (action === 'runner') {
      switchRightTab('runner');
      injectActiveBbox();
    } else if (action === 'mcp') {
      exportActiveLayer('mcp');
    } else {
      runQuickOp(action);
    }
  }

  /* File Import (GeoJSON, CSV, KML) */
  function triggerFileImport() {
    document.getElementById('file-import-input')?.click();
  }

  function parseCsvToGeojson(text) {
    const lines = text.split(/\r?\n/).filter(function (l) { return l.trim(); });
    if (lines.length < 2) return null;
    const headers = lines[0].split(',').map(function (h) { return h.trim().replace(/^"|"$/g, ''); });
    const latIdx = headers.findIndex(function (h) { return /^(lat|latitude|y)$/i.test(h); });
    const lonIdx = headers.findIndex(function (h) { return /^(lon|lng|longitude|x)$/i.test(h); });
    if (latIdx < 0 || lonIdx < 0) return null;
    const feats = [];
    for (let i = 1; i < lines.length; i++) {
      const cols = lines[i].split(',').map(function (c) { return c.trim().replace(/^"|"$/g, ''); });
      const lat = Number(cols[latIdx]), lon = Number(cols[lonIdx]);
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
      const props = {};
      headers.forEach(function (h, j) { props[h] = cols[j]; });
      feats.push({ type: 'Feature', geometry: { type: 'Point', coordinates: [lon, lat] }, properties: props });
    }
    return { type: 'FeatureCollection', features: feats };
  }

  function parseKmlToGeojson(text) {
    const doc = new DOMParser().parseFromString(text, 'application/xml');
    const pms = Array.from(doc.getElementsByTagName('Placemark'));
    const feats = [];
    pms.forEach(function (pm) {
      const name = pm.getElementsByTagName('name')[0]?.textContent || 'Placemark';
      const coordText = pm.getElementsByTagName('coordinates')[0]?.textContent || '';
      const pairs = coordText.trim().split(/\s+/).map(function (s) {
        const parts = s.split(',').map(Number);
        return parts.length >= 2 && Number.isFinite(parts[0]) && Number.isFinite(parts[1]) ? [parts[0], parts[1]] : null;
      }).filter(Boolean);
      if (pairs.length === 1) {
        feats.push({ type: 'Feature', geometry: { type: 'Point', coordinates: pairs[0] }, properties: { name: name } });
      } else if (pairs.length > 1) {
        feats.push({ type: 'Feature', geometry: { type: 'LineString', coordinates: pairs }, properties: { name: name } });
      }
    });
    return { type: 'FeatureCollection', features: feats };
  }

  function handleFileInput(files) {
    if (!files || !files.length) return;
    Array.from(files).forEach(function (file) {
      const reader = new FileReader();
      reader.onload = function () {
        const txt = String(reader.result || '');
        const base = file.name.replace(/\.[^.]+$/, '');
        try {
          let fc = null;
          if (/\.csv$/i.test(file.name)) fc = parseCsvToGeojson(txt);
          else if (/\.kml$/i.test(file.name)) fc = parseKmlToGeojson(txt);
          else fc = JSON.parse(txt);
          if (fc) {
            addOrUpdateLayer(base, fc, 'file_import');
            appendLog('SUCCESS', `Imported ${file.name} as @${base}.`);
          } else {
            showToast(`Could not parse spatial features from ${file.name}.`, true);
          }
        } catch (err) {
          showToast(`Import error (${file.name}): ${err.message}`, true);
        }
      };
      reader.readAsText(file);
    });
  }

  /* Live Browser EO Engine */
  async function runBrowserTool(name, args) {
    const a = args || {};
    if (name === 'list_supported_collections') {
      return { collections: SUPPORTED_COLLECTIONS };
    }
    if (name === 'discover_eo_tools') {
      const cat = window.EO_MCP_TOOLS_CATALOG;
      if (!cat) return { error: 'Catalog not loaded.' };
      const q = String(a.query || '').toLowerCase();
      const c = String(a.category || '').toLowerCase();
      const matched = cat.tools.filter(function (t) {
        if (c && !t.categories.includes(c)) return false;
        if (q && !t.name.toLowerCase().includes(q) && !t.description.toLowerCase().includes(q)) return false;
        return true;
      });
      return { count: matched.length, tools: matched.map(function (t) { return { name: t.name, category: t.category, runtime: t.runtime }; }) };
    }
    if (name === 'query_spectral_indices') {
      const sc = window.EO_MCP_SPECTRAL_INDICES;
      if (!sc) return { error: 'Spectral catalog not loaded.' };
      const dom = String(a.domain || '').toLowerCase();
      const q = String(a.query || '').toLowerCase();
      const hits = sc.indices.filter(function (item) {
        if (dom && item.domain !== dom) return false;
        if (q && !item.short_name.toLowerCase().includes(q) && !item.long_name.toLowerCase().includes(q)) return false;
        return true;
      });
      return { total_matches: hits.length, sample: hits.slice(0, 15) };
    }
    if (name === 'eo_geocode') {
      const q = String(a.query || 'Valencia, Spain');
      const url = `https://nominatim.openstreetmap.org/search?format=jsonv2&limit=5&q=${encodeURIComponent(q)}`;
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(`Nominatim HTTP ${resp.status}`);
      const rows = await resp.json();
      const fc = {
        type: 'FeatureCollection',
        features: rows.map(function (r) {
          return {
            type: 'Feature',
            geometry: { type: 'Point', coordinates: [Number(r.lon), Number(r.lat)] },
            properties: { name: r.display_name, type: r.type, bbox: r.boundingbox ? r.boundingbox.join(',') : '' }
          };
        })
      };
      if (fc.features.length) addOrUpdateLayer(`geocode_${q.split(',')[0]}`, fc, 'eo_geocode');
      return { count: fc.features.length, query: q, results: fc.features.map(function (f) { return f.properties; }) };
    }
    if (name === 'stac_search') {
      const bbox = Array.isArray(a.bbox) && a.bbox.length === 4 ? a.bbox.map(Number) : getActiveBbox();
      const collections = Array.isArray(a.collections) && a.collections.length ? a.collections : ['sentinel-2-l2a'];
      const rawDt = String(a.datetime_range || '2024-06-01/2024-08-31').trim();
      const dt = rawDt.split('/').map(function (part, idx) {
        const p = part.trim();
        if (/^\d{4}-\d{2}-\d{2}$/.test(p)) return p + (idx === 0 ? 'T00:00:00Z' : 'T23:59:59Z');
        return p;
      }).join('/');
      const maxCloud = Number(a.max_cloud_cover ?? 20);
      const limit = Math.min(20, Math.max(1, Number(a.limit || 8)));
      const body = { collections: collections, bbox: bbox, datetime: dt, limit: limit };
      if (collections.some(function (c) { return c.includes('sentinel-2') || c.includes('landsat'); })) {
        body.query = { 'eo:cloud_cover': { lt: maxCloud } };
      }
      const resp = await fetch('https://earth-search.aws.element84.com/v1/search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      if (!resp.ok) throw new Error(`STAC HTTP ${resp.status}`);
      const data = await resp.json();
      const feats = (data.features || []).map(function (item) {
        const props = item.properties || {};
        return {
          type: 'Feature',
          geometry: item.geometry,
          properties: {
            scene_id: item.id,
            collection: item.collection,
            datetime: String(props.datetime || '').slice(0, 10),
            cloud_cover_pct: props['eo:cloud_cover'] !== undefined ? Number(props['eo:cloud_cover']).toFixed(1) : 'n/a',
            platform: props.platform || ''
          }
        };
      });
      const layerName = `stac_${collections[0].replace(/[^a-z0-9]/gi, '_')}`;
      if (feats.length) addOrUpdateLayer(layerName, { type: 'FeatureCollection', features: feats }, 'stac_search');
      return { catalog: 'AWS Earth Search v1', collection: collections[0], count: feats.length, scenes: feats.map(function (f) { return f.properties; }) };
    }
    if (name === 'detect_active_wildfires') {
      const limit = Math.min(40, Math.max(1, Number(a.limit || 25)));
      const url = `https://eonet.gsfc.nasa.gov/api/v3/events?status=open&category=wildfires&limit=${limit}`;
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(`NASA EONET HTTP ${resp.status}`);
      const data = await resp.json();
      const feats = [];
      (data.events || []).forEach(function (ev) {
        const geoms = ev.geometry || [];
        const latest = geoms[geoms.length - 1];
        if (!latest || !Array.isArray(latest.coordinates)) return;
        feats.push({
          type: 'Feature',
          geometry: { type: latest.type || 'Point', coordinates: latest.coordinates },
          properties: {
            id: ev.id,
            title: ev.title,
            category: 'Wildfires',
            date: String(latest.date || '').slice(0, 10),
            source: (ev.sources && ev.sources[0] && ev.sources[0].id) || 'EONET'
          }
        });
      });
      if (feats.length) addOrUpdateLayer('nasa_eonet_wildfires', { type: 'FeatureCollection', features: feats }, 'detect_active_wildfires');
      return { source: 'NASA EONET v3', active_events: feats.length, sample: feats.slice(0, 6).map(function (f) { return f.properties; }) };
    }
    if (name === 'get_elevation_profile') {
      const bbox = Array.isArray(a.bbox) && a.bbox.length === 4 ? a.bbox.map(Number) : [6.80, 45.80, 6.95, 45.95];
      const n = 16;
      const lats = [], lons = [];
      for (let i = 0; i < n; i++) {
        const t = i / (n - 1);
        lats.push(Number((bbox[1] + t * (bbox[3] - bbox[1])).toFixed(5)));
        lons.push(Number((bbox[0] + t * (bbox[2] - bbox[0])).toFixed(5)));
      }
      const url = `https://api.open-meteo.com/v1/elevation?latitude=${lats.join(',')}&longitude=${lons.join(',')}`;
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(`Open-Meteo HTTP ${resp.status}`);
      const data = await resp.json();
      const elevs = (data.elevation || []).map(Number);
      const distKm = haversineKm(lats[0], lons[0], lats[n - 1], lons[n - 1]);
      state.lastElevationProfile = { title: 'DEM Transect Profile', elevations: elevs, distanceKm: distKm };
      const fc = {
        type: 'FeatureCollection',
        features: [{
          type: 'Feature',
          geometry: { type: 'LineString', coordinates: lons.map(function (lo, i) { return [lo, lats[i]]; }) },
          properties: {
            source: 'Open-Meteo DEM',
            min_m: Math.min.apply(null, elevs),
            max_m: Math.max.apply(null, elevs),
            distance_km: Number(distKm.toFixed(2))
          }
        }]
      };
      addOrUpdateLayer('dem_transect', fc, 'get_elevation_profile');
      switchDrawerTab('pane-stats');
      return {
        min_elevation_m: Math.min.apply(null, elevs),
        max_elevation_m: Math.max.apply(null, elevs),
        distance_km: Number(distKm.toFixed(2)),
        samples: elevs
      };
    }
    throw new Error(`Tool "${name}" requires the local Python bridge (eo-mcp serve --open).`);
  }

  /* Local Python Bridge Client */
  function getBridgeUrl() {
    const input = document.getElementById('local-bridge-url');
    return ((input && input.value.trim()) || state.bridgeUrl).replace(/\/+$/, '');
  }

  function getBridgeToken() {
    const input = document.getElementById('local-bridge-token');
    const tok = (input && input.value.trim()) || state.bridgeToken;
    if (tok) {
      state.bridgeToken = tok;
      sessionStorage.setItem('eomcp_bridge_token', tok);
    }
    return tok;
  }

  async function bridgeFetch(url, options) {
    const opts = Object.assign({}, options || {});
    const hdrs = Object.assign({}, opts.headers || {});
    const tok = getBridgeToken();
    if (tok) hdrs.Authorization = `Bearer ${tok}`;
    opts.headers = hdrs;
    return fetch(url, opts);
  }

  async function pingLocalBridge(verbose) {
    const pill = document.getElementById('bridge-status-pill');
    const txt = document.getElementById('bridge-status-text');
    const hint = document.getElementById('bridge-offline-hint');
    try {
      const resp = await bridgeFetch(`${getBridgeUrl()}/api/health`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      state.bridgeConnected = true;
      state.bridgeUrl = getBridgeUrl();
      pill?.classList.add('connected');
      if (txt) txt.textContent = `Local Bridge: ${data.tool_count} Tools`;
      if (hint) hint.style.display = 'none';
      if (verbose) {
        const hasToken = Boolean(getBridgeToken());
        showToast(hasToken ? `Connected to eo-mcp bridge (${data.tool_count} tools).` : 'Bridge online. Paste token from eo-mcp serve to run Python tools.');
        appendLog('SUCCESS', `Bridge online at ${state.bridgeUrl} (${data.tool_count} tools).${hasToken ? '' : ' Paste the Bearer token to authenticate.'}`);
      }
      return true;
    } catch (_err) {
      state.bridgeConnected = false;
      pill?.classList.remove('connected');
      if (txt) txt.textContent = 'Local Bridge: Offline';
      if (hint) hint.style.display = 'block';
      if (verbose) {
        showToast('Local bridge offline. Run: eo-mcp serve --open', true);
        appendLog('ERROR', 'Local bridge offline. Start it with: eo-mcp serve --port 8765 --open');
      }
      return false;
    }
  }

  async function invokeLocalBridgeTool(toolName, args, opts) {
    const t0 = performance.now();
    const resp = await bridgeFetch(`${getBridgeUrl()}/api/invoke`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tool: toolName, args: args || {} })
    });
    const data = await resp.json();
    const ms = data.elapsed_ms || (performance.now() - t0);
    if (resp.status === 401) {
      throw new Error('Bridge authentication failed (401). Paste the Bearer token printed by `eo-mcp serve`.');
    }
    if (data.geojson) {
      addOrUpdateLayer(data.layer_handle || toolName, data.geojson, toolName, { syncedToBridge: true });
    }
    if (Array.isArray(data.raster_stack) && data.raster_stack.length) {
      loadRasterStack(data.raster_stack, toolName);
    } else if (data.raster_overlay && data.raster_overlay.data_url && data.raster_overlay.bounds) {
      const rHandle = data.raster_overlay.handle || `${toolName}_raster`;
      addOrUpdateRasterLayer(rHandle, data.raster_overlay.data_url, data.raster_overlay.bounds, toolName, {
        month: data.result && data.result.scene_date ? String(data.result.scene_date).slice(0, 7) : null,
        sceneDate: data.result && data.result.scene_date ? String(data.result.scene_date).slice(0, 10) : null,
        sceneId: data.result && data.result.scene_id ? String(data.result.scene_id) : null,
        statistics: data.result && data.result.statistics ? data.result.statistics : null
      });
    }
    if (!(opts && opts.quiet)) {
      appendToolCard({
        tool: toolName,
        args: args,
        ok: data.ok !== false && resp.ok,
        ms: ms,
        tags: ['Python Bridge'],
        resultPreview: typeof data.result === 'string' ? data.result.slice(0, 360) : JSON.stringify(data.result || data.error || data).slice(0, 360)
      });
    }
    return data;
  }

  async function syncLayerToBridge(layerObj) {
    if (!state.bridgeConnected || !layerObj || layerObj.kind !== 'vector') return false;
    const resp = await bridgeFetch(`${getBridgeUrl()}/api/layers/upload`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: layerObj.handle.replace(/^@/, ''), geojson: layerObj.geojson })
    });
    if (!resp.ok) throw new Error(`Upload failed: HTTP ${resp.status}`);
    layerObj.syncedToBridge = true;
    showToast(`Synced ${layerObj.handle} to local Python bridge.`);
    return true;
  }

  async function previewLocalRoute() {
    if (!state.bridgeConnected) {
      const ok = await pingLocalBridge(true);
      if (!ok) return;
    }
    const q = document.getElementById('agent-prompt')?.value.trim() || 'wildfire flood satellite';
    try {
      const resp = await bridgeFetch(`${getBridgeUrl()}/api/route`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ q: q, top_k: 8 })
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      appendToolCard({
        tool: 'route_tools (top-8)',
        args: { query: q },
        ok: true,
        tags: ['Router'],
        resultPreview: (data.tools || []).map(function (t) { return t.name; }).join(', ')
      });
    } catch (err) {
      appendLog('ERROR', `Route preview failed: ${err.message}`);
    }
  }

  /* Live Missions & Quick Ops */
  async function runMission(slug) {
    dismissQuickBanner();
    state.activeShareMission = slug;
    if (slug === 'valencia-stac') {
      showToast('Querying AWS Earth Search STAC for Valencia Sentinel-2...');
      appendLog('TOOL', 'Mission: Sentinel-2 Scene Hunt (Valencia, Spain)');
      await executeToolWithCard('stac_search', {
        bbox: [-0.42, 39.38, -0.31, 39.52],
        collections: ['sentinel-2-l2a'],
        datetime_range: '2024-06-01/2024-08-31',
        max_cloud_cover: 15,
        limit: 8
      });
    } else if (slug === 'eonet-wildfires') {
      showToast('Fetching open active wildfires from NASA EONET v3...');
      appendLog('TOOL', 'Mission: NASA EONET Global Active Wildfires');
      await executeToolWithCard('detect_active_wildfires', { limit: 25 });
    } else if (slug === 'alps-dem') {
      showToast('Sampling Mont Blanc elevation profile via Open-Meteo DEM...');
      appendLog('TOOL', 'Mission: Mont Blanc DEM Elevation Transect');
      await executeToolWithCard('get_elevation_profile', { bbox: [6.80, 45.80, 6.95, 45.95] });
    }
  }

  async function runPreset(key) {
    if (key === 'stac_valencia') return runMission('valencia-stac');
    if (key === 'ucayali_amazon') {
      showToast('Querying AWS Earth Search STAC for Ucayali River (Peruvian Amazon)...');
      appendLog('TOOL', 'Preset: Ucayali River Meandering Bends (Peru)');
      return executeToolWithCard('stac_search', {
        bbox: [-74.55, -8.72, -74.35, -8.52],
        collections: ['sentinel-2-l2a'],
        datetime_range: '2024-06-01/2024-10-31',
        max_cloud_cover: 20,
        limit: 8
      });
    }
    if (key === 'stac_paris') {
      return executeToolWithCard('stac_search', {
        bbox: [2.25, 48.80, 2.42, 48.92],
        collections: ['landsat-c2-l2'],
        datetime_range: '2024-05-01/2024-09-30',
        max_cloud_cover: 20,
        limit: 6
      });
    }
    if (key === 'dem_alps') return runMission('alps-dem');
    if (key === 'wildfires') return runMission('eonet-wildfires');
    if (key === 'geocode_rhodes') return executeToolWithCard('eo_geocode', { query: 'Rhodes, Greece' });
    if (key === 'collections') return executeToolWithCard('list_supported_collections', {});
    if (key === 'spectral_water') {
      switchDrawerTab('pane-spectral');
      const sel = document.getElementById('spectral-domain');
      if (sel) sel.value = 'water';
      renderSpectralExplorer();
      return executeToolWithCard('query_spectral_indices', { domain: 'water' });
    }
  }

  async function runQuickOp(op) {
    const active = getActiveLayer();
    if (!active) { showToast('Select or draw a layer first.', true); return; }
    const bbox = active.bbox || getActiveBbox();
    if (op === 'stac') {
      await executeToolWithCard('stac_search', { bbox: bbox, collections: ['sentinel-2-l2a'], datetime_range: '2024-06-01/2024-08-31', max_cloud_cover: 20, limit: 6 });
    } else if (op === 'elevation') {
      await executeToolWithCard('get_elevation_profile', { bbox: bbox });
    } else if (op === 'bbox') {
      const utm = utmEpsgFor((bbox[1] + bbox[3]) / 2, (bbox[0] + bbox[2]) / 2);
      const txt = `bbox=[${bbox.join(', ')}] | EPSG:${utm}`;
      copyText(txt);
      showToast(`Copied ${txt}`);
    } else if (op === 'buffer') {
      if (state.bridgeConnected) {
        await invokeLocalBridgeTool('assess_location_hazard', { location: bbox.join(', '), hazard_type: 'flood_inundation' });
      } else {
        const dLat = 10 / 111.32;
        const midLat = (bbox[1] + bbox[3]) / 2;
        const dLon = 10 / (111.32 * Math.max(0.2, Math.cos(midLat * Math.PI / 180)));
        const nb = [Number((bbox[0] - dLon).toFixed(4)), Number((bbox[1] - dLat).toFixed(4)), Number((bbox[2] + dLon).toFixed(4)), Number((bbox[3] + dLat).toFixed(4))];
        const fc = {
          type: 'FeatureCollection',
          features: [{
            type: 'Feature',
            geometry: { type: 'Polygon', coordinates: [[[nb[0], nb[1]], [nb[2], nb[1]], [nb[2], nb[3]], [nb[0], nb[3]], [nb[0], nb[1]]]] },
            properties: { source: '10km_buffer_bbox', bbox: nb.join(', ') }
          }]
        };
        addOrUpdateLayer(`${active.handle}_buf10km`, fc, 'buffer_10km');
      }
    } else if (op === 'mcp') {
      exportActiveLayer('mcp');
    } else if (op === 'sync') {
      if (!state.bridgeConnected) {
        showToast('Connect local bridge (eo-mcp serve) first.', true);
        setMode('local');
        return;
      }
      try { await syncLayerToBridge(active); } catch (err) { showToast(err.message, true); }
    }
  }

  async function executeToolWithCard(toolName, args) {
    const t0 = performance.now();
    try {
      let out, tag = 'Browser';
      if (BROWSER_TOOLS.has(toolName)) {
        out = await runBrowserTool(toolName, args);
      } else if (state.bridgeConnected) {
        return await invokeLocalBridgeTool(toolName, args);
      } else {
        throw new Error(`"${toolName}" runs in Python. Start "eo-mcp serve --open" and connect the bridge to run it live.`);
      }
      appendToolCard({
        tool: toolName,
        args: args,
        ok: true,
        ms: performance.now() - t0,
        tags: [tag],
        resultPreview: JSON.stringify(out).slice(0, 360)
      });
      return out;
    } catch (err) {
      appendToolCard({
        tool: toolName,
        args: args,
        ok: false,
        ms: performance.now() - t0,
        tags: ['Error'],
        resultPreview: err.message
      });
      showToast(err.message, true);
      return { error: err.message };
    }
  }

  /* Prompt Execution Router */
  async function executePrompt() {
    const box = document.getElementById('agent-prompt');
    const prompt = (box?.value || '').trim();
    if (!prompt) return;
    if (state.mode === 'llm' && window.EOAgent && window.EOAgent.executeHybridByoLlm) {
      await window.EOAgent.executeHybridByoLlm(prompt);
      return;
    }
    const low = prompt.toLowerCase();
    if (low.includes('wildfire') || low.includes('fire') || low.includes('eonet')) return runMission('eonet-wildfires');
    if (low.includes('elevat') || low.includes('dem') || low.includes('mont blanc') || low.includes('slope')) return runMission('alps-dem');
    if (low.includes('stac') || low.includes('sentinel') || low.includes('landsat') || low.includes('scene')) {
      if (low.includes('paris')) return runPreset('stac_paris');
      return runMission('valencia-stac');
    }
    if (low.includes('spectral') || low.includes('ndvi') || low.includes('ndwi') || low.includes('nbr')) {
      switchDrawerTab('pane-spectral');
      return executeToolWithCard('query_spectral_indices', { query: low.includes('ndwi') ? 'ndwi' : (low.includes('nbr') ? 'nbr' : 'ndvi') });
    }
    if (low.includes('collection') || low.includes('catalog')) return executeToolWithCard('list_supported_collections', {});
    if (low.startsWith('geocode ') || low.includes('find ') || low.includes('where is ')) {
      const place = prompt.replace(/^(geocode|find|where is)\s+/i, '').trim();
      return executeToolWithCard('eo_geocode', { query: place || 'Valencia, Spain' });
    }
    if (state.bridgeConnected) {
      appendLog('THOUGHT', `Routing "${prompt}" via local eo-mcp bridge...`);
      return previewLocalRoute();
    }
    appendLog('THOUGHT', 'Browser mode matched no direct feed; running geocode fallback...');
    return executeToolWithCard('eo_geocode', { query: prompt });
  }

  /* 56-Tool Catalog Runner */
  function initCatalogUI() {
    const cat = window.EO_MCP_TOOLS_CATALOG;
    if (!cat) return;
    const pill = document.getElementById('tool-count-pill');
    if (pill) pill.textContent = `${cat.tool_count} Tools`;
    const localLbl = document.querySelector('#mode-local .lbl-full');
    if (localLbl) localLbl.textContent = `Local Python (${cat.tool_count})`;
    const runnerTab = document.getElementById('tab-runner-btn');
    if (runnerTab) runnerTab.textContent = `All ${cat.tool_count} Tools`;
    const sel = document.getElementById('runner-category');
    if (sel) {
      sel.innerHTML = `<option value="">All ${cat.category_count} Categories (${cat.tool_count})</option>` +
        cat.categories.map(function (c) {
          return `<option value="${escapeHtml(c.key)}">${escapeHtml(c.label)} (${c.count})</option>`;
        }).join('');
    }
    filterCatalogTools();
    selectCatalogTool(state.selectedToolName);
  }

  function filterCatalogTools() {
    const cat = window.EO_MCP_TOOLS_CATALOG;
    const listEl = document.getElementById('runner-tool-list');
    if (!cat || !listEl) return;
    const q = (document.getElementById('runner-search')?.value || '').trim().toLowerCase();
    const c = (document.getElementById('runner-category')?.value || '').trim();
    const hits = cat.tools.filter(function (t) {
      if (c && !t.categories.includes(c)) return false;
      if (!q) return true;
      return t.name.toLowerCase().includes(q) || t.description.toLowerCase().includes(q) || t.category.toLowerCase().includes(q);
    });
    listEl.innerHTML = hits.map(function (t) {
      const badge = t.runtime === 'browser' ? 'Browser' : (state.bridgeConnected ? 'Python' : 'CLI/Local');
      return `<div class="catalog-item ${t.name === state.selectedToolName ? 'active' : ''}" onclick="EOWB.selectCatalogTool('${escapeHtml(t.name)}')">
        <div class="catalog-item-head">
          <span class="catalog-item-name">${escapeHtml(t.name)}</span>
          <span class="badge-pill">${badge}</span>
        </div>
        <div class="catalog-item-desc">${escapeHtml(t.description)}</div>
      </div>`;
    }).join('') || '<div style="padding:10px;color:var(--text-muted);font-size:0.74rem;">No tools match your filter.</div>';
  }

  function selectCatalogTool(name) {
    const cat = window.EO_MCP_TOOLS_CATALOG;
    if (!cat) return;
    const t = cat.tools.find(function (x) { return x.name === name; }) || cat.tools[0];
    if (!t) return;
    state.selectedToolName = t.name;
    document.getElementById('runner-title').textContent = t.name;
    document.getElementById('runner-runtime-badge').textContent = t.runtime === 'browser' ? 'Browser + Python' : 'Python / MCP';
    document.getElementById('runner-desc').textContent = t.description;
    document.getElementById('runner-args').value = JSON.stringify(t.example_args || {}, null, 2);
    document.getElementById('runner-cli').textContent = t.cli_example || '';
    filterCatalogTools();
  }

  function injectActiveBbox() {
    const ta = document.getElementById('runner-args');
    if (!ta) return;
    try {
      const obj = JSON.parse(ta.value || '{}');
      obj.bbox = getActiveBbox();
      ta.value = JSON.stringify(obj, null, 2);
      showToast('Injected active AOI bbox.');
    } catch (_e) { showToast('Invalid JSON in arguments editor.', true); }
  }

  function injectActiveLayerHandle() {
    const active = getActiveLayer();
    if (!active) { showToast('No active @layer selected.', true); return; }
    const ta = document.getElementById('runner-args');
    try {
      const obj = JSON.parse(ta.value || '{}');
      if ('features_geojson' in obj) obj.features_geojson = active.handle;
      else if ('location' in obj) obj.location = active.handle;
      else obj.bbox = active.handle;
      ta.value = JSON.stringify(obj, null, 2);
      showToast(`Injected ${active.handle}.`);
    } catch (_e) { showToast('Invalid JSON in arguments editor.', true); }
  }

  async function executeSelectedTool() {
    let args = {};
    try { args = JSON.parse(document.getElementById('runner-args')?.value || '{}'); }
    catch (err) { showToast(`Invalid JSON args: ${err.message}`, true); return; }
    switchRightTab('copilot');
    await executeToolWithCard(state.selectedToolName, args);
  }

  function copySelectedMcp() {
    let args = {};
    try { args = JSON.parse(document.getElementById('runner-args')?.value || '{}'); } catch (_e) {}
    copyText(JSON.stringify({ tool: state.selectedToolName, arguments: args }, null, 2));
    showToast('Copied MCP JSON call.');
  }

  function copySelectedCli() {
    copyText(document.getElementById('runner-cli')?.textContent || '');
    showToast('Copied CLI snippet.');
  }

  /* Initialization */
  function initMap() {
    applyTheme(state.theme);
    const bridgeInput = document.getElementById('local-bridge-url');
    if (bridgeInput) bridgeInput.value = state.bridgeUrl;
    const tokInput = document.getElementById('local-bridge-token');
    if (tokInput && state.bridgeToken) tokInput.value = state.bridgeToken;

    map = L.map('map', { zoomControl: true }).setView([39.46, -0.37], 9);
    drawGuideGroup = L.layerGroup().addTo(map);
    switchBaseLayer('satellite');

    map.on('click', onMapClick);
    map.on('mousemove', function (ev) {
      const hud = document.getElementById('cursor-hud');
      if (!hud) return;
      const lat = ev.latlng.lat, lon = ev.latlng.lng;
      hud.textContent = `Lat ${lat.toFixed(4)}, Lon ${lon.toFixed(4)} | EPSG:${utmEpsgFor(lat, lon)}`;
    });

    // Drag & Drop File Import
    const stage = document.getElementById('map-stage');
    const overlay = document.getElementById('drop-overlay');
    if (stage && overlay) {
      stage.addEventListener('dragover', function (e) { e.preventDefault(); overlay.classList.add('active'); });
      stage.addEventListener('dragleave', function () { overlay.classList.remove('active'); });
      stage.addEventListener('drop', function (e) {
        e.preventDefault();
        overlay.classList.remove('active');
        if (e.dataTransfer && e.dataTransfer.files) handleFileInput(e.dataTransfer.files);
      });
    }

    // Prompt keyboard submit
    const promptBox = document.getElementById('agent-prompt');
    if (promptBox) {
      promptBox.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          executePrompt();
        }
      });
    }

    if (COMPACT_MQ.matches) {
      setPanelCollapsed('layers-panel', 'toggle-left-btn', true);
      setPanelCollapsed('bottom-drawer', 'toggle-bottom-btn', true);
      if (MOBILE_MQ.matches) setPanelCollapsed('copilot-panel', 'toggle-right-btn', true);
    }

    initCatalogUI();
    renderSpectralExplorer();
    handleDeepLinks();
    pingLocalBridge(false);
  }

  function handleDeepLinks() {
    const params = new URLSearchParams(window.location.search);
    const bboxParam = params.get('bbox');
    if (bboxParam) {
      const nums = bboxParam.split(',').map(Number);
      if (nums.length === 4 && nums.every(Number.isFinite)) {
        map.fitBounds([[nums[1], nums[0]], [nums[3], nums[2]]], { padding: [30, 30] });
      }
    }
    const toolParam = params.get('tool');
    if (toolParam) {
      switchRightTab('runner');
      selectCatalogTool(toolParam);
    }
    const missionParam = params.get('mission');
    if (missionParam) {
      setTimeout(function () { runMission(missionParam); }, 350);
    }
  }

  window.EOWB = {
    state: state,
    BROWSER_TOOLS: BROWSER_TOOLS,
    escapeHtml: escapeHtml,
    showToast: showToast,
    appendLog: appendLog,
    appendToolCard: appendToolCard,
    copyText: copyText,
    toggleTheme: toggleTheme,
    switchBaseLayer: switchBaseLayer,
    togglePanel: togglePanel,
    showMobileMap: showMobileMap,
    switchRightTab: switchRightTab,
    switchDrawerTab: switchDrawerTab,
    setMode: setMode,
    selectActiveLayer: selectActiveLayer,
    toggleLayerVisibility: toggleLayerVisibility,
    setLayerOpacity: setLayerOpacity,
    zoomToLayer: zoomToLayer,
    removeLayer: removeLayer,
    clearAllLayers: clearAllLayers,
    fitAllVisibleLayers: fitAllVisibleLayers,
    highlightFeatureOnMap: highlightFeatureOnMap,
    renderInspector: renderInspector,
    exportActiveLayer: exportActiveLayer,
    renderSpectralExplorer: renderSpectralExplorer,
    selectSpectral: selectSpectral,
    updateBandVal: updateBandVal,
    setDrawMode: setDrawMode,
    finishActiveDrawing: finishActiveDrawing,
    cancelActiveDrawing: cancelActiveDrawing,
    dismissQuickBanner: dismissQuickBanner,
    hideDrawNextBar: hideDrawNextBar,
    runDrawNext: runDrawNext,
    triggerFileImport: triggerFileImport,
    handleFileInput: handleFileInput,
    runBrowserTool: runBrowserTool,
    pingLocalBridge: pingLocalBridge,
    invokeLocalBridgeTool: invokeLocalBridgeTool,
    previewLocalRoute: previewLocalRoute,
    bridgeFetch: bridgeFetch,
    getBridgeUrl: getBridgeUrl,
    runMission: runMission,
    runPreset: runPreset,
    runQuickOp: runQuickOp,
    executePrompt: executePrompt,
    filterCatalogTools: filterCatalogTools,
    selectCatalogTool: selectCatalogTool,
    injectActiveBbox: injectActiveBbox,
    injectActiveLayerHandle: injectActiveLayerHandle,
    executeSelectedTool: executeSelectedTool,
    copySelectedMcp: copySelectedMcp,
    copySelectedCli: copySelectedCli,
    getActiveBbox: getActiveBbox,
    loadRasterStack: loadRasterStack,
    setTimeFrame: setTimeFrame,
    stepTimeFrame: stepTimeFrame,
    toggleTimePlay: toggleTimePlay,
    hideTimeBar: hideTimeBar,
    getMap: function () { return map; }
  };

  document.addEventListener('DOMContentLoaded', initMap);
})();
