"""轻量结构变点检测（BinSeg 二分变点分割）：零编译依赖纯 Python + NumPy 实现。"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


def _extract_ts(point: Dict[str, Any], fallback_idx: int) -> int:
    """兼容提取 K 线点时间戳（支持 timestamp / ts / time / t 字段）。"""
    for key in ("timestamp", "ts", "time", "t"):
        raw = point.get(key)
        if raw is not None:
            try:
                ts = int(float(raw))
                if ts > 10**11:
                    ts //= 1000
                return ts
            except (TypeError, ValueError):
                continue
    return int(fallback_idx)


def _extract_ohlc(points: List[Dict[str, Any]]) -> Tuple[np.ndarray, np.ndarray, np.ndarray, List[int]]:
    """安全提取收盘价、最高价、最低价数组与时间戳列表，防止非正值或 NaN 引发异常。"""
    n = len(points)
    closes = np.empty(n, dtype=np.float64)
    highs = np.empty(n, dtype=np.float64)
    lows = np.empty(n, dtype=np.float64)
    timestamps: List[int] = []

    for i, p in enumerate(points):
        try:
            c = float(p.get("close", 0.0))
        except (TypeError, ValueError):
            c = 0.01
        if not math.isfinite(c) or c <= 0.0:
            c = 0.01

        try:
            h = float(p.get("high", c))
        except (TypeError, ValueError):
            h = c
        if not math.isfinite(h) or h <= 0.0:
            h = c

        try:
            l = float(p.get("low", c))
        except (TypeError, ValueError):
            l = c
        if not math.isfinite(l) or l <= 0.0:
            l = c

        h = max(h, c)
        l = min(l, c)
        closes[i] = c
        highs[i] = h
        lows[i] = l
        timestamps.append(_extract_ts(p, i))

    return closes, highs, lows, timestamps


def _rolling_log_vol(log_c: np.ndarray, window: int = 5) -> np.ndarray:
    """计算 5 日滚动对数收益率标准差序列（长度与输入一致，首部平滑补齐）。"""
    n = len(log_c)
    roll_vol = np.zeros(n, dtype=np.float64)
    if n < 2:
        return roll_vol

    log_rets = np.diff(log_c)  # 长度 n - 1，第 j 项对应 day j -> day j+1
    for i in range(1, n):
        start = max(0, i - window)
        seg = log_rets[start:i]
        if len(seg) >= 2:
            roll_vol[i] = float(np.std(seg))
        else:
            roll_vol[i] = 0.0

    # 第 0、1 日无足够样本计算标准差，使用第 2 日波动率平滑补齐，避免人为 0 尖峰误导变点
    if n >= 3:
        roll_vol[0] = roll_vol[2]
        roll_vol[1] = roll_vol[2]

    return roll_vol


class _SegmentCostPrefix:
    """基于前缀和的 O(1) 区间代价评估器（线性趋势残差 SSE + 0.5 * 波动率均值 SSE）。"""

    def __init__(self, z_price: np.ndarray, z_vol: np.ndarray) -> None:
        n = len(z_price)
        self.n = n
        # 中心化下标坐标以提升数值稳定性
        idx = np.arange(n, dtype=np.float64) - (n - 1) * 0.5

        self.px = np.concatenate([[0.0], np.cumsum(idx)])
        self.pxx = np.concatenate([[0.0], np.cumsum(idx * idx)])
        self.py = np.concatenate([[0.0], np.cumsum(z_price)])
        self.pyy = np.concatenate([[0.0], np.cumsum(z_price * z_price)])
        self.pxy = np.concatenate([[0.0], np.cumsum(idx * z_price)])

        self.pv = np.concatenate([[0.0], np.cumsum(z_vol)])
        self.pvv = np.concatenate([[0.0], np.cumsum(z_vol * z_vol)])

    def segment_cost(self, a: int, b: int) -> float:
        """计算单个区间 [a, b) 的分段代价。"""
        m = float(b - a)
        if m <= 1.0:
            return 0.0

        sx = self.px[b] - self.px[a]
        sxx = self.pxx[b] - self.pxx[a]
        sy = self.py[b] - self.py[a]
        syy = self.pyy[b] - self.pyy[a]
        sxy = self.pxy[b] - self.pxy[a]

        vxx = sxx - (sx * sx) / m
        vyy = syy - (sy * sy) / m
        vxy = sxy - (sx * sy) / m
        sse_linear = max(0.0, vyy - (vxy * vxy) / max(vxx, 1e-12))

        sv = self.pv[b] - self.pv[a]
        svv = self.pvv[b] - self.pvv[a]
        sse_vol = max(0.0, svv - (sv * sv) / m)

        return float(sse_linear + 0.5 * sse_vol)

    def best_split(self, a: int, b: int, min_size: int) -> Optional[Tuple[int, float]]:
        """向量化评估区间 [a, b) 内所有满足最小长度约束的分割点，返回 (最优分割索引, 最大增益)。"""
        if b - a < 2 * min_size:
            return None

        ks = np.arange(a + min_size, b - min_size + 1, dtype=np.int64)
        if len(ks) == 0:
            return None

        parent_cost = self.segment_cost(a, b)

        # 左子段 [a, k)
        ml = (ks - a).astype(np.float64)
        sxl = self.px[ks] - self.px[a]
        sxxl = self.pxx[ks] - self.pxx[a]
        syl = self.py[ks] - self.py[a]
        syyl = self.pyy[ks] - self.pyy[a]
        sxyl = self.pxy[ks] - self.pxy[a]

        vxxl = np.maximum(sxxl - (sxl * sxl) / ml, 1e-12)
        vyyl = syyl - (syl * syl) / ml
        vxyl = sxyl - (sxl * syl) / ml
        sse_lin_l = np.maximum(0.0, vyyl - (vxyl * vxyl) / vxxl)

        svl = self.pv[ks] - self.pv[a]
        svvl = self.pvv[ks] - self.pvv[a]
        sse_vol_l = np.maximum(0.0, svvl - (svl * svl) / ml)

        # 右子段 [k, b)
        mr = (b - ks).astype(np.float64)
        sxr = self.px[b] - self.px[ks]
        sxxr = self.pxx[b] - self.pxx[ks]
        syr = self.py[b] - self.py[ks]
        syyr = self.pyy[b] - self.pyy[ks]
        sxyr = self.pxy[b] - self.pxy[ks]

        vxxr = np.maximum(sxxr - (sxr * sxr) / mr, 1e-12)
        vyyr = syyr - (syr * syr) / mr
        vxyr = sxyr - (sxr * syr) / mr
        sse_lin_r = np.maximum(0.0, vyyr - (vxyr * vxyr) / vxxr)

        svr = self.pv[b] - self.pv[ks]
        svvr = self.pvv[b] - self.pvv[ks]
        sse_vol_r = np.maximum(0.0, svvr - (svr * svr) / mr)

        gains = parent_cost - (sse_lin_l + 0.5 * sse_vol_l + sse_lin_r + 0.5 * sse_vol_r)
        best_pos = int(np.argmax(gains))
        best_gain = float(gains[best_pos])
        if not math.isfinite(best_gain):
            return None
        return int(ks[best_pos]), best_gain


def _classify_phase(
    cum_ret_pct: float,
    daily_slope_pct: float,
    volatility_pct: float,
    amplitude_pct: float,
) -> str:
    """根据四维段特征严格划分市场阶段标签。"""
    if cum_ret_pct >= 12.0 or (cum_ret_pct >= 7.0 and daily_slope_pct >= 0.55):
        return "主升拉盘"
    if cum_ret_pct <= -7.0 or (cum_ret_pct <= -4.0 and daily_slope_pct <= -0.35):
        return "回调洗盘"
    if volatility_pct <= 3.2 or amplitude_pct <= 22.0:
        return "横盘吸筹"
    return "震荡整理"


def _build_segments(
    closes: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    timestamps: List[int],
    bkps: List[int],
) -> List[Dict[str, Any]]:
    """按变点边界生成每段结构指标与阶段分类。"""
    n = len(closes)
    bounds = [0] + bkps + [n]
    segments: List[Dict[str, Any]] = []

    for idx in range(len(bounds) - 1):
        a = bounds[idx]
        b = bounds[idx + 1]
        if b <= a:
            continue

        duration = b - a
        c_start = float(closes[a])
        c_end = float(closes[b - 1])
        cum_ret_pct = round((c_end - c_start) / max(c_start, 1e-9) * 100.0, 2)
        daily_slope_pct = cum_ret_pct / max(duration - 1, 1)

        seg_closes = closes[a:b]
        if len(seg_closes) >= 2:
            seg_log_rets = np.diff(np.log(np.maximum(seg_closes, 0.01))) * 100.0
            volatility_pct = round(float(np.std(seg_log_rets)), 2)
        else:
            volatility_pct = 0.0

        seg_high = float(np.max(highs[a:b]))
        seg_low = float(np.min(lows[a:b]))
        amplitude_pct = (seg_high - seg_low) / max(seg_low, 1e-9) * 100.0

        phase = _classify_phase(cum_ret_pct, daily_slope_pct, volatility_pct, amplitude_pct)
        segments.append(
            {
                "start_idx": int(a),
                "end_idx": int(b),
                "start_ts": int(timestamps[a]),
                "end_ts": int(timestamps[b - 1]),
                "duration_days": int(duration),
                "phase": phase,
                "cum_ret_pct": float(cum_ret_pct),
                "volatility_pct": float(volatility_pct),
            }
        )

    return segments


def detect_market_changepoints(
    points: List[Dict[str, Any]],
    *,
    min_size: int = 8,
    max_bkps: int = 4,
) -> Dict[str, Any]:
    """
    对单品日 K 线序列执行轻量二分结构变点检测（BinSeg）：
    - 样本不足 20 根时安全降级返回 available=False；
    - 对全平/零方差序列提供零除保护，直接返回单段「横盘吸筹」；
    - 结合标准化对数价格线性趋势与 5 日滚动对数收益波动率寻找结构拐点，
      并划分「主升拉盘 / 回调洗盘 / 横盘吸筹 / 震荡整理」四类市场阶段。
    """
    if not points or len(points) < 20:
        return {
            "available": False,
            "changepoint_indices": [],
            "changepoint_timestamps": [],
            "segments": [],
            "current_phase": None,
        }

    min_size = max(int(min_size), 2)
    max_bkps = max(int(max_bkps), 0)
    n = len(points)

    closes, highs, lows, timestamps = _extract_ohlc(points)
    log_c = np.log(np.maximum(closes, 0.01))
    std_log_c = float(np.std(log_c))

    # 全平 / 零方差序列保护：严禁在无波动时执行标准化除零
    if not math.isfinite(std_log_c) or std_log_c < 1e-9:
        single_seg = {
            "start_idx": 0,
            "end_idx": int(n),
            "start_ts": int(timestamps[0]),
            "end_ts": int(timestamps[-1]),
            "duration_days": int(n),
            "phase": "横盘吸筹",
            "cum_ret_pct": 0.0,
            "volatility_pct": 0.0,
        }
        return {
            "available": True,
            "changepoint_indices": [],
            "changepoint_timestamps": [],
            "segments": [single_seg],
            "current_phase": {
                "phase": "横盘吸筹",
                "duration_days": int(n),
                "cum_ret_pct": 0.0,
                "volatility_pct": 0.0,
                "start_ts": int(timestamps[0]),
            },
        }

    z_price = (log_c - float(np.mean(log_c))) / std_log_c

    roll_vol = _rolling_log_vol(log_c, window=5)
    std_vol = float(np.std(roll_vol))
    if math.isfinite(std_vol) and std_vol >= 1e-9:
        z_vol = (roll_vol - float(np.mean(roll_vol))) / std_vol
    else:
        z_vol = np.zeros(n, dtype=np.float64)

    cost_calc = _SegmentCostPrefix(z_price, z_vol)

    # 维护活跃区间的候选最佳分割：(a, b) -> (best_k, best_gain) 或 None
    active_splits: Dict[Tuple[int, int], Optional[Tuple[int, float]]] = {
        (0, n): cost_calc.best_split(0, n, min_size)
    }
    bkps: List[int] = []

    def _run_greedy_pass(gain_threshold: float, target_max_bkps: int) -> None:
        while len(bkps) < target_max_bkps:
            best_seg: Optional[Tuple[int, int]] = None
            best_k = -1
            best_gain = -1.0

            for seg, cand in active_splits.items():
                if cand is None:
                    continue
                k, gain = cand
                if gain >= gain_threshold and gain > best_gain:
                    best_seg = seg
                    best_k = k
                    best_gain = gain

            if best_seg is None:
                break

            a, b = best_seg
            del active_splits[best_seg]
            bkps.append(best_k)
            active_splits[(a, best_k)] = cost_calc.best_split(a, best_k, min_size)
            active_splits[(best_k, b)] = cost_calc.best_split(best_k, b, min_size)

    min_gain = max(2.0 * math.log(n), 4.5)
    _run_greedy_pass(min_gain, max_bkps)

    # 长序列（n >= 40）在主阈值下切分不足 2 个变点时，启用次阈值补切至至少 2 个变点
    if n >= 40 and len(bkps) < 2 and max_bkps >= 2:
        soft_gain = max(0.45 * min_gain, 1.5 + 1e-12)
        _run_greedy_pass(soft_gain, min(2, max_bkps))

    bkps.sort()
    changepoint_indices = [int(k) for k in bkps]
    changepoint_timestamps = [int(timestamps[k]) for k in changepoint_indices]

    segments = _build_segments(closes, highs, lows, timestamps, changepoint_indices)
    last_seg = segments[-1]
    current_phase = {
        "phase": last_seg["phase"],
        "duration_days": last_seg["duration_days"],
        "cum_ret_pct": last_seg["cum_ret_pct"],
        "volatility_pct": last_seg["volatility_pct"],
        "start_ts": last_seg["start_ts"],
    }

    return {
        "available": True,
        "changepoint_indices": changepoint_indices,
        "changepoint_timestamps": changepoint_timestamps,
        "segments": segments,
        "current_phase": current_phase,
    }
