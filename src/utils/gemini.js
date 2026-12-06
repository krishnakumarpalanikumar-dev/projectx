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
 * Calls POST /predict/analyze (LightGBM + yfinance). If imageBase64 is provided,
 * also submits to POST /predict/image so the screenshot is pixel-scanned and logged
 * into ai_model/data/chart_upload_log.json for future LightGBM retraining.
 */
export async function analyzeChart(imageBase64, mimeType, pair, timeframe, currentPrice = null, analysisDepth = 'standard') {
  const normalizedPair = normalizePair(pair);

  if (!normalizedPair && !imageBase64) {
    throw new Error('Please select a trading pair or attach a chart screenshot to analyze.');
  }

  if (normalizedPair) {
    let uploadMeta = null;
    let pixelSummary = '';

    const analyzePromise = api.post('/predict/analyze', {
      pair: normalizedPair,
      timeframe: timeframe || '1h',
      analysis_depth: analysisDepth || 'standard'
    });

    const imagePromise = imageBase64
      ? api.post('/predict/image', {
          image_base64: imageBase64,
          pair: normalizedPair,
          timeframe: timeframe || '1h'
        }).catch(err => {
          console.warn('Chart image logging/scan warning:', err.message);
          return null;
        })
      : Promise.resolve(null);

    const [result, imgResult] = await Promise.all([analyzePromise, imagePromise]);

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
        risk_reward_ratio: result.risk_reward || null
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
