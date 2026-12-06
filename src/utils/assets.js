// TradeVision AI — Shared Asset Catalog, Contract Specs & Risk Math

export const ASSETS = [
  { key: 'EURUSD', symbol: 'EUR/USD', name: 'Euro / US Dollar', category: 'fx', lotSize: 100000, decimals: 5 },
  { key: 'XAUUSD', symbol: 'XAU/USD', name: 'Gold Futures', category: 'fx', lotSize: 100, decimals: 2 },
  { key: 'GBPUSD', symbol: 'GBP/USD', name: 'British Pound / USD', category: 'fx', lotSize: 100000, decimals: 5 },
  { key: 'USDJPY', symbol: 'USD/JPY', name: 'US Dollar / Yen', category: 'fx', lotSize: 100000, decimals: 3 },
  { key: 'AUDUSD', symbol: 'AUD/USD', name: 'Australian Dollar / USD', category: 'fx', lotSize: 100000, decimals: 5 },
  { key: 'BTCUSDT', symbol: 'BTC/USDT', name: 'Bitcoin / USD', category: 'crypto', lotSize: 1, decimals: 2 },
  { key: 'AAPL', symbol: 'AAPL', name: 'Apple Inc.', category: 'stocks', lotSize: 1, decimals: 2 },
  { key: 'NVDA', symbol: 'NVDA', name: 'NVIDIA Corp.', category: 'stocks', lotSize: 1, decimals: 2 },
  { key: 'TSLA', symbol: 'TSLA', name: 'Tesla Inc.', category: 'stocks', lotSize: 1, decimals: 2 },
  { key: 'MSFT', symbol: 'MSFT', name: 'Microsoft Corp.', category: 'stocks', lotSize: 1, decimals: 2 },
  { key: 'AMZN', symbol: 'AMZN', name: 'Amazon.com Inc.', category: 'stocks', lotSize: 1, decimals: 2 },
  { key: 'GOOGL', symbol: 'GOOGL', name: 'Alphabet Inc.', category: 'stocks', lotSize: 1, decimals: 2 },
];

// ── Broker-accurate MT5 contract specifications ────────
const _fxStd = { contractSize: 100000, pipSize: 0.0001, pipLabel: 'pips', unitLabel: 'units', quoteCurrency: 'USD', minLot: 0.01, lotStep: 0.01 };
const _stock = { contractSize: 1, pipSize: 0.01, pipLabel: 'cents', unitLabel: 'shares', quoteCurrency: 'USD', minLot: 1, lotStep: 1 };

export const CONTRACT_SPECS = {
  EURUSD:  { ..._fxStd },
  GBPUSD:  { ..._fxStd },
  AUDUSD:  { ..._fxStd },
  USDJPY:  { contractSize: 100000, pipSize: 0.01, pipLabel: 'pips', unitLabel: 'units', quoteCurrency: 'JPY', minLot: 0.01, lotStep: 0.01 },
  XAUUSD:  { contractSize: 100, pipSize: 0.1, pipLabel: 'pips ($0.10)', unitLabel: 'oz', quoteCurrency: 'USD', minLot: 0.01, lotStep: 0.01 },
  BTCUSDT: { contractSize: 1, pipSize: 1.0, pipLabel: 'pts ($1)', unitLabel: 'BTC', quoteCurrency: 'USD', minLot: 0.01, lotStep: 0.01 },
  AAPL:    { ..._stock },
  NVDA:    { ..._stock },
  TSLA:    { ..._stock },
  MSFT:    { ..._stock },
  AMZN:    { ..._stock },
  GOOGL:   { ..._stock },
};

export function getContractSpec(pair) {
  const clean = String(pair || 'EURUSD').replace(/[\/\-\s]/g, '').toUpperCase();
  return CONTRACT_SPECS[clean] || _fxStd;
}

export function getAssetMeta(pair) {
  const clean = String(pair || 'EURUSD').replace(/[\/\-\s]/g, '').toUpperCase();
  return ASSETS.find(a => a.key === clean) || ASSETS[0];
}

export function formatPrice(pair, value) {
  if (value === null || value === undefined || value === '' || isNaN(Number(value))) return 'N/A';
  const num = Number(value);
  const meta = getAssetMeta(pair);
  const decimals = Math.abs(num) >= 100 ? 2 : meta.decimals;
  return num.toFixed(decimals);
}

export function getSignalBadgeClass(signal) {
  const s = String(signal || 'HOLD').toUpperCase();
  if (s === 'STRONG BUY') return 'sig-strong-buy';
  if (s.includes('BUY')) return 'sig-buy';
  if (s === 'STRONG SELL') return 'sig-strong-sell';
  if (s.includes('SELL')) return 'sig-sell';
  return 'sig-hold';
}

export function formatDataAge(seconds) {
  if (seconds === null || seconds === undefined || isNaN(Number(seconds))) return 'N/A';
  const s = Math.max(0, Math.round(Number(seconds)));
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m ago`;
  const d = Math.floor(h / 24);
  return `${d}d ${h % 24}h ago`;
}

export function computePositionSizing({ pair, balance, riskPct, entry, stopLoss, takeProfit }) {
  const meta = getAssetMeta(pair);
  const spec = getContractSpec(pair);
  const bal = Math.max(0, Number(balance) || 0);
  const risk = Math.max(0, Number(riskPct) || 0);
  const riskDollars = bal * (risk / 100);

  const e = Number(entry);
  const sl = Number(stopLoss);
  const tp = Number(takeProfit);

  if (!isFinite(e) || !isFinite(sl) || e <= 0 || sl <= 0 || Math.abs(e - sl) <= 0) {
    return {
      ready: false,
      riskDollars,
      actualRiskDollars: 0,
      targetProfitDollars: null,
      recommendedLots: 0,
      contractExposure: 0,
      slPips: 0,
      slDistance: 0,
      unitLabel: spec.unitLabel,
      pipLabel: spec.pipLabel,
      warning: null,
    };
  }

  const slDistance = Number(Math.abs(e - sl).toFixed(8));
  const tpDistance = isFinite(tp) && tp > 0 ? Number(Math.abs(tp - e).toFixed(8)) : 0;
  const quoteDivisor = spec.quoteCurrency === 'JPY' && e > 0 ? e : 1;
  const riskPerLot = (slDistance * spec.contractSize) / quoteDivisor;
  const rawLots = riskPerLot > 0 ? riskDollars / riskPerLot : 0;

  let recommendedLots = 0;
  let warning = null;

  const decimals = spec.lotStep < 1 ? 2 : 0;
  const candidateLots = Number((Math.floor((rawLots / spec.lotStep) + 1e-9) * spec.lotStep).toFixed(decimals));
  if (candidateLots >= spec.minLot) {
    recommendedLots = candidateLots;
  } else if (rawLots > 0) {
    warning = `SL too wide for ${spec.minLot} min lot at current balance/risk`;
  }

  const contractExposure = recommendedLots * spec.contractSize;
  const slPips = slDistance / spec.pipSize;
  const actualRiskDollars = recommendedLots * riskPerLot;
  const targetProfitDollars = tpDistance > 0
    ? recommendedLots * ((tpDistance * spec.contractSize) / quoteDivisor)
    : null;

  return {
    ready: true,
    riskDollars,
    actualRiskDollars,
    targetProfitDollars,
    recommendedLots,
    contractExposure,
    slPips,
    slDistance,
    unitLabel: spec.unitLabel,
    pipLabel: spec.pipLabel,
    warning,
  };
}

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}
