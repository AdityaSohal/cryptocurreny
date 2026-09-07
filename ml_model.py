import numpy as np
import pandas as pd
import requests
import time
import pickle
import os
import logging
from datetime import datetime, timedelta
import ta  # Technical Analysis library
import warnings
warnings.filterwarnings('ignore')

# ---------------------------------------------------------------------------
# DATA SOURCE: Binance public REST API
# ---------------------------------------------------------------------------
# Why Binance instead of CoinGecko:
#   - CoinGecko's free /coins/{id}/ohlc endpoint ONLY accepts days in
#     {1,7,14,30,90,180,365}. Any other value (e.g. 60, 100, 200) returns
#     HTTP 400, which the old retry loop mistook for a transient error and
#     kept retrying until it gave up.
#   - CoinGecko's free tier rate limit is ~5-15 req/min, which a training
#     loop over 8 symbols x 2 endpoints blows through immediately.
#   - Binance's public market-data endpoints need no API key, allow ~1200
#     weight/min, and return raw daily OHLCV directly (no need to merge two
#     endpoints for volume like CoinGecko required).
# Why not go back to Yahoo/yfinance: it actively blocks cloud/datacenter
# IPs (Render, AWS, GCP, etc.), which is what caused the original
# JSONDecodeError problem — that hasn't changed.
#
# NOTE: Binance is geo-restricted in a handful of countries/regions. If
# requests to binance.com fail with a connection error in your deployment
# region, use Binance.US (api.binance.us, same schema, fewer symbols) or
# keep the CoinGecko fallback included below.

BINANCE_BASE_URL = "https://api.binance.com/api/v3"

# Maps our ticker symbols to Binance trading pairs (always vs USDT)
BINANCE_SYMBOLS = {
    'BTC': 'BTCUSDT',
    'ETH': 'ETHUSDT',
    'ADA': 'ADAUSDT',
    'SOL': 'SOLUSDT',
    'DOT': 'DOTUSDT',
    'AVAX': 'AVAXUSDT',
    'LINK': 'LINKUSDT',
    'LTC': 'LTCUSDT',
}

# Kept for the CoinGecko fallback path only
COINGECKO_IDS = {
    'BTC': 'bitcoin',
    'ETH': 'ethereum',
    'ADA': 'cardano',
    'SOL': 'solana',
    'DOT': 'polkadot',
    'AVAX': 'avalanche-2',
    'LINK': 'chainlink',
    'LTC': 'litecoin',
}
COINGECKO_BASE_URL = "https://api.coingecko.com/api/v3"

# --- CONFIGURE LOGGING ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('crypto_model.log'),
        logging.StreamHandler()
    ]
)

# --- IMPORTS ---
from sklearn.preprocessing import MinMaxScaler, RobustScaler
from tensorflow.keras.models import Sequential, load_model, Model
from tensorflow.keras.layers import (LSTM, Dense, Dropout, Bidirectional,
                                     BatchNormalization, Attention, Input,
                                     Concatenate, Conv1D, MaxPooling1D, Flatten)
from tensorflow.keras.regularizers import l1_l2
from tensorflow.keras.callbacks import EarlyStopping, ModelCheckpoint, ReduceLROnPlateau
from tensorflow.keras.optimizers import Adam
import tensorflow as tf

os.environ['TF_CPP_MIN_LOG_LEVEL'] = '2'
tf.get_logger().setLevel('ERROR')


class CryptoPredictionModel:
    def __init__(self):
        self.models = {}
        self.scalers = {}
        self.feature_scalers = {}
        self.lookback_days = 90

        if not os.path.exists('models'):
            os.makedirs('models')
        if not os.path.exists('scalers'):
            os.makedirs('scalers')

        np.random.seed(42)
        tf.random.set_seed(42)

        self.load_or_train_models()

    def _period_to_days(self, period):
        """Converts strings like '5y', '1y', '90d' into an integer day count."""
        period = str(period).strip().lower()
        try:
            if period.endswith("y"):
                days = int(float(period[:-1]) * 365)
            elif period.endswith("mo"):
                days = int(float(period[:-2]) * 30)
            elif period.endswith("d"):
                days = int(float(period[:-1]))
            else:
                days = int(period)
        except ValueError:
            days = 365
        return max(2, days)  # no 365-day cap needed with Binance

    # -----------------------------------------------------------------
    # Generic HTTP GET with retry/backoff, respecting Retry-After and
    # distinguishing "bad request" (don't retry) from rate-limit/5xx
    # (do retry).
    # -----------------------------------------------------------------
    def _http_get(self, url, params, max_retries=5, backoff_base=1.5):
        last_exc = None
        for attempt in range(max_retries):
            try:
                resp = requests.get(url, params=params, timeout=15)
                if resp.status_code in (429, 418):  # Binance: 418 = IP banned briefly
                    wait = float(resp.headers.get("Retry-After", backoff_base ** attempt))
                    logging.warning(f"Rate limited ({resp.status_code}). Retrying in {wait}s...")
                    time.sleep(wait)
                    continue
                if 400 <= resp.status_code < 500:
                    # Client error (bad params etc.) - retrying won't help
                    logging.error(f"Request failed with {resp.status_code}: {resp.text[:300]}")
                    resp.raise_for_status()
                resp.raise_for_status()
                return resp.json()
            except requests.exceptions.HTTPError as e:
                last_exc = e
                if e.response is not None and 400 <= e.response.status_code < 500:
                    raise  # don't retry client errors
                wait = backoff_base ** attempt
                time.sleep(wait)
            except requests.exceptions.RequestException as e:
                last_exc = e
                wait = backoff_base ** attempt
                logging.warning(f"Request failed ({e}). Retrying in {wait}s...")
                time.sleep(wait)
        raise last_exc or RuntimeError("Request failed after retries")

    # -----------------------------------------------------------------
    # Binance klines, paginated backwards in chunks of up to 1000 candles
    # -----------------------------------------------------------------
    def _get_binance_klines(self, pair, days):
        limit = 1000
        end_time = int(datetime.now().timestamp() * 1000)
        all_rows = []
        remaining = days

        while remaining > 0:
            fetch_count = min(limit, remaining)
            params = {
                "symbol": pair,
                "interval": "1d",
                "endTime": end_time,
                "limit": fetch_count,
            }
            batch = self._http_get(f"{BINANCE_BASE_URL}/klines", params)
            if not batch:
                break
            all_rows = batch + all_rows
            earliest_open_time = batch[0][0]
            end_time = earliest_open_time - 1  # step back before this batch
            remaining -= len(batch)
            if len(batch) < fetch_count:
                break  # ran out of history
            time.sleep(0.1)  # be polite, Binance limit is generous but no need to hammer

        return all_rows

    def get_crypto_data(self, symbol, period="5y"):
        """
        Fetches daily OHLCV data from Binance (primary) with a CoinGecko
        fallback if Binance is unreachable (e.g. geo-blocked).
        """
        days = self._period_to_days(period)
        pair = BINANCE_SYMBOLS.get(symbol)

        if pair:
            try:
                rows = self._get_binance_klines(pair, days)
                if rows:
                    df = pd.DataFrame(rows, columns=[
                        "open_time", "Open", "High", "Low", "Close", "Volume",
                        "close_time", "quote_asset_volume", "num_trades",
                        "taker_buy_base", "taker_buy_quote", "ignore"
                    ])
                    df["Date"] = pd.to_datetime(df["open_time"], unit="ms").dt.normalize()
                    df = df[["Date", "Open", "High", "Low", "Close", "Volume"]]
                    for col in ["Open", "High", "Low", "Close", "Volume"]:
                        df[col] = df[col].astype(float)
                    df = df.set_index("Date").sort_index()
                    df = df[~df.index.duplicated(keep="last")]
                    df['Volume'] = df['Volume'].ffill().fillna(0)
                    df = df.interpolate(method='linear').dropna()
                    if not df.empty:
                        return df
                    logging.error(f"Binance returned empty data for {symbol}")
            except Exception as e:
                logging.error(f"Binance fetch failed for {symbol}: {e}. Falling back to CoinGecko.")

        # ---- CoinGecko fallback ----
        return self._get_coingecko_data(symbol, days)

    def _get_coingecko_data(self, symbol, days):
        coingecko_id = COINGECKO_IDS.get(symbol)
        if not coingecko_id:
            logging.error(f"No CoinGecko id mapped for symbol {symbol}")
            return None
        try:
            # CoinGecko OHLC only accepts these exact values on the free tier
            allowed = [1, 7, 14, 30, 90, 180, 365]
            cg_days = min(allowed, key=lambda x: abs(x - min(days, 365)))

            ohlc_raw = self._http_get(
                f"{COINGECKO_BASE_URL}/coins/{coingecko_id}/ohlc",
                params={"vs_currency": "usd", "days": cg_days},
            )
            if not ohlc_raw:
                return None
            ohlc_df = pd.DataFrame(ohlc_raw, columns=["timestamp", "Open", "High", "Low", "Close"])
            ohlc_df["Date"] = pd.to_datetime(ohlc_df["timestamp"], unit="ms").dt.normalize()
            ohlc_df = ohlc_df.drop(columns=["timestamp"])

            chart_raw = self._http_get(
                f"{COINGECKO_BASE_URL}/coins/{coingecko_id}/market_chart",
                params={"vs_currency": "usd", "days": cg_days, "interval": "daily"},
            )
            volumes = chart_raw.get("total_volumes", []) if chart_raw else []
            vol_df = pd.DataFrame(volumes, columns=["timestamp", "Volume"])
            if not vol_df.empty:
                vol_df["Date"] = pd.to_datetime(vol_df["timestamp"], unit="ms").dt.normalize()
                vol_df = vol_df.drop(columns=["timestamp"]).groupby("Date", as_index=False)["Volume"].mean()
                data = pd.merge(ohlc_df, vol_df, on="Date", how="left")
            else:
                data = ohlc_df.copy()
                data["Volume"] = 0.0

            data = data.set_index("Date").sort_index()
            data = data[~data.index.duplicated(keep="last")]
            data['Volume'] = data['Volume'].ffill().fillna(0)
            data = data.interpolate(method='linear').dropna()
            return data if not data.empty else None
        except Exception as e:
            logging.error(f"CoinGecko fallback also failed for {symbol}: {e}")
            return None

    def get_current_prices(self, symbols):
        """Fetches current USD prices for multiple symbols via Binance ticker."""
        prices = {s: 0.0 for s in symbols}
        pairs = [BINANCE_SYMBOLS[s] for s in symbols if s in BINANCE_SYMBOLS]
        if not pairs:
            return prices
        try:
            import json
            result = self._http_get(
                f"{BINANCE_BASE_URL}/ticker/price",
                params={"symbols": json.dumps(pairs)},
            )
            pair_to_symbol = {v: k for k, v in BINANCE_SYMBOLS.items()}
            for item in result or []:
                sym = pair_to_symbol.get(item.get("symbol"))
                if sym:
                    prices[sym] = float(item["price"])
        except Exception as e:
            logging.error(f"Binance current price fetch failed: {e}. Falling back to CoinGecko.")
            try:
                ids = [COINGECKO_IDS[s] for s in symbols if s in COINGECKO_IDS]
                result = self._http_get(
                    f"{COINGECKO_BASE_URL}/simple/price",
                    params={"ids": ",".join(ids), "vs_currencies": "usd"},
                )
                id_to_symbol = {v: k for k, v in COINGECKO_IDS.items()}
                for coingecko_id, value in (result or {}).items():
                    sym = id_to_symbol.get(coingecko_id)
                    if sym and "usd" in value:
                        prices[sym] = float(value["usd"])
            except Exception as e2:
                logging.error(f"CoinGecko price fallback also failed: {e2}")
        return prices

    # -----------------------------------------------------------------
    # Everything below is unchanged from the original script
    # -----------------------------------------------------------------
    def engineer_features(self, data):
        df = data.copy()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        close_series = pd.Series(df['Close'].values.flatten(), index=df.index)
        high_series = pd.Series(df['High'].values.flatten(), index=df.index)
        low_series = pd.Series(df['Low'].values.flatten(), index=df.index)
        volume_series = pd.Series(df['Volume'].values.flatten(), index=df.index)

        df['returns'] = close_series.pct_change()
        df['log_returns'] = np.log(close_series / close_series.shift(1))
        df['sma_7'] = close_series.rolling(window=7).mean()
        df['sma_21'] = close_series.rolling(window=21).mean()
        df['sma_50'] = close_series.rolling(window=50).mean()
        df['ema_12'] = close_series.ewm(span=12).mean()
        df['ema_26'] = close_series.ewm(span=26).mean()
        df['volatility'] = df['returns'].rolling(window=21).std()
        df['rsi'] = ta.momentum.RSIIndicator(close_series, window=14).rsi()

        macd_indicator = ta.trend.MACD(close_series)
        df['macd'] = macd_indicator.macd()
        df['macd_signal'] = macd_indicator.macd_signal()
        df['macd_diff'] = macd_indicator.macd_diff()

        bollinger = ta.volatility.BollingerBands(close_series)
        df['bb_high'] = bollinger.bollinger_hband()
        df['bb_low'] = bollinger.bollinger_lband()
        df['bb_mid'] = bollinger.bollinger_mavg()
        df['bb_width'] = (df['bb_high'] - df['bb_low']) / df['bb_mid']

        df['volume_sma'] = volume_series.rolling(window=21).mean()
        df['volume_ratio'] = volume_series / df['volume_sma']

        df['atr'] = ta.volatility.AverageTrueRange(high_series, low_series, close_series, window=14).average_true_range()

        stoch = ta.momentum.StochasticOscillator(high_series, low_series, close_series)
        df['stoch_k'] = stoch.stoch()
        df['stoch_d'] = stoch.stoch_signal()

        df['obv'] = ta.volume.OnBalanceVolumeIndicator(close_series, volume_series).on_balance_volume()
        df['momentum'] = close_series - close_series.shift(4)
        df['roc'] = ta.momentum.ROCIndicator(close_series, window=12).roc()

        df = df.dropna()
        return df

    def _build_advanced_model(self, n_features):
        input_layer = Input(shape=(self.lookback_days, n_features))
        lstm1 = Bidirectional(LSTM(units=128, return_sequences=True,
                                   kernel_regularizer=l1_l2(l1=0.0001, l2=0.001)))(input_layer)
        lstm1 = BatchNormalization()(lstm1)
        lstm1 = Dropout(0.3)(lstm1)

        lstm2 = Bidirectional(LSTM(units=128, return_sequences=True,
                                   kernel_regularizer=l1_l2(l1=0.0001, l2=0.001)))(lstm1)
        lstm2 = BatchNormalization()(lstm2)
        lstm2 = Dropout(0.3)(lstm2)

        lstm3 = Bidirectional(LSTM(units=96, return_sequences=True,
                                   kernel_regularizer=l1_l2(l1=0.0001, l2=0.001)))(lstm2)
        lstm3 = BatchNormalization()(lstm3)
        lstm3 = Dropout(0.3)(lstm3)

        lstm4 = Bidirectional(LSTM(units=64, return_sequences=True))(lstm3)
        lstm4 = BatchNormalization()(lstm4)
        lstm4 = Dropout(0.3)(lstm4)

        attention = Attention()([lstm4, lstm4])

        lstm_final = LSTM(units=64, return_sequences=False)(attention)
        lstm_final = BatchNormalization()(lstm_final)
        lstm_final = Dropout(0.3)(lstm_final)

        dense1 = Dense(128, activation='relu', kernel_regularizer=l1_l2(l1=0.0001, l2=0.001))(lstm_final)
        dense1 = BatchNormalization()(dense1)
        dense1 = Dropout(0.3)(dense1)

        dense2 = Dense(64, activation='relu')(dense1)
        dense2 = BatchNormalization()(dense2)
        dense2 = Dropout(0.2)(dense2)

        dense3 = Dense(32, activation='relu')(dense2)
        dense3 = Dropout(0.2)(dense3)

        output = Dense(1)(dense3)

        model = Model(inputs=input_layer, outputs=output)
        optimizer = Adam(learning_rate=0.001, clipnorm=1.0)
        model.compile(optimizer=optimizer, loss='huber', metrics=['mae', 'mse'])
        return model

    def prepare_features(self, data_with_features):
        feature_columns = [
            'Close', 'returns', 'log_returns', 'sma_7', 'sma_21', 'sma_50',
            'ema_12', 'ema_26', 'volatility', 'rsi', 'macd', 'macd_signal',
            'macd_diff', 'bb_high', 'bb_low', 'bb_mid', 'bb_width',
            'volume_ratio', 'atr', 'stoch_k', 'stoch_d', 'obv', 'momentum', 'roc'
        ]
        available_features = [col for col in feature_columns if col in data_with_features.columns]
        feature_data = data_with_features[available_features].values

        scaler = RobustScaler()
        scaled_features = scaler.fit_transform(feature_data)

        X, y = [], []
        for i in range(self.lookback_days, len(scaled_features)):
            X.append(scaled_features[i - self.lookback_days:i])
            y.append(scaled_features[i, 0])

        return np.array(X), np.array(y), scaler

    def train_model(self, symbol):
        logging.info(f"Starting ADVANCED CNN-LSTM model training for {symbol}...")

        data = self.get_crypto_data(symbol, period="5y")
        if data is None or len(data) < self.lookback_days + 100:
            logging.error(f"Insufficient data for {symbol}")
            return False

        data_with_features = self.engineer_features(data)
        X, y, feature_scaler = self.prepare_features(data_with_features)
        if X is None or len(X) < 100:
            logging.error(f"Insufficient prepared data for {symbol}")
            return False

        model_path = f"models/model_{symbol.lower()}.keras"
        scaler_path = f"scalers/scaler_{symbol.lower()}.pkl"
        feature_scaler_path = f"scalers/feature_scaler_{symbol.lower()}.pkl"

        n_features = X.shape[2]
        model = self._build_advanced_model(n_features)

        early_stop = EarlyStopping(monitor='val_loss', patience=15, verbose=1,
                                    restore_best_weights=True, min_delta=0.0001)
        checkpoint = ModelCheckpoint(model_path, monitor='val_loss', save_best_only=True, verbose=1)
        reduce_lr = ReduceLROnPlateau(monitor='val_loss', factor=0.5, patience=5, min_lr=0.00001, verbose=1)

        logging.info(f"Training advanced model for {symbol}...")
        logging.info(f"Training samples: {len(X)}, Features: {n_features}")

        history = model.fit(
            X, y,
            epochs=200,
            batch_size=32,
            verbose=1,
            validation_split=0.15,
            callbacks=[early_stop, checkpoint, reduce_lr],
            shuffle=True
        )

        with open(scaler_path, 'wb') as f:
            price_scaler = MinMaxScaler()
            price_scaler.fit(data['Close'].values.reshape(-1, 1))
            pickle.dump(price_scaler, f)

        with open(feature_scaler_path, 'wb') as f:
            pickle.dump(feature_scaler, f)

        self.models[symbol] = load_model(model_path)
        self.scalers[symbol] = price_scaler
        self.feature_scalers[symbol] = feature_scaler

        final_loss = min(history.history['val_loss'])
        logging.info(f"Training complete for {symbol}. Best val_loss: {final_loss:.6f}")
        return True

    def load_or_train_models(self):
        symbols = ['BTC', 'ETH', 'ADA', 'SOL', 'DOT', 'AVAX', 'LINK', 'LTC']

        for symbol in symbols:
            model_path = f"models/model_{symbol.lower()}.keras"
            scaler_path = f"scalers/scaler_{symbol.lower()}.pkl"
            feature_scaler_path = f"scalers/feature_scaler_{symbol.lower()}.pkl"

            if (os.path.exists(model_path) and os.path.exists(scaler_path)
                    and os.path.exists(feature_scaler_path)):
                try:
                    self.models[symbol] = load_model(model_path)
                    with open(scaler_path, 'rb') as f:
                        self.scalers[symbol] = pickle.load(f)
                    with open(feature_scaler_path, 'rb') as f:
                        self.feature_scalers[symbol] = pickle.load(f)
                    logging.info(f"Loaded existing advanced model for {symbol}")
                    continue
                except Exception as e:
                    logging.error(f"Error loading {symbol}: {e}. Model not loaded.")
            else:
                logging.error(f"Model files missing for {symbol}. Model not loaded.")

    def predict_price(self, symbol, days_ahead=1):
        if symbol not in self.models or symbol not in self.feature_scalers:
            return None

        try:
            model = self.models[symbol]
            feature_scaler = self.feature_scalers[symbol]

            data = self.get_crypto_data(symbol, period="1y")
            if data is None or len(data) < self.lookback_days + 50:
                return None

            data_with_features = self.engineer_features(data)

            feature_columns = [
                'Close', 'returns', 'log_returns', 'sma_7', 'sma_21', 'sma_50',
                'ema_12', 'ema_26', 'volatility', 'rsi', 'macd', 'macd_signal',
                'macd_diff', 'bb_high', 'bb_low', 'bb_mid', 'bb_width',
                'volume_ratio', 'atr', 'stoch_k', 'stoch_d', 'obv', 'momentum', 'roc'
            ]
            available_features = [col for col in feature_columns if col in data_with_features.columns]

            recent_data = data_with_features[available_features].tail(self.lookback_days).values
            scaled_input = feature_scaler.transform(recent_data)
            X_test = np.reshape(scaled_input, (1, self.lookback_days, len(available_features)))

            scaled_prediction = model.predict(X_test, verbose=0)

            dummy_features = np.zeros((1, len(available_features)))
            dummy_features[0, 0] = scaled_prediction[0, 0]
            predicted_price = feature_scaler.inverse_transform(dummy_features)[0, 0]

            current_price_series_or_scalar = data['Close'].iloc[-1]
            if isinstance(current_price_series_or_scalar, pd.Series):
                current_price = float(current_price_series_or_scalar.iloc[0])
            else:
                current_price = float(current_price_series_or_scalar)

            recent_volatility = data_with_features['volatility'].iloc[-1]
            confidence = max(0.5, min(0.95, 1 - (recent_volatility * 10)))

            return {
                'symbol': symbol,
                'current_price': current_price,
                'predicted_price': float(predicted_price),
                'change_percent': float((predicted_price - current_price) / current_price * 100),
                'confidence': float(confidence),
                'prediction_date': (datetime.now() + timedelta(days=days_ahead)).strftime('%Y-%m-%d'),
                'volatility': float(recent_volatility) if not pd.isna(recent_volatility) else None
            }

        except Exception as e:
            logging.error(f"Error predicting {symbol}: {e}")
            import traceback
            logging.error(traceback.format_exc())
            return None

    def get_historical_data(self, symbol, days=30):
        try:
            data = self.get_crypto_data(symbol, period=f"{days+30}d")
            if data is None:
                return None

            data = data.tail(days)

            chart_data = []
            for date, row in data.iterrows():
                price_series_or_scalar = row['Close']
                if isinstance(price_series_or_scalar, pd.Series):
                    price_float = float(price_series_or_scalar.iloc[0])
                else:
                    price_float = float(price_series_or_scalar)

                chart_data.append({
                    'date': date.strftime('%Y-%m-%d'),
                    'price': price_float
                })
            return chart_data
        except Exception as e:
            logging.error(f"Error getting history for {symbol}: {e}")
            return None


# --- MAIN EXECUTION ---
if __name__ == "__main__":
    print("=" * 60)
    print("ADVANCED CRYPTOCURRENCY PREDICTION MODEL (Binance data)")
    print("=" * 60)
    print("\nInitializing model... This may take a while on first run.")
    print("The model will train on 5 years of data with 200 epochs.\n")

    try:
        model = CryptoPredictionModel()

        print("\n" + "=" * 60)
        print("MAKING PREDICTIONS FOR ALL CRYPTOCURRENCIES")
        print("=" * 60 + "\n")

        symbols = ['BTC', 'ETH', 'ADA', 'SOL', 'DOT', 'AVAX', 'LINK', 'LTC']

        results = []
        for symbol in symbols:
            print(f"\nPredicting {symbol}...")
            prediction = model.predict_price(symbol)

            if prediction:
                results.append(prediction)
                print(f"✓ {symbol}: Current ${prediction['current_price']:.2f} → "
                      f"Predicted ${prediction['predicted_price']:.2f} "
                      f"({prediction['change_percent']:+.2f}%) "
                      f"[Confidence: {prediction['confidence']*100:.1f}%]")
            else:
                print(f"✗ {symbol}: Prediction failed")

        print("\n" + "=" * 60)
        print("PREDICTION SUMMARY")
        print("=" * 60)

        if results:
            results.sort(key=lambda x: x['change_percent'], reverse=True)

            print("\n📈 TOP GAINERS (Predicted):")
            for r in results[:3]:
                print(f"  {r['symbol']}: {r['change_percent']:+.2f}% "
                      f"(${r['current_price']:.2f} → ${r['predicted_price']:.2f})")

            print("\n📉 TOP LOSERS (Predicted):")
            for r in results[-3:]:
                print(f"  {r['symbol']}: {r['change_percent']:+.2f}% "
                      f"(${r['current_price']:.2f} → ${r['predicted_price']:.2f})")

            avg_change = np.mean([r['change_percent'] for r in results])
            avg_confidence = np.mean([r['confidence'] for r in results])

            print(f"\n📊 MARKET OUTLOOK:")
            print(f"  Average predicted change: {avg_change:+.2f}%")
            print(f"  Average confidence: {avg_confidence*100:.1f}%")
            print(f"  Market sentiment: {'BULLISH 🚀' if avg_change > 0 else 'BEARISH 🐻'}")

        print("\n" + "=" * 60)
        print("DONE! Models saved in 'models/' directory")
        print("Logs saved in 'crypto_model.log'")
        print("=" * 60 + "\n")

    except Exception as e:
        print(f"\n❌ ERROR: {e}")
        import traceback
        traceback.print_exc()
        logging.error(f"Fatal error: {e}")
        logging.error(traceback.format_exc())