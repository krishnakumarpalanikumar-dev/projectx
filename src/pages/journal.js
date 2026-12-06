// ============================================
// Workspace 4: Risk & Journal
// Daily Drawdown Circuit Breaker + Full CRUD Trade Log
// ============================================

import { storage, STORAGE_KEYS } from '../utils/storage.js';
import { ASSETS, getAssetMeta, escapeHtml } from '../utils/assets.js';
import { icon } from '../utils/icons.js';
import {
  getRiskSettings,
  saveRiskSettings,
  computeDailyGuardStats,
  refreshDailyLossGuard,
} from '../main.js';

export async function renderJournal(container) {
  let statusFilter = 'all';

  function getTrades() {
    const arr = storage.get(STORAGE_KEYS.TRADE_JOURNAL);
    return Array.isArray(arr) ? arr : [];
  }

  function saveTrades(trades) {
    storage.set(STORAGE_KEYS.TRADE_JOURNAL, trades);
    refreshDailyLossGuard();
  }

  function exportCsv(trades) {
    const header = ['Date', 'Pair', 'Side', 'Entry', 'SL', 'TP', 'Lots', 'Status', 'PnL_USD', 'Notes'];
    const rows = trades.map(t => [
      t.date || '',
      t.symbol || t.pair || '',
      t.direction || '',
      t.entry ?? '',
      t.sl ?? '',
      t.tp ?? '',
      t.lots ?? t.size ?? '',
      t.status || 'open',
      t.pnl ?? 0,
      `"${String(t.notes || '').replace(/"/g, '""')}"`,
    ].join(','));
    const blob = new Blob([[header.join(','), ...rows].join('\n')], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `tradevision-journal-${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  function computeMetrics(trades) {
    const closed = trades.filter(t => t.status === 'win' || t.status === 'loss' || t.status === 'breakeven');
    const wins = closed.filter(t => t.status === 'win' || Number(t.pnl) > 0);
    const losses = closed.filter(t => t.status === 'loss' || Number(t.pnl) < 0);

    const netPnl = closed.reduce((acc, t) => acc + Number(t.pnl || 0), 0);
    const grossProfit = wins.reduce((acc, t) => acc + Math.max(0, Number(t.pnl || 0)), 0);
    const grossLoss = Math.abs(losses.reduce((acc, t) => acc + Math.min(0, Number(t.pnl || 0)), 0));
    const winRate = closed.length ? (wins.length / closed.length) * 100 : 0;
    const profitFactor = grossLoss > 0 ? grossProfit / grossLoss : grossProfit > 0 ? Infinity : 0;

    return {
      total: trades.length,
      openCount: trades.filter(t => t.status === 'open').length,
      closedCount: closed.length,
      winRate,
      netPnl,
      profitFactor,
    };
  }

  function renderView() {
    const trades = getTrades();
    const guard = computeDailyGuardStats();
    const metrics = computeMetrics(trades);
    const filtered = statusFilter === 'all' ? trades : trades.filter(t => (t.status || 'open') === statusFilter);

    const guardColor = guard.level === 'tripped'
      ? 'var(--bearish)'
      : guard.level === 'warning'
      ? 'var(--caution)'
      : 'var(--bullish)';

    container.innerHTML = `
      <div class="workspace-scroll">
        <div class="workspace-header">
          <div>
            <h1 class="workspace-title">Risk &amp; Journal</h1>
            <div class="workspace-subtitle">
              Daily drawdown circuit breaker, account risk parameters, and persistent local trade journal.
            </div>
          </div>
          <div style="display:flex;gap:8px;">
            <button class="btn btn-outline btn-sm" id="jrn-export-btn">
              ${icon('download', 13)} <span>Export CSV</span>
            </button>
          </div>
        </div>

        <!-- Daily Drawdown Circuit Breaker Bar -->
        <div class="guard-banner">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
            <div style="display:flex;align-items:center;gap:10px;">
              <span class="guard-badge ${guard.level}" style="cursor:default;">
                ${icon(guard.level === 'tripped' ? 'alert' : 'shield', 14)}
                <span>Daily Circuit Breaker: ${guard.level.toUpperCase()}</span>
              </span>
              <span class="mono" style="font-size:12.5px;color:var(--text-secondary);">
                Today Realized P&amp;L:
                <strong style="color:${guard.todayPnl >= 0 ? 'var(--bullish)' : 'var(--bearish)'};">
                  ${guard.todayPnl >= 0 ? '+' : '-'}$${Math.abs(guard.todayPnl).toFixed(2)}
                </strong>
                / Daily Loss Limit: <strong>-$${guard.maxDailyLossUsd.toFixed(2)} (${guard.settings.maxDailyLossPct}%)</strong>
              </span>
            </div>

            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
              <label style="font-size:11px;color:var(--text-secondary);display:flex;align-items:center;gap:6px;">
                Account $
                <input class="obs-input mono" id="guard-bal-input" type="number" min="100" step="100" value="${guard.settings.balance}" style="width:105px;height:28px;" />
              </label>
              <label style="font-size:11px;color:var(--text-secondary);display:flex;align-items:center;gap:6px;">
                Max Daily Loss %
                <input class="obs-input mono" id="guard-maxloss-input" type="number" min="1" max="25" step="0.5" value="${guard.settings.maxDailyLossPct}" style="width:74px;height:28px;" />
              </label>
              <button class="btn btn-outline btn-sm" id="guard-save-btn">Save Guard</button>
            </div>
          </div>

          <div class="prob-track" style="height:8px;">
            <div style="width:${guard.utilizationPct.toFixed(1)}%;height:100%;background:${guardColor};border-radius:999px;transition:width 0.3s ease;"></div>
          </div>
        </div>

        <!-- 4 Performance KPIs -->
        <div class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-label">Net P&amp;L</div>
            <div class="kpi-value ${metrics.netPnl >= 0 ? 'text-bullish' : 'text-bearish'}">
              ${metrics.netPnl >= 0 ? '+' : '-'}$${Math.abs(metrics.netPnl).toFixed(2)}
            </div>
            <div class="kpi-sub">${metrics.closedCount} closed trades</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Win Rate</div>
            <div class="kpi-value text-accent">${metrics.winRate.toFixed(1)}%</div>
            <div class="kpi-sub">Across settled journal entries</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Profit Factor</div>
            <div class="kpi-value">${metrics.profitFactor === Infinity ? '&infin;' : metrics.profitFactor.toFixed(2)}</div>
            <div class="kpi-sub">Gross win / gross loss</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Tracked Positions</div>
            <div class="kpi-value">${metrics.total}</div>
            <div class="kpi-sub">${metrics.openCount} currently open</div>
          </div>
        </div>

        <!-- Logger Form + CRUD Table -->
        <div class="journal-split">
          <form class="obs-card" id="jrn-form" style="display:flex;flex-direction:column;gap:11px;">
            <div style="font-size:13px;font-weight:700;margin-bottom:2px;">Log New Trade</div>

            <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
              <div class="field-group">
                <label class="field-label" for="jrn-pair">Symbol</label>
                <select class="obs-select" id="jrn-pair">
                  ${ASSETS.map(a => `<option value="${a.key}">${escapeHtml(a.symbol)}</option>`).join('')}
                </select>
              </div>
              <div class="field-group">
                <label class="field-label" for="jrn-side">Side</label>
                <select class="obs-select" id="jrn-side">
                  <option value="BUY">BUY (Long)</option>
                  <option value="SELL">SELL (Short)</option>
                </select>
              </div>
            </div>

            <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;">
              <div class="field-group">
                <label class="field-label" for="jrn-entry">Entry</label>
                <input class="obs-input mono" id="jrn-entry" type="number" step="any" placeholder="1.0950" required />
              </div>
              <div class="field-group">
                <label class="field-label" for="jrn-sl">Stop Loss</label>
                <input class="obs-input mono" id="jrn-sl" type="number" step="any" placeholder="1.0910" />
              </div>
              <div class="field-group">
                <label class="field-label" for="jrn-tp">Take Profit</label>
                <input class="obs-input mono" id="jrn-tp" type="number" step="any" placeholder="1.1030" />
              </div>
            </div>

            <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;">
              <div class="field-group">
                <label class="field-label" for="jrn-lots">Lots / Qty</label>
                <input class="obs-input mono" id="jrn-lots" type="number" step="0.01" value="0.25" />
              </div>
              <div class="field-group">
                <label class="field-label" for="jrn-status">Status</label>
                <select class="obs-select" id="jrn-status">
                  <option value="open">Open</option>
                  <option value="win">Win</option>
                  <option value="loss">Loss</option>
                  <option value="breakeven">Breakeven</option>
                </select>
              </div>
              <div class="field-group">
                <label class="field-label" for="jrn-pnl">P&amp;L ($)</label>
                <input class="obs-input mono" id="jrn-pnl" type="number" step="any" value="0" />
              </div>
            </div>

            <div class="field-group">
              <label class="field-label" for="jrn-notes">Execution Notes</label>
              <textarea class="obs-textarea" id="jrn-notes" placeholder="Setup confluence, session timing, execution discipline..."></textarea>
            </div>

            <button class="btn btn-primary btn-full" type="submit">
              ${icon('plus', 15)} <span>Add to Trade Journal</span>
            </button>
          </form>

          <div style="display:flex;flex-direction:column;gap:10px;min-width:0;">
            <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
              <div class="pill-tabs" id="jrn-status-filters">
                ${['all', 'open', 'win', 'loss', 'breakeven'].map(s => `
                  <button class="pill-tab ${s === statusFilter ? 'active' : ''}" data-status="${s}">
                    ${s.charAt(0).toUpperCase() + s.slice(1)}
                  </button>
                `).join('')}
              </div>
              <span class="mono text-muted" style="font-size:11px;">${filtered.length} entries shown</span>
            </div>

            <div class="terminal-table-wrap">
              <table class="terminal-table">
                <thead>
                  <tr>
                    <th>Date</th>
                    <th>Asset</th>
                    <th>Side</th>
                    <th>Entry</th>
                    <th>SL / TP</th>
                    <th>Lots</th>
                    <th>Status</th>
                    <th>P&amp;L ($)</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody id="jrn-tbody">
                  ${filtered.length ? filtered.map(t => {
                    const pnlVal = Number(t.pnl || 0);
                    const statusCls = t.status === 'win' ? 'win' : t.status === 'loss' ? 'loss' : 'pending';
                    return `
                      <tr data-id="${escapeHtml(t.id)}">
                        <td class="mono">${escapeHtml((t.date || t.timestamp || '').slice(0, 10))}</td>
                        <td>
                          <div style="font-weight:700;">${escapeHtml(t.symbol || getAssetMeta(t.pair).symbol)}</div>
                          <div style="font-size:10.5px;color:var(--text-muted);max-width:170px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${escapeHtml(t.notes || '')}">
                            ${escapeHtml(t.notes || '')}
                          </div>
                        </td>
                        <td><span class="signal-badge ${t.direction === 'SELL' ? 'sig-sell' : 'sig-buy'}">${escapeHtml(t.direction || 'BUY')}</span></td>
                        <td class="mono">${t.entry != null ? escapeHtml(String(t.entry)) : '--'}</td>
                        <td class="mono" style="font-size:11px;">
                          <span class="text-bearish">${t.sl != null ? escapeHtml(String(t.sl)) : '—'}</span> /
                          <span class="text-bullish">${t.tp != null ? escapeHtml(String(t.tp)) : '—'}</span>
                        </td>
                        <td class="mono">${t.lots ?? t.size ?? '--'}</td>
                        <td><span class="status-pill ${statusCls}">${escapeHtml(t.status || 'open')}</span></td>
                        <td class="mono ${pnlVal > 0 ? 'text-bullish' : pnlVal < 0 ? 'text-bearish' : 'text-secondary'}" style="font-weight:700;">
                          ${pnlVal >= 0 ? '+' : '-'}$${Math.abs(pnlVal).toFixed(2)}
                        </td>
                        <td>
                          <div style="display:flex;gap:4px;">
                            ${t.status === 'open' ? `
                              <button class="btn btn-bullish btn-sm jrn-close-btn" data-id="${escapeHtml(t.id)}" data-outcome="win" title="Mark Win">+</button>
                              <button class="btn btn-bearish btn-sm jrn-close-btn" data-id="${escapeHtml(t.id)}" data-outcome="loss" title="Mark Loss">-</button>
                            ` : ''}
                            <button class="btn btn-outline btn-sm jrn-edit-pnl-btn" data-id="${escapeHtml(t.id)}" title="Update P&amp;L">$</button>
                            <button class="btn btn-outline btn-sm jrn-del-btn" data-id="${escapeHtml(t.id)}" title="Delete">${icon('trash', 12)}</button>
                          </div>
                        </td>
                      </tr>
                    `;
                  }).join('') : `
                    <tr>
                      <td colspan="9" style="text-align:center;padding:28px;color:var(--text-secondary);">
                        No trades match this filter. Log one from the Terminal Execution Dock or the form on the left.
                      </td>
                    </tr>
                  `}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    `;

    bindEvents();
  }

  function bindEvents() {
    document.getElementById('guard-save-btn')?.addEventListener('click', () => {
      const bal = Number(document.getElementById('guard-bal-input')?.value || 10000);
      const maxLoss = Number(document.getElementById('guard-maxloss-input')?.value || 5);
      saveRiskSettings({
        balance: Math.max(100, bal),
        maxDailyLossPct: Math.min(50, Math.max(0.5, maxLoss)),
      });
      window.showToast?.('Updated Daily Loss Guard parameters', 'success');
      renderView();
    });

    document.getElementById('jrn-export-btn')?.addEventListener('click', () => {
      const trades = getTrades();
      if (!trades.length) {
        window.showToast?.('Journal is empty — nothing to export.', 'info');
        return;
      }
      exportCsv(trades);
    });

    document.getElementById('jrn-form')?.addEventListener('submit', (e) => {
      e.preventDefault();
      const pair = document.getElementById('jrn-pair')?.value || 'EURUSD';
      const side = document.getElementById('jrn-side')?.value || 'BUY';
      const entry = Number(document.getElementById('jrn-entry')?.value);
      const slRaw = document.getElementById('jrn-sl')?.value;
      const tpRaw = document.getElementById('jrn-tp')?.value;
      const lots = Number(document.getElementById('jrn-lots')?.value || 0.1);
      const status = document.getElementById('jrn-status')?.value || 'open';
      let pnl = Number(document.getElementById('jrn-pnl')?.value || 0);
      if (status === 'loss' && pnl > 0) pnl = -pnl;

      const trades = getTrades();
      trades.unshift({
        id: `tr_${Date.now()}`,
        date: new Date().toISOString().slice(0, 10),
        timestamp: new Date().toISOString(),
        pair,
        symbol: getAssetMeta(pair).symbol,
        direction: side,
        entry,
        sl: slRaw ? Number(slRaw) : null,
        tp: tpRaw ? Number(tpRaw) : null,
        size: lots,
        lots,
        pnl,
        status,
        notes: document.getElementById('jrn-notes')?.value?.trim() || '',
      });

      saveTrades(trades);
      window.showToast?.(`Added ${side} ${getAssetMeta(pair).symbol} to Trade Journal`, 'success');
      renderView();
    });

    document.getElementById('jrn-status-filters')?.addEventListener('click', (e) => {
      const btn = e.target.closest('.pill-tab[data-status]');
      if (!btn) return;
      statusFilter = btn.dataset.status;
      renderView();
    });

    document.getElementById('jrn-tbody')?.addEventListener('click', (e) => {
      const delBtn = e.target.closest('.jrn-del-btn');
      if (delBtn) {
        const next = getTrades().filter(t => t.id !== delBtn.dataset.id);
        saveTrades(next);
        window.showToast?.('Removed trade entry', 'info');
        renderView();
        return;
      }

      const closeBtn = e.target.closest('.jrn-close-btn');
      if (closeBtn) {
        const outcome = closeBtn.dataset.outcome;
        const guard = computeDailyGuardStats();
        const riskUsd = guard.settings.balance * (guard.settings.riskPct / 100);
        const suggested = outcome === 'win' ? (riskUsd * 2).toFixed(2) : (-riskUsd).toFixed(2);
        const input = window.prompt(`Enter realized P&L ($) for this ${outcome.toUpperCase()} trade:`, suggested);
        if (input === null) return;
        let pnlNum = Number(input);
        if (!Number.isFinite(pnlNum)) return;
        if (outcome === 'loss' && pnlNum > 0) pnlNum = -pnlNum;

        const trades = getTrades().map(t =>
          t.id === closeBtn.dataset.id ? { ...t, status: outcome, pnl: pnlNum } : t
        );
        saveTrades(trades);
        renderView();
        return;
      }

      const editBtn = e.target.closest('.jrn-edit-pnl-btn');
      if (editBtn) {
        const trades = getTrades();
        const current = trades.find(t => t.id === editBtn.dataset.id);
        if (!current) return;
        const input = window.prompt('Update realized P&L ($):', String(current.pnl ?? 0));
        if (input === null) return;
        const val = Number(input);
        if (!Number.isFinite(val)) return;
        current.pnl = val;
        if (current.status === 'open') {
          current.status = val > 0 ? 'win' : val < 0 ? 'loss' : 'breakeven';
        }
        saveTrades(trades);
        renderView();
      }
    });
  }

  renderView();
  return () => {};
}
