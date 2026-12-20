// TradeVision AI — Backend API Bridge
// Connects cleanly to FastAPI backend (LightGBM + yfinance + Chart Upload Logger)

import { api } from './api.js';

export function setUseBuiltIn() {}
export function getUseBuiltIn() { return true; }

/**
 * Normalize pair format: "EUR/USD" -> "EURUSD", "BTC/USDT" -> "BTCUSDT".
 */
export function normalizePair(pair) {
  if (!pair) return '';
  return pair.replace(/[\/\-\s]/g, '').toUpperCase();
}

/**
 * Main analysis bridge:
 * Calls POST /predict/analyze (LightGBM + MT5/yfinance). Supports both:
 *   - analyzeChart(pair, timeframe, options = {})
 *   - legacy analyzeChart(imageBase64, mimeType, pair, timeframe, currentPrice, analysisDepth, options = {})
 */
export async function analyzeChart(arg0, arg1, arg2, arg3, arg4 = null, arg5 = 'standard', arg6 = {}) {
  const isShortSig =
    typeof arg0 === 'string' &&
    !String(arg1 || '').startsWith('image/') &&
    (arguments.length <= 2 || (arguments.length === 3 && (arg2 === null || typeof arg2 === 'object')));

  let imageBase64 = null;
  let mimeType = 'image/png';
  let pair = '';
  let timeframe = '1h';
  let currentPrice = null;
  let analysisDepth = 'standard';
  let options = {};

  if (isShortSig) {
    pair = arg0;
    timeframe = arg1 || '1h';
    options = (arg2 && typeof arg2 === 'object') ? arg2 : {};
    imageBase64 = options.imageBase64 || null;
    mimeType = options.mimeType || 'image/png';
    currentPrice = options.currentPrice ?? null;
    analysisDepth = options.analysisDepth || 'standard';
  } else {
    imageBase64 = arg0;
    mimeType = arg1 || 'image/png';
    pair = arg2;
    timeframe = arg3 || '1h';
    currentPrice = arg4 ?? null;
    analysisDepth = arg5 || 'standard';
    options = (arg6 && typeof arg6 === 'object') ? arg6 : {};
  }

  const normalizedPair = normalizePair(pair);
  const visionMode = Boolean(options.visionMode);
  let visualBias = options.visualBias || null;

  if (!normalizedPair && !imageBase64) {
    throw new Error('Please select a trading pair or attach a chart screenshot to analyze.');
  }

  if (normalizedPair) {
    let uploadMeta = null;
    let pixelSummary = '';
    let imgResult = null;

    if (imageBase64) {
      imgResult = await api.post('/predict/image', {
        image_base64: imageBase64,
        pair: normalizedPair,
        timeframe: timeframe || '1h'
      }).catch(err => {
        console.warn('Chart image logging/scan warning:', err.message);
        return null;
      });
      if (!visualBias && imgResult) {
        visualBias = imgResult.visual_bias || (imgResult.trend ? String(imgResult.trend).toUpperCase() : null);
      }
    }

    const result = await api.post('/predict/analyze', {
      pair: normalizedPair,
      timeframe: timeframe || '1h',
      analysis_depth: analysisDepth || 'standard',
      vision_mode: visionMode,
      visual_bias: visualBias || null
    });

    if (imgResult) {
      uploadMeta = {
        upload_id: imgResult.upload_id || null,
        training_log_status: imgResult.training_log_status || 'pending',
        pixel_analysis: imgResult.pixel_analysis || null,
        visual_trend: imgResult.trend || null,
        visual_summary: imgResult.summary || ''
      };
      if (imgResult.summary) {
        pixelSummary = ` Chart visual scan: ${imgResult.summary}`;
      }
    }

    const fullSummary = (result.reasons || ['Analysis complete.']).join(' ') + pixelSummary;

    return {
      trend: {
        direction: result.trend || 'sideways',
        strength: result.trend_strength || 'weak',
        description: (result.reasons || []).join('. ') || ''
      },
      support_resistance: {
        support_levels: result.stop_loss != null ? [String(result.stop_loss)] : [],
        resistance_levels: result.take_profit != null ? [String(result.take_profit)] : [],
        key_level: `Entry at ${result.entry_price != null ? result.entry_price : (currentPrice || 'N/A')}`
      },
      patterns: {
        detected: [],
        description: (result.reasons || []).join('. ')
      },
      signals: {
        recommendation: result.signal || 'HOLD',
        confidence: result.confidence || 'low',
        confidence_pct: result.confidence_pct ?? 38.0,
        ml_win_probability: result.ml_win_probability ?? null,
        entry_price: result.entry_price != null ? result.entry_price : (currentPrice ?? null),
        stop_loss: result.stop_loss != null ? result.stop_loss : null,
        take_profit_1: result.take_profit != null ? result.take_profit : null,
        take_profit_2: null,
        take_profit_3: null,
        risk_reward_ratio: result.risk_reward || null,
        setup_grade: result.setup_grade || null
      },
      indicators: {
        rsi: result.indicators?.rsi ?? null,
        macd: result.indicators?.macd ?? null,
        macd_signal: result.indicators?.macd_signal ?? null,
        ema_20: result.indicators?.ema_20 ?? null,
        rsi_reading: result.indicators?.rsi != null ? `${result.indicators.rsi.toFixed(1)}` : 'N/A',
        moving_averages: result.indicators?.ema_20 != null ? `EMA-20: ${result.indicators.ema_20.toFixed(5)}` : 'N/A',
        macd_reading: result.indicators?.macd != null ? `MACD: ${result.indicators.macd.toFixed(5)} (Sig: ${result.indicators.macd_signal?.toFixed(5)})` : 'N/A',
        volume: result.ohlc_count ? `${result.ohlc_count} candles` : 'N/A'
      },
      current_price: result.current_price,
      pair: result.pair,
      symbol: result.symbol,
      timeframe: result.timeframe,
      ohlc_count: result.ohlc_count,
      data_age_seconds: result.data_age_seconds ?? null,
      data_source: result.data_source || 'yfinance',
      mtf_bias: result.mtf_bias ?? null,
      ist_session: result.ist_session || null,
      spread: result.spread ?? null,
      spread_guard: result.spread_guard || null,
      ml_win_probability: result.ml_win_probability ?? null,
      setup_grade: result.setup_grade || null,
      model_key: result.model_key || 'legacy_v1',
      model_ready_for_live: Boolean(result.model_ready_for_live),
      prob_buy: result.prob_buy ?? null,
      prob_sell: result.prob_sell ?? null,
      sr_warning: result.sr_warning || null,
      sr_context: result.sr_context || null,
      upload: uploadMeta,
      reasons: result.reasons || [],
      summary: fullSummary,
      engine: result.engine || 'lightgbm_yfinance',
      timestamp: result.timestamp
    };
  }

  // Fallback: image-only if no pair provided
  const imgResult = await api.post('/predict/image', {
    image_base64: imageBase64,
    pair: null,
    timeframe: timeframe || '1h'
  });

  return {
    trend: {
      direction: imgResult.trend || 'sideways',
      strength: 'moderate',
      description: imgResult.summary || ''
    },
    support_resistance: {
      support_levels: [],
      resistance_levels: [],
      key_level: ''
    },
    patterns: {
      detected: [],
      description: imgResult.summary || ''
    },
    signals: {
      recommendation: imgResult.signal || 'HOLD',
      confidence: imgResult.confidence ? `${imgResult.confidence}%` : 'low',
      confidence_pct: imgResult.confidence || 40.0,
      ml_win_probability: null,
      entry_price: imgResult.current_price || currentPrice || null,
      stop_loss: null,
      take_profit_1: null,
      take_profit_2: null,
      take_profit_3: null,
      risk_reward_ratio: null
    },
    indicators: {
      rsi: null,
      macd: null,
      macd_signal: null,
      ema_20: null,
      rsi_reading: 'N/A',
      moving_averages: 'N/A',
      macd_reading: 'N/A',
      volume: 'N/A'
    },
    upload: {
      upload_id: imgResult.upload_id || null,
      training_log_status: imgResult.training_log_status || 'pending',
      pixel_analysis: imgResult.pixel_analysis || null,
      visual_trend: imgResult.trend || null,
      visual_summary: imgResult.summary || ''
    },
    summary: imgResult.summary || 'Chart image analysis complete.',
    reasons: [imgResult.summary || 'Chart pixel bias analysis complete.'],
    engine: imgResult.engine || 'pixel_analysis'
  };
}

export async function generateSignals(pairs = ['EURUSD', 'XAUUSD', 'GBPUSD', 'USDJPY', 'AUDUSD', 'BTCUSDT'], timeframe = '1h') {
  const requests = pairs.map(pair =>
    api.post('/predict/analyze', { pair, timeframe }).catch(err => ({
      success: false,
      pair,
      error: err.message
    }))
  );
  return await Promise.all(requests);
}
