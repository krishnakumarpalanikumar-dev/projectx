// ============================================
// Workspace 5: Shadow Tracker
// Live Forward Paper-Trade Research Dashboard
// ============================================

import { api } from '../utils/api.js';
import { escapeHtml, formatPrice } from '../utils/assets.js';
import { icon } from '../utils/icons.js';
import { showToast } from '../utils/toast.js';

const MODE_META = [
  { key: 'auto_overlap', label: 'Auto Overlap', hint: '13:00–17:00 UTC (incl. <0.35 calls)' },
  { key: 'auto_scanner', label: 'Auto Scanner', hint: 'Closed M15 bars ≥ 0.35 cutoff' },
  { key: 'shadow_v4',    label: 'Shadow v4',    hint: 'ASIAN_RANGE_BO 1:2 RAW (07–11 UTC)' },
  { key: 'vision',       label: 'Vision',       hint: 'Manual Screenshot Vision verdicts' },
  { key: 'scanner',      label: 'Scanner',      hint: 'Manual /predict/analyze calls' },
];

function fmtTimestamp(iso) {
  if (!iso) return 'Never';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toISOString().replace('T', ' ').slice(0, 19) + ' UTC';
}

function fmtSignedR(val) {
  const n = Number(val || 0);
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(2)}R`;
}

function fmtAvgR(val) {
  const n = Number(val || 0);
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(4)}R`;
}

function fmtRClass(val) {
  const n = Number(val || 0);
  if (n > 0) return 'text-bullish';
  if (n < 0) return 'text-bearish';
  return 'text-muted';
}

export async function renderShadowTracker(container) {
  let disposed = false;
  let excludeHoliday = false;
  let loading = false;
  let resolving = false;
  let lastData = null;

  container.innerHTML = `
    <div class="workspace-scroll">
      <div class="workspace-header">
        <div>
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <h1 class="workspace-title">Shadow Tracker</h1>
            <span class="shadow-unproven-badge" title="Forward paper-trade ledger only — no live or demo orders are placed in MetaTrader 5.">
              SHADOW MODE &mdash; PAPER ONLY
            </span>
          </div>
          <div class="workspace-subtitle">
            Forward M15 paper-trade ledger resolved conservatively (SL-before-TP, real MT5 bid/ask spread). Zero live orders placed.
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <button class="btn btn-outline btn-sm" id="shadow-refresh-btn">
            ${icon('refresh', 14)} <span>Refresh</span>
          </button>
          <button class="btn btn-primary btn-sm" id="shadow-resolve-btn">
            ${icon('check', 14)} <span>Resolve Now</span>
          </button>
        </div>
      </div>

      <!-- Poller Status Strip -->
      <div class="shadow-poller-grid" id="shadow-poller-grid">
        <div class="kpi-card">
          <div class="kpi-label">MT5 Connection</div>
          <div class="kpi-value" id="sp-mt5" style="font-size:15px;">--</div>
          <div class="kpi-sub">MetaTrader 5 Terminal</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">M15 Poller State</div>
          <div class="kpi-value" id="sp-running" style="font-size:15px;">--</div>
          <div class="kpi-sub" id="sp-interval">Interval: 60s</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Last Poll</div>
          <div class="kpi-value mono" id="sp-last-poll" style="font-size:13px;">--</div>
          <div class="kpi-sub" id="sp-error">No errors</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Bars Logged (Session)</div>
          <div class="kpi-value mono" id="sp-bars-logged" style="font-size:18px;">0</div>
          <div class="kpi-sub" id="sp-overall-counts">0 total in SQLite</div>
        </div>
      </div>

      <!-- Holiday Filter Toggle & Overall Summary -->
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
        <div class="pill-tabs" id="shadow-holiday-tabs">
          <button class="pill-tab active" data-holiday="all">All Data</button>
          <button class="pill-tab" data-holiday="normal">Normal Liquidity Only (excl. Dec 21&ndash;Jan 2 holiday)</button>
        </div>
        <div class="mono text-muted" style="font-size:11px;" id="shadow-filter-meta">
          Loading summary...
        </div>
      </div>

      <!-- Mode Comparison Table -->
      <section class="shadow-section-card">
        <div class="shadow-section-header">
          <div>
            <div style="font-size:13px;font-weight:700;">Forward Performance by Mode</div>
            <div style="font-size:11px;color:var(--text-muted);">Strict forward outcomes recorded from closed M15 bars &amp; live requests (no backtest leakage).</div>
          </div>
          <span class="status-pill" id="shadow-overall-pill">0 Closed</span>
        </div>
        <div class="shadow-table-wrap">
          <table class="shadow-table">
            <thead>
              <tr>
                <th>Mode</th>
                <th class="num">Open / Closed</th>
                <th class="num">W / L / T</th>
                <th class="num">Win Rate</th>
                <th class="num">Avg R</th>
                <th class="num">Total R</th>
                <th class="num">Profit Factor</th>
                <th class="num">Max DD (R)</th>
              </tr>
            </thead>
            <tbody id="shadow-modes-tbody">
              <tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:18px;">Loading modes...</td></tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- Recent Logged Shadow Trades -->
      <section class="shadow-section-card">
        <div class="shadow-section-header">
          <div>
            <div style="font-size:13px;font-weight:700;">Recent Logged Shadow Trades</div>
            <div style="font-size:11px;color:var(--text-muted);">Latest 30 entries matching the active liquidity filter.</div>
          </div>
          <span class="mono text-muted" style="font-size:11px;" id="shadow-recent-count">0 shown</span>
        </div>
        <div id="shadow-recent-wrap"></div>
      </section>
    </div>
  `;

  function renderData(data) {
    if (disposed || !data) return;
    lastData = data;
    const ps = data.poller_status || {};
    const overall = data.overall || {};

    const mt5El = document.getElementById('sp-mt5');
    if (mt5El) {
      mt5El.innerHTML = ps.mt5_connected
        ? '<span class="status-pill win">Connected</span>'
        : '<span class="status-pill loss">Disconnected</span>';
    }
    const runEl = document.getElementById('sp-running');
    if (runEl) {
      if (!ps.enabled) runEl.innerHTML = '<span class="status-pill pending">Disabled</span>';
      else if (ps.running) runEl.innerHTML = '<span class="status-pill win">Running</span>';
      else runEl.innerHTML = '<span class="status-pill loss">Stopped</span>';
    }
    const intEl = document.getElementById('sp-interval');
    if (intEl) intEl.textContent = `Interval: ${ps.interval_seconds || 60}s`;
    const lpEl = document.getElementById('sp-last-poll');
    if (lpEl) lpEl.textContent = fmtTimestamp(ps.last_poll_utc);
    const errEl = document.getElementById('sp-error');
    if (errEl) {
      errEl.textContent = ps.last_error ? String(ps.last_error).slice(0, 48) : 'No errors';
      errEl.style.color = ps.last_error ? 'var(--bearish)' : 'var(--text-muted)';
    }
    const blEl = document.getElementById('sp-bars-logged');
    if (blEl) blEl.textContent = String(ps.bars_logged_total ?? 0);
    const ocEl = document.getElementById('sp-overall-counts');
    if (ocEl) {
      const totalUnf = data.total_unfiltered ?? overall.total ?? 0;
      ocEl.textContent = `${totalUnf} total in SQLite`;
    }

    const filterMetaEl = document.getElementById('shadow-filter-meta');
    if (filterMetaEl) {
      const excl = Number(data.holiday_excluded_count || 0);
      filterMetaEl.textContent = excludeHoliday
        ? `Normal Liquidity active • ${excl} holiday row${excl === 1 ? '' : 's'} excluded`
        : `Showing all ${data.total_unfiltered ?? overall.total ?? 0} logged row${(data.total_unfiltered ?? overall.total ?? 0) === 1 ? '' : 's'}`;
    }

    const ovPill = document.getElementById('shadow-overall-pill');
    if (ovPill) {
      ovPill.textContent = `${overall.open || 0} Open / ${overall.closed || 0} Closed`;
      ovPill.className = `status-pill ${(overall.closed || 0) > 0 ? 'info' : ''}`;
    }

    // Mode table
    const tbody = document.getElementById('shadow-modes-tbody');
    if (tbody) {
      const byMode = data.by_mode || {};
      tbody.innerHTML = MODE_META.map(m => {
        const s = byMode[m.key] || {};
        const openN = Number(s.open || 0);
        const closedN = Number(s.closed || 0);
        const wr = closedN > 0 ? `${Number(s.win_rate_pct || 0).toFixed(1)}%` : '--';
        const avgR = closedN > 0 ? fmtAvgR(s.avg_r) : '--';
        const totR = closedN > 0 ? fmtSignedR(s.total_r) : '--';
        const pf = closedN > 0 ? Number(s.profit_factor || 0).toFixed(2) : '--';
        const dd = closedN > 0 ? `${Number(s.max_dd_r || 0).toFixed(2)}R` : '--';
        return `
          <tr>
            <td>
              <div style="font-weight:600;color:var(--text-primary);">${escapeHtml(m.label)}</div>
              <div style="font-size:10.5px;color:var(--text-muted);">${escapeHtml(m.hint)}</div>
            </td>
            <td class="num mono">${openN} / ${closedN}</td>
            <td class="num mono">${s.wins || 0} / ${s.losses || 0} / ${s.timeouts || 0}</td>
            <td class="num mono">${wr}</td>
            <td class="num mono ${closedN > 0 ? fmtRClass(s.avg_r) : 'text-muted'}">${avgR}</td>
            <td class="num mono ${closedN > 0 ? fmtRClass(s.total_r) : 'text-muted'}">${totR}</td>
            <td class="num mono">${pf}</td>
            <td class="num mono">${dd}</td>
          </tr>
        `;
      }).join('');
    }

    // Recent trades
    const recentWrap = document.getElementById('shadow-recent-wrap');
    const recentCount = document.getElementById('shadow-recent-count');
    const trades = data.recent_trades || [];
    if (recentCount) recentCount.textContent = `${trades.length} shown`;
    if (!recentWrap) return;

    if (!trades.length) {
      recentWrap.innerHTML = `
        <div class="shadow-empty-state">
          <div style="color:var(--text-secondary);font-weight:600;font-size:13px;">No shadow trades logged yet</div>
          <div style="color:var(--text-muted);font-size:11.5px;max-width:520px;">
            ${excludeHoliday
              ? 'No non-holiday shadow entries match the filter yet. Switch to "All Data" or wait for normal-liquidity M15 bar closes.'
              : 'The automated M15 poller is monitoring MetaTrader 5 every 60s. Entries will populate automatically on the next live M15 bar close (e.g., Monday market open).'}
          </div>
        </div>
      `;
      return;
    }

    recentWrap.innerHTML = `
      <div class="shadow-table-wrap">
        <table class="shadow-table">
          <thead>
            <tr>
              <th>Bar Open (UTC)</th>
              <th>Pair / TF</th>
              <th>Mode</th>
              <th>Signal</th>
              <th class="num">Prob B / S</th>
              <th class="num">Entry / SL / TP</th>
              <th class="num">Spread</th>
              <th>Flags</th>
              <th>Status</th>
              <th class="num">R Out</th>
            </tr>
          </thead>
          <tbody>
            ${trades.map(t => {
              const pair = String(t.pair || '').toUpperCase();
              const isBuy = String(t.signal || '').toUpperCase().includes('BUY');
              const spDec = (pair === 'XAUUSD' || pair === 'USDJPY' || pair === 'BTCUSDT') ? 2 : 5;
              const statusCls = t.status === 'WIN' ? 'win' : t.status === 'LOSS' ? 'loss' : t.status === 'TIMEOUT' ? 'pending' : 'info';
              const cleared = Number(t.cleared_threshold ?? 1) === 1;
              const holiday = Number(t.is_holiday_period ?? 0) === 1;
              const flags = [];
              if (!cleared) flags.push('<span class="status-pill">&lt;0.35</span>');
              if (holiday) flags.push('<span class="status-pill pending">Holiday</span>');
              if (t.sr_warning) flags.push(`<span class="status-pill pending" title="${escapeHtml(t.sr_warning)}">S/R</span>`);
              const rOut = t.r_outcome != null ? fmtSignedR(t.r_outcome) : '--';
              return `
                <tr>
                  <td class="mono" style="font-size:11px;white-space:nowrap;">${escapeHtml(fmtTimestamp(t.bar_open_utc))}</td>
                  <td class="mono" style="font-weight:600;white-space:nowrap;">${escapeHtml(pair)} / ${escapeHtml(t.timeframe || '15m')}</td>
                  <td class="mono" style="font-size:11px;">${escapeHtml(t.mode || '')}</td>
                  <td><span class="signal-badge ${isBuy ? 'sig-buy' : 'sig-sell'}">${escapeHtml(t.signal || '')}</span></td>
                  <td class="num mono" style="font-size:11px;">${t.prob_buy != null ? (Number(t.prob_buy) > 1 ? Number(t.prob_buy).toFixed(1) : (Number(t.prob_buy) * 100).toFixed(1)) : '--'}% / ${t.prob_sell != null ? (Number(t.prob_sell) > 1 ? Number(t.prob_sell).toFixed(1) : (Number(t.prob_sell) * 100).toFixed(1)) : '--'}%</td>
                  <td class="num mono" style="font-size:11px;white-space:nowrap;">${formatPrice(pair, t.entry_price)} / ${formatPrice(pair, t.stop_loss)} / ${formatPrice(pair, t.take_profit)}</td>
                  <td class="num mono" style="font-size:11px;">${t.mt5_spread != null ? Number(t.mt5_spread).toFixed(spDec) : '--'}</td>
                  <td><div style="display:flex;gap:4px;flex-wrap:wrap;">${flags.join('') || '<span class="text-muted" style="font-size:11px;">&mdash;</span>'}</div></td>
                  <td><span class="status-pill ${statusCls}">${escapeHtml(t.status || 'OPEN')}</span></td>
                  <td class="num mono ${t.r_outcome != null ? fmtRClass(t.r_outcome) : 'text-muted'}">${rOut}</td>
                </tr>
              `;
            }).join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  async function fetchSummary(silent = false) {
    if (loading || disposed) return;
    loading = true;
    try {
      const qs = excludeHoliday ? '?exclude_holiday=true' : '?exclude_holiday=false';
      const data = await api.get(`/shadow/summary${qs}`, { cache: 'no-store' });
      renderData(data);
    } catch (err) {
      if (!silent) showToast(`Shadow summary error: ${err.message}`, 'error');
      const meta = document.getElementById('shadow-filter-meta');
      if (meta) meta.textContent = `Offline / Error: ${err.message}`;
    } finally {
      loading = false;
    }
  }

  document.getElementById('shadow-refresh-btn')?.addEventListener('click', () => {
    fetchSummary(false);
  });

  document.getElementById('shadow-resolve-btn')?.addEventListener('click', async () => {
    if (resolving) return;
    resolving = true;
    const btn = document.getElementById('shadow-resolve-btn');
    if (btn) btn.disabled = true;
    try {
      const res = await api.post('/shadow/resolve', {});
      showToast(
        `Resolved ${res.resolved || 0} of ${res.checked || 0} open trades (${res.still_open || 0} still open).`,
        'success'
      );
      await fetchSummary(true);
    } catch (err) {
      showToast(`Resolve failed: ${err.message}`, 'error');
    } finally {
      resolving = false;
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById('shadow-holiday-tabs')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.pill-tab[data-holiday]');
    if (!btn) return;
    excludeHoliday = btn.dataset.holiday === 'normal';
    document.querySelectorAll('#shadow-holiday-tabs .pill-tab').forEach(el => {
      el.classList.toggle('active', el === btn);
    });
    fetchSummary(false);
  });

  await fetchSummary(true);

  return () => {
    disposed = true;
  };
}
