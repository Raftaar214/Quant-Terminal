"""Vectorised strike selection. Backtests pass many signals at once; paper trading passes one.

Every function returns, per signal, the index of the chosen strike or -1 when none qualifies.
Ties always resolve to the strike further out of the money.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .strategy_spec import StrikeRule


@dataclass
class ChainView:
    strikes: np.ndarray    # (K) ascending
    prices: np.ndarray     # (S, K) NaN where the contract has no fresh price
    deltas: np.ndarray     # (S, K) NaN where unknown
    atm: np.ndarray        # (S) ATM strike
    step: np.ndarray       # (S) strike grid
    straddle: np.ndarray   # (S) ATM CE + PE premium
    atm_iv: np.ndarray     # (S) fraction, 0.12 = 12%
    forward: np.ndarray    # (S)


def _further_otm(mask: np.ndarray, is_call: bool) -> np.ndarray:
    """Per row: furthest OTM True column, -1 for rows with none."""
    found = mask.any(axis=1)
    if is_call:
        index = mask.shape[1] - 1 - np.argmax(mask[:, ::-1], axis=1)
    else:
        index = np.argmax(mask, axis=1)
    return np.where(found, index, -1)


def _nearest(score: np.ndarray, is_call: bool) -> np.ndarray:
    """Per row: column of the smallest score. NaN or inf never wins."""
    clean = np.where(np.isfinite(score), np.round(score, 6), np.inf)
    best = clean.min(axis=1, keepdims=True)
    return _further_otm((clean == best) & np.isfinite(clean), is_call)


def _snap(view: ChainView, target: np.ndarray, is_call: bool) -> np.ndarray:
    listed = np.isfinite(view.prices)
    score = np.where(listed, np.abs(view.strikes[None, :] - target[:, None]), np.inf)
    return _nearest(score, is_call)


def _by_premium(view: ChainView, target: np.ndarray, match: str, is_call: bool) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        if match == "nearest_ge":
            return _further_otm(view.prices >= target[:, None], is_call)
        return _nearest(np.abs(view.prices - target[:, None]), is_call)


def mround(value: np.ndarray, base: int = 50) -> np.ndarray:
    return np.floor(value / base + 0.5) * base


def select_strikes(view: ChainView, opt_type: str, rule: StrikeRule) -> np.ndarray:
    is_call = opt_type == "CE"
    side = 1.0 if is_call else -1.0
    name = rule.rule
    if name == "atm_offset":
        picked = _snap(view, view.atm + side * rule.n * view.step, is_call)
    elif name == "atm_points":
        picked = _snap(view, view.atm + side * rule.points, is_call)
    elif name == "premium":
        picked = _by_premium(view, np.full(view.atm.shape, rule.premium), rule.match, is_call)
    elif name == "pct_straddle":
        target = np.maximum(rule.pct / 100.0 * view.straddle, rule.min_premium)
        picked = _by_premium(view, target, rule.match, is_call)
    elif name == "straddle_mult":
        picked = _snap(view, view.atm + side * mround(view.straddle * rule.y), is_call)
    elif name == "iv_move":
        move = view.atm_iv / np.sqrt(252.0) * rule.z * view.forward
        picked = _snap(view, view.atm + side * mround(move), is_call)
    elif name == "delta":
        # Same as the backtester (D:\Engine bt/selectors.py): nearest delta, skipped when it is more than
        # `tolerance` away on either side. `match` applies to premium rules only.
        distance = np.abs(np.abs(view.deltas) * 100.0 - rule.delta)
        distance = np.where(np.isfinite(view.prices), distance, np.nan)
        picked = _nearest(distance, is_call)
        if rule.tolerance is not None:
            rows = np.arange(len(picked))
            chosen = np.where(picked >= 0, distance[rows, np.maximum(picked, 0)], np.inf)
            picked = np.where(np.round(chosen, 6) <= rule.tolerance, picked, -1)
    else:
        raise ValueError(f"Unknown strike rule {name}")
    # A target that could not be computed (missing straddle, IV or ATM) selects nothing.
    if name in ("atm_offset", "atm_points", "straddle_mult", "iv_move"):
        unknown = ~np.isfinite(view.atm)
        if name == "straddle_mult":
            unknown |= ~np.isfinite(view.straddle)
        if name == "iv_move":
            unknown |= ~np.isfinite(view.atm_iv) | ~np.isfinite(view.forward)
        picked = np.where(unknown, -1, picked)
    if name == "pct_straddle":
        picked = np.where(np.isfinite(view.straddle), picked, -1)
    return picked
