// ============================================
// Workspace 1: Trading Terminal
// 3-Column Obsidian Institutional Layout
// ============================================

import { createChart, CandlestickSeries, LineSeries } from 'lightweight-charts';
import { api } from '../utils/api.js';
import { analyzeChart } from '../utils/gemini.js';
import { saveAnalysisToHistory, storage, STORAGE_KEYS } from '../utils/storage.js';
import { setChatAnalysis, processMessage, getChatHistory, clearChatHistory } from '../utils/chatbot.js';
import {
  ASSETS,
  getAssetMeta,
  getContractSpec,
  formatPrice,
  getSignalBadgeClass,
  formatDataAge,
  computePositionSizing,
  escapeHtml,
} from '../utils/assets.js';
import { icon } from '../utils/icons.js';
import { appState, getRiskSettings, saveRiskSettings, refreshDailyLossGuard } from '../main.js';

// In-memory session caches
const watchlistQuotes = {};
let lastVisionUpload = null; // { base64, mimeType, fileName, dataUrl, uploadId, visualBias, status, statusMessage, pixelSummary }
let currentImageLoggedId = null;

function detectPairFromFilename(fileName) {
  if (!fileName) return null;
  const upper = String(fileName).toUpperCase();
  const compact = upper.replace(/[\/\-_\s.]+/g, '');
  const pairTokens = [
    ['XAUUSD', 'XAUUSD'],
    ['GOLD', 'XAUUSD'],
    ['EURUSD', 'EURUSD'],
    ['GBPUSD', 'GBPUSD'],
    ['USDJPY', 'USDJPY'],
    ['AUDUSD', 'AUDUSD'],
    ['BTCUSDT', 'BTCUSDT'],
    ['BTCUSD', 'BTCUSDT'],
    ['AAPL', 'AAPL'],
    ['NVDA', 'NVDA'],
    ['TSLA', 'TSLA'],
    ['MSFT', 'MSFT'],
    ['AMZN', 'AMZN'],
    ['GOOGL', 'GOOGL'],
  ];
  for (const [token, mapped] of pairTokens) {
    if (token === 'GOLD') {
      if (/(?:^|[^A-Z0-9])GOLD(?:$|[^A-Z0-9])/.test(upper) || compact.includes('GOLD')) {
        return mapped;
      }
    } else if (compact.includes(token)) {
      return mapped;
    }
  }
  return null;
}

function detectTimeframeFromFilename(fileName) {
  if (!fileName) return null;
  const lower = String(fileName).toLowerCase();
  const stdMatch = lower.match(/(?:^|[^a-z0-9])(15m|5m|1h|4h|1d)(?:$|[^a-z0-9])/);
  if (stdMatch) return stdMatch[1];
  const mtMatch = lower.match(/(?:^|[^a-z0-9])(m15|m5|h1|h4|d1)(?:$|[^a-z0-9])/);
  if (mtMatch) {
    const map = { m5: '5m', m15: '15m', h1: '1h', h4: '4h', d1: '1d' };
    return map[mtMatch[1]] || null;
  }
  return null;
}

function calculateEmaArray(candles, period = 20) {
  if (!candles.length) return [];
  const k = 2 / (period + 1);
  let ema = candles[0].close;
  return candles.map((c, idx) => {
    ema = idx === 0 ? c.close : c.close * k + ema * (1 - k);
    return { time: c.time, value: ema };
  });
}

function parseCandleTimestamp(dtStr) {
  const ms = Date.parse(dtStr);
  if (!Number.isFinite(ms)) return null;
  return Math.floor(ms / 1000);
}

function formatMarkdownChat(text) {
  return escapeHtml(text).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
}

export async function renderTerminal(container, opts = {}) {
  let disposed = false;
  let activeFilter = 'all';
  let activePair = opts.pair || appState.activePair || 'EURUSD';
  let activeTimeframe = opts.timeframe || appState.activeTimeframe || '1h';
  let viewMode = opts.mode === 'vision' ? 'vision' : 'chart';
  let dockTab = 'execution'; // 'execution' | 'copilot'
  let latestAnalysis = null;
  let currentLivePrice = null;
  let activeDataSource = 'yfinance'; // 'mt5_live' | 'yfinance'
  let chartLoadToken = 0;
  let analysisToken = 0;

  appState.activePair = activePair;
  appState.activeTimeframe = activeTimeframe;

  const riskInit = getRiskSettings();

  container.innerHTML = `
    <div class="terminal-shell">
      <!-- Column 1: Watchlist (250px) -->
      <aside class="watchlist-pane">
        <div class="watchlist-header">
          <div class="watchlist-title-row">
            <span>Watchlist (${ASSETS.length})</span>
            <button class="btn btn-ghost btn-sm" id="wl-refresh-btn" title="Refresh Watchlist" style="height:22px;padding:0 6px;">
              ${icon('refresh', 13)}
            </button>
          </div>
          <div class="pill-tabs" id="wl-filter-tabs">
            <button class="pill-tab active" data-cat="all">All</button>
            <button class="pill-tab" data-cat="fx">FX</button>
            <button class="pill-tab" data-cat="crypto">Crypto</button>
            <button class="pill-tab" data-cat="stocks">Stocks</button>
          </div>
        </div>
        <div class="watchlist-list" id="wl-list"></div>
      </aside>

      <!-- Column 2: Center Chart & AI Confluence Deck -->
      <section class="center-deck">
        <div class="chart-toolbar">
          <div class="chart-toolbar-left">
            <div class="pair-ticker-badge">
              <span class="pair-ticker-symbol" id="term-pair-symbol">--</span>
              <span class="pair-ticker-price" id="term-live-price">--</span>
              <span class="mono text-muted" style="font-size:11px;" id="term-pair-chg">--</span>
              <span class="feed-source-pill" id="term-feed-pill" style="font-size:10px;padding:2px 8px;border-radius:9999px;font-weight:600;letter-spacing:0.03em;margin-left:6px;white-space:nowrap;align-self:center;"></span>
            </div>
            <div class="tf-group" id="term-tf-group">
              ${['5m', '15m', '1h', '4h', '1d'].map(tf => `
                <button class="tf-btn ${tf === activeTimeframe ? 'active' : ''}" data-tf="${tf}">${tf}</button>
              `).join('')}
              <button class="tf-btn" id="term-reset-view-btn" type="button" title="Reset Price &amp; Time Scale (Auto-Fit)" style="margin-left:4px;border-color:var(--border-subtle);color:var(--accent-primary);">Auto</button>
            </div>
          </div>

          <div class="chart-toolbar-right">
            <div class="seg-control" id="term-mode-toggle">
              <button class="seg-btn ${viewMode === 'chart' ? 'active' : ''}" data-mode="chart">
                ${icon('chart', 13)} <span>Live Chart</span>
              </button>
              <button class="seg-btn ${viewMode === 'vision' ? 'active' : ''}" data-mode="vision">
                ${icon('image', 13)} <span>Screenshot Vision</span>
              </button>
            </div>
            <button class="btn btn-outline btn-sm" id="term-upload-btn" title="Upload Chart Screenshot">
              ${icon('upload', 13)} <span>Upload Chart</span>
            </button>
            <button class="btn btn-primary btn-sm" id="term-analyze-btn">
              ${icon('sparkles', 13)} <span>Analyze Setup</span>
            </button>
            <input type="file" id="term-file-input" accept="image/png,image/jpeg,image/webp" hidden />
          </div>
        </div>

        <div class="chart-stage">
          <!-- Live Chart Mount -->
          <div id="term-live-wrap" style="display:${viewMode === 'chart' ? 'flex' : 'none'};flex-direction:column;position:relative;flex:1;width:100%;height:100%;min-height:360px;">
            <div class="chart-overlay-legend" id="term-chart-legend">
              <span class="mono" style="font-weight:700;" id="legend-symbol">${escapeHtml(getAssetMeta(activePair).symbol)}</span>
              <span class="text-accent mono">EMA-20</span>
              <span class="text-muted mono" id="legend-ohlc">Hover candles for OHLC</span>
            </div>
            <div class="tv-chart-mount" id="tv-chart-mount"></div>
            <div class="chart-loading-mask" id="term-chart-loading">
              <span class="spinner"></span>
              <span>Loading OHLC candles...</span>
            </div>
          </div>

          <!-- Screenshot Vision Stage -->
          <div class="vision-stage ${viewMode === 'vision' ? 'active' : ''}" id="term-vision-stage">
            <div class="vision-context-bar" id="vision-context-bar">
              <div class="vision-context-controls">
                <span style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:var(--text-secondary);">Chart Context</span>
                <select class="obs-select vision-pair-select" id="vision-pair-select" aria-label="Screenshot Pair">
                  ${ASSETS.map(a => `<option value="${a.key}" ${a.key === activePair ? 'selected' : ''}>${escapeHtml(a.symbol)} — ${escapeHtml(a.name)}</option>`).join('')}
                </select>
                <div class="tf-group" id="vision-tf-group">
                  ${['5m', '15m', '1h'].map(tf => `
                    <button type="button" class="tf-btn ${tf === activeTimeframe ? 'active' : ''}" data-tf="${tf}">${tf}</button>
                  `).join('')}
                </div>
              </div>
              <span class="mono text-muted" style="font-size:11px;">Switch pair/TF for instant MT5 re-scan</span>
            </div>

            <div class="vision-dropzone" id="term-vision-dropzone">
              <div style="width:42px;height:42px;border-radius:10px;background:var(--accent-muted);border:1px solid rgba(56,189,248,0.3);display:flex;align-items:center;justify-content:center;color:var(--accent-primary);">
                ${icon('upload', 20)}
              </div>
              <div style="font-size:14px;font-weight:600;color:var(--text-primary);">
                Drop TradingView / MetaTrader screenshot or press <kbd class="kbd-shortcut">Ctrl+V</kbd>
              </div>
              <div style="font-size:12px;color:var(--text-secondary);max-width:440px;">
                Supports PNG, JPG, and WebP (max 10 MB). Filename symbol/timeframe auto-detects; every chart scans live MT5 levels and saves to the <strong>LightGBM Training Log</strong>.
              </div>
              <button class="btn btn-outline btn-sm" type="button" id="vision-browse-btn">Browse Image File</button>
            </div>

            <div class="vision-preview-card" id="vision-preview-card" style="display:none;">
              <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
                <div style="display:flex;align-items:center;gap:8px;">
                  <span class="status-pill info" id="vision-log-badge">
                    ${icon('check', 12)} <span>Ready — will save to LightGBM Training Log</span>
                  </span>
                  <span class="mono text-muted" style="font-size:11px;" id="vision-filename"></span>
                </div>
                <div style="display:flex;align-items:center;gap:6px;">
                  <button class="btn btn-primary btn-sm" id="vision-run-btn">
                    ${icon('sparkles', 13)} <span>Scan &amp; Analyze Setup</span>
                  </button>
                  <button class="btn btn-ghost btn-sm" id="vision-clear-btn">Clear</button>
                </div>
              </div>
              <img id="vision-preview-img" class="vision-preview-img" alt="Uploaded chart screenshot preview" />

              <!-- Decisive Screenshot Trade Verdict Card -->
              <div class="vision-verdict-card" id="vision-verdict-card" style="display:none;">
                <div class="vision-verdict-header">
                  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                    <span class="vision-verdict-badge buy" id="vision-verdict-dir">BUY</span>
                    <span class="status-pill win" id="vision-verdict-grade">HIGH CONVICTION</span>
                    <span class="shadow-unproven-badge" id="vision-verdict-unproven" style="display:none;" title="Shadow research model only — use for confluence, position sizing, and journaling; NOT a verified live trading edge.">SHADOW MODE &mdash; UNPROVEN</span>
                    <span class="mono text-muted" style="font-size:11px;" id="vision-verdict-context">--</span>
                  </div>
                  <div style="display:flex;align-items:center;gap:8px;">
                    <span class="mono text-secondary" style="font-size:11px;" id="vision-verdict-prob">ML --%</span>
                    <span class="status-pill info" id="vision-verdict-feed">--</span>
                  </div>
                </div>
                <div class="vision-verdict-grid">
                  <div class="vision-verdict-cell">
                    <div class="vision-verdict-label">Entry Price</div>
                    <div class="vision-verdict-val text-accent" id="vision-verdict-entry">--</div>
                    <div class="vision-verdict-sub" id="vision-verdict-entry-sub">Market</div>
                  </div>
                  <div class="vision-verdict-cell">
                    <div class="vision-verdict-label">Stop Loss (1.5x ATR)</div>
                    <div class="vision-verdict-val text-bearish" id="vision-verdict-sl">--</div>
                    <div class="vision-verdict-sub" id="vision-verdict-sl-sub">--</div>
                  </div>
                  <div class="vision-verdict-cell">
                    <div class="vision-verdict-label">Take Profit (3.0x ATR)</div>
                    <div class="vision-verdict-val text-bullish" id="vision-verdict-tp">--</div>
                    <div class="vision-verdict-sub">1:2 R:R Target</div>
                  </div>
                  <div class="vision-verdict-cell">
                    <div class="vision-verdict-label">MT5 Lot Size (0.01)</div>
                    <div class="vision-verdict-val text-accent" id="vision-verdict-lots">--</div>
                    <div class="vision-verdict-sub" id="vision-verdict-lots-sub">--</div>
                  </div>
                </div>
                <div class="verdict-meta-strip" id="vision-verdict-meta-strip">
                  <span class="status-pill" id="vision-verdict-spread">Spread: --</span>
                  <span class="status-pill" id="vision-verdict-h1" style="display:none;">H1: --</span>
                  <span class="status-pill info" id="vision-verdict-session" style="display:none;">Session: --</span>
                  <span class="status-pill pending" id="vision-verdict-sr" style="display:none;">--</span>
                </div>
                <div style="font-size:11px;color:var(--text-secondary);line-height:1.45;" id="vision-verdict-note"></div>
              </div>

              <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;padding-top:2px;">
                <span class="status-pill info" id="vision-upload-status-pill">Ready — select or paste a screenshot</span>
              </div>
            </div>
          </div>
        </div>

        <!-- Bottom Confluence Strip -->
        <div class="confluence-strip" id="term-confluence-strip">
          <div class="confluence-top-row">
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
              <span class="signal-badge sig-hold" id="conf-signal-badge">HOLD</span>
              <span class="status-pill" id="conf-h1-pill" style="display:none;">H1 Bias: --</span>
              <span class="status-pill info" id="conf-session-pill" style="display:none;">IST Session: --</span>
              <span class="status-pill pending" id="conf-sr-pill" style="display:none;">S/R Caution</span>
              <span class="status-pill" id="conf-model-pill" style="display:none;">model: --</span>
              <div style="min-width:170px;">
                <div style="display:flex;justify-content:space-between;font-size:11px;margin-bottom:3px;gap:8px;">
                  <span class="text-secondary" id="conf-ml-label">LightGBM Win Prob</span>
                  <span class="mono" style="font-weight:700;" id="conf-ml-prob">--%</span>
                </div>
                <div class="prob-track">
                  <div class="prob-fill" id="conf-ml-bar" style="width:0%;"></div>
                </div>
              </div>
            </div>

            <div class="confluence-metrics-row">
              <div class="conf-metric">
                <span class="conf-metric-label">RSI(14)</span>
                <span class="conf-metric-val" id="conf-rsi">--</span>
              </div>
              <div class="conf-metric">
                <span class="conf-metric-label">MACD</span>
                <span class="conf-metric-val" id="conf-macd">--</span>
              </div>
              <div class="conf-metric">
                <span class="conf-metric-label">EMA-20</span>
                <span class="conf-metric-val" id="conf-ema20">--</span>
              </div>
              <div class="conf-metric">
                <span class="conf-metric-label">MT5 Spread</span>
                <span class="conf-metric-val" id="conf-spread">--</span>
              </div>
              <div class="conf-metric">
                <span class="conf-metric-label">UTC Age</span>
                <span class="conf-metric-val" id="conf-age">--</span>
              </div>
            </div>
          </div>

          <div class="confluence-reasons" id="conf-reasons">
            <div class="reason-line">
              <span class="reason-dot"></span>
              <span>Select a symbol or click Analyze Setup to run LightGBM + structural confluence.</span>
            </div>
          </div>
        </div>
      </section>

      <!-- Column 3: Right Execution & Copilot Dock (340px) -->
      <aside class="execution-dock">
        <div class="dock-header">
          <div class="seg-control" style="width:100%;" id="dock-tab-toggle">
            <button class="seg-btn active" data-dock="execution" style="flex:1;justify-content:center;">Execution &amp; Risk</button>
            <button class="seg-btn" data-dock="copilot" style="flex:1;justify-content:center;">AI Copilot</button>
          </div>
        </div>

        <div class="dock-body" id="dock-execution-pane">
          <div style="display:flex;align-items:center;justify-content:space-between;">
            <span style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:var(--text-secondary);">Trade Levels</span>
            <span class="mono text-muted" style="font-size:11px;" id="exec-pair-label">--</span>
          </div>

          <div id="xau-futures-banner" style="display:none;background:var(--caution-muted);border:1px solid rgba(245,158,11,0.42);color:var(--caution);border-radius:var(--radius-sm);padding:8px 10px;font-size:11px;line-height:1.45;font-weight:600;">
            &#9888; yfinance Gold Futures (GC=F) active (~$35 above Spot Gold). Open Octa/JustMarkets MT5 before executing live XAU/USD trades.
          </div>

          <div class="levels-2x2">
            <div class="level-box">
              <div class="level-label">Entry</div>
              <div class="level-value text-accent" id="exec-entry">--</div>
            </div>
            <div class="level-box">
              <div class="level-label">Stop Loss</div>
              <div class="level-value text-bearish" id="exec-sl">N/A</div>
            </div>
            <div class="level-box">
              <div class="level-label">Take Profit</div>
              <div class="level-value text-bullish" id="exec-tp">N/A</div>
            </div>
            <div class="level-box">
              <div class="level-label">Risk : Reward</div>
              <div class="level-value" id="exec-rr">N/A</div>
            </div>
          </div>

          <div class="obs-card-elevated" style="display:flex;flex-direction:column;gap:10px;">
            <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:var(--text-secondary);">Position Sizing</div>
            <div class="field-group">
              <label class="field-label" for="risk-balance-input">Account Balance ($)</label>
              <input class="obs-input mono" type="number" id="risk-balance-input" min="100" step="100" value="${riskInit.balance}" />
            </div>
            <div class="field-group">
              <div style="display:flex;justify-content:space-between;align-items:center;">
                <label class="field-label" for="risk-pct-range">Risk per Trade</label>
                <span class="mono text-accent" style="font-size:12px;font-weight:700;" id="risk-pct-display">${riskInit.riskPct.toFixed(1)}%</span>
              </div>
              <input class="obs-range" type="range" id="risk-pct-range" min="0.5" max="3.0" step="0.1" value="${riskInit.riskPct}" />
            </div>
          </div>

          <div class="sizing-summary">
            <div class="sizing-row" style="font-size:14px;">
              <span class="text-secondary">MT5 Lot Size</span>
              <span class="mono text-accent" style="font-weight:700;font-size:15px;" id="size-lots">--</span>
            </div>
            <div class="sizing-row">
              <span class="text-secondary">Contract Exposure</span>
              <span class="mono" style="font-weight:700;" id="size-exposure">--</span>
            </div>
            <div class="sizing-row">
              <span class="text-secondary">SL Distance</span>
              <span class="mono" style="font-weight:700;" id="size-sl-pips">--</span>
            </div>
            <div class="sizing-row">
              <span class="text-secondary">Actual Risk ($)</span>
              <span class="mono text-bearish" style="font-weight:700;" id="size-actual-risk">--</span>
            </div>
            <div class="sizing-row">
              <span class="text-secondary">Target Profit ($)</span>
              <span class="mono text-bullish" style="font-weight:700;" id="size-target-profit">--</span>
            </div>
            <div id="size-warning" style="display:none;font-size:11px;color:var(--caution);background:var(--caution-muted);border:1px solid rgba(245,158,11,0.35);border-radius:5px;padding:6px 8px;font-weight:600;"></div>
          </div>

          <button class="btn btn-bullish btn-full" id="exec-log-trade-btn">
            ${icon('plus', 15)} <span>Log Trade to Journal</span>
          </button>

          <div style="font-size:11px;color:var(--text-muted);line-height:1.45;" id="exec-sizing-note">
            ATR 1.5x Stop Loss / 3.0x Take Profit (1:2 R:R). On HOLD signals, wait for aligned LightGBM confluence.
          </div>
        </div>

        <div class="dock-body" id="dock-copilot-pane" style="display:none;padding:12px;">
          <div class="copilot-wrap">
            <div class="copilot-chips" id="copilot-chips">
              <button type="button" class="copilot-chip" data-prompt="What do you see in the chart?">Summary</button>
              <button type="button" class="copilot-chip" data-prompt="Should I enter this trade?">Should I trade?</button>
              <button type="button" class="copilot-chip" data-prompt="Where should I place stop loss?">SL &amp; TP</button>
              <button type="button" class="copilot-chip" data-prompt="Explain RSI and MACD">RSI / MACD</button>
            </div>
            <div class="copilot-messages" id="copilot-messages"></div>
            <form class="copilot-input-row" id="copilot-form">
              <input type="text" class="obs-input" id="copilot-input" placeholder="Ask Copilot about this setup..." autocomplete="off" />
              <button type="submit" class="btn btn-primary" style="padding:0 11px;" title="Send">
                ${icon('send', 14)}
              </button>
            </form>
          </div>
        </div>
      </aside>
    </div>
  `;

  // ── Lightweight Charts v5 Setup ──────────────
  const chartMount = document.getElementById('tv-chart-mount');
  const chart = createChart(chartMount, {
    layout: {
      background: { color: '#090A0F' },
      textColor: '#9CA3AF',
      fontFamily: "'JetBrains Mono', monospace",
      fontSize: 11,
    },
    grid: {
      vertLines: { color: 'rgba(255, 255, 255, 0.04)' },
      horzLines: { color: 'rgba(255, 255, 255, 0.04)' },
    },
    crosshair: {
      mode: 1,
      vertLine: { color: 'rgba(56, 189, 248, 0.45)', labelBackgroundColor: '#181B24' },
      horzLine: { color: 'rgba(56, 189, 248, 0.45)', labelBackgroundColor: '#181B24' },
    },
    rightPriceScale: {
      borderColor: 'rgba(255, 255, 255, 0.08)',
      autoScale: true,
      scaleMargins: { top: 0.1, bottom: 0.1 },
    },
    timeScale: {
      borderColor: 'rgba(255, 255, 255, 0.08)',
      timeVisible: true,
      secondsVisible: false,
      rightOffset: 6,
      minBarSpacing: 2,
    },
  });

  const candleSeries = chart.addSeries(CandlestickSeries, {
    upColor: '#10B981',
    downColor: '#F43F5E',
    borderVisible: false,
    wickUpColor: '#10B981',
    wickDownColor: '#F43F5E',
  });

  const emaSeries = chart.addSeries(LineSeries, {
    color: '#38BDF8',
    lineWidth: 2,
    priceLineVisible: false,
    lastValueVisible: true,
  });

  let activePriceLines = [];

  function resetChartView() {
    try {
      chart.priceScale('right').applyOptions({
        autoScale: true,
        scaleMargins: { top: 0.1, bottom: 0.1 },
      });
      chart.timeScale().applyOptions({ rightOffset: 6 });
      chart.timeScale().fitContent();
    } catch {
      // ignore if chart disposed
    }
  }

  function clearChartPriceLines() {
    for (const pl of activePriceLines) {
      try {
        candleSeries.removePriceLine(pl);
      } catch {
        // ignore if already removed
      }
    }
    activePriceLines = [];
  }

  function applyChartLevels(pair, analysis) {
    clearChartPriceLines();
    if (!analysis || !analysis.signals) return;
    const { entry_price, stop_loss, take_profit_1, recommendation } = analysis.signals;
    const addLine = (price, title, color, lineStyle = 2) => {
      if (price == null || isNaN(Number(price))) return;
      const pl = candleSeries.createPriceLine({
        price: Number(price),
        color,
        lineWidth: 1,
        lineStyle,
        axisLabelVisible: true,
        title,
      });
      activePriceLines.push(pl);
    };

    if (entry_price != null && !isNaN(Number(entry_price))) {
      addLine(entry_price, `ENTRY (${recommendation || 'LIVE'})`, '#38BDF8', 2);
    }
    if (stop_loss != null && !isNaN(Number(stop_loss))) {
      addLine(stop_loss, 'SL', '#F43F5E', 2);
    }
    if (take_profit_1 != null && !isNaN(Number(take_profit_1))) {
      addLine(take_profit_1, 'TP (1:2)', '#10B981', 2);
    }
  }

  // Responsive chart sizing via ResizeObserver
  const resizeObserver = new ResizeObserver((entries) => {
    if (disposed) return;
    for (const entry of entries) {
      const { width, height } = entry.contentRect;
      if (width > 0 && height > 0) {
        chart.applyOptions({ width: Math.floor(width), height: Math.floor(height) });
      }
    }
  });
  resizeObserver.observe(chartMount);

  chart.subscribeCrosshairMove((param) => {
    const legendOhlc = document.getElementById('legend-ohlc');
    if (!legendOhlc) return;
    if (!param || !param.time || !param.seriesData) return;
    const bar = param.seriesData.get(candleSeries);
    if (bar && bar.open != null) {
      legendOhlc.textContent = `O ${formatPrice(activePair, bar.open)}  H ${formatPrice(activePair, bar.high)}  L ${formatPrice(activePair, bar.low)}  C ${formatPrice(activePair, bar.close)}`;
    }
  });

  // ── Watchlist Rendering & Fetching ───────────
  function renderWatchlist() {
    const listEl = document.getElementById('wl-list');
    if (!listEl) return;

    const filtered = activeFilter === 'all'
      ? ASSETS
      : ASSETS.filter(a => a.category === activeFilter);

    listEl.innerHTML = filtered.map(asset => {
      const q = watchlistQuotes[asset.key];
      const priceText = q?.price != null ? formatPrice(asset.key, q.price) : '--';
      const chgPct = q?.changePct;
      const chgClass = chgPct == null ? 'text-muted' : chgPct >= 0 ? 'text-bullish' : 'text-bearish';
      const chgText = chgPct == null ? '--' : `${chgPct >= 0 ? '+' : ''}${chgPct.toFixed(2)}%`;

      return `
        <button class="watch-row ${asset.key === activePair ? 'active' : ''}" data-pair="${asset.key}">
          <div>
            <div class="watch-sym">${escapeHtml(asset.symbol)}</div>
            <div class="watch-name">${escapeHtml(asset.name)}</div>
          </div>
          <div class="watch-right">
            <div class="watch-price">${priceText}</div>
            <div class="watch-chg ${chgClass}">${chgText}</div>
          </div>
        </button>
      `;
    }).join('');
  }

  async function hydrateWatchlist(force = false) {
    const queue = ASSETS.map(a => a.key);
    const worker = async () => {
      while (queue.length && !disposed) {
        const pair = queue.shift();
        if (!force && watchlistQuotes[pair]?.ts && Date.now() - watchlistQuotes[pair].ts < 30000) {
          continue;
        }
        try {
          const [priceRes, dailyRes] = await Promise.all([
            api.get(`/market/price/${pair}`),
            api.get(`/market/ohlc/${pair}?interval=1d&limit=2`).catch(() => null),
          ]);
          const price = priceRes?.price;
          let changePct = null;
          const candles = dailyRes?.candles || [];
          if (candles.length >= 2 && candles[candles.length - 2].close > 0 && price != null) {
            const prevClose = Number(candles[candles.length - 2].close);
            changePct = ((price - prevClose) / prevClose) * 100;
          }
          watchlistQuotes[pair] = {
            price,
            changePct,
            dataSource: priceRes?.data_source || dailyRes?.data_source || null,
            ts: Date.now(),
          };
          if (!disposed) {
            renderWatchlist();
            if (pair === activePair) {
              if (priceRes?.data_source) activeDataSource = priceRes.data_source;
              updateHeaderTicker();
            }
          }
        } catch {
          // keep graceful fallback
        }
      }
    };
    await Promise.all([worker(), worker(), worker(), worker()]);
  }

  function updateGoldSafetyBanner() {
    const banner = document.getElementById('xau-futures-banner');
    if (banner) {
      banner.style.display = (activePair === 'XAUUSD' && activeDataSource !== 'mt5_live') ? 'block' : 'none';
    }
  }

  function updateHeaderTicker() {
    const meta = getAssetMeta(activePair);
    const symEl = document.getElementById('term-pair-symbol');
    const pxEl = document.getElementById('term-live-price');
    const chgEl = document.getElementById('term-pair-chg');
    const legEl = document.getElementById('legend-symbol');
    const execLabel = document.getElementById('exec-pair-label');
    const feedPill = document.getElementById('term-feed-pill');

    if (symEl) symEl.textContent = meta.symbol;
    if (legEl) legEl.textContent = `${meta.symbol} • ${activeTimeframe}`;
    if (execLabel) execLabel.textContent = `${meta.symbol} (${activeTimeframe})`;
    updateGoldSafetyBanner();

    // Feed source pill
    if (feedPill) {
      if (activeDataSource === 'mt5_live') {
        feedPill.textContent = 'MT5 Broker Live';
        feedPill.style.background = 'rgba(16, 185, 129, 0.15)';
        feedPill.style.color = '#10B981';
        feedPill.style.border = '1px solid rgba(16, 185, 129, 0.3)';
      } else {
        feedPill.textContent = 'yfinance Feed';
        feedPill.style.background = 'rgba(56, 189, 248, 0.10)';
        feedPill.style.color = '#38BDF8';
        feedPill.style.border = '1px solid rgba(56, 189, 248, 0.2)';
      }
    }

    const q = watchlistQuotes[activePair];
    const px = currentLivePrice ?? q?.price;
    if (pxEl) pxEl.textContent = px != null ? formatPrice(activePair, px) : '--';
    if (chgEl) {
      if (q?.changePct != null) {
        chgEl.textContent = `${q.changePct >= 0 ? '+' : ''}${q.changePct.toFixed(2)}% (24h)`;
        chgEl.className = `mono ${q.changePct >= 0 ? 'text-bullish' : 'text-bearish'}`;
      } else {
        chgEl.textContent = '';
      }
    }
  }

  // ── Chart Loading ────────────────────────────
  async function loadChartData(pair, tf, clearPrevious = false) {
    const myToken = ++chartLoadToken;
    const mask = document.getElementById('term-chart-loading');
    if (mask) mask.classList.add('active');
    clearChartPriceLines();

    const legendOhlc = document.getElementById('legend-ohlc');
    if (legendOhlc) legendOhlc.textContent = 'Hover candles for OHLC';

    if (clearPrevious) {
      candleSeries.setData([]);
      emaSeries.setData([]);
    }

    try {
      const res = await api.get(`/market/ohlc/${pair}?interval=${encodeURIComponent(tf)}&limit=150`);
      if (disposed || myToken !== chartLoadToken || pair !== activePair) return;

      // Track feed source from backend response
      if (res?.data_source) {
        activeDataSource = res.data_source;
        updateHeaderTicker();
      }

      const raw = res?.candles || [];
      const seen = new Set();
      const parsed = [];
      for (const c of raw) {
        const t = parseCandleTimestamp(c.datetime);
        const o = Number(c.open);
        const h = Number(c.high);
        const l = Number(c.low);
        const cl = Number(c.close);
        if (
          t === null ||
          seen.has(t) ||
          !Number.isFinite(o) || o <= 0 ||
          !Number.isFinite(h) || h <= 0 ||
          !Number.isFinite(l) || l <= 0 ||
          !Number.isFinite(cl) || cl <= 0
        ) {
          continue;
        }
        seen.add(t);
        parsed.push({ time: t, open: o, high: h, low: l, close: cl });
      }
      parsed.sort((a, b) => a.time - b.time);

      const meta = getAssetMeta(pair);
      const precision = meta.decimals;
      const fmt = {
        type: 'price',
        precision,
        minMove: 1 / Math.pow(10, precision),
      };
      candleSeries.applyOptions({ priceFormat: fmt });
      emaSeries.applyOptions({ priceFormat: fmt });

      if (parsed.length) {
        candleSeries.setData(parsed);
        emaSeries.setData(calculateEmaArray(parsed, 20));
        resetChartView();
        requestAnimationFrame(() => {
          if (!disposed && myToken === chartLoadToken) resetChartView();
        });
        currentLivePrice = parsed[parsed.length - 1].close;
        updateHeaderTicker();
      } else {
        window.showToast?.(`No candle bars returned for ${meta.symbol} (${tf}).`, 'info');
      }
    } catch (err) {
      if (!disposed && myToken === chartLoadToken) {
        window.showToast?.(`Chart error for ${pair}: ${err.message}`, 'error');
      }
    } finally {
      if (mask && !disposed && myToken === chartLoadToken) {
        mask.classList.remove('active');
      }
    }
  }

  // ── Update Confluence & Execution Dock ───────
  function updateExecutionDock() {
    const balanceEl = document.getElementById('risk-balance-input');
    const riskEl = document.getElementById('risk-pct-range');
    const bal = Number(balanceEl?.value || 10000);
    const riskPct = Number(riskEl?.value || 1.0);

    const entryEl = document.getElementById('exec-entry');
    const slEl = document.getElementById('exec-sl');
    const tpEl = document.getElementById('exec-tp');
    const rrEl = document.getElementById('exec-rr');
    const lotsEl = document.getElementById('size-lots');
    const exposureEl = document.getElementById('size-exposure');
    const slPipsEl = document.getElementById('size-sl-pips');
    const actualRiskEl = document.getElementById('size-actual-risk');
    const targetProfitEl = document.getElementById('size-target-profit');
    const warningEl = document.getElementById('size-warning');

    const spec = getContractSpec(activePair);
    const sig = latestAnalysis?.signals;
    const isHold = !sig || sig.recommendation === 'HOLD';
    const entry = sig?.entry_price ?? currentLivePrice;
    const sl = isHold ? null : sig?.stop_loss;
    const tp = isHold ? null : sig?.take_profit_1;

    if (entryEl) entryEl.textContent = entry != null ? formatPrice(activePair, entry) : '--';
    if (slEl) slEl.textContent = sl != null ? formatPrice(activePair, sl) : 'N/A';
    if (tpEl) tpEl.textContent = tp != null ? formatPrice(activePair, tp) : 'N/A';
    if (rrEl) rrEl.textContent = (!isHold && sig?.risk_reward_ratio) ? sig.risk_reward_ratio : 'N/A';

    const sizing = computePositionSizing({
      pair: activePair,
      balance: bal,
      riskPct,
      entry,
      stopLoss: sl,
      takeProfit: tp,
    });

    if (sizing.ready) {
      const lotDisplay = spec.lotStep >= 1
        ? `${sizing.recommendedLots} ${spec.unitLabel}`
        : `${sizing.recommendedLots.toFixed(2)} lots`;
      if (lotsEl) lotsEl.textContent = lotDisplay;

      if (exposureEl) {
        const expRounded = Number(sizing.contractExposure.toFixed(2));
        exposureEl.textContent = `${expRounded.toLocaleString(undefined, { maximumFractionDigits: 2 })} ${spec.unitLabel}`;
      }

      if (slPipsEl) slPipsEl.textContent = `${sizing.slPips.toFixed(1)} ${spec.pipLabel}`;
      if (actualRiskEl) actualRiskEl.textContent = `$${sizing.actualRiskDollars.toFixed(2)}`;
      if (targetProfitEl) targetProfitEl.textContent = sizing.targetProfitDollars != null ? `+$${sizing.targetProfitDollars.toFixed(2)}` : 'N/A';

      if (warningEl) {
        if (sizing.warning) {
          warningEl.style.display = 'block';
          warningEl.textContent = `⚠ ${sizing.warning}`;
        } else {
          warningEl.style.display = 'none';
        }
      }
    } else {
      if (lotsEl) lotsEl.textContent = 'Awaiting SL';
      if (exposureEl) exposureEl.textContent = '--';
      if (slPipsEl) slPipsEl.textContent = '--';
      if (actualRiskEl) actualRiskEl.textContent = `$${sizing.riskDollars.toFixed(2)}`;
      if (targetProfitEl) targetProfitEl.textContent = 'N/A';
      if (warningEl) warningEl.style.display = 'none';
    }

    updateVisionVerdictCard(bal, riskPct);
  }

  function updateVisionVerdictCard(balanceOverride = null, riskPctOverride = null) {
    const verdictCard = document.getElementById('vision-verdict-card');
    if (!verdictCard) return;

    const sig = latestAnalysis?.signals;
    const rec = String(sig?.recommendation || '').toUpperCase();
    const hasVerdict = lastVisionUpload && latestAnalysis && (rec.includes('BUY') || rec.includes('SELL'));
    if (!hasVerdict) {
      verdictCard.style.display = 'none';
      return;
    }

    const isBuy = rec.includes('BUY');
    const dirLabel = isBuy ? 'BUY' : 'SELL';
    const grade = latestAnalysis.setup_grade || sig?.setup_grade || 'SCALP / CAUTION';
    const isHigh = String(grade).toUpperCase().includes('HIGH');

    verdictCard.style.display = 'flex';
    verdictCard.className = `vision-verdict-card ${isBuy ? 'verdict-buy' : 'verdict-sell'}`;

    const dirEl = document.getElementById('vision-verdict-dir');
    const gradeEl = document.getElementById('vision-verdict-grade');
    const ctxEl = document.getElementById('vision-verdict-context');
    const probEl = document.getElementById('vision-verdict-prob');
    const feedEl = document.getElementById('vision-verdict-feed');
    const unprovenEl = document.getElementById('vision-verdict-unproven');
    const spreadMetaEl = document.getElementById('vision-verdict-spread');
    const h1MetaEl = document.getElementById('vision-verdict-h1');
    const sessionMetaEl = document.getElementById('vision-verdict-session');
    const srMetaEl = document.getElementById('vision-verdict-sr');
    const entryEl = document.getElementById('vision-verdict-entry');
    const entrySubEl = document.getElementById('vision-verdict-entry-sub');
    const slEl = document.getElementById('vision-verdict-sl');
    const slSubEl = document.getElementById('vision-verdict-sl-sub');
    const tpEl = document.getElementById('vision-verdict-tp');
    const lotsEl = document.getElementById('vision-verdict-lots');
    const lotsSubEl = document.getElementById('vision-verdict-lots-sub');
    const noteEl = document.getElementById('vision-verdict-note');

    const meta = getAssetMeta(activePair);
    const spec = getContractSpec(activePair);
    const entry = sig?.entry_price ?? currentLivePrice;
    const sl = sig?.stop_loss;
    const tp = sig?.take_profit_1;

    const bal = balanceOverride ?? Number(document.getElementById('risk-balance-input')?.value || 10000);
    const riskPct = riskPctOverride ?? Number(document.getElementById('risk-pct-range')?.value || 1.0);
    const sizing = computePositionSizing({
      pair: activePair,
      balance: bal,
      riskPct,
      entry,
      stopLoss: sl,
      takeProfit: tp,
    });

    if (dirEl) {
      dirEl.className = `vision-verdict-badge ${isBuy ? 'buy' : 'sell'}`;
      dirEl.textContent = dirLabel;
    }
    if (gradeEl) {
      gradeEl.className = `status-pill ${isHigh ? 'win' : 'pending'}`;
      gradeEl.textContent = grade;
    }
    if (ctxEl) ctxEl.textContent = `${meta.symbol} • ${activeTimeframe}`;
    const mlProb = latestAnalysis.ml_win_probability ?? sig?.ml_win_probability ?? sig?.confidence_pct ?? 0;
    const buyP = latestAnalysis.prob_buy;
    const sellP = latestAnalysis.prob_sell;
    const mk = latestAnalysis.model_key || 'legacy_v1';
    if (probEl) {
      probEl.textContent = (buyP != null && sellP != null && buyP !== sellP)
        ? `B ${Number(buyP).toFixed(1)}% / S ${Number(sellP).toFixed(1)}% [${mk}]`
        : `ML ${Number(mlProb).toFixed(1)}% [${mk}]`;
    }
    if (feedEl) {
      const isMt5 = latestAnalysis.data_source === 'mt5_live';
      feedEl.className = `status-pill ${isMt5 ? 'win' : 'info'}`;
      feedEl.textContent = isMt5 ? 'MT5 Live' : 'yfinance';
    }
    if (unprovenEl) {
      unprovenEl.style.display = latestAnalysis.model_ready_for_live ? 'none' : 'inline-flex';
    }
    if (spreadMetaEl) {
      const spVal = latestAnalysis.spread ?? latestAnalysis.spread_guard?.spread;
      const blocked = Boolean(latestAnalysis.spread_guard?.blocked);
      if (spVal != null) {
        const spDec = (activePair === 'XAUUSD' || activePair === 'USDJPY' || activePair === 'BTCUSDT') ? 2 : 5;
        spreadMetaEl.className = `status-pill ${blocked ? 'loss' : 'win'}`;
        spreadMetaEl.textContent = blocked ? `MT5 Spread ${Number(spVal).toFixed(spDec)} BLOCKED` : `MT5 Spread ${Number(spVal).toFixed(spDec)}`;
      } else {
        spreadMetaEl.className = 'status-pill';
        spreadMetaEl.textContent = latestAnalysis.data_source === 'mt5_live' ? 'MT5 Spread --' : 'Spread N/A (yf)';
      }
    }
    if (h1MetaEl) {
      if (latestAnalysis.mtf_bias) {
        const hb = String(latestAnalysis.mtf_bias).toUpperCase();
        h1MetaEl.style.display = 'inline-flex';
        h1MetaEl.className = `status-pill ${hb === 'BULLISH' ? 'win' : hb === 'BEARISH' ? 'loss' : 'pending'}`;
        h1MetaEl.textContent = `H1 Bias: ${hb}`;
      } else {
        h1MetaEl.style.display = 'none';
      }
    }
    if (sessionMetaEl) {
      if (latestAnalysis.ist_session?.label) {
        const sk = latestAnalysis.ist_session.session;
        sessionMetaEl.style.display = 'inline-flex';
        sessionMetaEl.className = `status-pill ${sk === 'LONDON_NY_OVERLAP' ? 'win' : sk === 'THIN_OVERNIGHT' ? 'pending' : 'info'}`;
        sessionMetaEl.textContent = latestAnalysis.ist_session.label;
      } else {
        sessionMetaEl.style.display = 'none';
      }
    }
    if (srMetaEl) {
      if (latestAnalysis.sr_warning) {
        srMetaEl.style.display = 'inline-flex';
        srMetaEl.className = 'status-pill pending';
        srMetaEl.textContent = latestAnalysis.sr_warning;
      } else {
        srMetaEl.style.display = 'none';
      }
    }

    if (entryEl) entryEl.textContent = entry != null ? formatPrice(activePair, entry) : '--';
    if (entrySubEl) entrySubEl.textContent = latestAnalysis.data_source === 'mt5_live' ? 'MT5 Live Quote' : 'Market Quote';
    if (slEl) slEl.textContent = sl != null ? formatPrice(activePair, sl) : '--';
    if (slSubEl) slSubEl.textContent = sizing.ready ? `${sizing.slPips.toFixed(1)} ${spec.pipLabel}` : '1.5x ATR Stop';
    if (tpEl) tpEl.textContent = tp != null ? formatPrice(activePair, tp) : '--';

    if (lotsEl) {
      if (sizing.ready) {
        lotsEl.textContent = spec.lotStep >= 1
          ? `${sizing.recommendedLots} ${spec.unitLabel}`
          : `${sizing.recommendedLots.toFixed(2)} lots`;
      } else {
        lotsEl.textContent = 'Awaiting SL';
      }
    }
    if (lotsSubEl) {
      if (sizing.ready) {
        lotsSubEl.textContent = sizing.warning
          ? sizing.warning
          : `Risk $${sizing.actualRiskDollars.toFixed(2)} (${riskPct.toFixed(1)}%)`;
      } else {
        lotsSubEl.textContent = `Target ${riskPct.toFixed(1)}% risk`;
      }
    }
    if (noteEl) {
      noteEl.textContent = (latestAnalysis.reasons && latestAnalysis.reasons[0]) ? latestAnalysis.reasons[0] : '';
    }
  }

  function applyAnalysisResult(analysis) {
    latestAnalysis = analysis;
    setChatAnalysis(analysis);

    if (analysis.data_source) {
      activeDataSource = analysis.data_source;
    }

    if (analysis.current_price != null) {
      currentLivePrice = analysis.current_price;
      watchlistQuotes[activePair] = {
        ...(watchlistQuotes[activePair] || {}),
        price: analysis.current_price,
        dataSource: analysis.data_source || watchlistQuotes[activePair]?.dataSource || null,
        ts: Date.now(),
      };
      renderWatchlist();
    }
    updateHeaderTicker();

    const sig = analysis.signals?.recommendation || 'HOLD';
    const badgeEl = document.getElementById('conf-signal-badge');
    if (badgeEl) {
      badgeEl.className = `signal-badge ${getSignalBadgeClass(sig)}`;
      badgeEl.textContent = sig;
    }

    const mlProb = analysis.ml_win_probability ?? analysis.signals?.ml_win_probability ?? analysis.signals?.confidence_pct ?? 0;
    const probText = document.getElementById('conf-ml-prob');
    const probBar = document.getElementById('conf-ml-bar');
    if (probText) probText.textContent = `${Number(mlProb).toFixed(1)}%`;
    if (probBar) {
      probBar.style.width = `${Math.min(100, Math.max(4, Number(mlProb)))}%`;
      probBar.className = `prob-fill ${Number(mlProb) >= 48 ? 'high' : Number(mlProb) >= 38 ? 'medium' : 'low'}`;
    }

    const ind = analysis.indicators || {};
    const rsiEl = document.getElementById('conf-rsi');
    const macdEl = document.getElementById('conf-macd');
    const emaEl = document.getElementById('conf-ema20');
    const spreadEl = document.getElementById('conf-spread');
    const ageEl = document.getElementById('conf-age');
    const h1Pill = document.getElementById('conf-h1-pill');
    const sessionPill = document.getElementById('conf-session-pill');
    const srPill = document.getElementById('conf-sr-pill');
    const modelPill = document.getElementById('conf-model-pill');
    const mlLabelEl = document.getElementById('conf-ml-label');

    if (srPill) {
      if (analysis.sr_warning) {
        srPill.style.display = 'inline-flex';
        srPill.className = 'status-pill pending';
        srPill.textContent = analysis.sr_warning;
      } else {
        srPill.style.display = 'none';
      }
    }

    if (modelPill) {
      const mk = analysis.model_key || 'legacy_v1';
      modelPill.style.display = 'inline-flex';
      if (analysis.model_ready_for_live) {
        modelPill.className = 'status-pill win';
        modelPill.textContent = mk;
        modelPill.title = 'Validated live model';
      } else {
        modelPill.className = 'shadow-unproven-badge';
        modelPill.textContent = `SHADOW MODE — UNPROVEN (${mk})`;
        modelPill.title = 'Shadow research model only — use for confluence, position sizing, and journaling; NOT a verified live trading edge.';
      }
    }

    if (mlLabelEl) {
      if (analysis.prob_buy != null && analysis.prob_sell != null && analysis.prob_buy !== analysis.prob_sell) {
        mlLabelEl.textContent = `BUY ${Number(analysis.prob_buy).toFixed(1)}% / SELL ${Number(analysis.prob_sell).toFixed(1)}%`;
      } else {
        mlLabelEl.textContent = 'LightGBM Win Prob';
      }
    }

    if (h1Pill) {
      if ((activeTimeframe === '5m' || activeTimeframe === '15m') && analysis.mtf_bias) {
        const b = String(analysis.mtf_bias).toUpperCase();
        h1Pill.style.display = 'inline-flex';
        h1Pill.className = `status-pill ${b === 'BULLISH' ? 'win' : b === 'BEARISH' ? 'loss' : 'pending'}`;
        h1Pill.textContent = `H1 Bias: ${b}`;
      } else {
        h1Pill.style.display = 'none';
      }
    }

    if (sessionPill) {
      if (analysis.ist_session?.label) {
        const sKey = analysis.ist_session.session;
        sessionPill.style.display = 'inline-flex';
        sessionPill.className = `status-pill ${sKey === 'LONDON_NY_OVERLAP' ? 'win' : sKey === 'THIN_OVERNIGHT' ? 'pending' : 'info'}`;
        sessionPill.textContent = analysis.ist_session.label;
      } else {
        sessionPill.style.display = 'none';
      }
    }

    if (rsiEl) rsiEl.textContent = ind.rsi != null ? Number(ind.rsi).toFixed(1) : ind.rsi_reading || '--';
    if (macdEl) macdEl.textContent = ind.macd != null ? Number(ind.macd).toFixed(5) : '--';
    if (emaEl) emaEl.textContent = ind.ema_20 != null ? formatPrice(activePair, ind.ema_20) : '--';
    if (spreadEl) {
      const spVal = analysis.spread ?? analysis.spread_guard?.spread;
      const blocked = Boolean(analysis.spread_guard?.blocked);
      if (spVal != null) {
        const spDecimals = (activePair === 'XAUUSD' || activePair === 'USDJPY' || activePair === 'BTCUSDT') ? 2 : 5;
        spreadEl.textContent = blocked ? `${Number(spVal).toFixed(spDecimals)} BLOCKED` : `${Number(spVal).toFixed(spDecimals)} OK`;
        spreadEl.style.color = blocked ? 'var(--bearish)' : 'var(--bullish)';
      } else {
        spreadEl.textContent = 'N/A (yf)';
        spreadEl.style.color = 'var(--text-muted)';
      }
    }
    if (ageEl) ageEl.textContent = analysis.data_age_seconds != null ? formatDataAge(analysis.data_age_seconds) : 'Live';

    const reasonsEl = document.getElementById('conf-reasons');
    if (reasonsEl) {
      const reasons = [...(analysis.reasons || [])];
      if (analysis.upload?.visual_summary) reasons.push(analysis.upload.visual_summary);
      else if (lastVisionUpload?.uploadId && lastVisionUpload?.pixelSummary && viewMode === 'vision') {
        reasons.push(lastVisionUpload.pixelSummary);
      }
      reasonsEl.innerHTML = reasons.slice(0, 6).map(r => `
        <div class="reason-line">
          <span class="reason-dot"></span>
          <span>${escapeHtml(r)}</span>
        </div>
      `).join('');
    }

    applyChartLevels(activePair, analysis);
    updateExecutionDock();
    updateGoldSafetyBanner();

    if (analysis.upload?.upload_id) {
      currentImageLoggedId = analysis.upload.upload_id;
      lastVisionUpload = {
        ...(lastVisionUpload || {}),
        uploadId: analysis.upload.upload_id,
        status: 'saved',
        statusMessage: `Saved to Training Log (ID: ${analysis.upload.upload_id}) — label in Strategy Lab`,
      };
      showVisionPreview();
    }
  }

  function syncContextControls() {
    document.querySelectorAll('#term-tf-group .tf-btn[data-tf]').forEach(b => {
      b.classList.toggle('active', b.dataset.tf === activeTimeframe);
    });
    document.querySelectorAll('#vision-tf-group .tf-btn[data-tf]').forEach(b => {
      b.classList.toggle('active', b.dataset.tf === activeTimeframe);
    });
    const visionPairSel = document.getElementById('vision-pair-select');
    if (visionPairSel && visionPairSel.value !== activePair) {
      visionPairSel.value = activePair;
    }
  }

  async function runSetupAnalysis(includeImage = false, analyzeOpts = {}) {
    const targetPair = activePair;
    const targetTf = activeTimeframe;
    const myToken = ++analysisToken;
    const isVisionMode = analyzeOpts.visionMode ?? (viewMode === 'vision');
    const visualBias = analyzeOpts.visualBias ?? lastVisionUpload?.visualBias ?? null;

    const analyzeBtn = document.getElementById('term-analyze-btn');
    const visionBtn = document.getElementById('vision-run-btn');
    const activeBtn = includeImage ? visionBtn : analyzeBtn;
    const origHtml = activeBtn?.innerHTML;
    if (activeBtn) {
      activeBtn.disabled = true;
      activeBtn.innerHTML = `<span class="spinner"></span><span>Analyzing...</span>`;
    }

    try {
      const shouldUploadImage = Boolean(
        (includeImage || (viewMode === 'vision' && lastVisionUpload)) &&
        lastVisionUpload?.base64 &&
        !currentImageLoggedId &&
        !lastVisionUpload?.uploadAttempted
      );
      const imgPayload = shouldUploadImage ? lastVisionUpload : null;
      const result = await analyzeChart(targetPair, targetTf, {
        imageBase64: imgPayload?.base64 || null,
        mimeType: imgPayload?.mimeType || 'image/png',
        currentPrice: currentLivePrice,
        visionMode: isVisionMode,
        visualBias,
      });
      if (disposed || myToken !== analysisToken || targetPair !== activePair || targetTf !== activeTimeframe) return;

      if (result.upload?.visual_trend && lastVisionUpload) {
        lastVisionUpload.visualBias = String(result.upload.visual_trend).toUpperCase();
      }
      applyAnalysisResult(result);

      if (imgPayload?.base64) {
        saveAnalysisToHistory(imgPayload.base64, imgPayload.mimeType, getAssetMeta(targetPair).symbol, targetTf, result);
        window.showToast?.(`Screenshot analyzed & logged (${result.upload?.upload_id || 'saved'})`, 'success');
      } else if (viewMode === 'vision' && currentImageLoggedId && lastVisionUpload?.base64) {
        const gradeTag = result.setup_grade ? ` — ${result.setup_grade}` : '';
        window.showToast?.(`${getAssetMeta(targetPair).symbol}: ${result.signals.recommendation}${gradeTag}`, 'info');
      } else {
        window.showToast?.(`${getAssetMeta(targetPair).symbol}: ${result.signals.recommendation} (${result.ml_win_probability ?? result.signals.confidence_pct}%)`, 'info');
      }
    } catch (err) {
      if (!disposed && myToken === analysisToken) window.showToast?.(`Analysis failed: ${err.message}`, 'error');
    } finally {
      if (activeBtn && !disposed) {
        activeBtn.disabled = false;
        activeBtn.innerHTML = origHtml;
      }
    }
  }

  // ── Mode & Pair Switchers ────────────────────
  function setViewMode(mode) {
    viewMode = mode === 'vision' ? 'vision' : 'chart';
    document.querySelectorAll('#term-mode-toggle .seg-btn').forEach(b => {
      b.classList.toggle('active', b.dataset.mode === viewMode);
    });
    const liveWrap = document.getElementById('term-live-wrap');
    const visionStage = document.getElementById('term-vision-stage');
    if (liveWrap) liveWrap.style.display = viewMode === 'chart' ? 'flex' : 'none';
    if (visionStage) visionStage.classList.toggle('active', viewMode === 'vision');

    if (viewMode === 'chart') {
      requestAnimationFrame(() => resetChartView());
    }
  }

  async function autoLogSelectedImage(uploadSnapshot, targetPair, targetTf) {
    uploadSnapshot.uploadAttempted = true;
    try {
      const imgRes = await api.post('/predict/image', {
        image_base64: uploadSnapshot.base64,
        pair: targetPair,
        timeframe: targetTf,
      });
      if (disposed || lastVisionUpload !== uploadSnapshot) return;

      const visualBias = imgRes?.visual_bias || (imgRes?.trend ? String(imgRes.trend).toUpperCase() : null);
      currentImageLoggedId = imgRes?.upload_id || null;
      uploadSnapshot.uploadId = currentImageLoggedId;
      uploadSnapshot.visualBias = visualBias;
      uploadSnapshot.status = currentImageLoggedId ? 'saved' : 'error';
      uploadSnapshot.statusMessage = currentImageLoggedId
        ? `Saved to Training Log (ID: ${currentImageLoggedId}) \u2014 label in Strategy Lab`
        : 'Log failed: missing upload_id';
      uploadSnapshot.pixelSummary = imgRes?.summary || '';
      showVisionPreview();

      if (currentImageLoggedId) {
        window.showToast?.(`Saved to Training Log (ID: ${currentImageLoggedId})`, 'success');
      }

      // Immediately run decisive vision-mode analysis using pixel visual_bias + live MT5/LightGBM
      await runSetupAnalysis(false, { visionMode: true, visualBias });
      if (!disposed && lastVisionUpload === uploadSnapshot && latestAnalysis) {
        saveAnalysisToHistory(
          uploadSnapshot.base64,
          uploadSnapshot.mimeType,
          getAssetMeta(targetPair).symbol,
          targetTf,
          {
            ...latestAnalysis,
            upload: {
              upload_id: currentImageLoggedId,
              training_log_status: imgRes?.training_log_status || 'pending',
              visual_summary: imgRes?.summary || '',
            },
          }
        );
      }
    } catch (err) {
      if (disposed || lastVisionUpload !== uploadSnapshot) return;
      currentImageLoggedId = null;
      uploadSnapshot.uploadId = null;
      uploadSnapshot.status = 'error';
      uploadSnapshot.statusMessage = `Log failed: ${err.message}`;
      showVisionPreview();
      window.showToast?.(`Screenshot log failed: ${err.message}`, 'error');
    }
  }

  function handleSelectedImageFile(file) {
    if (!file) return;
    if (!file.type.startsWith('image/')) {
      window.showToast?.('Please attach a valid PNG, JPG, or WebP screenshot.', 'error');
      return;
    }
    if (file.size > 10 * 1024 * 1024) {
      window.showToast?.('Image exceeds 10 MB limit.', 'error');
      return;
    }

    const detectedPair = detectPairFromFilename(file.name);
    const detectedTf = detectTimeframeFromFilename(file.name);
    const pairChanged = Boolean(detectedPair && detectedPair !== activePair);
    const tfChanged = Boolean(detectedTf && detectedTf !== activeTimeframe);

    if (pairChanged) {
      activePair = detectedPair;
      appState.activePair = detectedPair;
      currentLivePrice = watchlistQuotes[detectedPair]?.price ?? null;
      activeDataSource = watchlistQuotes[detectedPair]?.dataSource || 'yfinance';
    }
    if (tfChanged) {
      activeTimeframe = detectedTf;
      appState.activeTimeframe = detectedTf;
    }
    if (pairChanged || tfChanged) {
      renderWatchlist();
      syncContextControls();
      updateHeaderTicker();
      loadChartData(activePair, activeTimeframe, pairChanged);
      window.showToast?.(
        `Auto-detected ${getAssetMeta(activePair).symbol} (${activeTimeframe}) from filename`,
        'info'
      );
    }

    const targetPair = activePair;
    const targetTf = activeTimeframe;

    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result || '');
      const base64 = dataUrl.includes(',') ? dataUrl.split(',')[1] : dataUrl;
      currentImageLoggedId = null;
      const uploadSnapshot = {
        base64,
        mimeType: file.type || 'image/png',
        fileName: file.name || `clipboard_${Date.now()}.png`,
        dataUrl,
        uploadId: null,
        visualBias: null,
        uploadAttempted: false,
        status: 'uploading',
        statusMessage: 'Saving screenshot & running Vision analysis...',
        pixelSummary: '',
      };
      lastVisionUpload = uploadSnapshot;
      setViewMode('vision');
      showVisionPreview();
      autoLogSelectedImage(uploadSnapshot, targetPair, targetTf);
    };
    reader.readAsDataURL(file);
  }

  function showVisionPreview() {
    const dropzone = document.getElementById('term-vision-dropzone');
    const card = document.getElementById('vision-preview-card');
    const img = document.getElementById('vision-preview-img');
    const nameEl = document.getElementById('vision-filename');
    const badge = document.getElementById('vision-log-badge');
    const bottomPill = document.getElementById('vision-upload-status-pill');
    if (!dropzone || !card || !img) return;

    if (lastVisionUpload) {
      dropzone.style.display = 'none';
      card.style.display = 'flex';
      img.src = lastVisionUpload.dataUrl;
      if (nameEl) nameEl.textContent = lastVisionUpload.fileName;

      const st = lastVisionUpload.status;
      const msg = lastVisionUpload.statusMessage || 'Queued for LightGBM Training Log';
      const applyPillState = (el) => {
        if (!el) return;
        if (st === 'saved' && lastVisionUpload.uploadId) {
          el.className = 'status-pill win';
          el.innerHTML = `${icon('check', 12)} <span>${escapeHtml(msg)}</span>`;
        } else if (st === 'error') {
          el.className = 'status-pill loss';
          el.innerHTML = `${icon('alert', 12)} <span>${escapeHtml(msg)}</span>`;
        } else if (st === 'uploading') {
          el.className = 'status-pill info';
          el.innerHTML = `<span class="spinner" style="width:11px;height:11px;border-width:1.5px;"></span> <span>${escapeHtml(msg)}</span>`;
        } else {
          el.className = 'status-pill info';
          el.innerHTML = `${icon('sparkles', 12)} <span>${escapeHtml(msg)}</span>`;
        }
      };

      applyPillState(badge);
      applyPillState(bottomPill);
      updateVisionVerdictCard();
    } else {
      dropzone.style.display = 'flex';
      card.style.display = 'none';
      img.src = '';
      updateVisionVerdictCard();
    }
  }

  async function selectPair(pair, runAnalyze = true) {
    const pairChanged = pair !== activePair;
    activePair = pair;
    appState.activePair = pair;
    currentLivePrice = watchlistQuotes[pair]?.price ?? null;
    if (watchlistQuotes[pair]?.dataSource) {
      activeDataSource = watchlistQuotes[pair].dataSource;
    }
    renderWatchlist();
    syncContextControls();
    updateHeaderTicker();
    if (viewMode === 'vision') {
      loadChartData(pair, activeTimeframe, pairChanged);
      if (runAnalyze && !disposed && pair === activePair) {
        await runSetupAnalysis(false, { visionMode: true, visualBias: lastVisionUpload?.visualBias || null });
      }
      return;
    }
    await loadChartData(pair, activeTimeframe, pairChanged);
    if (runAnalyze && !disposed && pair === activePair) {
      await runSetupAnalysis(false);
    }
  }

  // ── Copilot Chat Rendering ───────────────────
  function renderChatMessages() {
    const msgBox = document.getElementById('copilot-messages');
    if (!msgBox) return;
    const history = getChatHistory();
    if (!history.length) {
      msgBox.innerHTML = `
        <div class="chat-msg assistant">
          <strong>AI Copilot ready.</strong> Synced to ${escapeHtml(getAssetMeta(activePair).symbol)}. Click a prompt chip above or ask about entry, stop loss, RSI, MACD, or position sizing.
        </div>
      `;
      return;
    }
    msgBox.innerHTML = history.map(m => `
      <div class="chat-msg ${m.role === 'user' ? 'user' : 'assistant'}">${formatMarkdownChat(m.text)}</div>
    `).join('');
    msgBox.scrollTop = msgBox.scrollHeight;
  }

  // ── Bind Listeners ───────────────────────────
  document.getElementById('wl-filter-tabs')?.addEventListener('click', (e) => {
    const tab = e.target.closest('.pill-tab[data-cat]');
    if (!tab) return;
    activeFilter = tab.dataset.cat;
    document.querySelectorAll('#wl-filter-tabs .pill-tab').forEach(b => {
      b.classList.toggle('active', b.dataset.cat === activeFilter);
    });
    renderWatchlist();
  });

  document.getElementById('wl-list')?.addEventListener('click', (e) => {
    const row = e.target.closest('.watch-row[data-pair]');
    if (!row) return;
    selectPair(row.dataset.pair, true);
  });

  document.getElementById('wl-refresh-btn')?.addEventListener('click', () => {
    hydrateWatchlist(true);
  });

  document.getElementById('term-reset-view-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    resetChartView();
    window.showToast?.('Chart scale reset to auto-fit', 'info');
  });

  document.getElementById('term-tf-group')?.addEventListener('click', async (e) => {
    const btn = e.target.closest('.tf-btn[data-tf]');
    if (!btn) return;
    activeTimeframe = btn.dataset.tf;
    appState.activeTimeframe = activeTimeframe;
    syncContextControls();
    updateHeaderTicker();
    if (viewMode === 'vision') {
      loadChartData(activePair, activeTimeframe, false);
      if (!disposed) {
        await runSetupAnalysis(false, { visionMode: true, visualBias: lastVisionUpload?.visualBias || null });
      }
      return;
    }
    await loadChartData(activePair, activeTimeframe, false);
    if (!disposed) await runSetupAnalysis(false);
  });

  document.getElementById('vision-pair-select')?.addEventListener('change', async (e) => {
    const nextPair = e.target.value;
    if (!nextPair) return;
    await selectPair(nextPair, true);
  });

  document.getElementById('vision-tf-group')?.addEventListener('click', async (e) => {
    const btn = e.target.closest('.tf-btn[data-tf]');
    if (!btn) return;
    activeTimeframe = btn.dataset.tf;
    appState.activeTimeframe = activeTimeframe;
    syncContextControls();
    updateHeaderTicker();
    loadChartData(activePair, activeTimeframe, false);
    if (!disposed) {
      await runSetupAnalysis(false, { visionMode: true, visualBias: lastVisionUpload?.visualBias || null });
    }
  });

  document.getElementById('term-mode-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn[data-mode]');
    if (!btn) return;
    setViewMode(btn.dataset.mode);
  });

  const fileInput = document.getElementById('term-file-input');
  document.getElementById('term-upload-btn')?.addEventListener('click', () => {
    setViewMode('vision');
    fileInput?.click();
  });
  document.getElementById('vision-browse-btn')?.addEventListener('click', (e) => {
    e.stopPropagation();
    fileInput?.click();
  });
  document.getElementById('term-vision-dropzone')?.addEventListener('click', () => fileInput?.click());
  fileInput?.addEventListener('change', (e) => {
    if (e.target.files?.[0]) handleSelectedImageFile(e.target.files[0]);
    e.target.value = '';
  });

  const visionStage = document.getElementById('term-vision-stage');
  const dropzone = document.getElementById('term-vision-dropzone');
  visionStage?.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropzone?.classList.add('dragover');
  });
  visionStage?.addEventListener('dragleave', () => dropzone?.classList.remove('dragover'));
  visionStage?.addEventListener('drop', (e) => {
    e.preventDefault();
    dropzone?.classList.remove('dragover');
    if (e.dataTransfer?.files?.[0]) handleSelectedImageFile(e.dataTransfer.files[0]);
  });

  const onPaste = (e) => {
    const items = e.clipboardData?.items || [];
    for (const item of items) {
      if (item.type && item.type.startsWith('image/')) {
        const blob = item.getAsFile();
        if (blob) {
          e.preventDefault();
          handleSelectedImageFile(blob);
          break;
        }
      }
    }
  };
  document.addEventListener('paste', onPaste);

  document.getElementById('vision-clear-btn')?.addEventListener('click', () => {
    lastVisionUpload = null;
    currentImageLoggedId = null;
    showVisionPreview();
  });
  document.getElementById('vision-run-btn')?.addEventListener('click', () => runSetupAnalysis(!currentImageLoggedId, { visionMode: true, visualBias: lastVisionUpload?.visualBias || null }));
  document.getElementById('term-analyze-btn')?.addEventListener('click', () => runSetupAnalysis(viewMode === 'vision' && Boolean(lastVisionUpload) && !currentImageLoggedId, { visionMode: viewMode === 'vision', visualBias: viewMode === 'vision' ? (lastVisionUpload?.visualBias || null) : null }));

  document.getElementById('dock-tab-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn[data-dock]');
    if (!btn) return;
    dockTab = btn.dataset.dock;
    document.querySelectorAll('#dock-tab-toggle .seg-btn').forEach(b => {
      b.classList.toggle('active', b.dataset.dock === dockTab);
    });
    const execPane = document.getElementById('dock-execution-pane');
    const copilotPane = document.getElementById('dock-copilot-pane');
    if (execPane) execPane.style.display = dockTab === 'execution' ? 'flex' : 'none';
    if (copilotPane) copilotPane.style.display = dockTab === 'copilot' ? 'flex' : 'none';
  });

  document.getElementById('risk-balance-input')?.addEventListener('input', (e) => {
    const val = Number(e.target.value);
    if (val > 0) saveRiskSettings({ balance: val });
    updateExecutionDock();
  });

  document.getElementById('risk-pct-range')?.addEventListener('input', (e) => {
    const val = Number(e.target.value);
    const disp = document.getElementById('risk-pct-display');
    if (disp) disp.textContent = `${val.toFixed(1)}%`;
    saveRiskSettings({ riskPct: val });
    updateExecutionDock();
  });

  document.getElementById('exec-log-trade-btn')?.addEventListener('click', () => {
    const sig = latestAnalysis?.signals;
    const recommendation = sig?.recommendation || 'BUY';
    const side = recommendation.includes('SELL') ? 'SELL' : 'BUY';
    const entry = sig?.entry_price ?? currentLivePrice;
    if (entry == null) {
      window.showToast?.('Load live market data before logging a trade.', 'error');
      return;
    }

    const bal = Number(document.getElementById('risk-balance-input')?.value || 10000);
    const riskPct = Number(document.getElementById('risk-pct-range')?.value || 1.0);
    const sl = sig?.stop_loss ?? null;
    const tp = sig?.take_profit_1 ?? null;
    const sizing = computePositionSizing({ pair: activePair, balance: bal, riskPct, entry, stopLoss: sl, takeProfit: tp });
    const spec = getContractSpec(activePair);
    const loggedSize = sizing.ready ? sizing.recommendedLots : spec.minLot;

    const newTrade = {
      id: `tr_${Date.now()}`,
      date: new Date().toISOString().slice(0, 10),
      timestamp: new Date().toISOString(),
      pair: activePair,
      symbol: getAssetMeta(activePair).symbol,
      direction: side,
      entry: Number(entry),
      sl: sl != null ? Number(sl) : null,
      tp: tp != null ? Number(tp) : null,
      size: loggedSize,
      lots: loggedSize,
      units: sizing.ready ? sizing.contractExposure : null,
      pnl: 0,
      status: 'open',
      notes: `Terminal ${activeTimeframe} | ${recommendation}${latestAnalysis?.ml_win_probability != null ? ` (ML ${latestAnalysis.ml_win_probability}%)` : ''}`,
    };

    const existing = storage.get(STORAGE_KEYS.TRADE_JOURNAL) || [];
    existing.unshift(newTrade);
    storage.set(STORAGE_KEYS.TRADE_JOURNAL, existing);
    refreshDailyLossGuard();
    const sizeText = spec.lotStep >= 1 ? `${loggedSize} ${spec.unitLabel}` : `${Number(loggedSize).toFixed(2)} lots`;
    window.showToast?.(`Logged ${side} ${newTrade.symbol} (${sizeText}) to Trade Journal`, 'success');
  });

  document.getElementById('copilot-chips')?.addEventListener('click', (e) => {
    const chip = e.target.closest('.copilot-chip[data-prompt]');
    if (!chip) return;
    processMessage(chip.dataset.prompt);
    renderChatMessages();
  });

  document.getElementById('copilot-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    const input = document.getElementById('copilot-input');
    const txt = input?.value?.trim();
    if (!txt) return;
    input.value = '';
    processMessage(txt);
    renderChatMessages();
  });

  // ── Initial Boot ─────────────────────────────
  renderWatchlist();
  updateHeaderTicker();
  showVisionPreview();
  clearChatHistory();
  renderChatMessages();
  loadChartData(activePair, activeTimeframe, false).then(() => {
    if (!disposed) {
      runSetupAnalysis(false);
      hydrateWatchlist(false);
    }
  });

  return () => {
    disposed = true;
    document.removeEventListener('paste', onPaste);
    resizeObserver.disconnect();
    clearChartPriceLines();
    chart.remove();
  };
}
