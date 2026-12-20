// ============================================
// Workspace 2: Signal Scanner
// Multi-Asset Live LightGBM Screener (12 Symbols)
// ============================================

import { api } from '../utils/api.js';
import {
  ASSETS,
  getAssetMeta,
  formatPrice,
  getSignalBadgeClass,
  formatDataAge,
  escapeHtml,
} from '../utils/assets.js';
import { icon } from '../utils/icons.js';

let cachedScanResults = {};
let lastScanTime = null;
let lastIstSession = null;

function getClientIstSession() {
  const now = new Date();
  const utcMins = now.getUTCHours() * 60 + now.getUTCMinutes();
  if (utcMins >= 780 && utcMins < 1020) {
    return { session: 'LONDON_NY_OVERLAP', label: 'Peak Liquidity (6:30\u201310:30 PM IST)', min_prob: 38.0 };
  }
  if ((utcMins >= 450 && utcMins < 780) || (utcMins >= 1020 && utcMins < 1080)) {
    return { session: 'ACTIVE_SESSION', label: 'Active Session (IST)', min_prob: 38.0 };
  }
  if (utcMins >= 1080 || utcMins < 30) {
    return { session: 'THIN_OVERNIGHT', label: 'Low-Liquidity Overnight (11:30 PM\u20136:00 AM IST)', min_prob: 44.0 };
  }
  return { session: 'ASIAN_SESSION', label: 'Asian Session (6:00 AM\u20131:00 PM IST)', min_prob: 40.0 };
}

export async function renderScanner(container, opts = {}) {
  let disposed = false;
  let activeCategory = 'all';
  let activeTimeframe = '1h';
  let scanning = false;
  if (!lastIstSession) lastIstSession = getClientIstSession();

  container.innerHTML = `
    <div class="workspace-scroll">
      <div class="workspace-header">
        <div>
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <h1 class="workspace-title">Signal Scanner</h1>
            <span class="status-pill ${lastIstSession.session === 'LONDON_NY_OVERLAP' ? 'win' : lastIstSession.session === 'THIN_OVERNIGHT' ? 'pending' : 'info'}" id="scanner-ist-badge">
              ${escapeHtml(lastIstSession.label)}
            </span>
          </div>
          <div class="workspace-subtitle" id="scanner-subtitle">
            Batch-screen all 12 Forex, Gold, Crypto &amp; Equity tickers through LightGBM + MT5 / yfinance confluence.
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <select class="obs-select mono" id="scanner-tf-select" style="width:92px;">
            <option value="5m">5m</option>
            <option value="15m">15m</option>
            <option value="1h" selected>1h</option>
            <option value="4h">4h</option>
            <option value="1d">1d</option>
          </select>
          <button class="btn btn-primary" id="scanner-run-btn">
            ${icon('radar', 15)} <span>Scan All Live</span>
          </button>
        </div>
      </div>

      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
        <div class="pill-tabs" id="scanner-cat-tabs">
          <button class="pill-tab active" data-cat="all">All Assets (${ASSETS.length})</button>
          <button class="pill-tab" data-cat="fx">Forex &amp; Gold (${ASSETS.filter(a => a.category === 'fx').length})</button>
          <button class="pill-tab" data-cat="crypto">Crypto (${ASSETS.filter(a => a.category === 'crypto').length})</button>
          <button class="pill-tab" data-cat="stocks">Stocks (${ASSETS.filter(a => a.category === 'stocks').length})</button>
        </div>
        <div class="mono text-muted" style="font-size:11.5px;" id="scanner-progress-text">
          ${lastScanTime ? `Last scan: ${lastScanTime}` : 'Click "Scan All Live" to evaluate setups'}
        </div>
      </div>

      <div class="scanner-grid" id="scanner-grid"></div>
    </div>
  `;

  function getFilteredAssets() {
    if (activeCategory === 'all') return ASSETS;
    return ASSETS.filter(a => a.category === activeCategory);
  }

  function renderCards() {
    const grid = document.getElementById('scanner-grid');
    if (!grid) return;

    const list = getFilteredAssets();
    // Sort actionable BUY/SELL signals first, then highest ML win probability
    const ordered = [...list].sort((a, b) => {
      const ra = cachedScanResults[a.key];
      const rb = cachedScanResults[b.key];
      const score = (r) => {
        if (!r || !r.success) return -1;
        const base = r.signal === 'STRONG BUY' || r.signal === 'STRONG SELL' ? 200
          : r.signal !== 'HOLD' ? 100 : 0;
        return base + Number(r.ml_win_probability || 0);
      };
      return score(rb) - score(ra);
    });

    grid.innerHTML = ordered.map(asset => {
      const r = cachedScanResults[asset.key];
      if (!r) {
        return `
          <article class="scanner-card">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;">
              <div>
                <div style="font-size:14px;font-weight:700;">${escapeHtml(asset.symbol)}</div>
                <div style="font-size:11px;color:var(--text-muted);">${escapeHtml(asset.name)} &bull; ${asset.category.toUpperCase()}</div>
              </div>
              <span class="status-pill">Not Scanned</span>
            </div>
            <div style="font-size:12px;color:var(--text-secondary);padding:12px 0;">
              Awaiting live LightGBM + indicator evaluation.
            </div>
            <div style="display:flex;justify-content:flex-end;">
              <button class="btn btn-outline btn-sm scanner-open-btn" data-pair="${asset.key}">
                <span>Open in Terminal &rarr;</span>
              </button>
            </div>
          </article>
        `;
      }

      if (!r.success) {
        return `
          <article class="scanner-card" style="border-color:rgba(244,63,94,0.3);">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;">
              <div>
                <div style="font-size:14px;font-weight:700;">${escapeHtml(asset.symbol)}</div>
                <div style="font-size:11px;color:var(--text-muted);">${escapeHtml(asset.name)}</div>
              </div>
              <span class="status-pill loss">Error</span>
            </div>
            <div style="font-size:12px;color:var(--bearish);">${escapeHtml(r.error || 'Request failed')}</div>
            <div style="display:flex;justify-content:flex-end;">
              <button class="btn btn-outline btn-sm scanner-open-btn" data-pair="${asset.key}">Open in Terminal &rarr;</button>
            </div>
          </article>
        `;
      }

      const mlProb = Number(r.ml_win_probability ?? r.confidence_pct ?? 0);
      const fillClass = mlProb >= 48 ? 'high' : mlProb >= 38 ? 'medium' : 'low';
      const isHold = r.signal === 'HOLD';
      const primaryReason = r.reasons?.[0] || 'LightGBM evaluation complete.';
      const mtfBias = r.mtf_bias ? String(r.mtf_bias).toUpperCase() : null;
      const mtfPillCls = mtfBias === 'BULLISH' ? 'win' : mtfBias === 'BEARISH' ? 'loss' : 'pending';
      const spreadVal = r.spread ?? r.spread_guard?.spread;
      const spreadBlocked = Boolean(r.spread_guard?.blocked);
      const spDecimals = (asset.key === 'XAUUSD' || asset.key === 'USDJPY' || asset.key === 'BTCUSDT') ? 2 : 5;
      const spreadLabel = spreadBlocked
        ? `Spread ${spreadVal != null ? Number(spreadVal).toFixed(spDecimals) : ''} BLOCKED`
        : spreadVal != null
        ? `Spread ${Number(spreadVal).toFixed(spDecimals)}`
        : (r.data_source === 'mt5_live' ? 'MT5 Live' : 'yf Feed');

      return `
        <article class="scanner-card">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
            <div>
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span style="font-size:15px;font-weight:700;">${escapeHtml(asset.symbol)}</span>
                <span class="status-pill">${asset.category.toUpperCase()}</span>
                ${mtfBias ? `<span class="status-pill ${mtfPillCls}">H1 ${escapeHtml(mtfBias)}</span>` : ''}
                <span class="status-pill ${spreadBlocked ? 'loss' : r.data_source === 'mt5_live' ? 'win' : ''}">${escapeHtml(spreadLabel)}</span>
                ${r.model_ready_for_live ? '' : `<span class="shadow-unproven-badge" title="Shadow research model only — use for confluence, position sizing, and journaling; NOT a verified live trading edge.">SHADOW MODE &mdash; UNPROVEN</span>`}
              </div>
              <div style="font-size:11px;color:var(--text-muted);margin-top:2px;">
                ${escapeHtml(asset.name)} &bull; ${escapeHtml(r.timeframe || activeTimeframe)} &bull; ${formatDataAge(r.data_age_seconds)}
              </div>
            </div>
            <span class="signal-badge ${getSignalBadgeClass(r.signal)}">${escapeHtml(r.signal)}</span>
          </div>

          <div style="display:flex;align-items:baseline;justify-content:space-between;">
            <span class="text-secondary" style="font-size:11.5px;">Live Price</span>
            <span class="mono" style="font-size:15px;font-weight:700;">${formatPrice(asset.key, r.current_price)}</span>
          </div>

          <div class="prob-bar-wrap">
            <div style="display:flex;justify-content:space-between;font-size:11px;">
              <span class="text-secondary">LightGBM Win Prob</span>
              <span class="mono" style="font-weight:700;">${mlProb.toFixed(1)}%</span>
            </div>
            <div class="prob-track">
              <div class="prob-fill ${fillClass}" style="width:${Math.min(100, Math.max(4, mlProb))}%"></div>
            </div>
          </div>

          <div class="scanner-levels-grid">
            <div>
              <div class="level-label">Entry</div>
              <div class="mono" style="font-size:12px;font-weight:600;color:var(--accent-primary);margin-top:2px;">
                ${formatPrice(asset.key, r.entry_price)}
              </div>
            </div>
            <div>
              <div class="level-label">Stop Loss</div>
              <div class="mono" style="font-size:12px;font-weight:600;color:var(--bearish);margin-top:2px;">
                ${!isHold && r.stop_loss != null ? formatPrice(asset.key, r.stop_loss) : 'N/A'}
              </div>
            </div>
            <div>
              <div class="level-label">Take Profit</div>
              <div class="mono" style="font-size:12px;font-weight:600;color:var(--bullish);margin-top:2px;">
                ${!isHold && r.take_profit != null ? formatPrice(asset.key, r.take_profit) : 'N/A'}
              </div>
            </div>
          </div>

          <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-secondary);">
            <span>RSI: <strong class="mono">${r.indicators?.rsi != null ? Number(r.indicators.rsi).toFixed(1) : '--'}</strong></span>
            <span>MACD: <strong class="mono">${r.indicators?.macd != null ? Number(r.indicators.macd).toFixed(4) : '--'}</strong></span>
            <span>R:R: <strong class="mono">${!isHold && r.risk_reward ? r.risk_reward : 'N/A'}</strong></span>
          </div>

          <div style="font-size:11.5px;color:var(--text-secondary);line-height:1.4;min-height:32px;">
            ${escapeHtml(primaryReason)}
          </div>

          <div style="display:flex;justify-content:flex-end;margin-top:auto;padding-top:4px;">
            <button class="btn btn-outline btn-sm scanner-open-btn" data-pair="${asset.key}">
              <span>Open in Terminal &rarr;</span>
            </button>
          </div>
        </article>
      `;
    }).join('');
  }

  async function scanAllLive() {
    if (scanning) return;
    scanning = true;
    const btn = document.getElementById('scanner-run-btn');
    const prog = document.getElementById('scanner-progress-text');
    const origHtml = btn?.innerHTML;
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = `<span class="spinner"></span><span>Scanning 0/${ASSETS.length}...</span>`;
    }

    const queue = ASSETS.map(a => a.key);
    let completed = 0;

    const worker = async () => {
      while (queue.length && !disposed) {
        const pair = queue.shift();
        try {
          const res = await api.post('/predict/analyze', { pair, timeframe: activeTimeframe });
          cachedScanResults[pair] = res;
          if (res?.ist_session?.label && !disposed) {
            lastIstSession = res.ist_session;
            const badge = document.getElementById('scanner-ist-badge');
            if (badge) {
              const sKey = res.ist_session.session;
              badge.className = `status-pill ${sKey === 'LONDON_NY_OVERLAP' ? 'win' : sKey === 'THIN_OVERNIGHT' ? 'pending' : 'info'}`;
              badge.textContent = res.ist_session.label;
            }
          }
        } catch (err) {
          cachedScanResults[pair] = { success: false, pair, error: err.message };
        }
        completed += 1;
        if (!disposed) {
          if (btn) btn.innerHTML = `<span class="spinner"></span><span>Scanning ${completed}/${ASSETS.length}...</span>`;
          if (prog) prog.textContent = `Evaluated ${completed} of ${ASSETS.length} symbols (${activeTimeframe})...`;
          renderCards();
        }
      }
    };

    await Promise.all([worker(), worker(), worker(), worker()]);

    scanning = false;
    if (!disposed) {
      lastScanTime = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = origHtml;
      }
      if (prog) prog.textContent = `Scanned ${ASSETS.length} assets (${activeTimeframe}) at ${lastScanTime}`;
      const actionable = ASSETS.filter(a => cachedScanResults[a.key]?.signal && cachedScanResults[a.key].signal !== 'HOLD').length;
      window.showToast?.(`Scan complete: ${actionable} directional signals across ${ASSETS.length} symbols`, 'success');
    }
  }

  document.getElementById('scanner-cat-tabs')?.addEventListener('click', (e) => {
    const tab = e.target.closest('.pill-tab[data-cat]');
    if (!tab) return;
    activeCategory = tab.dataset.cat;
    document.querySelectorAll('#scanner-cat-tabs .pill-tab').forEach(b => {
      b.classList.toggle('active', b.dataset.cat === activeCategory);
    });
    renderCards();
  });

  document.getElementById('scanner-tf-select')?.addEventListener('change', (e) => {
    activeTimeframe = e.target.value;
  });

  document.getElementById('scanner-run-btn')?.addEventListener('click', scanAllLive);

  document.getElementById('scanner-grid')?.addEventListener('click', (e) => {
    const openBtn = e.target.closest('.scanner-open-btn[data-pair]');
    if (!openBtn) return;
    window.openSymbolInTerminal?.(openBtn.dataset.pair, activeTimeframe);
  });

  renderCards();
  if (opts.autoScan || Object.keys(cachedScanResults).length === 0) {
    scanAllLive();
  }

  return () => {
    disposed = true;
  };
}
