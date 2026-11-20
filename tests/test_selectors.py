"""Strike selection rules, including ties and missing prices."""
from __future__ import annotations

import numpy as np

from app.selectors import ChainView, select_strikes
from app.strategy_spec import StrikeRule

STRIKES = np.array([24800.0, 24900.0, 25000.0, 25100.0, 25200.0])


def view(prices, deltas=None, atm=25000.0, straddle=200.0):
    prices = np.asarray(prices, dtype=float)[None, :]
    deltas = np.full(prices.shape, np.nan) if deltas is None else np.asarray(deltas, dtype=float)[None, :]
    one = lambda x: np.array([x], dtype=float)
    return ChainView(STRIKES, prices, deltas, one(atm), one(100.0), one(straddle), one(0.15), one(25000.0))


def pick(chain, kind, rule):
    return int(select_strikes(chain, kind, rule)[0])


def test_premium_tie_goes_further_out_of_the_money():
    prices = [50.0, 50.0, 50.0, 50.0, 50.0]
    rule = StrikeRule("premium", premium=50.0, match="closest")
    assert pick(view(prices), "CE", rule) == 4
    assert pick(view(prices), "PE", rule) == 0


def test_premium_at_least_picks_the_cheapest_qualifying_strike():
    assert pick(view([300.0, 200.0, 100.0, 40.0, 10.0]), "CE", StrikeRule("premium", premium=35.0)) == 3
    assert pick(view([10.0, 40.0, 100.0, 200.0, 300.0]), "PE", StrikeRule("premium", premium=35.0)) == 1


def test_delta_tie_tolerance_and_missing_prices():
    deltas = [0.30, 0.20, 0.10, 0.20, 0.10]
    assert pick(view([9.0] * 5, deltas), "CE", StrikeRule("delta", delta=10.0, tolerance=None)) == 4
    assert pick(view([9.0] * 5, deltas), "PE", StrikeRule("delta", delta=10.0, tolerance=None)) == 2
    assert pick(view([9.0] * 5, [0.45] * 5), "CE", StrikeRule("delta", delta=10.0, tolerance=5.0)) == -1
    assert pick(view([np.nan, 9.0, 9.0, 9.0, np.nan], deltas), "CE", StrikeRule("delta", delta=10.0, tolerance=None)) == 2


def test_offsets_snap_to_listed_strikes_and_empty_chain_selects_nothing():
    assert pick(view([9.0] * 5), "CE", StrikeRule("atm_offset", n=1)) == 3
    assert pick(view([9.0] * 5), "PE", StrikeRule("atm_points", points=200.0)) == 0
    assert pick(view([9.0, 9.0, 9.0, np.nan, 9.0]), "CE", StrikeRule("atm_offset", n=1)) == 4
    assert pick(view([np.nan] * 5), "CE", StrikeRule("atm_offset", n=0)) == -1
    assert pick(view([9.0] * 5, straddle=np.nan), "CE", StrikeRule("pct_straddle", pct=10.0)) == -1
