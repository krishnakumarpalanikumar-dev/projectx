// ============================================
// Workspace 3: Strategy Lab
// Backtester + Equity Curve + Chart Upload Log + LightGBM Retrain
// ============================================

import { createChart, AreaSeries } from 'lightweight-charts';
import { api, API_URL } from '../utils/api.js';
import { getAnalysisHistory, deleteAnalysisFromHistory } from '../utils/storage.js';
import { ASSETS, formatPrice, getSignalBadgeClass, escapeHtml } from '../utils/assets.js';
import { icon } from '../utils/icons.js';

let lastBacktestData = null;

function exportStandaloneHtmlReport(item) {
  const analysis = item.result || {};
  const sig = analysis.signals || {};
  const html = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>TradeVision AI Report — ${escapeHtml(item.pair)} (${escapeHtml(item.timeframe)})</title>
<style>
  body { background:#090A0F; color:#F3F4F6; font-family:Inter,system-ui,sans-serif; padding:32px; max-width:920px; margin:0 auto; }
  .card { background:#11131A; border:1px solid rgba(255,255,255,0.1); border-radius:10px; padding:20px; margin-bottom:18px; }
  .grid { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }
  .val { font-family:monospace; font-size:18px; font-weight:700; margin-top:4px; }
  img { width:100%; max-height:460px; object-fit:contain; border-radius:8px; background:#050608; }
</style>
</head>
<body>
  <div class="card">
    <h1 style="margin:0 0 6px;">TradeVision AI — Analysis Snapshot</h1>
    <p style="margin:0;color:#9CA3AF;">Pair: ${escapeHtml(item.pair)} &bull; Timeframe: ${escapeHtml(item.timeframe)} &bull; ${new Date(item.timestamp).toLocaleString()}</p>
  </div>
  <div class="card grid">
    <div><div style="color:#9CA3AF;font-size:12px;">SIGNAL</div><div class="val">${escapeHtml(sig.recommendation || 'HOLD')}</div></div>
    <div><div style="color:#9CA3AF;font-size:12px;">ENTRY</div><div class="val">${escapeHtml(sig.entry_price ?? 'N/A')}</div></div>
    <div><div style="color:#9CA3AF;font-size:12px;">STOP LOSS</div><div class="val" style="color:#F43F5E;">${escapeHtml(sig.stop_loss ?? 'N/A')}</div></div>
    <div><div style="color:#9CA3AF;font-size:12px;">TAKE PROFIT</div><div class="val" style="color:#10B981;">${escapeHtml(sig.take_profit_1 ?? 'N/A')}</div></div>
  </div>
  ${item.image ? `<div class="card"><img src="${item.image}" alt="Chart" /></div>` : ''}
  <div class="card">
    <h3 style="margin-top:0;">Confluence Reasons</h3>
    <ul>${(analysis.reasons || [analysis.summary || '']).map(r => `<li>${escapeHtml(r)}</li>`).join('')}</ul>
  </div>
</body>
</html>`;

  const blob = new Blob([html], { type: 'text/html' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `tradevision-${String(item.pair || 'chart').replace(/[^a-z0-9]/gi, '_')}-${item.id}.html`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export async function renderStrategyLab(container, opts = {}) {
  let disposed = false;
  let activeSubTab = opts.tab === 'uploads' ? 'uploads' : opts.tab === 'archive' ? 'archive' : 'trades';
  let uploadsList = [];

  container.innerHTML = `
    <div class="workspace-scroll">
      <div class="workspace-header">
        <div>
          <h1 class="workspace-title">Strategy Lab</h1>
          <div class="workspace-subtitle">
            Historical triple-barrier simulation, interactive equity curve, user chart upload labeling, and LightGBM retraining.
          </div>
        </div>
      </div>

      <!-- Backtest Controls -->
      <div class="lab-controls">
        <div class="field-group" style="min-width:175px;">
          <label class="field-label" for="lab-pair-select">Asset / Pair</label>
          <select class="obs-select" id="lab-pair-select">
            ${ASSETS.map(a => `<option value="${a.key}" ${a.key === (lastBacktestData?.pair || 'EURUSD') ? 'selected' : ''}>${escapeHtml(a.symbol)} — ${escapeHtml(a.name)}</option>`).join('')}
          </select>
        </div>

        <div class="field-group" style="min-width:110px;">
          <label class="field-label" for="lab-tf-select">Timeframe</label>
          <select class="obs-select mono" id="lab-tf-select">
            ${['15m', '1h', '4h', '1d'].map(tf => `<option value="${tf}" ${tf === (lastBacktestData?.timeframe || '1h') ? 'selected' : ''}>${tf}</option>`).join('')}
          </select>
        </div>

        <div class="field-group" style="min-width:130px;">
          <label class="field-label" for="lab-lookback-select">Lookback Days</label>
          <select class="obs-select mono" id="lab-lookback-select">
            <option value="30">30 Days</option>
            <option value="90">90 Days</option>
            <option value="180" selected>180 Days</option>
            <option value="365">365 Days</option>
          </select>
        </div>

        <button class="btn btn-primary" id="lab-run-backtest-btn">
          ${icon('flask', 15)} <span>Run Backtest</span>
        </button>
      </div>

      <!-- 4 KPI Cards -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">Win Rate</div>
          <div class="kpi-value text-bullish" id="lab-kpi-winrate">--%</div>
          <div class="kpi-sub" id="lab-kpi-winloss">Run a simulation above</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Total Signals</div>
          <div class="kpi-value" id="lab-kpi-signals">--</div>
          <div class="kpi-sub" id="lab-kpi-days">-- days covered</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Strong Signal Win Rate</div>
          <div class="kpi-value text-accent" id="lab-kpi-strong">--%</div>
          <div class="kpi-sub" id="lab-kpi-strong-sub">High-conviction (&ge; 48%)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Net Pips / Points</div>
          <div class="kpi-value" id="lab-kpi-pips">--</div>
          <div class="kpi-sub" id="lab-kpi-candles">1:2 Risk/Reward triple-barrier</div>
        </div>
      </div>

      <!-- Interactive Equity Curve -->
      <div class="lab-equity-card">
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
          <span style="font-size:12.5px;font-weight:700;">Cumulative Equity Curve (Pips / Points)</span>
          <span class="mono text-muted" style="font-size:11px;" id="lab-equity-meta">Lightweight Charts v5 AreaSeries</span>
        </div>
        <div class="equity-chart-mount" id="lab-equity-chart"></div>
      </div>

      <!-- 3 Sub-Tabs -->
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
        <div class="seg-control" id="lab-subtabs">
          <button class="seg-btn ${activeSubTab === 'trades' ? 'active' : ''}" data-subtab="trades">
            Simulated Trade Log
          </button>
          <button class="seg-btn ${activeSubTab === 'uploads' ? 'active' : ''}" data-subtab="uploads" id="lab-subtab-uploads-btn">
            Chart Upload &amp; LightGBM Training Log
          </button>
          <button class="seg-btn ${activeSubTab === 'archive' ? 'active' : ''}" data-subtab="archive">
            Saved Analyses Archive
          </button>
        </div>
      </div>

      <!-- Sub-Tab 1: Simulated Trade Log -->
      <div id="lab-pane-trades" style="display:${activeSubTab === 'trades' ? 'block' : 'none'};"></div>

      <!-- Sub-Tab 2: Chart Upload & LightGBM Training Log -->
      <div id="lab-pane-uploads" style="display:${activeSubTab === 'uploads' ? 'block' : 'none'};">
        <div class="obs-card" style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:14px;">
          <div style="display:flex;align-items:center;gap:18px;flex-wrap:wrap;" id="lab-model-stats">
            <div>
              <div class="kpi-label">Model Status</div>
              <div class="mono" style="font-size:13px;font-weight:700;margin-top:2px;" id="retrain-status-txt">Loading metrics...</div>
            </div>
            <div>
              <div class="kpi-label">Historical Samples</div>
              <div class="mono" style="font-size:13px;font-weight:700;margin-top:2px;" id="retrain-hist-txt">--</div>
            </div>
            <div>
              <div class="kpi-label">User Upload Samples (3x Weight)</div>
              <div class="mono text-accent" style="font-size:13px;font-weight:700;margin-top:2px;" id="retrain-logged-txt">--</div>
            </div>
            <div>
              <div class="kpi-label">Validation ROC-AUC</div>
              <div class="mono text-bullish" style="font-size:13px;font-weight:700;margin-top:2px;" id="retrain-auc-txt">--</div>
            </div>
          </div>

          <div style="display:flex;align-items:center;gap:8px;">
            <button class="btn btn-outline btn-sm" id="lab-refresh-uploads-btn">
              ${icon('refresh', 13)} <span>Refresh Log</span>
            </button>
            <button class="btn btn-primary" id="lab-retrain-btn">
              ${icon('sparkles', 14)} <span>Retrain LightGBM Model</span>
            </button>
          </div>
        </div>

        <div id="lab-uploads-container"></div>
      </div>

      <!-- Sub-Tab 3: Saved Analyses Archive -->
      <div id="lab-pane-archive" style="display:${activeSubTab === 'archive' ? 'block' : 'none'};"></div>
    </div>
  `;

  // ── Equity Curve (Lightweight Charts v5 AreaSeries) ──
  const eqMount = document.getElementById('lab-equity-chart');
  const eqChart = createChart(eqMount, {
    layout: {
      background: { color: '#11131A' },
      textColor: '#9CA3AF',
      fontFamily: "'JetBrains Mono', monospace",
      fontSize: 11,
    },
    grid: {
      vertLines: { color: 'rgba(255,255,255,0.04)' },
      horzLines: { color: 'rgba(255,255,255,0.04)' },
    },
    rightPriceScale: { borderColor: 'rgba(255,255,255,0.08)' },
    timeScale: { borderColor: 'rgba(255,255,255,0.08)', timeVisible: true },
  });

  const eqSeries = eqChart.addSeries(AreaSeries, {
    lineColor: '#38BDF8',
    topColor: 'rgba(56, 189, 248, 0.32)',
    bottomColor: 'rgba(56, 189, 248, 0.02)',
    lineWidth: 2,
  });

  const eqResizeObserver = new ResizeObserver((entries) => {
    if (disposed) return;
    for (const entry of entries) {
      const { width, height } = entry.contentRect;
      if (width > 0 && height > 0) {
        eqChart.applyOptions({ width: Math.floor(width), height: Math.floor(height) });
      }
    }
  });
  eqResizeObserver.observe(eqMount);

  function renderBacktestOutput(data) {
    lastBacktestData = data;
    const winRateEl = document.getElementById('lab-kpi-winrate');
    const winLossEl = document.getElementById('lab-kpi-winloss');
    const sigEl = document.getElementById('lab-kpi-signals');
    const daysEl = document.getElementById('lab-kpi-days');
    const strongEl = document.getElementById('lab-kpi-strong');
    const strongSubEl = document.getElementById('lab-kpi-strong-sub');
    const pipsEl = document.getElementById('lab-kpi-pips');
    const candlesEl = document.getElementById('lab-kpi-candles');
    const eqMetaEl = document.getElementById('lab-equity-meta');

    const trades = data?.trades || [];
    const netPips = trades.reduce((acc, t) => acc + Number(t.pips_points || 0), 0);

    if (winRateEl) winRateEl.textContent = `${Number(data.win_rate_pct || 0).toFixed(1)}%`;
    if (winLossEl) winLossEl.textContent = `${data.wins} Wins / ${data.losses} Losses / ${data.skipped} Unresolved`;
    if (sigEl) sigEl.textContent = String(data.total_signals ?? 0);
    if (daysEl) daysEl.textContent = `${data.actual_days_covered ?? data.lookback_days} actual days covered`;

    const strong = data.breakdown?.strong || {};
    if (strongEl) strongEl.textContent = `${Number(strong.win_rate_pct || 0).toFixed(1)}%`;
    if (strongSubEl) strongSubEl.textContent = `${strong.total || 0} strong signals (${strong.wins || 0}W / ${strong.losses || 0}L)`;

    if (pipsEl) {
      pipsEl.textContent = `${netPips >= 0 ? '+' : ''}${netPips.toFixed(1)}`;
      pipsEl.className = `kpi-value ${netPips >= 0 ? 'text-bullish' : 'text-bearish'}`;
    }
    if (candlesEl) candlesEl.textContent = `${data.candles_analyzed || 0} bars evaluated`;
    if (eqMetaEl) eqMetaEl.textContent = `${data.symbol || data.pair} • ${data.timeframe} • ${trades.length} simulated trades`;

    // Build monotonic Equity Curve points
    let cum = 0;
    let prevTs = 0;
    const points = trades.map((t, idx) => {
      cum += Number(t.pips_points || 0);
      const parsedMs = Date.parse(t.exit_time || t.entry_time || '');
      let ts = Number.isFinite(parsedMs) ? Math.floor(parsedMs / 1000) : Math.floor(Date.now() / 1000) + idx * 3600;
      if (ts <= prevTs) ts = prevTs + 1;
      prevTs = ts;
      return { time: ts, value: Number(cum.toFixed(2)) };
    });

    if (points.length) {
      eqSeries.setData(points);
      eqChart.timeScale().fitContent();
    } else {
      eqSeries.setData([]);
    }

    // Populate Simulated Trade Log table
    const pane = document.getElementById('lab-pane-trades');
    if (pane) {
      if (!trades.length) {
        pane.innerHTML = `<div class="obs-card text-secondary">No directional setups crossed LightGBM thresholds during this window.</div>`;
      } else {
        pane.innerHTML = `
          <div class="terminal-table-wrap">
            <table class="terminal-table">
              <thead>
                <tr>
                  <th>Entry Time (UTC)</th>
                  <th>Signal</th>
                  <th>ML Prob</th>
                  <th>Entry</th>
                  <th>Stop Loss</th>
                  <th>Take Profit</th>
                  <th>Exit Price</th>
                  <th>Outcome</th>
                  <th>Held</th>
                  <th>Pips / Pts</th>
                </tr>
              </thead>
              <tbody>
                ${[...trades].reverse().map(t => `
                  <tr>
                    <td class="mono">${escapeHtml(String(t.entry_time || '').slice(0, 16).replace('T', ' '))}</td>
                    <td><span class="signal-badge ${getSignalBadgeClass(t.signal)}">${escapeHtml(t.signal)}</span></td>
                    <td class="mono">${t.ml_win_probability != null ? `${Number(t.ml_win_probability).toFixed(1)}%` : '--'}</td>
                    <td class="mono">${formatPrice(data.pair, t.entry_price)}</td>
                    <td class="mono text-bearish">${formatPrice(data.pair, t.stop_loss)}</td>
                    <td class="mono text-bullish">${formatPrice(data.pair, t.take_profit)}</td>
                    <td class="mono">${formatPrice(data.pair, t.exit_price)}</td>
                    <td><span class="status-pill ${t.outcome === 'win' ? 'win' : t.outcome === 'loss' ? 'loss' : 'pending'}">${escapeHtml(t.outcome)}</span></td>
                    <td class="mono">${t.candles_held} bars</td>
                    <td class="mono ${t.pips_points >= 0 ? 'text-bullish' : 'text-bearish'}" style="font-weight:700;">
                      ${t.pips_points >= 0 ? '+' : ''}${Number(t.pips_points).toFixed(1)}
                    </td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          </div>
        `;
      }
    }
  }

  async function runBacktest() {
    const pair = document.getElementById('lab-pair-select')?.value || 'EURUSD';
    const timeframe = document.getElementById('lab-tf-select')?.value || '1h';
    const lookbackDays = Number(document.getElementById('lab-lookback-select')?.value || 180);
    const btn = document.getElementById('lab-run-backtest-btn');
    const orig = btn?.innerHTML;
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = `<span class="spinner"></span><span>Running simulation...</span>`;
    }

    try {
      const res = await api.post('/backtest/run', { pair, timeframe, lookback_days: lookbackDays });
      if (!disposed) {
        renderBacktestOutput(res);
        window.showToast?.(`Backtest complete: ${res.total_signals} trades (${res.win_rate_pct}% win rate)`, 'success');
      }
    } catch (err) {
      if (!disposed) window.showToast?.(`Backtest failed: ${err.message}`, 'error');
    } finally {
      if (btn && !disposed) {
        btn.disabled = false;
        btn.innerHTML = orig;
      }
    }
  }

  // ── Chart Upload & LightGBM Training Log ─────
  async function loadModelStats() {
    try {
      const health = await api.get('/health', { cache: 'no-store' });
      if (disposed) return;
      const m = health?.model_metrics || {};
      const statusEl = document.getElementById('retrain-status-txt');
      const histEl = document.getElementById('retrain-hist-txt');
      const loggedEl = document.getElementById('retrain-logged-txt');
      const aucEl = document.getElementById('retrain-auc-txt');

      if (statusEl) statusEl.textContent = health.services?.model_loaded ? 'Active in Memory' : 'Artifact Missing';
      if (histEl) histEl.textContent = (m.historical_samples ?? m.sample_count ?? '--').toLocaleString();
      if (loggedEl) loggedEl.textContent = String(m.logged_chart_samples ?? 0);
      if (aucEl) aucEl.textContent = m.val_roc_auc != null ? `${Number(m.val_roc_auc).toFixed(4)} (Acc ${(Number(m.val_accuracy || 0) * 100).toFixed(1)}%)` : '--';
    } catch {
      // ignore if backend offline
    }
  }

  function renderUploadsGrid() {
    const target = document.getElementById('lab-uploads-container');
    if (!target) return;

    if (!uploadsList.length) {
      target.innerHTML = `
        <div class="obs-card" style="text-align:center;padding:34px;color:var(--text-secondary);">
          No uploaded chart screenshots logged yet. Paste (<kbd class="kbd-shortcut">Ctrl+V</kbd>) or drop a chart in <strong>Trading Terminal &rarr; Screenshot Vision</strong> to populate the LightGBM Training Log.
        </div>
      `;
      return;
    }

    target.innerHTML = `
      <div class="uploads-grid">
        ${uploadsList.map(u => {
          const vm = u.visual_metrics || {};
          const badgeClass = u.status === 'win' ? 'win' : u.status === 'loss' ? 'loss' : 'pending';
          const badgeLabel = u.status === 'win' ? 'Win (1)' : u.status === 'loss' ? 'Loss (0)' : 'Pending';
          const srcUrl = `${API_URL}${u.image_url}`;
          return `
            <article class="upload-card" data-upload-id="${escapeHtml(u.upload_id)}">
              <div class="upload-thumb-wrap">
                <img class="upload-thumb" src="${escapeHtml(srcUrl)}" alt="Chart upload ${escapeHtml(u.upload_id)}" loading="lazy" />
              </div>
              <div class="upload-body">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                  <div>
                    <div style="font-weight:700;font-size:13.5px;">${escapeHtml(u.symbol || u.pair || 'Image Only')} <span class="mono text-muted" style="font-size:11px;">${escapeHtml(u.timeframe)}</span></div>
                    <div class="mono text-muted" style="font-size:10.5px;">${escapeHtml(String(u.timestamp || '').slice(0, 19).replace('T', ' '))} UTC</div>
                  </div>
                  <span class="status-pill ${badgeClass}">${badgeLabel}${u.label_source ? ` • ${escapeHtml(u.label_source)}` : ''}</span>
                </div>

                <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-secondary);">
                  <span>Candle Bias: <strong class="text-bullish mono">${vm.green_pct ?? '--'}% G</strong> / <strong class="text-bearish mono">${vm.red_pct ?? '--'}% R</strong></span>
                  <span class="mono">${u.has_features ? '17 ML Feats' : 'No Pair'}</span>
                </div>

                <div class="upload-actions">
                  <button class="btn btn-bullish btn-sm upload-label-btn" data-id="${escapeHtml(u.upload_id)}" data-outcome="win" style="flex:1;">
                    ${icon('check', 12)} <span>Mark Win</span>
                  </button>
                  <button class="btn btn-bearish btn-sm upload-label-btn" data-id="${escapeHtml(u.upload_id)}" data-outcome="loss" style="flex:1;">
                    ${icon('x', 12)} <span>Mark Loss</span>
                  </button>
                  <button class="btn btn-outline btn-sm upload-delete-btn" data-id="${escapeHtml(u.upload_id)}" title="Delete Upload">
                    ${icon('trash', 13)}
                  </button>
                </div>
              </div>
            </article>
          `;
        }).join('')}
      </div>
    `;
  }

  async function refreshUploadsLog() {
    const target = document.getElementById('lab-uploads-container');
    if (target && !uploadsList.length) {
      target.innerHTML = `<div class="obs-card text-secondary" style="display:flex;align-items:center;gap:8px;"><span class="spinner"></span><span>Loading chart upload training log...</span></div>`;
    }
    try {
      const [uploadsRes] = await Promise.all([
        api.get('/predict/uploads', { cache: 'no-store' }),
        loadModelStats(),
      ]);
      if (!disposed) {
        uploadsList = uploadsRes?.uploads || [];
        const tabBtn = document.getElementById('lab-subtab-uploads-btn');
        if (tabBtn) {
          tabBtn.textContent = `Chart Upload & LightGBM Training Log (${uploadsList.length})`;
        }
        renderUploadsGrid();
      }
    } catch (err) {
      if (!disposed && target) {
        target.innerHTML = `<div class="obs-card text-bearish">Failed to load uploads: ${escapeHtml(err.message)}</div>`;
      }
    }
  }

  // ── Saved Analyses Archive (localStorage) ────
  function renderSavedArchive() {
    const pane = document.getElementById('lab-pane-archive');
    if (!pane) return;
    const history = getAnalysisHistory();

    if (!history.length) {
      pane.innerHTML = `<div class="obs-card text-secondary" style="text-align:center;padding:30px;">No locally archived screenshot analyses yet.</div>`;
      return;
    }

    pane.innerHTML = `
      <div class="uploads-grid">
        ${history.map(item => {
          const sig = item.result?.signals || {};
          return `
            <article class="upload-card">
              ${item.image ? `<div class="upload-thumb-wrap"><img class="upload-thumb" src="${item.image}" alt="${escapeHtml(item.pair)}" /></div>` : ''}
              <div class="upload-body">
                <div style="display:flex;justify-content:space-between;align-items:center;">
                  <div>
                    <div style="font-weight:700;">${escapeHtml(item.pair)} <span class="mono text-muted" style="font-size:11px;">${escapeHtml(item.timeframe)}</span></div>
                    <div class="mono text-muted" style="font-size:10.5px;">${new Date(item.timestamp).toLocaleString()}</div>
                  </div>
                  <span class="signal-badge ${getSignalBadgeClass(sig.recommendation)}">${escapeHtml(sig.recommendation || 'HOLD')}</span>
                </div>
                <div style="font-size:11.5px;color:var(--text-secondary);">
                  ${escapeHtml((item.result?.reasons?.[0] || item.result?.summary || '').slice(0, 120))}
                </div>
                <div class="upload-actions">
                  <button class="btn btn-outline btn-sm archive-export-btn" data-id="${escapeHtml(item.id)}" style="flex:1;">
                    ${icon('download', 13)} <span>Export .html Report</span>
                  </button>
                  <button class="btn btn-outline btn-sm archive-del-btn" data-id="${escapeHtml(item.id)}" title="Delete">
                    ${icon('trash', 13)}
                  </button>
                </div>
              </div>
            </article>
          `;
        }).join('')}
      </div>
    `;
  }

  // ── Listeners ────────────────────────────────
  document.getElementById('lab-subtabs')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn[data-subtab]');
    if (!btn) return;
    activeSubTab = btn.dataset.subtab;
    document.querySelectorAll('#lab-subtabs .seg-btn').forEach(b => b.classList.toggle('active', b.dataset.subtab === activeSubTab));
    document.getElementById('lab-pane-trades').style.display = activeSubTab === 'trades' ? 'block' : 'none';
    document.getElementById('lab-pane-uploads').style.display = activeSubTab === 'uploads' ? 'block' : 'none';
    document.getElementById('lab-pane-archive').style.display = activeSubTab === 'archive' ? 'block' : 'none';

    if (activeSubTab === 'trades') eqChart.timeScale().fitContent();
    if (activeSubTab === 'uploads') refreshUploadsLog();
    if (activeSubTab === 'archive') renderSavedArchive();
  });

  document.getElementById('lab-run-backtest-btn')?.addEventListener('click', runBacktest);
  document.getElementById('lab-refresh-uploads-btn')?.addEventListener('click', refreshUploadsLog);

  document.getElementById('lab-uploads-container')?.addEventListener('click', async (e) => {
    const labelBtn = e.target.closest('.upload-label-btn');
    if (labelBtn) {
      const id = labelBtn.dataset.id;
      const outcome = labelBtn.dataset.outcome;
      labelBtn.disabled = true;
      try {
        await api.post(`/predict/uploads/${encodeURIComponent(id)}/label`, { outcome });
        window.showToast?.(`Labeled #${id} as ${outcome.toUpperCase()}`, 'success');
        await refreshUploadsLog();
      } catch (err) {
        window.showToast?.(`Label failed: ${err.message}`, 'error');
        labelBtn.disabled = false;
      }
      return;
    }

    const delBtn = e.target.closest('.upload-delete-btn');
    if (delBtn) {
      const id = delBtn.dataset.id;
      delBtn.disabled = true;
      try {
        await api.delete(`/predict/uploads/${encodeURIComponent(id)}`);
        window.showToast?.(`Deleted upload #${id}`, 'info');
        await refreshUploadsLog();
      } catch (err) {
        window.showToast?.(`Delete failed: ${err.message}`, 'error');
        delBtn.disabled = false;
      }
    }
  });

  document.getElementById('lab-retrain-btn')?.addEventListener('click', async () => {
    const btn = document.getElementById('lab-retrain-btn');
    const orig = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span><span>Retraining LightGBM...</span>`;

    try {
      const res = await api.post('/predict/retrain', {});
      if (!disposed) {
        await Promise.all([loadModelStats(), refreshUploadsLog(), window.refreshBackendHealth?.()]);
        window.showToast?.(
          `Retrained LightGBM (${res.historical_samples} hist + ${res.logged_chart_samples} logged | AUC ${res.val_roc_auc})`,
          'success'
        );
      }
    } catch (err) {
      if (!disposed) window.showToast?.(`Retrain failed: ${err.message}`, 'error');
    } finally {
      if (!disposed) {
        btn.disabled = false;
        btn.innerHTML = orig;
      }
    }
  });

  document.getElementById('lab-pane-archive')?.addEventListener('click', (e) => {
    const exp = e.target.closest('.archive-export-btn');
    if (exp) {
      const item = getAnalysisHistory().find(x => x.id === exp.dataset.id);
      if (item) exportStandaloneHtmlReport(item);
      return;
    }
    const del = e.target.closest('.archive-del-btn');
    if (del) {
      deleteAnalysisFromHistory(del.dataset.id);
      renderSavedArchive();
      window.showToast?.('Removed saved analysis from archive', 'info');
    }
  });

  // Boot initial tab state
  if (lastBacktestData) {
    renderBacktestOutput(lastBacktestData);
  } else {
    runBacktest();
  }
  // Always fetch fresh upload log (cache: 'no-store') when Strategy Lab mounts
  refreshUploadsLog();
  if (activeSubTab === 'archive') renderSavedArchive();

  return () => {
    disposed = true;
    eqResizeObserver.disconnect();
    eqChart.remove();
  };
}
