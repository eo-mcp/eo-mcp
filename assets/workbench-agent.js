/* eo-mcp Spatial Workbench agent, Command Palette (Ctrl+K), Help Center, Share & Tour. */
(function () {
  'use strict';

  const TOUR_KEY = 'eomcp_tour_done';
  let paletteIdx = 0;
  let paletteItems = [];
  let tourStep = 0;

  const TOUR_STEPS = [
    {
      selector: '#layers-panel',
      title: 'Spatial @layer Stack',
      body: 'STAC footprints, active wildfires, drawn AOI boxes, and deterministic PNG rasters stack here under @handles.'
    },
    {
      selector: '.map-toolbar',
      title: 'Draw AOI & Import Data',
      body: 'Use Draw AOI for a 2-click WGS84 bounding box, measure distances, or drag-and-drop GeoJSON, KML, and CSV files onto the map.'
    },
    {
      selector: '.mode-bar',
      title: 'Three Execution Modes',
      body: 'Run live public STAC feeds with zero key in Browser Engine, plug in your LLM key in BYO LLM, or connect eo-mcp serve for all 55 Python tools.'
    },
    {
      selector: '#cmd-palette-btn',
      title: 'Command Palette (Ctrl+K)',
      body: 'Jump instantly to any of the 55 eo-mcp tools, 280 spectral indices, or 1-tap live missions with keyboard navigation.'
    },
    {
      selector: '#help-btn',
      title: 'Help Center & Docs',
      body: 'Press ? anytime for mode guides, CLI bridge instructions, and keyboard shortcuts.'
    }
  ];

  function resolveLlmProvider(key, model) {
    if (key.startsWith('AIza') || /^gemini-/.test(model)) {
      return { name: 'Google AI Studio', endpoint: 'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions' };
    }
    if (key.startsWith('sk-or-') || model.includes('/')) {
      return { name: 'OpenRouter', endpoint: 'https://openrouter.ai/api/v1/chat/completions' };
    }
    return { name: 'OpenAI', endpoint: 'https://api.openai.com/v1/chat/completions' };
  }

  async function buildHybridTools(promptText) {
    const cat = window.EO_MCP_TOOLS_CATALOG;
    const browserDefs = cat ? cat.tools.filter(function (t) { return window.EOWB.BROWSER_TOOLS.has(t.name); }).map(function (t) {
      return { type: 'function', function: { name: t.name, description: t.description, parameters: t.input_schema } };
    }) : [];
    if (!window.EOWB.state.bridgeConnected) return { tools: browserDefs, hybrid: false };
    try {
      const resp = await window.EOWB.bridgeFetch(`${window.EOWB.getBridgeUrl()}/api/route`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ q: promptText, top_k: 12 })
      });
      if (!resp.ok) return { tools: browserDefs, hybrid: false };
      const data = await resp.json();
      const merged = new Map();
      (data.tools || []).forEach(function (t) {
        merged.set(t.name, { type: 'function', function: { name: t.name, description: t.description || '', parameters: t.parameters || { type: 'object', properties: {} } } });
      });
      browserDefs.forEach(function (d) { if (!merged.has(d.function.name)) merged.set(d.function.name, d); });
      return { tools: Array.from(merged.values()), hybrid: true };
    } catch (_e) {
      return { tools: browserDefs, hybrid: false };
    }
  }

  async function executeHybridByoLlm(promptText) {
    const key = (document.getElementById('llm-api-key')?.value || '').trim();
    const model = document.getElementById('llm-model')?.value || 'gpt-4o-mini';
    if (!key) {
      window.EOWB.appendLog('ERROR', 'Enter an OpenAI, Google AI Studio, or OpenRouter API key above (or switch to Browser Engine).');
      return;
    }
    const provider = resolveLlmProvider(key, model);
    const bundle = await buildHybridTools(promptText);
    const messages = [
      { role: 'system', content: `You are eo-mcp Earth Observation Copilot with ${bundle.tools.length} tools (${bundle.hybrid ? 'hybrid browser + local Python bridge' : '7 live browser tools'}). Always cite real returned values and never fabricate satellite pixels.` },
      { role: 'user', content: promptText }
    ];
    window.EOWB.appendLog('THOUGHT', `Calling ${model} (${provider.name}) with ${bundle.tools.length} tools...`);

    for (let step = 0; step < 5; step++) {
      const resp = await fetch(provider.endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
        body: JSON.stringify({ model: model, messages: messages, tools: bundle.tools, tool_choice: 'auto' })
      });
      if (!resp.ok) {
        window.EOWB.appendLog('ERROR', `LLM HTTP ${resp.status}`);
        return;
      }
      const data = await resp.json();
      const msg = data.choices && data.choices[0] && data.choices[0].message;
      if (!msg) return;
      messages.push(msg);

      if (msg.tool_calls && msg.tool_calls.length) {
        for (let i = 0; i < msg.tool_calls.length; i++) {
          const tc = msg.tool_calls[i];
          const fn = tc.function.name;
          let args = {};
          try { args = JSON.parse(tc.function.arguments || '{}'); } catch (_e) {}
          const t0 = performance.now();
          let out, ok = true, tag = 'Browser';
          try {
            if (window.EOWB.BROWSER_TOOLS.has(fn)) {
              out = await window.EOWB.runBrowserTool(fn, args);
            } else if (window.EOWB.state.bridgeConnected) {
              tag = 'Python Bridge';
              out = await window.EOWB.invokeLocalBridgeTool(fn, args, { quiet: true });
            } else {
              ok = false; tag = 'Offline';
              out = { error: `Tool "${fn}" requires eo-mcp serve.` };
            }
          } catch (err) {
            ok = false; tag = 'Error'; out = { error: err.message };
          }
          window.EOWB.appendToolCard({
            tool: fn, args: args, ok: ok, ms: performance.now() - t0,
            tags: [tag], resultPreview: JSON.stringify(out).slice(0, 320)
          });
          messages.push({ role: 'tool', tool_call_id: tc.id, name: fn, content: JSON.stringify(out).slice(0, 4000) });
        }
        continue;
      }
      if (msg.content) window.EOWB.appendLog('SUCCESS', msg.content);
      return;
    }
  }

  /* Command Palette */
  function openCommandPalette() {
    const dlg = document.getElementById('command-palette-dialog');
    if (!dlg) return;
    if (!dlg.open) dlg.showModal();
    const input = document.getElementById('palette-search');
    if (input) { input.value = ''; input.focus(); }
    filterPalette();
  }

  function closeCommandPalette() {
    const dlg = document.getElementById('command-palette-dialog');
    if (dlg && dlg.open) dlg.close();
  }

  function filterPalette() {
    const list = document.getElementById('palette-results');
    if (!list) return;
    const q = (document.getElementById('palette-search')?.value || '').trim().toLowerCase();
    const items = [];

    const missions = [
      { kind: 'mission', id: 'valencia-stac', title: 'Mission: Sentinel-2 Scene Hunt (Valencia)', desc: 'Live AWS Earth Search STAC query', badge: 'Live' },
      { kind: 'mission', id: 'eonet-wildfires', title: 'Mission: NASA Active Wildfires (EONET)', desc: 'Global live wildfire events', badge: 'Live' },
      { kind: 'mission', id: 'alps-dem', title: 'Mission: Mont Blanc DEM Transect', desc: 'Open-Meteo elevation profile SVG', badge: 'Live' }
    ];
    missions.forEach(function (m) {
      if (!q || m.title.toLowerCase().includes(q) || m.desc.toLowerCase().includes(q)) items.push(m);
    });

    const cat = window.EO_MCP_TOOLS_CATALOG;
    if (cat && Array.isArray(cat.tools)) {
      cat.tools.forEach(function (t) {
        if (!q || t.name.toLowerCase().includes(q) || t.description.toLowerCase().includes(q) || t.category.toLowerCase().includes(q)) {
          items.push({ kind: 'tool', id: t.name, title: t.name, desc: t.description, badge: t.runtime === 'browser' ? 'Browser' : t.category });
        }
      });
    }

    const spec = window.EO_MCP_SPECTRAL_INDICES;
    if (spec && Array.isArray(spec.indices)) {
      spec.indices.forEach(function (s) {
        if (q && (s.short_name.toLowerCase().includes(q) || s.long_name.toLowerCase().includes(q))) {
          items.push({ kind: 'spectral', id: s.short_name, title: `Index: ${s.short_name}`, desc: `${s.long_name} | ${s.formula}`, badge: s.domain });
        }
      });
    }

    paletteItems = items.slice(0, 40);
    if (paletteIdx >= paletteItems.length) paletteIdx = 0;

    list.innerHTML = paletteItems.map(function (it, i) {
      return `<div class="palette-row ${i === paletteIdx ? 'active' : ''}" onclick="EOAgent.activatePaletteItem(${i})">
        <div class="palette-row-main">
          <div class="palette-row-title">${window.EOWB.escapeHtml(it.title)}</div>
          <div class="palette-row-desc">${window.EOWB.escapeHtml(it.desc)}</div>
        </div>
        <span class="badge-pill">${window.EOWB.escapeHtml(it.badge)}</span>
      </div>`;
    }).join('') || '<div style="padding:12px;color:var(--text-muted);font-size:0.76rem;">No matches found.</div>';
  }

  function activatePaletteItem(index) {
    const it = paletteItems[index];
    if (!it) return;
    closeCommandPalette();
    if (it.kind === 'mission') {
      window.EOWB.runMission(it.id);
    } else if (it.kind === 'tool') {
      window.EOWB.switchRightTab('runner');
      window.EOWB.selectCatalogTool(it.id);
      const panel = document.getElementById('copilot-panel');
      if (panel && panel.classList.contains('collapsed')) {
        window.EOWB.togglePanel('copilot-panel', document.getElementById('toggle-right-btn'));
      }
    } else if (it.kind === 'spectral') {
      window.EOWB.switchDrawerTab('pane-spectral');
      window.EOWB.selectSpectral(it.id);
      const drawer = document.getElementById('bottom-drawer');
      if (drawer && drawer.classList.contains('collapsed')) {
        window.EOWB.togglePanel('bottom-drawer', document.getElementById('toggle-bottom-btn'));
      }
    }
  }

  /* Help Center */
  function openHelpDialog() {
    const dlg = document.getElementById('help-dialog');
    if (dlg && !dlg.open) dlg.showModal();
  }

  function closeHelpDialog() {
    const dlg = document.getElementById('help-dialog');
    if (dlg && dlg.open) dlg.close();
  }

  function switchHelpTab(paneId, btn) {
    document.querySelectorAll('.help-tab-btn').forEach(function (b) { b.classList.remove('active'); });
    document.querySelectorAll('.help-pane').forEach(function (p) { p.classList.remove('active'); });
    if (btn) btn.classList.add('active');
    document.getElementById(paneId)?.classList.add('active');
  }

  /* Share Dialog */
  function openShareDialog() {
    const dlg = document.getElementById('share-dialog');
    if (!dlg) return;
    const sel = document.getElementById('share-mission-select');
    if (sel && window.EOWB.state.activeShareMission) sel.value = window.EOWB.state.activeShareMission;
    refreshShareUrl();
    if (!dlg.open) dlg.showModal();
  }

  function closeShareDialog() {
    const dlg = document.getElementById('share-dialog');
    if (dlg && dlg.open) dlg.close();
  }

  function refreshShareUrl() {
    const base = window.location.origin + window.location.pathname;
    const params = new URLSearchParams();
    const m = document.getElementById('share-mission-select')?.value;
    if (m) params.set('mission', m);
    if (document.getElementById('share-include-bbox')?.checked) {
      params.set('bbox', window.EOWB.getActiveBbox().join(','));
    }
    const input = document.getElementById('share-url-input');
    if (input) input.value = params.toString() ? `${base}?${params.toString()}` : base;
  }

  /* Welcome Tour */
  function clearTourHighlight() {
    document.querySelectorAll('.tour-highlight').forEach(function (el) { el.classList.remove('tour-highlight'); });
  }

  function showTourStep(idx) {
    clearTourHighlight();
    const card = document.getElementById('welcome-tour-card');
    if (!card || idx < 0 || idx >= TOUR_STEPS.length) return;
    tourStep = idx;
    const step = TOUR_STEPS[idx];
    document.getElementById('tour-step-counter').textContent = `Step ${idx + 1} of ${TOUR_STEPS.length}`;
    document.getElementById('tour-step-title').textContent = step.title;
    document.getElementById('tour-step-body').textContent = step.body;
    document.getElementById('tour-prev-btn').disabled = idx === 0;
    document.getElementById('tour-next-btn').textContent = idx === TOUR_STEPS.length - 1 ? 'Done' : 'Next';

    const target = document.querySelector(step.selector);
    if (target) {
      target.classList.add('tour-highlight');
      const r = target.getBoundingClientRect();
      const top = Math.min(window.innerHeight - 190, Math.max(60, r.bottom + 10));
      const left = Math.min(window.innerWidth - 340, Math.max(12, r.left));
      card.style.top = `${top}px`;
      card.style.left = `${left}px`;
    } else {
      card.style.top = '80px';
      card.style.left = '20px';
    }
    card.classList.add('visible');
  }

  function dismissTour(markDone) {
    clearTourHighlight();
    document.getElementById('welcome-tour-card')?.classList.remove('visible');
    if (markDone) localStorage.setItem(TOUR_KEY, '1');
  }

  function nextTourStep() {
    if (tourStep >= TOUR_STEPS.length - 1) dismissTour(true);
    else showTourStep(tourStep + 1);
  }

  function prevTourStep() {
    if (tourStep > 0) showTourStep(tourStep - 1);
  }

  function replayWelcomeTour() {
    closeHelpDialog();
    showTourStep(0);
  }

  /* Global Keyboard Shortcuts */
  document.addEventListener('keydown', function (e) {
    const tag = (e.target && e.target.tagName) || '';
    const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';

    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      openCommandPalette();
      return;
    }
    if (e.key === '?' && !inInput) {
      e.preventDefault();
      openHelpDialog();
      return;
    }
    if (e.key === 'Escape') {
      closeCommandPalette();
      closeHelpDialog();
      closeShareDialog();
      dismissTour(false);
      if (window.EOWB && window.EOWB.cancelActiveDrawing) window.EOWB.cancelActiveDrawing();
      return;
    }

    const dlg = document.getElementById('command-palette-dialog');
    if (dlg && dlg.open) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        paletteIdx = Math.min(paletteItems.length - 1, paletteIdx + 1);
        filterPalette();
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        paletteIdx = Math.max(0, paletteIdx - 1);
        filterPalette();
      } else if (e.key === 'Enter' && paletteItems.length) {
        e.preventDefault();
        activatePaletteItem(paletteIdx);
      }
    }
  });

  document.addEventListener('DOMContentLoaded', function () {
    const params = new URLSearchParams(window.location.search);
    if (!params.get('mission') && !localStorage.getItem(TOUR_KEY) && window.innerWidth > 900) {
      setTimeout(function () { showTourStep(0); }, 700);
    }
  });

  window.EOAgent = {
    executeHybridByoLlm: executeHybridByoLlm,
    openCommandPalette: openCommandPalette,
    closeCommandPalette: closeCommandPalette,
    filterPalette: filterPalette,
    activatePaletteItem: activatePaletteItem,
    openHelpDialog: openHelpDialog,
    closeHelpDialog: closeHelpDialog,
    switchHelpTab: switchHelpTab,
    openShareDialog: openShareDialog,
    closeShareDialog: closeShareDialog,
    refreshShareUrl: refreshShareUrl,
    dismissTour: dismissTour,
    nextTourStep: nextTourStep,
    prevTourStep: prevTourStep,
    replayWelcomeTour: replayWelcomeTour
  };
})();
