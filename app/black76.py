"""Vectorised Black-76 pricing, implied volatility and delta (r = 0, forward based)."""
from __future__ import annotations

import numpy as np
from scipy.special import ndtr

MIN_VOL, MAX_VOL = 1e-4, 20.0


def price(forward, strike, t_years, vol, is_call):
    f, k, t, v = (np.asarray(x, dtype=float) for x in (forward, strike, t_years, vol))
    with np.errstate(divide="ignore", invalid="ignore"):
        root = v * np.sqrt(t)
        d1 = (np.log(f / k) + 0.5 * root**2) / root
        d2 = d1 - root
        call = f * ndtr(d1) - k * ndtr(d2)
    intrinsic = np.maximum(f - k, 0.0)
    call = np.where(root > 0, call, intrinsic)
    return np.where(is_call, call, call - f + k)


def delta(forward, strike, t_years, vol, is_call):
    f, k, t, v = (np.asarray(x, dtype=float) for x in (forward, strike, t_years, vol))
    with np.errstate(divide="ignore", invalid="ignore"):
        root = v * np.sqrt(t)
        d1 = (np.log(f / k) + 0.5 * root**2) / root
        call = ndtr(d1)
    call = np.where(root > 0, call, np.nan)
    return np.where(is_call, call, call - 1.0)


def implied_vol(option_price, forward, strike, t_years, is_call, iterations: int = 60):
    """Bisection on the whole array at once. NaN where the price has no valid volatility."""
    p, f, k, t = np.broadcast_arrays(*(np.asarray(x, dtype=float) for x in (option_price, forward, strike, t_years)))
    calls = np.broadcast_to(np.asarray(is_call, dtype=bool), p.shape)
    intrinsic = np.where(calls, np.maximum(f - k, 0.0), np.maximum(k - f, 0.0))
    ceiling = np.where(calls, f, k)
    with np.errstate(invalid="ignore"):
        valid = (t > 0) & (f > 0) & (k > 0) & (p > intrinsic) & (p < ceiling)
    low = np.full(p.shape, MIN_VOL)
    high = np.full(p.shape, MAX_VOL)
    for _ in range(iterations):
        mid = 0.5 * (low + high)
        too_low = price(f, k, t, mid, calls) < p
        low = np.where(too_low, mid, low)
        high = np.where(too_low, high, mid)
    out = 0.5 * (low + high)
    at_bound = (out <= MIN_VOL * 1.01) | (out >= MAX_VOL * 0.99)
    return np.where(valid & ~at_bound, out, np.nan)
