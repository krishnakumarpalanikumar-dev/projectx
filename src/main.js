// ============================================
// TradeVision AI — Obsidian Terminal Shell
// ============================================

import { initToasts, showToast } from './utils/toast.js';
import { api } from './utils/api.js';
import { storage, STORAGE_KEYS } from './utils/storage.js';
import { ASSETS, escapeHtml } from './utils/assets.js';
import { icon } from './utils/icons.js';

export const WORKSPACES = [
  { id: 'terminal', label: 'Trading Terminal', iconName: 'terminal', hint: 'Live Chart, Vision & Execution' },
  { id: 'scanner', label: 'Signal Scanner', iconName: 'radar', hint: 'Multi-Asset LightGBM Screener' },
  { id: 'strategy-lab', label: 'Strategy Lab', iconName: 'flask', hint: 'Backtester, Chart Log & Retrain' },
  { id: 'shadow-tracker', label: 'Shadow Tracker', iconName: 'activity', hint: 'Forward M15 Paper-Trade Ledger' },
  { id: 'journal', label: 'Risk & Journal', iconName: 'shield', hint: 'Daily Drawdown Guard & Trade Log' },
];

export const appState = {
  workspace: 'terminal',
  activePair: 'EURUSD',
  activeTimeframe: '1h',
  railCollapsed: false,
  health: { connected: false, metrics: null },
  cleanup: null,
};

let cmdOpen = false;
let cmdSelectedIndex = 0;
let cmdFilteredItems = [];

function migrateLegacyStorage() {
  try {
    const oldData = localStorage.getItem('tv_trades');
    const newData = localStorage.getItem(STORAGE_KEYS.TRADE_JOURNAL);
    if (oldData && !newData) {
      localStorage.setItem(STORAGE_KEYS.TRADE_JOURNAL, oldData);
    }
  } catch {
    // ignore storage migration errors
  }
}

export function getRiskSettings() {
  const saved = storage.get(STORAGE_KEYS.RISK_SETTINGS);
  return {
    balance: Number(saved?.balance) > 0 ? Number(saved.balance) : 10000,
    riskPct: Number(saved?.riskPct) > 0 ? Number(saved.riskPct) : 1.0,
    maxDailyLossPct: Number(saved?.maxDailyLossPct) > 0 ? Number(saved.maxDailyLossPct) : 5.0,
  };
}

export function saveRiskSettings(partial) {
  const next = { ...getRiskSettings(), ...partial };
  storage.set(STORAGE_KEYS.RISK_SETTINGS, next);
  refreshDailyLossGuard();
  return next;
}

export function computeDailyGuardStats() {
  const settings = getRiskSettings();
  const journal = storage.get(STORAGE_KEYS.TRADE_JOURNAL) || [];
  const todayStr = new Date().toISOString().slice(0, 10);

  let todayPnl = 0;
  for (const t of journal) {
    const dateKey = (t.date || t.timestamp || '').slice(0, 10);
    if (dateKey === todayStr && (t.status === 'win' || t.status === 'loss' || t.status === 'breakeven' || t.pnl != null)) {
      todayPnl += Number(t.pnl || 0);
    }
  }

  const maxDailyLossUsd = settings.balance * (settings.maxDailyLossPct / 100);
  const drawdownUsd = todayPnl < 0 ? Math.abs(todayPnl) : 0;
  const drawdownPctOfBalance = settings.balance > 0 ? (drawdownUsd / settings.balance) * 100 : 0;
  const utilizationPct = maxDailyLossUsd > 0 ? Math.min(100, (drawdownUsd / maxDailyLossUsd) * 100) : 0;

  let level = 'safe';
  if (utilizationPct >= 100) level = 'tripped';
  else if (utilizationPct >= 65) level = 'warning';

  return {
    settings,
    todayPnl,
    drawdownUsd,
    drawdownPctOfBalance,
    maxDailyLossUsd,
    utilizationPct,
    level,
  };
}

export function refreshDailyLossGuard() {
  const badge = document.getElementById('daily-guard-badge');
  if (!badge) return;
  const stats = computeDailyGuardStats();
  badge.className = `guard-badge ${stats.level}`;
  const sign = stats.todayPnl > 0 ? '+' : stats.todayPnl < 0 ? '-' : '';
  const absPnl = Math.abs(stats.todayPnl).toFixed(0);
  const label = stats.level === 'tripped'
    ? `Guard Tripped (${sign}$${absPnl})`
    : stats.level === 'warning'
    ? `Guard Warn (${sign}$${absPnl})`
    : `Loss Guard: Safe (${sign}$${absPnl})`;

  badge.innerHTML = `${icon('shield', 13)}<span class="guard-badge-label mono">${label}</span>`;
  badge.title = `Today P&L: ${sign}$${absPnl} | Max Daily Loss Limit: -$${stats.maxDailyLossUsd.toFixed(0)} (${stats.settings.maxDailyLossPct}%)`;
}

window.refreshDailyLossGuard = refreshDailyLossGuard;

function renderShellDOM() {
  const app = document.getElementById('app');
  app.innerHTML = `
    <header class="top-bar">
      <div class="top-bar-left">
        <button class="rail-toggle-btn" id="rail-toggle-btn" title="Toggle Navigation Rail">
          ${icon('sidebar', 16)}
        </button>
        <div class="brand-mark">
          <div class="brand-emblem">${icon('hexLogo', 16)}</div>
          <span>TradeVision <span class="brand-ai">AI</span></span>
        </div>
        <div class="engine-pill">
          <span class="engine-pill-dot"></span>
          <span>LightGBM &bull; yfinance</span>
        </div>
      </div>

      <div class="top-bar-center">
        <button class="cmd-trigger" id="cmd-trigger" type="button">
          <span class="cmd-trigger-left">
            ${icon('search', 14)}
            <span>Search pairs, stocks, or commands...</span>
          </span>
          <kbd class="kbd-shortcut">Ctrl+K</kbd>
        </button>
      </div>

      <div class="top-bar-right">
        <button class="guard-badge safe" id="daily-guard-badge" type="button" title="Daily Loss Guard">
          ${icon('shield', 13)}
          <span class="guard-badge-label mono">Loss Guard: Safe</span>
        </button>
        <div class="health-badge" id="backend-health-badge" title="Checking FastAPI backend...">
          <span class="health-dot"></span>
          <span id="backend-health-text">Connecting...</span>
        </div>
      </div>
    </header>

    <div class="shell-body">
      <aside class="left-rail" id="left-rail">
        <div>
          <div class="rail-section-label">Workspaces</div>
          <nav class="rail-nav" id="rail-nav">
            ${WORKSPACES.map(ws => `
              <button class="rail-item ${ws.id === appState.workspace ? 'active' : ''}"
                      data-workspace="${ws.id}"
                      title="${ws.label}">
                ${icon(ws.iconName, 17)}
                <span class="rail-label">${ws.label}</span>
              </button>
            `).join('')}
          </nav>
        </div>

        <div class="rail-footer">
          <div class="rail-meta-card" id="rail-model-meta">
            <div style="font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:6px;">
              ${icon('activity', 13)} <span>LightGBM Engine</span>
            </div>
            <div class="rail-meta-row">
              <span class="text-muted">Val AUC</span>
              <span class="mono" id="rail-auc-val">--</span>
            </div>
            <div class="rail-meta-row">
              <span class="text-muted">Val Acc</span>
              <span class="mono" id="rail-acc-val">--</span>
            </div>
          </div>
        </div>
      </aside>

      <main class="workspace-root" id="workspace-root"></main>
    </div>

    <!-- Ctrl+K Command Palette -->
    <div class="cmd-backdrop" id="cmd-backdrop" role="dialog" aria-modal="true" aria-label="Command Palette">
      <div class="cmd-modal">
        <div class="cmd-input-row">
          ${icon('search', 16)}
          <input type="text" class="cmd-input" id="cmd-input" placeholder="Type a symbol (EURUSD, AAPL, BTCUSDT) or workspace..." autocomplete="off" />
          <kbd class="kbd-shortcut">ESC</kbd>
        </div>
        <div class="cmd-results" id="cmd-results"></div>
        <div class="cmd-footer">
          <span>Use &uarr;&darr; to navigate, Enter to select</span>
          <span class="mono">TradeVision Terminal</span>
        </div>
      </div>
    </div>
  `;
}

export async function navigateTo(workspaceId, opts = {}) {
  const valid = WORKSPACES.some(w => w.id === workspaceId);
  const target = valid ? workspaceId : 'terminal';

  if (typeof appState.cleanup === 'function') {
    try {
      appState.cleanup();
    } catch (err) {
      console.warn('Workspace cleanup warning:', err);
    }
    appState.cleanup = null;
  }

  appState.workspace = target;
  if (opts.pair) appState.activePair = opts.pair;
  if (opts.timeframe) appState.activeTimeframe = opts.timeframe;

  document.querySelectorAll('.rail-item[data-workspace]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.workspace === target);
  });

  const leftRail = document.getElementById('left-rail');
  if (leftRail) leftRail.classList.remove('mobile-open');

  const root = document.getElementById('workspace-root');
  if (!root) return;

  root.innerHTML = `
    <div style="flex:1;display:flex;align-items:center;justify-content:center;gap:10px;color:var(--text-secondary);">
      <span class="spinner"></span>
      <span>Loading workspace...</span>
    </div>
  `;

  try {
    if (target === 'terminal') {
      const { renderTerminal } = await import('./pages/terminal.js');
      appState.cleanup = await renderTerminal(root, opts);
    } else if (target === 'scanner') {
      const { renderScanner } = await import('./pages/scanner.js');
      appState.cleanup = await renderScanner(root, opts);
    } else if (target === 'strategy-lab') {
      const { renderStrategyLab } = await import('./pages/strategyLab.js');
      appState.cleanup = await renderStrategyLab(root, opts);
    } else if (target === 'shadow-tracker') {
      const { renderShadowTracker } = await import('./pages/shadowTracker.js');
      appState.cleanup = await renderShadowTracker(root, opts);
    } else if (target === 'journal') {
      const { renderJournal } = await import('./pages/journal.js');
      appState.cleanup = await renderJournal(root, opts);
    }
  } catch (err) {
    console.error('Failed to mount workspace:', err);
    root.innerHTML = `
      <div style="padding:24px;color:var(--bearish);">
        Failed to load workspace "${escapeHtml(target)}": ${escapeHtml(err.message)}
      </div>
    `;
  }
}

window.navigateToWorkspace = navigateTo;
window.openSymbolInTerminal = (pair, timeframe = null) => {
  navigateTo('terminal', { pair, timeframe: timeframe || appState.activeTimeframe, runAnalyze: true });
};

async function refreshBackendHealth() {
  const badge = document.getElementById('backend-health-badge');
  const text = document.getElementById('backend-health-text');
  const aucEl = document.getElementById('rail-auc-val');
  const accEl = document.getElementById('rail-acc-val');
  if (!badge || !text) return;

  try {
    const res = await api.get('/health');
    const healthy = res && res.status === 'healthy';
    appState.health = { connected: healthy, metrics: res?.model_metrics || null };

    if (healthy) {
      badge.className = 'health-badge connected';
      text.textContent = res.services?.model_loaded ? 'Connected' : 'API Ready';
      const m = res.model_metrics || {};
      if (aucEl && m.val_roc_auc != null) aucEl.textContent = Number(m.val_roc_auc).toFixed(3);
      if (accEl && m.val_accuracy != null) accEl.textContent = `${(Number(m.val_accuracy) * 100).toFixed(1)}%`;
      badge.title = `yfinance + LightGBM | Samples: ${m.sample_count ?? '--'} | AUC: ${m.val_roc_auc ?? '--'}`;
    } else {
      badge.className = 'health-badge offline';
      text.textContent = 'Offline';
    }
  } catch {
    appState.health = { connected: false, metrics: null };
    badge.className = 'health-badge offline';
    text.textContent = 'Offline';
  }
}

window.refreshBackendHealth = refreshBackendHealth;

// ── Ctrl+K Command Palette ──────────────────
function getPaletteCatalog() {
  const symbolItems = ASSETS.map(a => ({
    group: 'Symbols & Charts',
    id: `sym:${a.key}`,
    label: `${a.symbol} — ${a.name}`,
    tag: a.category.toUpperCase(),
    action: () => navigateTo('terminal', { pair: a.key, runAnalyze: true }),
  }));

  const workspaceItems = WORKSPACES.map(w => ({
    group: 'Workspaces',
    id: `ws:${w.id}`,
    label: w.label,
    tag: w.hint,
    action: () => navigateTo(w.id),
  }));

  const commandItems = [
    {
      group: 'Quick Commands',
      id: 'cmd:scan',
      label: 'Scan All 12 Symbols Live',
      tag: 'SCANNER',
      action: () => navigateTo('scanner', { autoScan: true }),
    },
    {
      group: 'Quick Commands',
      id: 'cmd:backtest',
      label: 'Open Backtester & Equity Curve',
      tag: 'STRATEGY LAB',
      action: () => navigateTo('strategy-lab', { tab: 'backtest' }),
    },
    {
      group: 'Quick Commands',
      id: 'cmd:uploads',
      label: 'Open Chart Upload & LightGBM Training Log',
      tag: 'RETRAIN',
      action: () => navigateTo('strategy-lab', { tab: 'uploads' }),
    },
    {
      group: 'Quick Commands',
      id: 'cmd:shadow',
      label: 'Open Shadow Tracker Research Ledger',
      tag: 'SHADOW',
      action: () => navigateTo('shadow-tracker'),
    },
    {
      group: 'Quick Commands',
      id: 'cmd:vision',
      label: 'Open Screenshot Vision Dropzone',
      tag: 'TERMINAL',
      action: () => navigateTo('terminal', { mode: 'vision' }),
    },
  ];

  return [...symbolItems, ...workspaceItems, ...commandItems];
}

function renderPaletteResults(query = '') {
  const resultsEl = document.getElementById('cmd-results');
  if (!resultsEl) return;

  const q = query.trim().toLowerCase();
  const catalog = getPaletteCatalog();
  cmdFilteredItems = q
    ? catalog.filter(item =>
        item.label.toLowerCase().includes(q) ||
        item.tag.toLowerCase().includes(q) ||
        item.group.toLowerCase().includes(q)
      )
    : catalog;

  if (cmdSelectedIndex >= cmdFilteredItems.length) cmdSelectedIndex = 0;

  if (!cmdFilteredItems.length) {
    resultsEl.innerHTML = `<div style="padding:20px;text-align:center;color:var(--text-muted);">No matching symbols or commands for "${escapeHtml(query)}".</div>`;
    return;
  }

  let html = '';
  let lastGroup = '';
  cmdFilteredItems.forEach((item, idx) => {
    if (item.group !== lastGroup) {
      html += `<div class="cmd-group-title">${escapeHtml(item.group)}</div>`;
      lastGroup = item.group;
    }
    html += `
      <button type="button" class="cmd-option ${idx === cmdSelectedIndex ? 'selected' : ''}" data-cmd-idx="${idx}">
        <span class="cmd-option-left">${escapeHtml(item.label)}</span>
        <span class="cmd-option-tag">${escapeHtml(item.tag)}</span>
      </button>
    `;
  });

  resultsEl.innerHTML = html;

  resultsEl.querySelectorAll('.cmd-option').forEach(btn => {
    btn.addEventListener('click', () => {
      const idx = Number(btn.dataset.cmdIdx);
      executePaletteItem(idx);
    });
  });
}

function executePaletteItem(idx) {
  const item = cmdFilteredItems[idx];
  if (!item) return;
  closeCommandPalette();
  item.action();
}

function openCommandPalette() {
  const backdrop = document.getElementById('cmd-backdrop');
  const input = document.getElementById('cmd-input');
  if (!backdrop || !input) return;
  cmdOpen = true;
  cmdSelectedIndex = 0;
  backdrop.classList.add('open');
  input.value = '';
  renderPaletteResults('');
  setTimeout(() => input.focus(), 10);
}

function closeCommandPalette() {
  const backdrop = document.getElementById('cmd-backdrop');
  if (!backdrop) return;
  cmdOpen = false;
  backdrop.classList.remove('open');
}

function bindShellEvents() {
  document.getElementById('rail-nav')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.rail-item[data-workspace]');
    if (!btn) return;
    navigateTo(btn.dataset.workspace);
  });

  document.getElementById('rail-toggle-btn')?.addEventListener('click', () => {
    const rail = document.getElementById('left-rail');
    if (!rail) return;
    if (window.innerWidth <= 900) {
      rail.classList.toggle('mobile-open');
    } else {
      appState.railCollapsed = !appState.railCollapsed;
      rail.classList.toggle('collapsed', appState.railCollapsed);
      window.dispatchEvent(new Event('resize'));
    }
  });

  document.getElementById('daily-guard-badge')?.addEventListener('click', () => {
    navigateTo('journal');
  });

  document.getElementById('cmd-trigger')?.addEventListener('click', openCommandPalette);

  const backdrop = document.getElementById('cmd-backdrop');
  backdrop?.addEventListener('click', (e) => {
    if (e.target === backdrop) closeCommandPalette();
  });

  const cmdInput = document.getElementById('cmd-input');
  cmdInput?.addEventListener('input', (e) => {
    cmdSelectedIndex = 0;
    renderPaletteResults(e.target.value);
  });

  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (cmdOpen) closeCommandPalette();
      else openCommandPalette();
      return;
    }

    if (!cmdOpen) return;

    if (e.key === 'Escape') {
      e.preventDefault();
      closeCommandPalette();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (cmdFilteredItems.length) {
        cmdSelectedIndex = (cmdSelectedIndex + 1) % cmdFilteredItems.length;
        renderPaletteResults(cmdInput?.value || '');
        document.querySelector(`.cmd-option[data-cmd-idx="${cmdSelectedIndex}"]`)?.scrollIntoView({ block: 'nearest' });
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (cmdFilteredItems.length) {
        cmdSelectedIndex = (cmdSelectedIndex - 1 + cmdFilteredItems.length) % cmdFilteredItems.length;
        renderPaletteResults(cmdInput?.value || '');
        document.querySelector(`.cmd-option[data-cmd-idx="${cmdSelectedIndex}"]`)?.scrollIntoView({ block: 'nearest' });
      }
    } else if (e.key === 'Enter') {
      e.preventDefault();
      executePaletteItem(cmdSelectedIndex);
    }
  });
}

function setBootProgress(pct, label) {
  const bar = document.getElementById('tv-boot-bar');
  const statusEl = document.getElementById('tv-boot-status');
  const pctEl = document.getElementById('tv-boot-pct');
  const clamped = Math.max(0, Math.min(100, Math.round(Number(pct) || 0)));
  if (bar) bar.style.width = `${clamped}%`;
  if (statusEl && label) statusEl.textContent = label;
  if (pctEl) pctEl.textContent = `${clamped}%`;
}

let bootDismissed = false;
function dismissBootLoader() {
  if (bootDismissed) return;
  bootDismissed = true;
  setBootProgress(100, 'TERMINAL READY');
  const loader = document.getElementById('tv-boot-loader');
  if (!loader) return;
  setTimeout(() => {
    loader.classList.add('tv-boot-exit');
    setTimeout(() => loader.remove(), 650);
  }, 120);
}

async function initApp() {
  const bootStart = performance.now();
  const minShowcaseMs = 1700;
  const hardFallbackTimer = setTimeout(() => {
    dismissBootLoader();
  }, 3500);

  setBootProgress(28, 'INITIALIZING OBSIDIAN CANVAS');
  migrateLegacyStorage();
  initToasts();
  renderShellDOM();
  bindShellEvents();
  refreshDailyLossGuard();

  await new Promise(r => setTimeout(r, 320));
  setBootProgress(64, 'CONNECTING MT5 & YFINANCE FEED');
  const healthPromise = refreshBackendHealth();
  await Promise.race([healthPromise, new Promise(r => setTimeout(r, 700))]);
  setInterval(refreshBackendHealth, 25000);

  setBootProgress(86, 'INITIALIZING LIGHTGBM ENGINE');
  await Promise.race([navigateTo('terminal'), new Promise(r => setTimeout(r, 700))]);

  const elapsed = performance.now() - bootStart;
  const remaining = Math.max(0, minShowcaseMs - elapsed);
  if (remaining > 0) {
    await new Promise(r => setTimeout(r, remaining));
  }

  clearTimeout(hardFallbackTimer);
  dismissBootLoader();
}

document.addEventListener('DOMContentLoaded', initApp);
window.showToast = showToast;
