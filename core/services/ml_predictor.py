"""Mô hình Học máy (RandomForest / HistGradientBoosting) dự báo mực nước ngắn hạn.

Huấn luyện trên dữ liệu chuỗi thời gian (lượng mưa t, t-1, mực triều t, mực nước t-1,
tỷ lệ công suất bơm đang chạy) và đánh giá bằng các chỉ số khoa học: RMSE, MAE, R2, NSE.
"""
import math
import numpy as np
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from core.models import DrainageChannel, Gate, Pump
from core.services import engine


def nash_sutcliffe_efficiency(y_true, y_pred):
    """Chỉ số Nash-Sutcliffe Efficiency (NSE) chuẩn thủy văn."""
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    denom = np.sum((y_true - np.mean(y_true)) ** 2)
    if denom <= 1e-12:
        return 1.0 if np.allclose(y_true, y_pred) else 0.0
    return float(1.0 - np.sum((y_true - y_pred) ** 2) / denom)


def _generate_training_series(channel, n_steps=240, seed=42):
    """Sinh tập chuỗi thời gian đa chế độ (mưa nhẹ, mưa cực đoan, triều cường)
    từ mô hình vật lý để huấn luyện và kiểm định khi DB chưa có chuỗi đo dài.
    """
    rng = np.random.default_rng(seed)
    pumps = list(Pump.objects.filter(channel=channel, station__is_active=True))
    gates = list(Gate.objects.filter(channel=channel, is_active=True))
    max_pump_cap = sum((p.capacity_m3h or 0.0) for p in pumps if p.status not in ('Fault', 'Maintenance'))

    invert = channel.invert_level_m or 0.0
    level = invert + 0.2
    prev_rain = 0.0

    X, y = [], []
    for t in range(n_steps):
        rain = float(max(0.0, rng.gamma(1.6, 18.0) if rng.random() < 0.45 else rng.uniform(0.0, 6.0)))
        tide = float(0.6 + 1.1 * math.sin(t * math.pi / 12.0) + rng.normal(0.0, 0.05))
        pump_ratio = float(1.0 if level >= (channel.pump_threshold_m or 0.7) else (0.5 if rain > 35.0 else 0.0))

        # Cập nhật trạng thái tạm thời trong bộ nhớ để mô phỏng
        saved = {p.id: p.status for p in pumps}
        active_cap = 0.0
        for p in pumps:
            if p.status in ('Fault', 'Maintenance'):
                continue
            if pump_ratio > 0 and active_cap < max_pump_cap * pump_ratio:
                p.status = 'Running'
                active_cap += (p.capacity_m3h or 0.0)
            else:
                p.status = 'Standby'

        res = engine.simulate_channel(
            channel, pumps, gates,
            rainfall_mm=rain,
            duration_minutes=60,
            initial_level_m=level,
            tide_level_m=tide,
        )
        for p in pumps:
            p.status = saved[p.id]

        # Nhiễu đo cảm biến thực tế (+/- 1.5 cm)
        next_level = float(max(invert, res['level_m'] + rng.normal(0.0, 0.015)))
        X.append([rain, prev_rain, tide, level, pump_ratio])
        y.append(next_level)

        prev_rain = rain
        level = next_level

    return np.array(X, dtype=float), np.array(y, dtype=float)


def train_and_evaluate(channel, n_steps=240):
    """Huấn luyện RandomForestRegressor theo split thời gian 80/20 và trả về metrics."""
    X, y = _generate_training_series(channel, n_steps=n_steps)
    split_idx = int(len(X) * 0.8)
    X_train, X_test = X[:split_idx], X[split_idx:]
    y_train, y_test = y[:split_idx], y[split_idx:]

    model = RandomForestRegressor(n_estimators=80, max_depth=10, random_state=42)
    model.fit(X_train, y_train)
    y_pred = model.predict(X_test)

    rmse = float(math.sqrt(mean_squared_error(y_test, y_pred)))
    mae = float(mean_absolute_error(y_test, y_pred))
    r2 = float(r2_score(y_test, y_pred))
    nse = nash_sutcliffe_efficiency(y_test, y_pred)

    return model, {
        'model_name': 'RandomForestRegressor (n=80)',
        'train_samples': len(X_train),
        'test_samples': len(X_test),
        'rmse_m': round(rmse, 4),
        'mae_m': round(mae, 4),
        'r2': round(r2, 4),
        'nse': round(nse, 4),
    }


def forecast_channel_water_level(channel_id=None, horizon_hours=6, rainfall_forecast=None, tide_forecast=None):
    """Dự báo mực nước ngắn hạn cho một cống kèm các chỉ số đánh giá mô hình."""
    if channel_id is not None:
        channel = DrainageChannel.objects.filter(id=channel_id, is_active=True).first()
    else:
        channel = DrainageChannel.objects.filter(is_active=True).order_by('id').first()

    if not channel:
        return {'error': 'Không tìm thấy cống thoát nước hoạt động.'}

    model, metrics = train_and_evaluate(channel)

    reading = channel.readings.first()
    cur_level = reading.level_m if reading else (channel.invert_level_m or 0.0)
    prev_rain = 0.0
    road_level = channel.road_level_m if channel.road_level_m is not None else 1.5

    rain_seq = rainfall_forecast or [25.0, 45.0, 60.0, 40.0, 20.0, 10.0][:horizon_hours]
    tide_seq = tide_forecast or [
        round(0.6 + 1.1 * math.sin(h * math.pi / 12.0), 3) for h in range(len(rain_seq))
    ]

    forecasts = []
    for h, rain in enumerate(rain_seq):
        tide = tide_seq[h] if h < len(tide_seq) else 0.5
        pump_ratio = 1.0 if cur_level >= (channel.pump_threshold_m or 0.7) else 0.0
        pred_level = float(model.predict([[float(rain), float(prev_rain), float(tide), float(cur_level), pump_ratio]])[0])
        pred_level = round(max(channel.invert_level_m or 0.0, pred_level), 4)
        forecasts.append({
            'hour': h + 1,
            'rainfall_mm': float(rain),
            'tide_level_m': float(tide),
            'predicted_level_m': pred_level,
            'road_level_m': road_level,
            'flood_risk': 'Danger' if pred_level >= road_level else ('Warning' if pred_level >= road_level - 0.25 else 'Safe'),
        })
        prev_rain = rain
        cur_level = pred_level

    return {
        'channel_id': channel.id,
        'channel_name': channel.channel_name,
        'metrics': metrics,
        'forecasts': forecasts,
    }
