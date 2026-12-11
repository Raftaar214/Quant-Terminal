"""Intraday option-buying algos for paper forward tests.

Three strategies run on live ticks every trading day until you stop them:

* scalper - option-buying scalper. A breakout of the last few one-minute candles of the future, on the right side of
  VWAP and with EMA 9 above (below) EMA 21, buys a call (put). The strike is the one between delta 0.55 and 0.75 with
  the best target score, sized with every lot the capital buys. Each trade risks a fixed rupee amount: the stop and
  target come from that risk, the quantity and the charges. Three trades and a daily loss limit end the day.
* mother - mother candle breakout. Two or more five-minute candles close inside the high and low of a mother candle, a candle
  closes outside, and the break of that breakout candle's high (low) in the next candle buys a call (put). Its other end,
  or its middle, is the stop.
* orb - opening range breakout. The high and low of the first 15 minutes are marked. A candle that closes beyond a
  level, comes back to retest it and bounces buys an in-the-money call (upside) or put (downside). Every break is
  checked for signs of a false breakout and the option chain (PCR, change in open interest, spread) is read first.

Both work on any underlying with options in the broker's instrument file (NIFTY, SENSEX, CRUDEOIL, NATURALGAS ...).
Entries buy at the ask and exits sell at the bid. Every strike that is checked is kept with the result of each filter,
so the page can show the chain in green and red. No order is sent to the broker.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from . import black76, instrument_file
from . import mother as mother_rules
from .analytics import years_to
from .brokers.base import BrokerError
from .costs import validate_rates
from .legs import segment_open, session_end, session_start
from .strategy_spec import SpecError

MAX_EVENTS = 400
QUOTE_RETRY_SEC = 10                       # mother: how long a break waits for a usable option quote
_PRIOR_CACHE: Dict[Any, List[dict]] = {}   # mother: candles of earlier days by (instrument, day, candle minutes), shared by every model
MAX_CANDLES = 1000
OPTION_SEGMENTS = ("NSE_FO", "BSE_FO", "MCX_FO", "NSE_COM")

CHARGES = [
    ("Charges", "brokerage_per_order", "Brokerage per order (₹)", "number", 20.0, {"min": 0}),
    ("Charges", "exchange_pct", "Exchange charges (% of turnover)", "number", 0.03553, {"min": 0, "max": 1}),
    ("Charges", "sebi_pct", "SEBI fee (% of turnover)", "number", 0.0001, {"min": 0, "max": 1}),
    ("Charges", "stt_sell_pct", "STT / CTT on sell (% of premium)", "number", 0.15, {"min": 0, "max": 1}),
    ("Charges", "stamp_buy_pct", "Stamp duty on buy (% of premium)", "number", 0.003, {"min": 0, "max": 1}),
    ("Charges", "gst_pct", "GST (% of brokerage and fees)", "number", 18.0, {"min": 0, "max": 50}),
]
EXPIRY_RULES = [["nearest", "Nearest expiry"], ["nearest_roll", "Nearest, next one on expiry day"], ["next", "Next expiry"]]

SCALPER_PARAMS = [
    ("Risk", "capital", "Capital for premium (₹)", "number", 30000.0, {"min": 1000}),
    ("Risk", "daily_loss", "Daily max loss incl. charges (₹)", "number", 1000.0, {"min": 1}),
    ("Risk", "max_trades", "Max trades per day", "int", 3, {"min": 1, "max": 50}),
    ("Risk", "max_losses", "Stop for the day after this many losing trades (0 = off)", "int", 0, {"min": 0, "max": 50}),
    ("Risk", "trade_risk", "Risk per trade (₹, blank = daily loss ÷ trades)", "optional_number", None, {"min": 1}),
    ("Risk", "reward_ratio", "Reward ÷ risk", "number", 1.5, {"min": 0.1, "max": 20}),
    ("Risk", "min_trade_risk", "No new trade if the risk left is below (₹)", "number", 200.0, {"min": 0}),
    ("Signal", "signal_source", "Signal instrument", "choice", "future", {"choices": [["future", "Current-month future"], ["spot", "Spot index"]]}),
    ("Signal", "candle_min", "Candle (minutes)", "int", 1, {"min": 1, "max": 15}),
    ("Signal", "breakout_candles", "Break the last N completed candles", "int", 5, {"min": 2, "max": 60}),
    ("Signal", "ema_fast", "EMA fast", "int", 9, {"min": 2, "max": 200}),
    ("Signal", "ema_slow", "EMA slow", "int", 21, {"min": 3, "max": 400}),
    ("Signal", "range_min", "Range of those candles at least (points)", "number", 8.0, {"min": 0}),
    ("Signal", "range_max", "Range of those candles at most (points)", "number", 30.0, {"min": 0}),
    ("Signal", "vwap_filter", "Price on the VWAP side of the trade", "bool", True, {}),
    ("Strike", "strikes_each_side", "Strikes scanned each side of ATM", "int", 10, {"min": 1, "max": 30}),
    ("Strike", "delta_min", "Delta at least", "number", 0.55, {"min": 0.01, "max": 1}),
    ("Strike", "delta_max", "Delta at most", "number", 0.75, {"min": 0.01, "max": 1}),
    ("Strike", "max_spread", "Bid-ask spread at most (₹)", "number", 1.0, {"min": 0}),
    ("Strike", "min_volume", "Volume at least (contracts, 0 = off)", "number", 50000.0, {"min": 0}),
    ("Strike", "min_oi", "Open interest at least (contracts, 0 = off)", "number", 25000.0, {"min": 0}),
    ("Strike", "volume_in_quantity", "Feed volume and OI are in quantity (divide by lot size)", "bool", True, {}),
    ("Strike", "min_stop_spreads", "Stop at least this many spreads", "number", 3.0, {"min": 0}),
    ("Strike", "stop_slippage", "Points kept for stop slippage", "number", 0.5, {"min": 0}),
    ("Trade", "entry_offset", "Entry limit above the ask (₹)", "number", 0.2, {"min": 0}),
    ("Trade", "max_hold_sec", "Max holding time (seconds)", "int", 180, {"min": 5, "max": 86400}),
    ("Trade", "cooldown_sec", "Wait after an exit (seconds)", "int", 300, {"min": 0, "max": 86400}),
    ("Trade", "lock_ladder", "Premium lock ladder: option points reach:lock, comma separated (6.5:0, 10:6.5 = at +6.5 lock the entry, at +10 lock +6.5; blank = off)", "ladder", [], {}),
    ("Trade", "target_off", "No fixed target: run until the stop, a ladder lock, the holding time or square-off", "bool", False, {}),
    ("Session", "entry_start", "Entries from", "time", "09:36", {}),
    ("Session", "entry_end", "Entries until", "time", "15:00", {}),
    ("Session", "square_off", "Square off at", "time", "15:10", {}),
    ("Session", "no_backfill", "Start fresh: use no candles from before the test started", "bool", False, {}),
    ("Expiry", "expiry_rule", "Option expiry", "choice", "nearest", {"choices": EXPIRY_RULES}),
    ("Expiry", "trade_on_expiry_day", "Trade on expiry day", "bool", False, {}),
    ("Expiry", "event_days", "No-trade dates (YYYY-MM-DD, comma separated)", "dates", [], {}),
    ("Expiry", "trade_dte", "Trade only on these days to expiry (0 = expiry day, comma separated, blank = every day)", "ints", [], {"min": 0, "max": 30}),
    ("Guards", "stale_quote_sec", "No entry if a quote is older than (seconds)", "number", 2.0, {"min": 0.1}),
    ("Guards", "feed_lost_sec", "Feed stopped: check the missed minutes after no tick for (seconds)", "number", 5.0, {"min": 1}),
] + CHARGES

ORB_PARAMS = [
    ("Opening range", "range_start", "Range starts (blank = market open)", "optional_time", None, {}),
    ("Opening range", "range_minutes", "Range length (minutes)", "int", 15, {"min": 1, "max": 180}),
    ("Opening range", "reference", "Levels from", "choice", "spot", {"choices": [["spot", "Spot (the option's underlying)"], ["future", "Current-month future"]]}),
    ("Opening range", "range_high", "Range high by hand (blank = from ticks)", "optional_number", None, {"min": 0}),
    ("Opening range", "range_low", "Range low by hand (blank = from ticks)", "optional_number", None, {"min": 0}),
    ("Opening range", "min_range_pct", "Skip the day if the range is below (% of price)", "number", 0.1, {"min": 0}),
    ("Opening range", "max_range_pct", "Skip the day if the range is above (% of price)", "number", 1.5, {"min": 0}),
    ("Breakout", "confirm_candle_min", "Breakout candle (minutes)", "int", 5, {"min": 1, "max": 60}),
    ("Breakout", "break_buffer_pct", "Close beyond the level by (% of range)", "number", 5.0, {"min": 0}),
    ("Breakout", "min_break_body_pct", "Breakout candle body at least (% of its high-low)", "number", 40.0, {"min": 0, "max": 100}),
    ("Breakout", "min_break_volume_ratio", "Breakout volume vs average (×, 0 = off)", "number", 1.2, {"min": 0}),
    ("Breakout", "volume_baseline", "Average volume of", "choice", "recent", {"choices": [["recent", "The 20 minutes before the breakout"], ["range", "The opening range"]]}),
    ("Breakout", "vwap_filter", "Breakout closes on the VWAP side", "bool", True, {}),
    ("Breakout", "ema_filter", "Trend EMA of 1-minute closes: calls above it, puts below it (0 = off)", "int", 0, {"min": 0, "max": 500}),
    ("Breakout", "require_retest", "Wait for a retest and bounce", "bool", True, {}),
    ("Breakout", "retest_zone_pct", "Retest: price returns within (% of range)", "number", 20.0, {"min": 0}),
    ("Breakout", "fail_close_pct", "False breakout: closes back inside by (% of range)", "number", 25.0, {"min": 0}),
    ("Breakout", "retest_timeout_min", "Give up waiting for the retest after (minutes)", "int", 60, {"min": 1, "max": 600}),
    ("Breakout", "trade_false_breakout", "Trade the reversal of a false breakout", "bool", False, {}),
    ("Option", "itm_strikes", "Strikes in the money (0 = ATM)", "int", 1, {"min": 0, "max": 10}),
    ("Option", "lots", "Lots", "int", 1, {"min": 1, "max": 100}),
    ("Option", "max_spread_pct", "Bid-ask spread at most (% of premium)", "number", 2.0, {"min": 0}),
    ("Option chain", "chain_strikes", "Strikes each side of ATM read for the analysis", "int", 10, {"min": 2, "max": 30}),
    ("Option chain", "volume_in_quantity", "Feed volume and OI are in quantity (divide by lot size)", "bool", True, {}),
    ("Option chain", "pcr_filter", "Use the put-call ratio", "bool", True, {}),
    ("Option chain", "pcr_min_ce", "Call entry needs PCR at least", "number", 0.7, {"min": 0}),
    ("Option chain", "pcr_max_pe", "Put entry needs PCR at most", "number", 1.3, {"min": 0}),
    ("Option chain", "oi_filter", "Change in OI near ATM supports the trade", "bool", True, {}),
    ("Exit", "exit_mode", "Exit by", "choice", "levels", {"choices": [["levels", "Stop and target on the underlying (below)"], ["rupees", "Fixed rupees per trade"]]}),
    ("Exit", "rupee_target", "Rupee exit: profit per trade after all charges (₹)", "number", 500.0, {"min": 1}),
    ("Exit", "rupee_stop", "Rupee exit: loss per trade including charges (₹)", "number", 300.0, {"min": 1}),
    ("Exit", "loss_cap", "Max loss per trade incl. charges (₹, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "profit_book", "Book profit at (₹ after all charges, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "profit_lock_at", "Profit lock: starts once the open profit reaches (₹ after all charges, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "profit_lock_keep", "Profit lock: then sell if it falls back to (₹ after all charges, 0 = breakeven)", "number", 0.0, {"min": 0}),
    ("Exit", "stop_basis", "Stop loss beyond", "choice", "retest", {"choices": [["retest", "The retest swing low / high"], ["level", "The level, back inside"], ["range_mid", "The middle of the range"]]}),
    ("Exit", "stop_buffer_pct", "Stop buffer (% of range)", "number", 10.0, {"min": 0}),
    ("Exit", "target_mode", "Target", "choice", "risk", {"choices": [["risk", "A multiple of the risk"], ["range", "A multiple of the range width"]]}),
    ("Exit", "target_r", "Target (× risk)", "number", 2.0, {"min": 0.1}),
    ("Exit", "target_range_mult", "Target (× range width)", "number", 1.0, {"min": 0.1}),
    ("Exit", "trail_breakeven_r", "Move the stop to entry after (× risk, 0 = off)", "number", 1.0, {"min": 0}),
    ("Exit", "premium_stop_pct", "Exit if the premium falls by (%, 0 = off)", "number", 30.0, {"min": 0, "max": 100}),
    ("Exit", "max_hold_min", "Max holding (minutes, 0 = off)", "int", 0, {"min": 0, "max": 900}),
    ("Risk", "capital", "Capital (₹)", "number", 50000.0, {"min": 1000}),
    ("Risk", "daily_loss", "Daily max loss incl. charges (₹)", "number", 3000.0, {"min": 1}),
    ("Risk", "max_trades", "Max trades per day", "int", 2, {"min": 1, "max": 20}),
    ("Risk", "max_losses", "Stop for the day after this many losing trades (0 = off)", "int", 0, {"min": 0, "max": 50}),
    ("Risk", "one_per_side", "One trade per side per day", "bool", True, {}),
    ("Session", "entry_start", "Entries from (blank = when the range ends)", "optional_time", None, {}),
    ("Session", "entry_end", "Entries until", "time", "14:30", {}),
    ("Session", "square_off", "Square off at", "time", "15:15", {}),
    ("Expiry", "expiry_rule", "Option expiry", "choice", "nearest_roll", {"choices": EXPIRY_RULES}),
    ("Expiry", "trade_on_expiry_day", "Trade on expiry day", "bool", True, {}),
    ("Expiry", "event_days", "No-trade dates (YYYY-MM-DD, comma separated)", "dates", [], {}),
    ("Expiry", "trade_dte", "Trade only on these days to expiry (0 = expiry day, comma separated, blank = every day)", "ints", [], {"min": 0, "max": 30}),
    ("Guards", "stale_quote_sec", "No entry if a quote is older than (seconds)", "number", 3.0, {"min": 0.1}),
    ("Guards", "feed_lost_sec", "Feed stopped: check the missed minutes after no tick for (seconds)", "number", 10.0, {"min": 1}),
] + CHARGES

MOTHER_PARAMS = [
    ("Signal", "reference", "Candles from", "choice", "spot", {"choices": [["spot", "Spot (the option's underlying)"], ["future", "Current-month future"]]}),
    ("Signal", "candle_min", "Candle (minutes)", "int", 5, {"min": 1, "max": 60}),
    ("Signal", "break_by", "Breakout candle at the latest (candles after the mother)", "int", 4, {"min": 3, "max": 12}),
    ("Signal", "inside_mode", "Candles between stay inside the mother", "choice", "close", {"choices": [["close", "By close (wicks may go outside)"], ["full", "High and low too"]]}),
    ("Signal", "entry_valid", "Entry only in the next (candles)", "int", 1, {"min": 1, "max": 3}),
    ("Signal", "sides", "Trades", "choice", "both", {"choices": [["both", "Calls and puts"], ["CE", "Calls only"], ["PE", "Puts only"]]}),
    ("Filters", "min_break_pct", "Breakout candle high-low at least (% of price, 0 = off)", "number", 0.0, {"min": 0, "max": 20}),
    ("Filters", "min_close_pct", "Breakout closes beyond the mother candle by at least (% of price, 0 = off)", "number", 0.0, {"min": 0, "max": 20}),
    ("Filters", "min_break_atr", "Breakout candle at least (× average candle before it, 0 = off)", "number", 0.0, {"min": 0, "max": 20}),
    ("Filters", "atr_candles", "Average of the last (candles, earlier days included)", "int", 14, {"min": 2, "max": 200}),
    ("Filters", "same_colour", "Mother candle green for a buy, red for a sell", "bool", False, {}),
    ("Option", "itm_strikes", "Strikes in the money (0 = ATM)", "int", 0, {"min": 0, "max": 10}),
    ("Option", "lots", "Lots", "int", 1, {"min": 1, "max": 100}),
    ("Option", "max_spread_pct", "Bid-ask spread at most (% of premium)", "number", 2.0, {"min": 0}),
    ("Option chain", "chain_strikes", "Strikes each side of ATM read for the analysis", "int", 10, {"min": 2, "max": 30}),
    ("Option chain", "volume_in_quantity", "Feed volume and OI are in quantity (divide by lot size)", "bool", True, {}),
    ("Option chain", "pcr_filter", "Use the put-call ratio", "bool", False, {}),
    ("Option chain", "pcr_min_ce", "Call entry needs PCR at least", "number", 0.7, {"min": 0}),
    ("Option chain", "pcr_max_pe", "Put entry needs PCR at most", "number", 1.3, {"min": 0}),
    ("Option chain", "oi_filter", "Change in OI near ATM supports the trade", "bool", False, {}),
    ("Exit", "stop_basis", "Stop loss at", "choice", "candle", {"choices": [["candle", "The other end of the breakout candle"], ["half", "The middle of the breakout candle"]]}),
    ("Exit", "target_r", "Target (× risk)", "number", 1.0, {"min": 0.1}),
    ("Exit", "ema_exit", "Trail: exit when a candle closes back across the EMA (length, 0 = off)", "int", 0, {"min": 0, "max": 200}),
    ("Exit", "trail_breakeven_r", "Move the stop to entry after (× risk, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "premium_stop_pct", "Exit if the premium falls by (%, 0 = off)", "number", 0.0, {"min": 0, "max": 100}),
    ("Exit", "loss_cap", "Max loss per trade incl. charges (₹, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "profit_book", "Book profit at (₹ after all charges, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "profit_lock_at", "Profit lock: starts once the open profit reaches (₹ after all charges, 0 = off)", "number", 0.0, {"min": 0}),
    ("Exit", "profit_lock_keep", "Profit lock: then sell if it falls back to (₹ after all charges, 0 = breakeven)", "number", 0.0, {"min": 0}),
    ("Exit", "max_hold_min", "Max holding (minutes, 0 = off)", "int", 0, {"min": 0, "max": 900}),
    ("Exit", "lock_ladder", "Premium lock ladder: option points reach:lock, comma separated (6.5:0, 10:6.5 = at +6.5 lock the entry, at +10 lock +6.5; blank = off)", "ladder", [], {}),
    ("Exit", "target_off", "No fixed target: run until the stop, a ladder lock or square-off", "bool", False, {}),
    ("Risk", "capital", "Capital (₹)", "number", 50000.0, {"min": 1000}),
    ("Risk", "daily_loss", "Daily max loss incl. charges (₹)", "number", 5000.0, {"min": 1}),
    ("Risk", "max_trades", "Max trades per day", "int", 2, {"min": 1, "max": 50}),
    ("Risk", "max_losses", "Stop for the day after this many losing trades (0 = off)", "int", 0, {"min": 0, "max": 50}),
    ("Risk", "max_open", "Positions open at once (a further one needs the capital left for its premium)", "int", 1, {"min": 1, "max": 10}),
    ("Session", "entry_start", "Entries from (blank = market open)", "optional_time", None, {}),
    ("Session", "entry_end", "Entries until", "time", "14:59", {}),
    ("Session", "square_off", "Square off at", "time", "15:15", {}),
    ("Session", "no_backfill", "Start fresh: use no candles from before the test started", "bool", False, {}),
    ("Expiry", "expiry_rule", "Option expiry", "choice", "nearest_roll", {"choices": EXPIRY_RULES}),
    ("Expiry", "trade_on_expiry_day", "Trade on expiry day", "bool", True, {}),
    ("Expiry", "event_days", "No-trade dates (YYYY-MM-DD, comma separated)", "dates", [], {}),
    ("Expiry", "trade_dte", "Trade only on these days to expiry (0 = expiry day, comma separated, blank = every day)", "ints", [], {"min": 0, "max": 30}),
    ("Guards", "stale_quote_sec", "No entry if a quote is older than (seconds)", "number", 3.0, {"min": 0.1}),
    ("Guards", "feed_lost_sec", "Feed stopped: check the missed minutes after no tick for (seconds)", "number", 10.0, {"min": 1}),
] + CHARGES

_RSS_SIGNAL = [
    ("Signal", "reference", "Candles from", "choice", "spot", {"choices": [["spot", "Spot (the option's underlying)"], ["future", "Current-month future"]]}),
    ("Signal", "candle_min", "Candle (minutes)", "int", 5, {"min": 1, "max": 60}),
    ("Signal", "min_inside", "Minimum inside candles (the box)", "int", 3, {"min": 1, "max": 20}),
    ("Signal", "body_only", "Use the candle body only (off = high and low wicks)", "bool", True, {}),
    ("Signal", "wait_candles", "After the box, wait for the breakout up to (candles); then the mother is left", "int", 3, {"min": 1, "max": 20}),
    ("Signal", "entry_valid", "Entry only in the next (candles)", "int", 1, {"min": 1, "max": 3}),
    ("Signal", "sides", "Trades", "choice", "both", {"choices": [["both", "Calls and puts"], ["CE", "Calls only"], ["PE", "Puts only"]]}),
]
RSS_PARAMS = _RSS_SIGNAL + [row for row in MOTHER_PARAMS if row[0] != "Signal" and row[1] not in ("same_colour", "stop_basis")]
MOTHER_FAMILY = ("mother", "rss")          # algos that find setups on finished candles and enter on the break of a level

ALGOS = {
    "scalper": {"label": "Option buying scalper", "params": SCALPER_PARAMS,
                "about": "Breakout of the last 5 one-minute candles of the future with VWAP and EMA 9/21 filters. Buys the CE or PE "
                         "between delta 0.55 and 0.75 with the best target score. Fixed rupee risk per trade, reward 1.5 times risk, "
                         "3 trades and a daily loss limit. Holds at most 3 minutes."},
    "orb": {"label": "Opening range breakout", "params": ORB_PARAMS,
            "about": "Marks the high and low of the first 15 minutes. A breakout that closes beyond a level, retests it and bounces "
                     "buys an in-the-money call (upside) or put (downside). Weak breakouts, false breakouts that close back inside, "
                     "and the option chain (PCR, change in OI, spread) are checked before entry."},
    "mother": {"label": "Mother candle breakout", "params": MOTHER_PARAMS,
               "about": "Two or more five-minute candles close inside a mother candle, then one closes outside on the 3rd or 4th candle. "
                        "The break of that candle's high in the next candle buys a call, the break of its low buys a put. The stop is the "
                        "other end of the breakout candle, the target a multiple of that risk."},
    "rss": {"label": "RSS inside candle zone", "params": RSS_PARAMS,
            "about": "The Multi Inside Candle Zone: at least 3 candles whose bodies stay inside the body of a mother candle make a box. "
                     "Within 3 candles of the box, a candle whose body closes above it buys a call, below it a put. The stop is the "
                     "other side of the box, the target a multiple of that risk. No breakout in time: the mother is left."},
}
# Defaults that differ by segment: MCX trades until late evening and has its own charges; BSE options have lower exchange charges.
SEGMENT_DEFAULTS = {
    "MCX_FO": {"scalper": {"entry_start": "09:21", "entry_end": "23:00", "square_off": "23:15", "volume_in_quantity": False,
                           "exchange_pct": 0.0418, "stt_sell_pct": 0.05},
               "orb": {"entry_end": "22:30", "square_off": "23:15", "volume_in_quantity": False, "exchange_pct": 0.0418, "stt_sell_pct": 0.05},
               "mother": {"entry_end": "22:30", "square_off": "23:15", "volume_in_quantity": False, "exchange_pct": 0.0418, "stt_sell_pct": 0.05,
                          "stale_quote_sec": 30.0, "feed_lost_sec": 60.0}},
    "BSE_FO": {"scalper": {"exchange_pct": 0.0325}, "orb": {"exchange_pct": 0.0325}, "mother": {"exchange_pct": 0.0325}},
}
for _segment in SEGMENT_DEFAULTS.values():
    _segment["rss"] = dict(_segment["mother"])


# Settings that can change while a test runs: exits and risk limits. Signal and range rules stay fixed for the day.
EDITABLE = {"max_losses", "profit_book", "profit_lock_at", "profit_lock_keep", "loss_cap", "daily_loss", "max_trades", "max_open", "target_r", "trail_breakeven_r", "premium_stop_pct", "entry_end", "square_off",
            "max_hold_min", "max_hold_sec", "reward_ratio", "trade_risk", "cooldown_sec"}


def _defaults(algo: str, segment: str) -> Dict[str, Any]:
    out = {key: default for _, key, _, _, default, _ in ALGOS[algo]["params"]}
    out.update(SEGMENT_DEFAULTS.get(segment, {}).get(algo, {}))
    return out


def describe(segment: str = "NSE_FO") -> List[Dict[str, Any]]:
    """Every algo with its editable parameters and their defaults for this segment."""
    out = []
    for algo, item in ALGOS.items():
        defaults = _defaults(algo, segment)
        params = [{"group": group, "key": key, "label": label, "type": kind, "default": defaults[key], **extra}
                  for group, key, label, kind, _, extra in item["params"]]
        out.append({"id": algo, "label": item["label"], "about": item["about"], "params": params})
    return out


def _hhmm(moment: datetime) -> str:
    return moment.strftime("%H:%M")


def _is_time(value: Any) -> bool:
    try:
        datetime.strptime(str(value), "%H:%M")
        return len(str(value)) == 5
    except ValueError:
        return False


def validate(algo: str, values: Dict[str, Any], segment: str) -> Dict[str, Any]:
    """Clean parameters, or raise SpecError naming the bad one."""
    if algo not in ALGOS:
        raise SpecError(f"Unknown algo {algo!r}")
    values = values or {}
    defaults = _defaults(algo, segment)
    clean: Dict[str, Any] = {}
    for _, key, label, kind, _, extra in ALGOS[algo]["params"]:
        raw = values.get(key, defaults[key])
        blank = raw is None or (isinstance(raw, str) and not raw.strip())
        if kind == "bool":
            clean[key] = raw if isinstance(raw, bool) else str(raw).lower() in ("1", "true", "yes", "on")
            continue
        if kind == "choice":
            allowed = [c[0] for c in extra["choices"]]
            if raw not in allowed:
                raise SpecError(f"{label}: choose one of {', '.join(allowed)}")
            clean[key] = raw
            continue
        if kind in ("time", "optional_time"):
            if blank and kind == "optional_time":
                clean[key] = None
                continue
            if blank or not _is_time(raw):
                raise SpecError(f"{label}: time must be HH:MM")
            clean[key] = str(raw)
            continue
        if kind == "ints":
            items = raw if isinstance(raw, list) else [x.strip() for x in str(raw or "").replace(";", ",").split(",") if x.strip()]
            out = set()
            for item in items:
                try:
                    number = float(item)
                except (TypeError, ValueError):
                    raise SpecError(f"{label}: {item!r} is not a whole number") from None
                if number != int(number) or number < extra.get("min", 0) or number > extra.get("max", 10 ** 9):
                    raise SpecError(f"{label}: {item!r} must be a whole number from {extra.get('min', 0)} to {extra.get('max')}")
                out.add(int(number))
            clean[key] = sorted(out)
            continue
        if kind == "ladder":
            clean[key] = _ladder(raw, label)
            continue
        if kind == "dates":
            items = raw if isinstance(raw, list) else [x.strip() for x in str(raw or "").replace(";", ",").split(",") if x.strip()]
            for item in items:
                try:
                    datetime.strptime(str(item), "%Y-%m-%d")
                except ValueError:
                    raise SpecError(f"{label}: {item!r} is not a YYYY-MM-DD date") from None
            clean[key] = sorted(set(str(x) for x in items))
            continue
        if blank:
            if kind == "optional_number":
                clean[key] = None
                continue
            raise SpecError(f"{label} is required")
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise SpecError(f"{label} must be a number") from None
        if not math.isfinite(number):
            raise SpecError(f"{label} must be a number")
        if kind == "int":
            if number != int(number):
                raise SpecError(f"{label} must be a whole number")
            number = int(number)
        low, high = extra.get("min"), extra.get("max")
        if low is not None and number < low or high is not None and number > high:
            raise SpecError(f"{label} must be between {low if low is not None else '-'} and {high if high is not None else '-'}")
        clean[key] = number
    p = clean
    if p["entry_start"] and p["entry_start"] >= p["entry_end"]:
        raise SpecError("Entries from must be before entries until")
    if p["entry_end"] > p["square_off"]:
        raise SpecError("Square off must be at or after the last entry time")
    if algo == "scalper":
        if p["delta_min"] >= p["delta_max"]:
            raise SpecError("Delta at least must be below delta at most")
        if p["range_min"] > p["range_max"]:
            raise SpecError("Range at least must not be above range at most")
        if p["ema_fast"] >= p["ema_slow"]:
            raise SpecError("EMA fast must be shorter than EMA slow")
    if algo == "orb":
        if (p["range_high"] is None) != (p["range_low"] is None):
            raise SpecError("Give both the range high and the range low, or leave both blank")
        if p["range_high"] is not None and p["range_high"] <= p["range_low"]:
            raise SpecError("Range high must be above range low")
        if p["min_range_pct"] > p["max_range_pct"]:
            raise SpecError("Minimum range must not be above maximum range")
    if algo != "scalper":
        if p["profit_lock_at"] and p["profit_lock_keep"] >= p["profit_lock_at"]:
            raise SpecError("The profit the lock keeps must be below the profit that starts it")
        if p["profit_lock_keep"] and not p["profit_lock_at"]:
            raise SpecError("Profit lock: give the profit that starts it, or set the profit it keeps to 0")
        if p["profit_lock_at"] and p.get("exit_mode") == "rupees":
            raise SpecError("The profit lock works with stop and target on the underlying, not with fixed rupees per trade")
    return clean


def _ladder(raw: Any, label: str) -> List[List[float]]:
    """'6.5:0, 10:6.5' -> [[6.5, 0.0], [10.0, 6.5]]: option points above the entry that arm a step, and the points it then keeps."""
    items = raw if isinstance(raw, list) else [x.strip() for x in str(raw or "").replace(";", ",").split(",") if x.strip()]
    steps = []
    for item in items:
        pair = item if isinstance(item, (list, tuple)) else str(item).split(":")
        try:
            reach, keep = (float(x) for x in pair)
        except (TypeError, ValueError):
            raise SpecError(f"{label}: write each step as reach:lock, like 6.5:0") from None
        if not (math.isfinite(reach) and math.isfinite(keep) and reach > 0 and 0 <= keep < reach):
            raise SpecError(f"{label}: in {reach:g}:{keep:g} the lock must be from 0 up to below the reach")
        steps.append([reach, keep])
    steps.sort()
    for (r1, k1), (r2, k2) in zip(steps, steps[1:]):
        if r2 == r1 or k2 < k1:
            raise SpecError(f"{label}: each step must reach further and lock at least as much as the one before")
    return steps


def apply_ladder(plan: Dict[str, Any], fill: float, p: Dict[str, Any]) -> Dict[str, Any]:
    """Add the premium lock ladder to an exit plan and take off the fixed target when the model asks for that."""
    plan["ladder"] = [[round(fill + r, 2), round(fill + k, 2), r, k] for r, k in (p.get("lock_ladder") or [])]
    plan["ladder_lock"], plan["ladder_min"] = None, ""
    if p.get("target_off"):
        plan["target" if plan["mode"] == "premium" else "target_ref"] = None
    return plan


def ladder_text(p: Dict[str, Any]) -> List[str]:
    steps = [f"+{r:g} lock {'entry' if k == 0 else f'+{k:g}'}" for r, k in (p.get("lock_ladder") or [])]
    return ([f"premium lock ladder {', '.join(steps)}"] if steps else [])


def build_plan(algo: str, segment: str, underlying: str, values: Dict[str, Any], broker: str, name: str = "") -> Dict[str, Any]:
    """The saved plan of an algo forward test, after checking the underlying has options in the instrument file."""
    if segment not in OPTION_SEGMENTS:
        raise SpecError("Choose an options segment: NSE F&O, BSE F&O or MCX")
    params = validate(algo, values, segment)
    underlying = (underlying or "").strip().upper()
    try:
        instrument_file.contracts(segment, underlying, "CE", "", broker=broker)
    except instrument_file.InstrumentFileError as exc:
        raise SpecError(str(exc)) from None
    title = (name or "").strip() or f"{ALGOS[algo]['label']} {underlying}"
    return {"name": title[:80], "tags": ["algo", algo], "algo": algo, "segment": segment, "underlying": underlying, "broker": broker,
            "params": params, "underlyings": [underlying], "legs": []}


# ---------------------------------------------------------------------------------------------------------- helpers
def side_charges(price: float, qty: float, is_buy: bool, p: Dict[str, Any]) -> float:
    """Charges of one order: brokerage, exchange, SEBI, STT on sell, stamp duty on buy, and GST."""
    turnover = float(price) * float(qty)
    brokerage = float(p["brokerage_per_order"])
    exchange = turnover * p["exchange_pct"] / 100.0
    sebi = turnover * p["sebi_pct"] / 100.0
    stt = 0.0 if is_buy else turnover * p["stt_sell_pct"] / 100.0
    stamp = turnover * p["stamp_buy_pct"] / 100.0 if is_buy else 0.0
    return brokerage + exchange + sebi + stt + stamp + p["gst_pct"] / 100.0 * (brokerage + exchange + sebi)


def round_trip(buy: float, sell: float, qty: float, p: Dict[str, Any]) -> float:
    return side_charges(buy, qty, True, p) + side_charges(sell, qty, False, p)


def loss_cap_points(fill: float, qty: float, p: Dict[str, Any], tick: float = 0.05) -> Optional[float]:
    """Points below the fill at which a trade has lost `loss_cap` rupees including both orders' charges, or None when
    the charges alone are larger than the cap."""
    if not (fill > 0 and qty > 0 and p.get("loss_cap")):
        return None
    points = math.floor((p["loss_cap"] - round_trip(fill, fill, qty, p)) / qty / tick + 1e-9) * tick
    return round(points, 2) if points > 0 else None


def profit_points(fill: float, qty: float, rupees: float, p: Dict[str, Any], tick: float = 0.05) -> Optional[float]:
    """Points above the fill at which selling nets `rupees` after both orders' charges (selling higher costs a little more)."""
    if not (fill > 0 and qty > 0 and rupees > 0):
        return None
    return _net_points(fill, qty, rupees, p, tick)


def _net_points(fill: float, qty: float, rupees: float, p: Dict[str, Any], tick: float = 0.05) -> float:
    points = math.ceil((rupees + round_trip(fill, fill, qty, p)) / qty / tick - 1e-9) * tick
    points = math.ceil((rupees + round_trip(fill, fill + points, qty, p)) / qty / tick - 1e-9) * tick
    return round(points, 2)


def profit_lock_prices(fill: float, qty: float, p: Dict[str, Any], tick: float = 0.05) -> Tuple[Optional[float], Optional[float]]:
    """(option price that starts the profit lock, option price it then sells at), or (None, None) when the lock is off."""
    if not (fill > 0 and qty > 0 and p.get("profit_lock_at")):
        return None, None
    return (round(fill + _net_points(fill, qty, p["profit_lock_at"], p, tick), 2),
            round(fill + _net_points(fill, qty, p.get("profit_lock_keep") or 0.0, p, tick), 2))


def rupee_exits(fill: float, qty: float, p: Dict[str, Any], tick: float = 0.05) -> Optional[Tuple[float, float]]:
    """(stop points, target points) below and above the fill so a trade nets +rupee_target after both orders' charges,
    or loses rupee_stop including them. None when the charges alone use up the stop."""
    if not (fill > 0 and qty > 0):
        return None
    fee = round_trip(fill, fill, qty, p)
    stop = math.floor((p["rupee_stop"] - fee) / qty / tick + 1e-9) * tick
    target = math.ceil((p["rupee_target"] + fee) / qty / tick - 1e-9) * tick
    fee_at_target = round_trip(fill, fill + target, qty, p)          # selling higher costs a little more
    target = math.ceil((p["rupee_target"] + fee_at_target) / qty / tick - 1e-9) * tick
    return (round(stop, 2), round(target, 2)) if stop > 0 else None


def ema(values: List[float], n: int) -> float:
    """Exponential average seeded with the first value."""
    out = values[0]
    alpha = 2.0 / (n + 1)
    for value in values[1:]:
        out += alpha * (value - out)
    return out


def implied_delta(forward: float, strike: float, years: float, price: float, kind: str) -> Optional[float]:
    """Absolute Black-76 delta from the option's mid price, or None if no volatility fits the price."""
    if not (forward > 0 and strike > 0 and years > 0 and price > 0):
        return None
    vol = float(black76.implied_vol(price, forward, strike, years, kind == "CE"))
    if not np.isfinite(vol):
        return None
    value = float(black76.delta(forward, strike, years, vol, kind == "CE"))
    return abs(value) if np.isfinite(value) else None


def implied_iv(forward: float, strike: float, years: float, price: float, kind: str) -> Optional[float]:
    if not (forward > 0 and strike > 0 and years > 0 and price > 0):
        return None
    vol = float(black76.implied_vol(price, forward, strike, years, kind == "CE"))
    return round(vol * 100.0, 2) if np.isfinite(vol) else None


def aggregate(candles: List[dict], minutes: int, anchor: str) -> List[dict]:
    """Completed candles of `minutes` length from one-minute candles, buckets counted from `anchor` (HH:MM)."""
    if minutes <= 1:
        return list(candles)
    start = int(anchor[:2]) * 60 + int(anchor[3:])
    groups: Dict[int, dict] = {}
    order: List[int] = []
    for c in candles:
        minute = int(c["t"][:2]) * 60 + int(c["t"][3:])
        if minute < start:
            continue
        bucket = start + (minute - start) // minutes * minutes
        g = groups.get(bucket)
        if g is None:
            groups[bucket] = g = {"t": f"{bucket // 60:02d}:{bucket % 60:02d}", "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": c.get("v", 0.0), "n": 1, "last": minute}
            order.append(bucket)
        else:
            g.update(h=max(g["h"], c["h"]), l=min(g["l"], c["l"]), c=c["c"], v=g["v"] + c.get("v", 0.0), n=g["n"] + 1, last=minute)
    out = [groups[b] for b in order]
    if out and out[-1]["last"] != order[-1] + minutes - 1:
        out.pop()                      # the last bucket is still forming
    return out


# Weekday market holidays used to count trading days to expiry live. Expiry dates come from the instrument file, so a moved
# expiry is already right; only a holiday between today and the expiry needs to be here. Add the year's list as it is announced.
MARKET_HOLIDAYS = ("2026-12-25", "2027-01-26")


def days_to_expiry(day: str, expiry: str, holidays=MARKET_HOLIDAYS) -> int:
    """Trading days from day to expiry: 0 on expiry day, 1 on the day before, and so on."""
    if expiry <= day:
        return 0
    return int(np.busday_count(day, expiry, holidays=[h for h in holidays if day <= h < expiry]))


def resolve_day(plan: Dict[str, Any], today: str) -> Dict[str, Any]:
    """Today's option expiry, chain, underlying and future from the broker's instrument file."""
    broker, segment, underlying, p = plan["broker"], plan["segment"], plan["underlying"], plan["params"]
    try:
        calls = instrument_file.contracts(segment, underlying, "CE", "", broker=broker)
        expiries = [e for e in calls["expiries"] if e >= today]
        if not expiries:
            raise BrokerError(f"No {underlying} options expire on or after {today}. Refresh the instrument file.")
        rule = p["expiry_rule"]
        index = 1 if rule == "next" or (rule == "nearest_roll" and expiries[0] == today) else 0
        expiry = expiries[min(index, len(expiries) - 1)]
        nearest = expiries[0]
        calls = instrument_file.contracts(segment, underlying, "CE", expiry, broker=broker)
        puts = instrument_file.contracts(segment, underlying, "PE", expiry, broker=broker)
    except instrument_file.InstrumentFileError as exc:
        raise BrokerError(str(exc)) from None
    chain: Dict[float, Dict[str, dict]] = {}
    units, tick = 1.0, 0.05
    for row in calls["rows"] + puts["rows"]:
        units = float(row["units_per_lot"]) or units
        tick = float(row.get("tick") or 0) or tick
        chain.setdefault(float(row["strike"]), {})[row["type"]] = {"key": row["key"], "label": row["symbol"], "strike": float(row["strike"]), "type": row["type"],
                                                                   "expiry": row["expiry"], "segment": row["segment"], "units": float(row["units_per_lot"]),
                                                                   "tick": float(row.get("tick") or 0) or 0.05}
    underlying_key = calls["underlying_key"]
    future_key = None
    if "INDEX" not in underlying_key.upper() and underlying_key.split("|")[0] in ("MCX_FO", "NSE_COM", "5"):
        future_key = underlying_key                     # commodity options are on a future: it is both the spot and the future
    else:
        try:
            futures = instrument_file.contracts(segment, underlying, "FUT", "", broker=broker)
            future_key = futures["rows"][0]["key"] if futures["rows"] else None
        except instrument_file.InstrumentFileError:
            future_key = None
    return {"expiry": expiry, "nearest": nearest, "dte": days_to_expiry(today, nearest), "chain": chain, "strikes": sorted(chain), "underlying_key": underlying_key, "future_key": future_key, "units": units, "tick": tick}


def _num(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _r(value, digits: int = 2):
    return None if value is None else round(float(value), digits)


# ---------------------------------------------------------------------------------------------------------- session
GAP_HOLD_SEC = 90            # exits wait this long at most for the check of the minutes without ticks
GAP_TRIES = 12
CANDLE_GRACE_SEC = 2.0       # with exchange trade times, the clock closes a minute this long after it ends (late ticks still count)
TRADE_TIME_TRUST_SEC = 60.0  # a trade time further than this from the receive time is not used


def p_gap(params: Dict[str, Any]) -> float:
    return max(60.0, float(params["feed_lost_sec"]))


class AlgoSession:
    """An algo paper test for the forward test runner. Positions use the same layout as manual leg trades."""

    kind = "algo"
    takes_trade_time = True    # the runner passes the exchange time of each tick's trade

    def __init__(self, plan: dict, rates: dict, state: Optional[dict] = None):
        self.strategy = self.plan = plan
        self.algo = plan["algo"]
        self.p = plan["params"]
        self.segment = plan["segment"]
        self.symbols = [plan["underlying"]]
        self.rates = validate_rates(rates)
        self.markets: Dict[str, bool] = {}
        self.deciders: Dict[str, Any] = {}
        self.dirty = False
        # set by the forward test runner: latest streamed values of an instrument (ltp, bid, ask, volume, oi, ...)
        self.book: Callable[[str], Dict[str, Any]] = lambda key: {}
        self.resubscribe: Optional[List[str]] = None
        self.resolver = resolve_day
        self.info: Optional[Dict[str, Any]] = None
        self.center: Optional[float] = None
        self.seen: Dict[str, datetime] = {}
        self.last_any: Optional[datetime] = None
        self._replaying = False                      # True while earlier candles of the day are run through the ORB checks
        self._vwap_override: Optional[float] = None
        self._repair: Optional[Dict[str, Any]] = None  # the next load of the day's candles after a late start or a feed stop
        self._broker = None                          # for the candles of earlier days and of minutes without ticks
        self._gap_done: Optional[datetime] = None    # the last tick before a feed stop that cannot be checked any more
        self._ref_at: Optional[datetime] = None      # mother: the last tick of the candle instrument, and of any instrument
        self._feed_at: Optional[datetime] = None
        self._trade_clock = False                    # the feed sends trade times: candles are built by them
        self._log_now: Optional[datetime] = None     # while minutes without ticks are caught up: their events are logged now
        self.state: Dict[str, Any] = state or {
            "next_id": 1, "day": None, "pending": [], "open": [], "closed": [], "events": [], "daily": {}, "realized_today": 0.0, "last_tick": None,
            "ticks": 0, "spot": {}, "closed_through": None, "finished": False, "algo": {}}

    finished = False

    # basics
    def log(self, moment: datetime, kind: str, text: str) -> None:
        moment = self._log_now or moment
        self.state["events"].append({"ts": moment.isoformat(timespec="seconds"), "kind": kind, "text": text})
        del self.state["events"][:-MAX_EVENTS]
        self.dirty = True

    @property
    def a(self) -> Dict[str, Any]:
        return self.state["algo"]

    def _new_day(self, day: str) -> Dict[str, Any]:
        return {"day": day, "machine": "IDLE", "trades": 0, "halted": "", "cooldown_until": None, "levels": {"CE": None, "PE": None},
                "candles": [], "forming": None, "last_volume": None, "carry_v": 0.0, "pv": 0.0, "vol": 0.0, "ref": None, "spot": None,
                "expiry": "", "keys": {}, "signal": None, "scan": None, "oi_open": {}, "ind": {}, "sides_traded": [], "orb": self._new_orb() if self.algo == "orb" else None,
                "mother": {"setups": [], "last_bar": None, "prior": None, "prior_try": None} if self.algo in MOTHER_FAMILY else None}

    def _new_orb(self) -> Dict[str, Any]:
        start = self.p["range_start"] or session_start(self.segment)
        minute = int(start[:2]) * 60 + int(start[3:]) + int(self.p["range_minutes"])
        end = f"{minute // 60:02d}:{minute % 60:02d}"
        side = lambda: {"phase": "watch", "level": None, "break_at": None, "pivot": None, "trigger": None, "extreme": None, "checks": [], "weak": 0}
        return {"start": start, "end": end, "high": None, "low": None, "vol": 0.0, "n": 0, "ready": False, "valid": None, "why": "",
                "agg": None, "false_breaks": [], "sides": {"CE": side(), "PE": side()}}

    def prepare_day(self, moment: datetime, broker=None) -> List[str]:
        state, day = self.state, moment.date().isoformat()
        if state["day"] != day:
            if state["day"] is not None:
                if state["open"]:
                    self._gap_past_day(moment, broker)
                for position in list(state["open"]):        # no candles of that day: it exits at its last price
                    self._exit(moment, position, "carried_over", use_last=True)
                state["daily"][state["day"]] = round(state["realized_today"], 2)
            state.update(day=day, realized_today=0.0)
            state["algo"] = self._new_day(day)
        a = self.a
        if not a:
            state["algo"] = a = self._new_day(day)
        info = self.resolver(self.plan, day)
        self.info = info
        reference = self.p.get("signal_source") or self.p.get("reference") or "spot"
        ref = info["future_key"] if reference == "future" and info["future_key"] else info["underlying_key"]
        a["expiry"] = info["expiry"]
        a["keys"] = {"ref": ref, "future": info["future_key"], "underlying": info["underlying_key"]}
        nearest = info.get("nearest") or info["expiry"]           # the index's own nearest expiry, even when the options roll to the next
        dte = info.get("dte", days_to_expiry(day, nearest))
        a["dte"] = dte
        reason = ""
        if day in self.p["event_days"]:
            reason = "Event day: no trades today"
        elif not self.p["trade_on_expiry_day"] and nearest == day:
            reason = "Expiry day: no trades today"
        elif self.p.get("trade_dte") and dte not in self.p["trade_dte"]:
            allowed = ", ".join(str(x) for x in self.p["trade_dte"])
            reason = f"{dte} day(s) to expiry ({nearest}): this model trades only at {allowed} day(s) to expiry"
        if reason and not a["halted"]:
            a["halted"], a["machine"] = reason, "HALTED"
            self.log(moment, "halt", reason)
        self.markets = {"algo": True}
        self.center = None
        self._broker = broker
        self._repair = None                          # a reload left from before this start does not limit what is caught up now
        if state["open"] and hasattr(broker, "intraday_candles"):     # the app was closed with a position open: check the minutes since the last tick
            seen = max([str(state.get("last_tick") or "")] + [position["fill_ts"] for position in state["open"]])
            self._gap_open(moment, (a.get("gap") or {}).get("from") or seen, "The app was closed with a position open")
        self._since(moment)
        if self.algo in MOTHER_FAMILY:
            for s in a["mother"]["setups"]:
                s["armed"] = False                   # a restart: the break may have come and gone while the app was closed
            self._mother_history(moment)
        self._backfill(moment, broker)
        if self.algo in MOTHER_FAMILY and broker is not None and hasattr(broker, "intraday_candles") and _hhmm(moment) > session_start(self.segment):
            # the broker gives the last finished minute some seconds late, and this minute was seen only in part: load both again soon
            self._repair = {"at": moment.replace(second=0, microsecond=0) + timedelta(seconds=75), "minute": _hhmm(moment), "left": 2}
        price = a.get("ref") if a.get("spot") is None else a["spot"]
        keys = self._keys(price or state.get("spot", {}).get(self.plan["underlying"]))
        self.dirty = True
        return keys

    def _since(self, moment: datetime) -> str:
        """When the test first ran today. Setups that break after it, while the PC was off or asleep, are taken from the
        candles; ones before it are not (the test was not running yet)."""
        a = self.a
        if not a.get("since"):
            day = moment.date().isoformat()
            seen = [e["ts"] for e in self.state["events"] if e["ts"][:10] == day]
            a["since"] = min(seen + [moment.isoformat(timespec="seconds")])
        return a["since"]

    def _backfill(self, moment: datetime, broker) -> None:
        """Started (or restarted) after the market opened: load today's earlier one-minute candles from the broker, so the
        opening range, VWAP and EMAs cover the whole day instead of starting from the first live tick."""
        a, day, label = self.a, moment.date().isoformat(), _hhmm(moment)
        start = session_start(self.segment)
        if broker is None or not hasattr(broker, "intraday_candles") or label <= start:
            return
        keys = a["keys"]
        label_of = getattr(broker, "label", "the broker")
        try:
            candles = broker.intraday_candles(keys["ref"], day)
            volume: Dict[str, float] = {}
            if keys.get("future") and keys["future"] != keys["ref"]:
                volume = {c["t"]: c["v"] for c in broker.intraday_candles(keys["future"], day)}   # an index has no volume: use the future's
        except BrokerError as exc:
            self.log(moment, "backfill", f"Today's earlier one-minute candles could not be loaded from {label_of} ({exc}). Candles start from the first live tick.")
            return
        end = session_end(self.segment, day)
        if self.p.get("no_backfill"):
            since = self._since(moment)
            first = since[11:16] if since[:10] == day else "99:99"
            start = max(start, first)                               # a fresh start: nothing from before the test began today
            if start >= label:
                if not a.get("fresh_logged"):
                    a["fresh_logged"] = True
                    self.log(moment, "backfill", f"Started fresh at {label}: no candles from before the start are used")
                return
        fetched = [{**c, "v": volume.get(c["t"], 0.0) if volume else c["v"]} for c in candles if start <= c["t"] < label and c["t"] <= end]
        if self.algo in MOTHER_FAMILY:                              # the minute in progress keeps the high and low it made before the start
            now = next((c for c in candles if c["t"] == label and c["t"] <= end), None)
            if now:
                old = a["forming"] if a["forming"] and a["forming"]["t"] == label else now
                a["forming"] = {"t": label, "o": now["o"], "h": max(now["h"], old["h"]), "l": min(now["l"], old["l"]), "c": now["c"], "v": 0.0}
        if not fetched:
            self.log(moment, "backfill", f"{label_of} returned no one-minute candles for today before {label}. Candles start from the first live tick.")
            return
        merged = {c["t"]: c for c in a["candles"]}
        merged.update({c["t"]: c for c in fetched})            # exchange candles replace the partly seen minute the test started in
        a["candles"] = [merged[t] for t in sorted(merged)][-MAX_CANDLES:]
        if a["forming"] and a["forming"]["t"] in merged:
            a["forming"] = None
        a["pv"] = sum((c["h"] + c["l"] + c["c"]) / 3 * c["v"] for c in a["candles"])
        a["vol"] = sum(c["v"] for c in a["candles"])
        a["last_volume"], a["carry_v"] = None, 0.0             # these candles already hold the volume traded while the app was closed
        a["ind"]["vwap"], a["ind"]["candles"] = _r(self._vwap()), len(a["candles"])
        a["backfill"] = {"at": moment.isoformat(timespec="seconds"), "count": len(fetched), "first": fetched[0]["t"], "last": fetched[-1]["t"]}
        self.log(moment, "backfill", f"Loaded {len(fetched)} one-minute candles {fetched[0]['t']}-{fetched[-1]['t']} of today from {label_of}"
                 + (" (volume from the future)" if volume else ""))
        if self.algo == "scalper":
            self._scalper_indicators()
        elif self.algo in MOTHER_FAMILY:
            self._mother_replay(moment)
        elif not a["orb"]["ready"]:
            self._orb_replay(moment)

    def _orb_replay(self, moment: datetime) -> None:
        """Rebuild the opening range from the day's candles and run the breakout checks over the candles since. A setup
        that completed before the test was running is not traded at old prices; it is logged and that side waits for a
        new break."""
        a, day = self.a, moment.date().isoformat()
        a["orb"] = self._new_orb()
        self._replaying = True
        pv = vol = 0.0
        closes: List[float] = []
        try:
            for c in a["candles"]:
                pv += (c["h"] + c["l"] + c["c"]) / 3 * c["v"]
                vol += c["v"]
                closes.append(c["c"])
                self._vwap_override = pv / vol if vol > 0 else sum(closes) / len(closes)   # VWAP as it was at that minute
                at = datetime.fromisoformat(f"{day}T{c['t']}:00") + timedelta(minutes=1)
                self._orb_candle(c, at)
        finally:
            self._replaying = False
            self._vwap_override = None
        if not a["orb"]["ready"] and _hhmm(moment) >= a["orb"]["end"]:
            self._orb_finish(moment)

    def _window(self, center: Optional[float], each: int) -> List[float]:
        strikes = self.info["strikes"] if self.info else []
        if not strikes or center is None:
            return []
        at = int(np.argmin([abs(k - center) for k in strikes]))
        return strikes[max(0, at - each): at + each + 1]

    def _each_side(self) -> int:
        return int(self.p.get("strikes_each_side") or self.p.get("chain_strikes") or 10)

    def _keys(self, center: Optional[float]) -> List[str]:
        a = self.a
        keys = {k for k in a["keys"].values() if k}
        for strike in self._window(center, self._each_side() + 2):
            for row in self.info["chain"][strike].values():
                keys.add(row["key"])
        for position in self.state["open"]:
            keys.update(l["key"] for l in position["legs"] if "exit" not in l)
        if center is not None:
            self.center = self._atm(center)
        return sorted(keys)

    def _atm(self, price: float) -> Optional[float]:
        strikes = self.info["strikes"] if self.info else []
        return min(strikes, key=lambda k: abs(k - price)) if strikes else None

    def _recenter(self, price: float, moment: Optional[datetime] = None) -> None:
        atm = self._atm(price)
        if atm is None:
            return
        strikes = self.info["strikes"]
        if self.center is None or abs(strikes.index(atm) - strikes.index(self.center)) >= 2:
            self.resubscribe = self._keys(price)
            if moment is not None:
                count = len(self._window(atm, self._each_side() + 2))
                self.log(moment, "feed", f"Option chain: streaming {count} strikes, calls and puts ({len(self.resubscribe)} instruments), around ATM {atm:g}")

    # ticks
    def on_tick(self, moment: datetime, key: str, price: float, traded: Optional[datetime] = None) -> None:
        """moment is when the tick arrived; traded is the exchange time of its trade, when the feed sends one."""
        if not price > 0 or self.info is None or not self.a:
            return
        a, keys = self.a, self.a["keys"]
        self.seen[key] = moment
        feed_before, self._feed_at = self._feed_at, moment
        hit = False
        if key == keys.get("underlying"):
            a["spot"] = price
            self.state["spot"][self.plan["underlying"]] = price
            self._recenter(price, moment)              # the strike window follows the at-the-money strike
            hit = True
        if key == keys.get("ref"):
            a["ref"] = price
            when = self._candle_at(moment, traded)
            self._candle_tick(moment, price, when)    # a new minute closes the last candle before this tick's volume is counted
            if self.algo in MOTHER_FAMILY:
                self._mother_bars(when)
            if a["spot"] is None:
                self._recenter(price, moment)
            hit = True
        if key == keys.get("future"):
            self._volume(moment, price)
            hit = True
        if key not in a["oi_open"]:
            oi = _num(self.book(key).get("oi"))
            if oi:
                a["oi_open"][key] = oi            # open interest when the test first saw it today: change in OI is counted from here
        for position in self.state["open"]:
            for leg in position["legs"]:
                if leg["key"] == key and "exit" not in leg:
                    leg["last"] = price
                    hit = True
        if not hit:
            return
        if self.last_any is not None and (moment - self.last_any).total_seconds() > p_gap(self.p) and segment_open(self.segment, moment):
            # ticks are back after a stop: the candles of the missed minutes are loaded, the latest ones come some seconds late
            self._repair = {"at": moment, "minute": _hhmm(moment), "left": 4}
        self._gap_watch(moment)
        if a.get("gap") and not a["gap"]["to"]:
            a["gap"].update(to=_hhmm(moment), checked=False, tries=0, hold=self._gap_until(moment), next=moment.isoformat())
        self.last_any = moment
        self.state["ticks"] += 1
        self.state["last_tick"] = moment.isoformat(timespec="seconds")
        self.dirty = True
        self._manage(moment, key)
        if key == keys.get("ref") and self.algo == "scalper":
            self._scalper_signal(moment, price)
        if key == keys.get("ref") and self.algo in MOTHER_FAMILY:
            self._mother_tick(moment, price, feed_before)

    def _volume(self, moment: datetime, price: float) -> None:
        a = self.a
        volume = _num(self.book(a["keys"]["future"]).get("volume"))
        if volume is None:
            return
        last, a["last_volume"] = a["last_volume"], volume
        if last is None or volume <= last or _hhmm(moment) < session_start(self.segment):
            return
        change = volume - last
        if a["forming"]:
            a["forming"]["v"] += change
        else:
            a["carry_v"] += change
        a["pv"] += (a["ref"] or price) * change
        a["vol"] += change

    def _candle_at(self, moment: datetime, traded: Optional[datetime]) -> datetime:
        """The time a tick of the candle instrument counts at: its exchange trade time, unless that is missing or far off."""
        if traded is None or abs((traded - moment).total_seconds()) > TRADE_TIME_TRUST_SEC:
            return moment
        self._trade_clock = True
        return traded

    def _candle_clock(self, moment: datetime) -> datetime:
        """The time by which minutes are finished when no tick closes them: a little behind the clock when candles follow
        trade times, so the last trades of a minute that arrive just after it ends still count."""
        return moment - timedelta(seconds=CANDLE_GRACE_SEC) if self._trade_clock else moment

    def _candle_tick(self, moment: datetime, price: float, when: Optional[datetime] = None) -> None:
        a, label = self.a, _hhmm(when or moment)
        if label < session_start(self.segment) or label > session_end(self.segment, (when or moment).date().isoformat()):
            return
        forming = a["forming"]
        if (forming and label < forming["t"]) or (not forming and a["candles"] and label <= a["candles"][-1]["t"]):
            return                                   # a trade of a minute that is already finished
        if forming and forming["t"] != label:
            self._close_candle(moment)
            forming = None
        if forming is None:
            a["forming"] = {"t": label, "o": price, "h": price, "l": price, "c": price, "v": a["carry_v"]}
            a["carry_v"] = 0.0
        else:
            forming.update(h=max(forming["h"], price), l=min(forming["l"], price), c=price)

    def _close_candle(self, moment: datetime) -> None:
        a = self.a
        candle = a["forming"]
        a["forming"] = None
        if candle is None:
            return
        a["candles"].append(candle)
        del a["candles"][:-MAX_CANDLES]
        a["ind"]["vwap"] = _r(self._vwap())
        a["ind"]["candles"] = len(a["candles"])
        if self.algo == "scalper":
            self._scalper_indicators()
        elif self.algo == "orb":
            self._orb_candle(candle, moment)
        self.dirty = True

    def _vwap(self) -> Optional[float]:
        if self._vwap_override is not None:
            return self._vwap_override
        a = self.a
        if a["vol"] > 0:
            return a["pv"] / a["vol"]
        if a["candles"]:                     # no volume from the feed: time-weighted average of the closes instead
            return sum(c["c"] for c in a["candles"]) / len(a["candles"])
        return None

    def _fresh(self, key: str, moment: datetime) -> bool:
        seen = self.seen.get(key)
        return seen is not None and (moment - seen).total_seconds() <= self.p["stale_quote_sec"]

    def _quote(self, key: str) -> Dict[str, Optional[float]]:
        q = self.book(key) or {}
        out = {f: _num(q.get(f)) for f in ("ltp", "bid", "ask", "volume", "oi", "bid_qty", "ask_qty")}
        if out["bid"] is not None and out["bid"] <= 0:
            out["bid"] = None
        if out["ask"] is not None and out["ask"] <= 0:
            out["ask"] = None
        return out

    def _forward(self, atm: float, fallback: float) -> float:
        row = self.info["chain"].get(atm, {})
        if "CE" in row and "PE" in row:
            c, p = self._quote(row["CE"]["key"]), self._quote(row["PE"]["key"])
            if c["bid"] and c["ask"] and p["bid"] and p["ask"]:
                return atm + (c["bid"] + c["ask"]) / 2 - (p["bid"] + p["ask"]) / 2
        return fallback

    def _day_pnl(self) -> float:
        """Realized net P&L today plus open positions marked at the bid, less their exit charges."""
        total = self.state["realized_today"]
        for position in self.state["open"]:
            for leg in position["legs"]:
                if "exit" not in leg:
                    bid = self._quote(leg["key"])["bid"] or leg["last"]
                    total += (bid - leg["entry"]) * leg["qty"] - side_charges(bid, leg["qty"], False, self.p)
        return total

    def _trade_risk(self) -> float:
        p = self.p
        per = p.get("trade_risk") or p["daily_loss"] / p["max_trades"]
        return min(per, p["daily_loss"] + self.state["realized_today"])

    def _can_enter(self, moment: datetime) -> Tuple[bool, str]:
        a, p = self.a, self.p
        label = _hhmm(moment)
        start = p["entry_start"] or (a["orb"]["end"] if a.get("orb") else session_start(self.segment))
        if a["halted"]:
            return False, a["halted"]
        most = int(p.get("max_open") or 1)
        if len(self.state["open"]) >= most:
            return False, "a position is open" if most == 1 else f"{most} positions are open"
        if not segment_open(self.segment, moment):
            return False, "market closed"
        if not start <= label <= p["entry_end"]:
            return False, f"outside entry time {start}-{p['entry_end']}"
        if a["cooldown_until"] and moment < datetime.fromisoformat(a["cooldown_until"]):
            return False, "cooling down after the last exit"
        if a["trades"] >= p["max_trades"]:
            self._halt(moment, f"{a['trades']} trades done today")
            return False, a["halted"]
        if p.get("max_losses") and self._losses_today(moment) >= p["max_losses"]:
            self._halt(moment, f"{self._losses_today(moment)} losing trades today")
            return False, a["halted"]
        if self._day_pnl() <= -p["daily_loss"]:
            self._halt(moment, "Daily loss limit reached")
            return False, a["halted"]
        if self.algo == "scalper" and self._trade_risk() < p["min_trade_risk"]:
            self._halt(moment, f"Risk left {self._trade_risk():,.0f} is below {p['min_trade_risk']:,.0f}")
            return False, a["halted"]
        return True, ""

    def _losses_today(self, moment: datetime) -> int:
        """Trades closed today with a loss after charges."""
        day = moment.date().isoformat()
        return sum(1 for t in self.state["closed"] if str(t.get("exit_ts", ""))[:10] == day and (t.get("net_pnl") or 0.0) < 0)

    def _halt(self, moment: datetime, reason: str) -> None:
        a = self.a
        if a["halted"] != reason:
            a["halted"] = reason
            if not self.state["open"]:
                a["machine"] = "HALTED"
            self.log(moment, "halt", f"No more entries today: {reason}")

    # ------------------------------------------------------------------------------------------------------ scalper
    def _scalper_candles(self) -> List[dict]:
        return aggregate(self.a["candles"], int(self.p["candle_min"]), session_start(self.segment))

    def _scalper_indicators(self) -> None:
        a, p = self.a, self.p
        candles = self._scalper_candles()
        ind = a["ind"]
        ind["completed"] = len(candles)
        ind["needed"] = max(p["ema_slow"], p["breakout_candles"])
        if len(candles) >= p["breakout_candles"]:
            look = candles[-int(p["breakout_candles"]):]
            ind.update(high=_r(max(c["h"] for c in look)), low=_r(min(c["l"] for c in look)))
            ind["width"] = _r(ind["high"] - ind["low"])
        if candles:
            closes = [c["c"] for c in candles]
            ind.update(ema_fast=_r(ema(closes, int(p["ema_fast"]))), ema_slow=_r(ema(closes, int(p["ema_slow"]))))

    def _scalper_signal(self, moment: datetime, price: float) -> None:
        a, p = self.a, self.p
        candles = self._scalper_candles()
        if len(candles) < max(p["ema_slow"], p["breakout_candles"]):
            return
        ok, _ = self._can_enter(moment)
        if not ok:
            return
        look = candles[-int(p["breakout_candles"]):]
        high, low = max(c["h"] for c in look), min(c["l"] for c in look)
        width = high - low
        closes = [c["c"] for c in candles]
        fast, slow = ema(closes, int(p["ema_fast"])), ema(closes, int(p["ema_slow"]))
        vwap = self._vwap()
        if not p["range_min"] <= width <= p["range_max"]:
            return
        above_vwap = vwap is None or not p["vwap_filter"] or price > vwap
        below_vwap = vwap is None or not p["vwap_filter"] or price < vwap
        side = level = None
        if price > high and above_vwap and fast > slow:
            side, level = "CE", high
        elif price < low and below_vwap and fast < slow:
            side, level = "PE", low
        if side is None or a["levels"][side] == level:
            return                                      # one entry per breakout level
        a["levels"][side] = level
        checks = [
            {"name": f"Breaks the {int(p['breakout_candles'])}-candle {'high' if side == 'CE' else 'low'}", "ok": True, "value": f"{price:.2f} vs {level:.2f}"},
            {"name": f"Range {p['range_min']:g}-{p['range_max']:g} points", "ok": True, "value": f"{width:.2f}"},
            {"name": "VWAP side", "ok": True, "value": "off" if not p["vwap_filter"] else (f"{price:.2f} vs {vwap:.2f}" if vwap is not None else "no VWAP yet")},
            {"name": f"EMA {int(p['ema_fast'])} vs EMA {int(p['ema_slow'])}", "ok": True, "value": f"{fast:.2f} vs {slow:.2f}"},
        ]
        signal = {"time": moment.isoformat(timespec="seconds"), "side": side, "level": _r(level), "price": _r(price), "vwap": _r(vwap),
                  "ema_fast": _r(fast), "ema_slow": _r(slow), "width": _r(width), "checks": checks}
        a["signal"] = signal
        scan = self._scalper_scan(moment, side)
        a["scan"] = scan
        chosen = next((r for r in scan["rows"] if r["chosen"]), None)
        if chosen is None:
            self.log(moment, "signal", f"{side} signal at {price:.2f} (broke {level:.2f}): no strike passed every filter, no trade")
            return
        row = self.info["chain"][chosen["strike"]][side]
        if not self._fresh(a["keys"]["ref"], moment) or not self._fresh(row["key"], moment):
            scan["result"] = f"Skipped: a quote is older than {p['stale_quote_sec']:g} s"
            self.log(moment, "skip", f"{side} signal at {price:.2f}: {row['label']} quote is older than {p['stale_quote_sec']:g} s, no trade")
            return
        fill = chosen["ask"]
        plan = {"mode": "premium", "stop": round(fill - chosen["stop_points"], 2), "target": round(fill + chosen["target_points"], 2),
                "deadline": (moment + timedelta(seconds=int(p["max_hold_sec"]))).isoformat(timespec="seconds"), "risk": _r(scan["risk"]),
                "limit": round(fill + p["entry_offset"], 2)}
        apply_ladder(plan, fill, p)
        self._enter(moment, side, row, int(chosen["lots"]), fill, plan, {"signal": signal, "scan": scan})
        scan["result"] = f"Bought {row['label']} at {fill:.2f}"

    def _scalper_scan(self, moment: datetime, side: str) -> Dict[str, Any]:
        """Check every strike of the window against each filter. The passing strike with the best target score is chosen."""
        a, p, info = self.a, self.p, self.info
        spot = a["spot"] or a["ref"]
        atm = self._atm(spot)
        forward = self._forward(atm, a["ref"] if a["keys"]["ref"] == a["keys"].get("future") else spot)
        years = years_to(self.segment, info["expiry"], moment)
        risk = self._trade_risk()
        cash = min(p["capital"], p["capital"] + self.state["realized_today"])
        rows = []
        for strike in self._window(atm, int(p["strikes_each_side"])):
            row = info["chain"][strike].get(side)
            if row is None:
                continue
            q = self._quote(row["key"])
            units, tick = row["units"], row["tick"] or 0.05
            bid, ask = q["bid"], q["ask"]
            out = {"strike": strike, "type": side, "label": row["label"], "atm": strike == atm, "bid": bid, "ask": ask, "ltp": q["ltp"], "spread": None,
                   "volume": None, "oi": None, "delta": None, "lots": None, "cost": None, "stop_points": None, "target_points": None, "score": None,
                   "checks": {}, "chosen": False, "reason": ""}
            checks = out["checks"]
            quoted = bool(bid and ask and ask > bid)
            checks["quote"] = quoted
            if not quoted:
                out["reason"] = "no two-sided quote"
                rows.append(out)
                continue
            spread = ask - bid
            out["spread"] = round(spread, 2)
            lots = int(cash // (ask * units))
            qty = lots * units
            out.update(lots=lots, cost=round(ask * qty, 2))
            checks["lots"] = lots >= 1
            checks["ask_qty"] = None if q["ask_qty"] is None or lots < 1 else q["ask_qty"] >= qty
            checks["spread"] = spread <= p["max_spread"] + 1e-9
            scale = units if p["volume_in_quantity"] else 1.0
            volume = q["volume"] / scale if q["volume"] is not None else None
            oi = q["oi"] / scale if q["oi"] is not None else None
            out.update(volume=_r(volume, 0), oi=_r(oi, 0))
            checks["volume"] = None if not p["min_volume"] or volume is None else volume >= p["min_volume"]
            checks["oi"] = None if not p["min_oi"] or oi is None else oi >= p["min_oi"]
            delta = implied_delta(forward, strike, years, (bid + ask) / 2, side)
            out["delta"] = _r(delta, 3)
            checks["delta"] = delta is not None and p["delta_min"] <= delta <= p["delta_max"]
            if lots >= 1:
                fee = round_trip(ask, ask, qty, p)
                stop = math.floor(((risk - fee) / qty - p["stop_slippage"]) / tick + 1e-9) * tick
                gain = math.ceil(((p["reward_ratio"] * risk + fee) / qty) / tick - 1e-9) * tick
                out.update(stop_points=round(stop, 2), target_points=round(gain, 2), fee=round(fee, 2))
                checks["stop"] = stop > 0 and stop >= p["min_stop_spreads"] * spread - 1e-9
                if stop + gain > 0:
                    out["score"] = round((stop - spread) / (stop + gain), 3)
            else:
                checks["stop"] = False
            failed = [name for name, value in checks.items() if value is False]
            out["reason"] = ", ".join(failed)
            rows.append(out)
        passing = [r for r in rows if not r["reason"] and r["score"] is not None]
        if passing:
            best = max(passing, key=lambda r: r["score"])
            best["chosen"] = True
        filters = [
            {"key": "quote", "label": "Two-sided quote"},
            {"key": "lots", "label": f"Capital ₹{cash:,.0f} buys a lot"},
            {"key": "ask_qty", "label": "Ask quantity covers the order"},
            {"key": "spread", "label": f"Spread ≤ ₹{p['max_spread']:g}"},
            {"key": "volume", "label": "Volume ≥ " + (f"{p['min_volume']:,.0f}" if p["min_volume"] else "off")},
            {"key": "oi", "label": "OI ≥ " + (f"{p['min_oi']:,.0f}" if p["min_oi"] else "off")},
            {"key": "delta", "label": f"Delta {p['delta_min']:g}-{p['delta_max']:g}"},
            {"key": "stop", "label": f"Stop ≥ {p['min_stop_spreads']:g} × spread"},
        ]
        return {"time": moment.isoformat(timespec="seconds"), "side": side, "atm": atm, "forward": _r(forward), "spot": _r(spot), "risk": round(risk, 2),
                "years": years, "filters": filters, "rows": rows, "strikes": len(rows), "passed": len(passing),
                "result": "" if passing else "No strike passed every filter"}

    # ------------------------------------------------------------------------------------------------------ ORB
    def _orb_levels(self) -> Tuple[float, float, float]:
        o = self.a["orb"]
        return o["high"], o["low"], o["high"] - o["low"]

    def _orb_candle(self, c: dict, moment: datetime) -> None:
        a, o, p = self.a, self.a["orb"], self.p
        if c["t"] < o["start"]:
            return
        if c["t"] < o["end"]:
            o["high"] = c["h"] if o["high"] is None else max(o["high"], c["h"])
            o["low"] = c["l"] if o["low"] is None else min(o["low"], c["l"])
            o["vol"] += c.get("v", 0.0)
            o["n"] += 1
            return
        if not o["ready"]:
            self._orb_finish(moment)
        if not o["valid"]:
            return
        for side in ("CE", "PE"):
            self._orb_minute(side, c, moment)
        n = int(p["confirm_candle_min"])
        start = int(o["end"][:2]) * 60 + int(o["end"][3:])
        minute = int(c["t"][:2]) * 60 + int(c["t"][3:])
        bucket = start + (minute - start) // n * n
        agg = o["agg"]
        if agg and agg["b"] != bucket:
            o["agg"] = None
            self._orb_confirm(agg, moment)
            agg = None
        if agg is None:
            o["agg"] = agg = {"b": bucket, "t": f"{bucket // 60:02d}:{bucket % 60:02d}", "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": c.get("v", 0.0), "n": 1}
        else:
            agg.update(h=max(agg["h"], c["h"]), l=min(agg["l"], c["l"]), c=c["c"], v=agg["v"] + c.get("v", 0.0), n=agg["n"] + 1)
        if minute == bucket + n - 1:
            o["agg"] = None
            self._orb_confirm(agg, moment)

    def _orb_finish(self, moment: datetime) -> None:
        o, p = self.a["orb"], self.p
        o["ready"] = True
        if p["range_high"] is not None:
            o["high"], o["low"], o["manual"] = float(p["range_high"]), float(p["range_low"]), True
        if o["high"] is None or o["low"] is None or (o["n"] == 0 and not o.get("manual")):
            o["valid"], o["why"] = False, (f"Opening range {o['start']}-{o['end']} was not recorded: the test started later and the broker's one-minute candles "
                                           f"for it could not be loaded. Enter the range by hand or let it run tomorrow.")
        else:
            high, low, width = self._orb_levels()
            pct = 100.0 * width / ((high + low) / 2)
            if width <= 0 or pct < p["min_range_pct"]:
                o["valid"], o["why"] = False, f"Range {width:.2f} ({pct:.2f}%) is narrower than {p['min_range_pct']:g}%: no trades today"
            elif pct > p["max_range_pct"]:
                o["valid"], o["why"] = False, f"Range {width:.2f} ({pct:.2f}%) is wider than {p['max_range_pct']:g}%: no trades today"
            else:
                o["valid"], o["why"] = True, ""
            o["width"], o["width_pct"] = round(width, 2), round(pct, 3)
            for side, level in (("CE", high), ("PE", low)):
                o["sides"][side]["level"] = level
        level = lambda v: "-" if v is None else f"{v:.2f}"
        self.log(moment, "range", f"Opening range {o['start']}-{o['end']}: high {level(o['high'])}, low {level(o['low'])}"
                 + (f", width {o['width']:.2f} ({o['width_pct']:.2f}%)" if o.get("width") is not None else "") + (f". {o['why']}" if o["why"] else ""))

    @staticmethod
    def _dir(side: str) -> int:
        return 1 if side == "CE" else -1

    def _orb_minute(self, side: str, c: dict, moment: datetime) -> None:
        """Retest and bounce, on one-minute candles."""
        o, p = self.a["orb"], self.p
        s = o["sides"][side]
        if s["phase"] not in ("broken", "retest"):
            return
        d, level = self._dir(side), s["level"]
        _, _, width = self._orb_levels()
        zone, fail, buffer = p["retest_zone_pct"] / 100 * width, p["fail_close_pct"] / 100 * width, p["break_buffer_pct"] / 100 * width
        far = c["h"] if d > 0 else c["l"]
        touch = c["l"] if d > 0 else c["h"]
        if s["extreme"] is None or (far - s["extreme"]) * d > 0:
            s["extreme"] = far
        if (moment - datetime.fromisoformat(s["break_at"])).total_seconds() > p["retest_timeout_min"] * 60:
            s["phase"] = "missed"
            self.log(moment, "orb", f"{side}: no retest of {level:.2f} within {int(p['retest_timeout_min'])} minutes, setup dropped")
            return
        if s["phase"] == "broken":
            if (touch - level) * d <= zone and (c["c"] - level) * d >= -fail:
                s.update(phase="retest", pivot=touch, trigger=far, retest_at=c["t"])
                self.log(moment, "orb", f"{side}: retest of {level:.2f} at {c['t']} ({'low' if d > 0 else 'high'} {touch:.2f}); entry on a close beyond {far:.2f}")
            return
        if (c["c"] - s["trigger"]) * d > 0 and (c["c"] - level) * d > buffer:
            setup = {"kind": "retest bounce", "level": level, "pivot": s["pivot"], "trigger": s["trigger"], "candle": c["t"]}
            s["phase"] = "done" if self._orb_entry(side, moment, setup) else "missed"
        elif (touch - level) * d <= zone:
            if (touch - s["pivot"]) * d < 0:
                s["pivot"] = touch
            s["trigger"] = far

    def _orb_confirm(self, k: dict, moment: datetime) -> None:
        """Breakouts and false breakouts, on breakout-timeframe candles."""
        o, p = self.a["orb"], self.p
        high, low, width = self._orb_levels()
        buffer, fail = p["break_buffer_pct"] / 100 * width, p["fail_close_pct"] / 100 * width
        for side in ("CE", "PE"):
            s, d = o["sides"][side], self._dir(side)
            level = s["level"]
            beyond = (k["c"] - level) * d
            if s["phase"] == "watch" and beyond > buffer:
                checks = self._break_checks(side, k, level, buffer)
                s["checks"] = checks
                failed = [c["name"] for c in checks if c["ok"] is False]
                if failed:
                    s["weak"] += 1
                    self.log(moment, "orb", f"{side}: weak close beyond {level:.2f} at {k['t']} ({', '.join(failed)}), possible false breakout, not taken")
                    continue
                s.update(phase="broken", break_at=moment.isoformat(timespec="seconds"), break_close=k["c"], break_candle=k["t"], extreme=k["h"] if d > 0 else k["l"])
                self.log(moment, "orb", f"{side}: breakout {'above' if d > 0 else 'below'} {level:.2f} confirmed by the {k['t']} candle close {k['c']:.2f}")
                if not p["require_retest"]:
                    setup = {"kind": "breakout", "level": level, "pivot": None, "trigger": None, "candle": k["t"]}
                    s["phase"] = "done" if self._orb_entry(side, moment, setup) else "missed"
            elif s["phase"] in ("broken", "retest") and beyond < -fail:
                o["false_breaks"].append({"side": side, "level": level, "at": k["t"], "close": k["c"], "extreme": s["extreme"]})
                self.log(moment, "orb", f"{side}: false breakout. The {k['t']} candle closed back inside at {k['c']:.2f}; watching for a new break")
                extreme = s["extreme"]
                s.update(phase="watch", break_at=None, pivot=None, trigger=None, extreme=None)
                if p["trade_false_breakout"]:
                    other = "PE" if side == "CE" else "CE"
                    if o["sides"][other]["phase"] != "done":
                        setup = {"kind": "false breakout reversal", "level": level, "pivot": extreme, "trigger": None, "candle": k["t"]}
                        if self._orb_entry(other, moment, setup):
                            o["sides"][other]["phase"] = "done"
            elif s["phase"] == "missed" and beyond < 0:
                s.update(phase="watch", break_at=None, pivot=None, trigger=None, extreme=None)

    def _break_checks(self, side: str, k: dict, level: float, buffer: float) -> List[Dict[str, Any]]:
        o, p, d = self.a["orb"], self.p, self._dir(side)
        span = k["h"] - k["l"]
        body = abs(k["c"] - k["o"])
        checks = [{"name": "Close beyond the level", "ok": (k["c"] - level) * d > buffer, "value": f"{k['c']:.2f} vs {level + d * buffer:.2f}"}]
        body_pct = 100.0 * body / span if span > 0 else 0.0
        checks.append({"name": f"Body ≥ {p['min_break_body_pct']:g}% of the candle", "ok": body_pct >= p["min_break_body_pct"] and (k["c"] - k["o"]) * d > 0,
                       "value": f"{body_pct:.0f}% {'green' if k['c'] >= k['o'] else 'red'}"})
        ratio = p["min_break_volume_ratio"]
        base, basis = None, ""
        if p.get("volume_baseline", "recent") == "recent":
            # the 20 one-minute candles before the breakout candle: the opening minutes are the busiest of the day, so
            # comparing a later breakout with them would call almost every break after the first hour weak
            prior = [c["v"] for c in self.a["candles"] if c["t"] < k["t"] and c.get("v")][-20:]
            if prior:
                base, basis = sum(prior) / len(prior), "last 20 minutes"
        if base is None and o["n"] and o["vol"] > 0:
            base, basis = o["vol"] / o["n"], "opening range"
        if ratio > 0 and base and k.get("v"):
            mine = k["v"] / max(1, k["n"])
            checks.append({"name": f"Volume ≥ {ratio:g} × {basis} average", "ok": mine >= ratio * base, "value": f"{mine / base:.2f}×"})
        else:
            checks.append({"name": "Volume", "ok": None, "value": "off" if ratio <= 0 else "no volume data"})
        vwap = self._vwap()
        if p["vwap_filter"] and vwap is not None:
            checks.append({"name": "VWAP side", "ok": (k["c"] - vwap) * d > 0, "value": f"{k['c']:.2f} vs {vwap:.2f}"})
        else:
            checks.append({"name": "VWAP side", "ok": None, "value": "off" if not p["vwap_filter"] else "no VWAP yet"})
        span = int(p.get("ema_filter") or 0)
        if span:
            last = k.get("b", int(k["t"][:2]) * 60 + int(k["t"][3:])) + int(p["confirm_candle_min"]) - 1
            last_label = f"{last // 60:02d}:{last % 60:02d}"
            closes = [c["c"] for c in self.a["candles"] if c["t"] <= last_label]      # the day's 1-minute closes up to this candle
            if closes:
                trend = ema(closes, span)
                checks.append({"name": f"EMA {span} side", "ok": (k["c"] - trend) * d > 0, "value": f"{k['c']:.2f} vs {trend:.2f}"})
        return checks

    def _chain_analysis(self, side: str, atm: float, moment: datetime) -> Dict[str, Any]:
        """The option chain around ATM: OI, change in OI, PCR, the largest call and put OI, and the filters for this side."""
        a, p, info = self.a, self.p, self.info
        rows, ce_oi, pe_oi, ce_add, pe_add, near = [], 0.0, 0.0, 0.0, 0.0, set(self._window(atm, 2))
        scale = info["units"] if p["volume_in_quantity"] else 1.0
        have_oi = False
        for strike in self._window(atm, int(p["chain_strikes"])):
            item = {"strike": strike, "atm": strike == atm}
            for kind in ("CE", "PE"):
                row = info["chain"][strike].get(kind)
                if row is None:
                    continue
                q = self._quote(row["key"])
                oi = q["oi"] / scale if q["oi"] is not None else None
                start = a["oi_open"].get(row["key"])
                change = (q["oi"] - start) / scale if q["oi"] is not None and start is not None else None
                item[kind] = {"key": row["key"], "bid": q["bid"], "ask": q["ask"], "ltp": q["ltp"], "oi": _r(oi, 0), "oi_change": _r(change, 0),
                              "volume": _r(q["volume"] / scale, 0) if q["volume"] is not None else None}
                if oi is not None:
                    have_oi = True
                    if kind == "CE":
                        ce_oi += oi
                    else:
                        pe_oi += oi
                if change is not None and strike in near:
                    if kind == "CE":
                        ce_add += change
                    else:
                        pe_add += change
            rows.append(item)
        pcr = pe_oi / ce_oi if have_oi and ce_oi > 0 else None
        oi_of = lambda kind: max((r for r in rows if r.get(kind, {}).get("oi") is not None), key=lambda r: r[kind]["oi"], default=None)
        call_wall, put_wall = oi_of("CE"), oi_of("PE")
        checks = []
        if p["pcr_filter"]:
            if pcr is None:
                checks.append({"name": "PCR", "ok": None, "value": "no OI data"})
            elif side == "CE":
                checks.append({"name": f"PCR ≥ {p['pcr_min_ce']:g}", "ok": pcr >= p["pcr_min_ce"], "value": f"{pcr:.2f}"})
            else:
                checks.append({"name": f"PCR ≤ {p['pcr_max_pe']:g}", "ok": pcr <= p["pcr_max_pe"], "value": f"{pcr:.2f}"})
        if p["oi_filter"]:
            if not a["oi_open"]:
                checks.append({"name": "Change in OI near ATM", "ok": None, "value": "no OI data"})
            elif side == "CE":
                checks.append({"name": "Put OI added ≥ call OI added (ATM ±2)", "ok": pe_add >= ce_add, "value": f"puts {pe_add:+,.0f}, calls {ce_add:+,.0f}"})
            else:
                checks.append({"name": "Call OI added ≥ put OI added (ATM ±2)", "ok": ce_add >= pe_add, "value": f"calls {ce_add:+,.0f}, puts {pe_add:+,.0f}"})
        return {"time": moment.isoformat(timespec="seconds"), "atm": atm, "rows": rows, "pcr": _r(pcr), "ce_oi": _r(ce_oi, 0), "pe_oi": _r(pe_oi, 0),
                "ce_oi_added": _r(ce_add, 0), "pe_oi_added": _r(pe_add, 0), "call_wall": call_wall["strike"] if call_wall else None,
                "put_wall": put_wall["strike"] if put_wall else None, "checks": checks}

    def _orb_entry(self, side: str, moment: datetime, setup: Dict[str, Any]) -> bool:
        a, p, info, o = self.a, self.p, self.info, self.a["orb"]
        if self._replaying:
            self.log(moment, "skip", f"{side} {setup['kind']} completed at {setup['candle']}, before the test was running: not traded at old prices")
            return False
        ok, why = self._can_enter(moment)
        if ok and p["one_per_side"] and side in a["sides_traded"]:
            ok, why = False, f"a {side} trade was already taken today"
        if not ok:
            self.log(moment, "skip", f"{side} {setup['kind']} at {setup['candle']}: no entry ({why})")
            return False
        spot = a["spot"] or a["ref"]
        atm = self._atm(spot)
        strikes = info["strikes"]
        at = strikes.index(atm) + (-1 if side == "CE" else 1) * int(p["itm_strikes"])
        chain = self._chain_analysis(side, atm, moment)
        checks = list(chain["checks"])
        row = info["chain"][strikes[at]].get(side) if 0 <= at < len(strikes) else None
        if row is None:
            checks.insert(0, {"name": f"{int(p['itm_strikes'])} strike(s) in the money listed", "ok": False, "value": "not in the chain"})
        q = self._quote(row["key"]) if row else {}
        qty = int(p["lots"]) * (row["units"] if row else 0)
        if row:
            bid, ask = q["bid"], q["ask"]
            quoted = bool(bid and ask and ask > bid)
            checks.insert(0, {"name": "Two-sided quote", "ok": quoted, "value": f"{bid or '-'} / {ask or '-'}"})
            if quoted:
                spread_pct = 100.0 * (ask - bid) / ask
                checks.insert(1, {"name": f"Spread ≤ {p['max_spread_pct']:g}% of premium", "ok": spread_pct <= p["max_spread_pct"], "value": f"{spread_pct:.2f}%"})
                checks.insert(2, {"name": "Ask quantity covers the order", "ok": None if q["ask_qty"] is None else q["ask_qty"] >= qty, "value": "-" if q["ask_qty"] is None else f"{q['ask_qty']:,.0f}"})
            checks.insert(1, {"name": f"Quotes newer than {p['stale_quote_sec']:g} s", "ok": self._fresh(row["key"], moment) and self._fresh(a["keys"]["ref"], moment), "value": ""})
            forward = self._forward(atm, spot)
            years = years_to(self.segment, info["expiry"], moment)
            if quoted:
                chain["option"] = {"label": row["label"], "strike": row["strike"], "iv": implied_iv(forward, row["strike"], years, (bid + ask) / 2, side),
                                   "delta": _r(implied_delta(forward, row["strike"], years, (bid + ask) / 2, side), 3), "bid": bid, "ask": ask}
        # stop and target on the underlying
        high, low, width = self._orb_levels()
        d, level, ref = self._dir(side), setup["level"], a["ref"]
        if setup["kind"] == "false breakout reversal":
            basis = setup["pivot"] if setup["pivot"] is not None else level
        elif p["stop_basis"] == "retest" and setup.get("pivot") is not None:
            basis = setup["pivot"]
        elif p["stop_basis"] == "range_mid":
            basis = (high + low) / 2
        else:
            basis = level - d * p["fail_close_pct"] / 100 * width
        stop_ref = basis - d * p["stop_buffer_pct"] / 100 * width
        risk_pts = (ref - stop_ref) * d
        rupees = p.get("exit_mode") == "rupees"
        exits = None
        if rupees:
            exits = rupee_exits(q.get("ask") or 0.0, qty, p) if row and q.get("ask") else None
            checks.append({"name": f"₹{p['rupee_stop']:g} stop covers the charges", "ok": exits is not None,
                           "value": f"stop {exits[0]:.2f}, target {exits[1]:.2f} points" if exits else "charges exceed the stop"})
        else:
            checks.append({"name": "Stop is on the right side of price", "ok": risk_pts > 0, "value": f"risk {risk_pts:.2f} points"})
            if p.get("loss_cap") and row and q.get("ask"):
                cap_points = loss_cap_points(q["ask"], qty, p)
                checks.append({"name": f"₹{p['loss_cap']:g} loss cap covers the charges", "ok": cap_points is not None,
                               "value": f"cap {cap_points:.2f} points below entry" if cap_points else "charges exceed the cap"})
        target_ref = ref + d * p["target_r"] * risk_pts if p["target_mode"] == "risk" else level + d * p["target_range_mult"] * width
        chain["checks"] = checks
        chain["setup"] = {**setup, "side": side, "stop_ref": _r(stop_ref), "target_ref": _r(target_ref), "risk_points": _r(risk_pts), "ref": _r(ref)}
        a["scan"] = chain
        failed = [c["name"] for c in checks if c["ok"] is False]
        if failed:
            chain["result"] = "Not taken: " + ", ".join(failed)
            self.log(moment, "skip", f"{side} {setup['kind']} at {setup['candle']}: not taken ({', '.join(failed)})")
            return False
        fill = q["ask"]
        deadline = (moment + timedelta(minutes=int(p["max_hold_min"]))).isoformat(timespec="seconds") if p["max_hold_min"] else None
        if rupees:
            # fixed rupees: the target nets rupee_target after both orders' charges, the stop loses rupee_stop including them
            plan = {"mode": "premium", "stop": round(fill - exits[0], 2), "target": round(fill + exits[1], 2), "deadline": deadline}
        else:
            plan = {"mode": "underlying", "dir": d, "entry_ref": _r(ref), "stop_ref": _r(stop_ref), "target_ref": _r(target_ref), "risk_points": _r(risk_pts),
                    "trail_at": _r(risk_pts * p["trail_breakeven_r"]) if p["trail_breakeven_r"] else None, "trailed": False,
                    "premium_stop": round(fill * (1 - p["premium_stop_pct"] / 100), 2) if p["premium_stop_pct"] else None, "deadline": deadline}
            cap_points = loss_cap_points(fill, qty, p) if p.get("loss_cap") else None
            plan["loss_cap_price"] = round(fill - cap_points, 2) if cap_points else None
            book_points = profit_points(fill, qty, p.get("profit_book") or 0.0, p)
            plan["profit_price"] = round(fill + book_points, 2) if book_points else None
            plan["lock_arm_price"], plan["lock_price"] = profit_lock_prices(fill, qty, p)
            plan["locked"] = False
        self._enter(moment, side, row, int(p["lots"]), fill, plan, {"setup": chain["setup"], "scan": chain, "breakout": o["sides"][side].get("checks", [])})
        a["sides_traded"].append(side)
        chain["result"] = f"Bought {row['label']} at {fill:.2f}"
        return True

    # ------------------------------------------------------------------------------------------------------ mother candle
    def _mother_history(self, moment: datetime) -> None:
        """The candles of the days before today, for the average candle and the EMA. Tried again every two minutes if the
        broker could not give them; until then the filters use today's candles only."""
        mo, p = self.a["mother"], self.p
        if mo["prior"] is not None or not (p["min_break_atr"] or p["ema_exit"]):
            return
        broker = self._broker
        if broker is None or not hasattr(broker, "historical_candles"):
            return
        if mo["prior_try"] and (moment - datetime.fromisoformat(mo["prior_try"])).total_seconds() < 120:
            return
        mo["prior_try"] = moment.isoformat(timespec="seconds")
        key, day, size = self.a["keys"]["ref"], moment.date(), int(p["candle_min"])
        bars = _PRIOR_CACHE.get((key, day.isoformat(), size))
        if bars is None:
            try:
                rows = broker.historical_candles(key, (day - timedelta(days=10)).isoformat(), (day - timedelta(days=1)).isoformat())
            except BrokerError as exc:
                self.log(moment, "history", f"The candles of earlier days could not be loaded ({exc}). Trying again every two minutes.")
                return
            rows = [r for r in rows or [] if str(r[0])[:10] < day.isoformat()]
            start, end = mother_rules.minute_of(session_start(self.segment)), mother_rules.minute_of(session_end(self.segment, day.isoformat()))
            bars = mother_rules.day_bars(rows, size, start, end)[-300:]
            if not bars:
                self.log(moment, "history", "The broker returned no candles of earlier days. Trying again every two minutes.")
                return
            if len(_PRIOR_CACHE) > 20:
                _PRIOR_CACHE.clear()
            _PRIOR_CACHE[(key, day.isoformat(), size)] = bars
        average = mother_rules.ema_series([b["c"] for b in bars], int(p["ema_exit"]) or 20)[-1]
        mo["prior"] = {"ranges": [round(b["h"] - b["l"], 4) for b in bars[-int(p["atr_candles"]):]], "ema": average, "n": len(bars)}
        self.log(moment, "history", f"Loaded {len(bars)} {size}-minute candles of earlier days for the average candle and the EMA")

    def _load_missed(self, moment: datetime) -> None:
        job = self._repair
        if job is None or moment < job["at"]:
            return
        job["left"] -= 1
        job["at"] = moment + timedelta(seconds=60)
        before = (self.a.get("backfill") or {}).get("at")
        self._backfill(moment, self._broker)
        loaded = self.a.get("backfill") or {}
        if loaded.get("at") != before and loaded.get("last", "") >= job["minute"] or job["left"] <= 0:
            self._repair = None

    def _mother_all(self, moment: datetime) -> List[dict]:
        now = moment.hour * 60 + moment.minute
        return mother_rules.bars_of(self.a["candles"], int(self.p["candle_min"]), mother_rules.minute_of(session_start(self.segment)), now)

    def _mother_find(self, bars: List[dict], at: int) -> Optional[Dict[str, Any]]:
        finder = mother_rules.find_zone_setup if self.algo == "rss" else mother_rules.find_setup
        return finder(bars, at, self.p, (self.a["mother"]["prior"] or {}).get("ranges", []))

    def _setup_kind(self) -> str:
        return "inside candle zone breakout" if self.algo == "rss" else "mother candle breakout"

    def _mother_bars(self, moment: datetime) -> None:
        """Runs when a candle finishes: drops setups whose entry candle is over, looks for a setup on the finished candle and
        checks the EMA exit."""
        mo, size = self.a["mother"], int(self.p["candle_min"])
        now = moment.hour * 60 + moment.minute
        start = mother_rules.minute_of(session_start(self.segment))
        if self._repair is not None:
            return                                   # the minutes around the start, or without ticks, are still incomplete
        for s in mo["setups"]:
            if s["status"] == "waiting" and now >= s["until"]:
                self._mother_end(moment, s, "expired", "the entry candle ended without a break")
        done = start + (now - start) // size * size - size             # the last candle that is finished by now
        if done < start or (mo["last_bar"] is not None and done <= mo["last_bar"]):
            return
        bars = self._mother_all(moment)
        fresh = [i for i, b in enumerate(bars) if mo["last_bar"] is None or b["m"] > mo["last_bar"]]
        mo["last_bar"] = done
        self._mother_note(bars)
        for i in fresh:
            found = self._mother_find(bars, i)
            if found and found["until"] > now and not any(s["t"] == found["t"] for s in mo["setups"]):
                self._mother_add(moment, found, armed=found["m"] == done)
        self._mother_ema(moment, bars, live=True)
        self.dirty = True

    def _mother_note(self, bars: List[dict]) -> None:
        mo, p = self.a["mother"], self.p
        mo["bars"] = len(bars)
        mo["last"] = {k: bars[-1][k] for k in ("t", "o", "h", "l", "c")} if bars else None
        ranges = ((mo["prior"] or {}).get("ranges", []) + [b["h"] - b["l"] for b in bars])[-int(p["atr_candles"]):]
        mo["average"] = _r(sum(ranges) / len(ranges)) if len(ranges) >= int(p["atr_candles"]) else None

    def _mother_add(self, moment: datetime, found: Dict[str, Any], armed: bool) -> Dict[str, Any]:
        """Record a setup. armed: ticks were running when its candle finished, so a later break is a fresh one."""
        s = {**found, "atr_x": _r(found["atr_x"]), "found_at": moment.isoformat(), "armed": armed, "retry_from": None, "why": "",
             "status": "waiting" if found["ok"] else "weak"}
        self.a["mother"]["setups"].append(s)
        del self.a["mother"]["setups"][:-200]
        what = "BUY above" if s["side"] == "CE" else "SELL below"
        text = (f"{what} {s['level']:.2f}, stop {s['stop']:.2f}: mother {s['mother_t']} ({s['mother_high']:.2f}-{s['mother_low']:.2f}), "
                f"breakout candle {s['t']} closed at {s['close']:.2f} (candle {s['number']})")
        if s["status"] == "weak":
            s["why"] = ", ".join(f"{c['name']}: {c['value']}" for c in s["checks"] if not c["ok"])
            self.log(moment, "mother", f"{text}: weak breakout, not taken ({s['why']})")
        else:
            self.log(moment, "mother", f"{text}. Entry until {mother_rules.label_of(s['until'])}")
        return s

    def _mother_end(self, moment: datetime, s: Dict[str, Any], status: str, why: str, kind: str = "mother") -> None:
        s.update(status=status, why=why)
        self.log(moment, kind, f"{s['side']} setup of {s['t']}: {'not taken' if status in ('skipped', 'missed') else status} ({why})")

    def _mother_ema(self, moment: datetime, bars: List[dict], live: bool) -> None:
        span, size = int(self.p["ema_exit"]), int(self.p["candle_min"])
        if not span or not self.state["open"] or not bars:
            return
        averages = mother_rules.ema_series([b["c"] for b in bars], span, (self.a["mother"]["prior"] or {}).get("ema"))
        for position in list(self.state["open"]):
            plan = position["exit_plan"]
            plan["ema"] = _r(averages[-1])
            if mother_rules.ema_crossed_back(bars, averages, mother_rules.minute_of(position["signal"]), size, plan["dir"]) is None:
                continue
            if live and segment_open(self.segment, moment):
                self._exit(moment, position, "ema_exit")
            else:
                plan["exit_due"] = plan.get("exit_due") or "ema_exit"

    def _mother_replay(self, moment: datetime) -> None:
        """Started or restarted during the day: find the day's setups again from the exchange candles. One that broke while
        the PC was off or asleep (after the test first ran today) is taken from the one-minute candles and its exits are
        run through the later minutes; one that broke before the test first ran today is not traded; one whose entry
        candle still runs waits for a fresh break."""
        a, mo, size = self.a, self.a["mother"], int(self.p["candle_min"])
        now = moment.hour * 60 + moment.minute
        limit = (self._repair or {}).get("minute") or _hhmm(moment)       # live ticks from this minute on
        since = self._since(moment)
        fill = hasattr(self._broker, "intraday_candles") and since[:10] == moment.date().isoformat()
        late: List[Tuple[Dict[str, Any], dict]] = []
        bars = self._mother_all(moment)
        mo["setups"] = [s for s in mo["setups"] if s["status"] != "waiting"]
        kept = {s["t"] for s in mo["setups"]}
        minutes = list(a["candles"]) + ([a["forming"]] if a["forming"] else [])
        self._ref_at = self._feed_at = None
        for i in range(len(bars)):
            found = self._mother_find(bars, i)
            if found is None or found["t"] in kept:
                continue
            s = self._mother_add(moment, found, armed=False)
            if s["status"] != "waiting":
                continue
            d = self._dir(s["side"])
            for c in minutes:
                if not found["m"] + size <= mother_rules.minute_of(c["t"]) < found["until"]:
                    continue
                far, near = (c["h"], c["l"]) if d > 0 else (c["l"], c["h"])
                if (near - s["opposite"]) * d < 0:
                    self._mother_end(moment, s, "cancelled", f"the other end {s['opposite']:.2f} broke first")
                elif (far - s["level"]) * d > 0:
                    if fill and since[11:16] <= c["t"] < limit and c is not a["forming"]:
                        s["status"] = "late"
                        late.append((s, c))
                    else:
                        self._mother_end(moment, s, "missed", f"{s['level']:.2f} broke at {c['t']}, before the test was running", "skip")
                if s["status"] != "waiting":
                    break
            if s["status"] == "waiting" and now >= s["until"]:
                self._mother_end(moment, s, "expired", "the entry candle ended without a break")
        mo["setups"].sort(key=lambda s: s["t"])
        mo["last_bar"] = bars[-1]["m"] if bars else None
        self._mother_note(bars)
        if late:
            self._mother_catch_up(moment, late, limit)
        self._mother_ema(moment, bars, live=False)

    def _mother_catch_up(self, moment: datetime, late: List[Tuple[Dict[str, Any], dict]], limit: str) -> None:
        """The minutes the PC was off or asleep, in time order: the exits of the positions open then, and the entries of the
        setups that broke then (bought at the option's one-minute price, as in the backtest). Doing both minute by minute
        keeps the open-positions limit, the capital and the daily loss as they were at each minute."""
        day, broker = moment.date().isoformat(), self._broker
        cache: Dict[str, Dict[str, dict]] = {}

        def option_of(k: str) -> Dict[str, dict]:
            if k not in cache:
                cache[k] = {c["t"]: c for c in broker.intraday_candles(k, day)}
            return cache[k]

        gap = self.a.get("gap")
        first = min([c["t"] for _, c in late] + ([gap["from"][11:16]] if gap else []))
        due = {}
        for s, c in late:
            due.setdefault(c["t"], []).append(s)
        self._log_now = moment
        try:
            for c in [c for c in self.a["candles"] if first <= c["t"] < limit]:
                t, gap = c["t"], self.a.get("gap")
                when = datetime.fromisoformat(f"{day}T{t}:59")
                checked = True
                for position in list(self.state["open"]):
                    plan, leg = position["exit_plan"], position["legs"][0]
                    if t <= position["fill_ts"][11:16] or plan.get("exit_due"):
                        continue
                    if position.get("late"):
                        if t <= plan.get("checked_to", ""):
                            continue
                    elif not gap or t < gap["from"][11:16] or t <= gap["through"]:
                        continue
                    try:
                        option = option_of(leg["key"])
                    except BrokerError:
                        checked = False
                        continue
                    self._gap_minute(when, position, c, option, day)
                    if any(x is position for x in self.state["open"]):
                        if t in option:
                            leg["last"] = float(option[t]["c"])
                        if position.get("late"):
                            plan["checked_to"] = t
                gap = self.a.get("gap")
                if gap and checked and t >= gap["from"][11:16] and t > gap["through"]:
                    gap["through"] = t
                for s in due.get(t, []):
                    self._mother_late(when, s, c, option_of, day)
        finally:
            self._log_now = None
        for s, c in late:
            if s["status"] == "late":
                self._mother_end(moment, s, "missed", f"{s['level']:.2f} broke at {c['t']} while the app was not running", "skip")

    def _mother_late(self, when: datetime, s: Dict[str, Any], c: dict, option_of: Callable[[str], Dict[str, dict]], day: str) -> None:
        """A setup that broke in minute c while the PC was off or asleep: bought at the option's price of that minute."""
        p, side, d, t = self.p, s["side"], self._dir(s["side"]), c["t"]
        broke = f"{s['level']:.2f} broke at {t} while the app was not running"
        ok, why = self._can_enter(when)
        if not ok:
            return self._mother_end(when, s, "skipped", why, "skip")
        if p["pcr_filter"] or p["oi_filter"]:
            return self._mother_end(when, s, "missed", f"{broke}; the PCR and OI filters need live quotes", "skip")
        gapped = (c["o"] - s["level"]) * d > 0                       # the minute opened beyond the level: bought at its open
        ref = float(c["o"]) if gapped else s["level"]
        strikes = self.info["strikes"]
        atm = self._atm(ref)
        at = strikes.index(atm) + (-1 if side == "CE" else 1) * int(p["itm_strikes"])
        row = self.info["chain"][strikes[at]].get(side) if 0 <= at < len(strikes) else None
        if row is None:
            return self._mother_end(when, s, "skipped", f"the strike {int(p['itm_strikes'])} in the money is not listed", "skip")
        try:
            o = option_of(row["key"]).get(t)
        except BrokerError as exc:
            return self._mother_end(when, s, "missed", f"{broke}; the option's candles could not be loaded ({exc})", "skip")
        px = (o["o"] if gapped else o["c"]) if o else None
        if not px or px <= 0:
            return self._mother_end(when, s, "missed", f"{broke}; {row['label']} has no candle at {t}", "skip")
        q = self._quote(row["key"])
        fill = round(px + (max(0.0, (q["ask"] - q["bid"]) / 2) if q["bid"] and q["ask"] else 0.0), 2)   # a buy pays half the spread
        qty = int(p["lots"]) * row["units"]
        risk = (ref - s["stop"]) * d
        if risk <= 0:
            return self._mother_end(when, s, "skipped", "Stop is on the right side of price", "skip")
        cash = min(p["capital"], p["capital"] + self.state["realized_today"]) - self._premium_used()
        if fill * qty > cash:
            return self._mother_end(when, s, "skipped", f"Capital covers the premium (₹{fill * qty:,.0f} of ₹{cash:,.0f})", "skip")
        target = ref + d * p["target_r"] * risk
        plan = self._mother_plan(when, ref, s["stop"], target, risk, fill, qty)
        plan["dir"] = d
        s.update(status="traded", why="")
        detail = {k: s[k] for k in ("t", "mother_t", "mother_high", "mother_low", "level", "stop", "number", "span_pct", "atr_x", "checks")}
        setup = {"kind": self._setup_kind(), "side": side, "level": _r(s["level"]), "candle": s["t"], "mother": s["mother_t"],
                 "stop_ref": _r(s["stop"]), "target_ref": _r(target), "risk_points": _r(risk), "ref": _r(ref), "late": t}
        stamp = when.replace(second=0) if gapped else when
        self._enter(stamp, side, row, int(p["lots"]), fill, plan, {"setup": setup, "mother": detail},
                    note=f"taken at {t} from the one-minute candles: the app was not running when {s['level']:.2f} broke")
        position = self.state["open"][-1]
        position["late"] = True
        position["legs"][0].update(filled_at="candle", last=float(o["c"]))
        position["exit_plan"]["checked_to"] = t

    def _mother_plan(self, moment: datetime, ref: float, stop: float, target: float, risk: float, price: float, qty: float) -> Dict[str, Any]:
        p, d = self.p, (1 if target > ref else -1)
        deadline = (moment + timedelta(minutes=int(p["max_hold_min"]))).isoformat(timespec="seconds") if p["max_hold_min"] else None
        cap = loss_cap_points(price, qty, p) if p["loss_cap"] else None
        book = profit_points(price, qty, p["profit_book"], p)
        arm_price, lock_price = profit_lock_prices(price, qty, p)
        return apply_ladder({"mode": "underlying", "dir": d, "entry_ref": _r(ref), "stop_ref": _r(stop), "target_ref": _r(target), "risk_points": _r(risk),
                "trail_at": _r(risk * p["trail_breakeven_r"]) if p["trail_breakeven_r"] else None, "trailed": False,
                "premium_stop": round(price * (1 - p["premium_stop_pct"] / 100), 2) if p["premium_stop_pct"] else None, "deadline": deadline,
                "loss_cap_price": round(price - cap, 2) if cap else None, "profit_price": round(price + book, 2) if book else None,
                "lock_arm_price": arm_price, "lock_price": lock_price, "locked": False, "ema_exit": int(p["ema_exit"]) or None}, price, p)

    def _mother_tick(self, moment: datetime, price: float, feed_before: Optional[datetime]) -> None:
        before, self._ref_at = self._ref_at, moment
        for s in self.a["mother"]["setups"]:
            if s["status"] != "waiting":
                continue
            d = self._dir(s["side"])
            first = before is None or before < datetime.fromisoformat(s["found_at"])
            last = (feed_before if before is None else max(before, feed_before or before)) if first else before
            if s["armed"] and s["retry_from"] is None and last is not None and (moment - last).total_seconds() > self.p["feed_lost_sec"]:
                s["armed"] = False                        # no ticks for a while: the break may have come and gone unseen
            if (price - s["opposite"]) * d < 0:
                self._mother_end(moment, s, "cancelled", f"the other end {s['opposite']:.2f} broke first")
            elif (price - s["level"]) * d <= 0:
                s["armed"] = True
            elif not s["armed"]:
                job = self._repair
                if (job is not None and hasattr(self._broker, "intraday_candles") and self._since(moment)[11:16] < job["minute"]
                        and mother_rules.label_of(s["m"] + int(self.p["candle_min"])) < job["minute"]):
                    continue                              # the minutes without ticks are loaded soon: a break among them is taken from them
                self._mother_end(moment, s, "missed", f"price was already beyond {s['level']:.2f} when ticks came", "skip")
            else:
                self._mother_entry(moment, s, price)

    def _mother_entry(self, moment: datetime, s: Dict[str, Any], ref: float) -> None:
        a, p, info = self.a, self.p, self.info
        side, d = s["side"], self._dir(s["side"])
        ok, why = self._can_enter(moment)
        if not ok:
            self._mother_end(moment, s, "skipped", why, "skip")
            return
        spot = a["spot"] or a["ref"]
        atm = self._atm(spot)
        strikes = info["strikes"]
        at = strikes.index(atm) + (-1 if side == "CE" else 1) * int(p["itm_strikes"])
        row = info["chain"][strikes[at]].get(side) if 0 <= at < len(strikes) else None
        if row is None:
            self._mother_end(moment, s, "skipped", f"the strike {int(p['itm_strikes'])} in the money is not listed", "skip")
            return
        chain = self._chain_analysis(side, atm, moment)
        q, qty = self._quote(row["key"]), int(p["lots"]) * row["units"]
        need = qty if p["volume_in_quantity"] else int(p["lots"])            # MCX streams depth in lots
        bid, ask = q["bid"], q["ask"]
        quoted = bool(bid and ask and ask > bid)
        quotes = [{"name": "Two-sided quote", "ok": quoted, "value": f"{bid or '-'} / {ask or '-'}"},
                  {"name": f"Quotes newer than {p['stale_quote_sec']:g} s", "ok": self._fresh(row["key"], moment) and self._fresh(a["keys"]["ref"], moment), "value": ""}]
        if quoted:
            spread_pct = 100.0 * (ask - bid) / ask
            quotes.append({"name": f"Spread ≤ {p['max_spread_pct']:g}% of premium", "ok": spread_pct <= p["max_spread_pct"], "value": f"{spread_pct:.2f}%"})
            quotes.append({"name": "Ask quantity covers the order", "ok": None if q["ask_qty"] is None else q["ask_qty"] >= need, "value": "-" if q["ask_qty"] is None else f"{q['ask_qty']:,.0f}"})
        risk = (ref - s["stop"]) * d
        rules = list(chain["checks"]) + [{"name": "Stop is on the right side of price", "ok": risk > 0, "value": f"risk {risk:.2f} points"}]
        if quoted:
            cash = min(p["capital"], p["capital"] + self.state["realized_today"]) - self._premium_used()
            rules.append({"name": "Capital covers the premium", "ok": ask * qty <= cash, "value": f"₹{ask * qty:,.0f} of ₹{cash:,.0f}"})
            if p["loss_cap"]:
                cap = loss_cap_points(ask, qty, p)
                rules.append({"name": f"₹{p['loss_cap']:g} loss cap covers the charges", "ok": cap is not None, "value": f"cap {cap:.2f} points below entry" if cap else "charges exceed the cap"})
            forward = self._forward(atm, spot)
            years = years_to(self.segment, info["expiry"], moment)
            chain["option"] = {"label": row["label"], "strike": row["strike"], "iv": implied_iv(forward, row["strike"], years, (bid + ask) / 2, side),
                               "delta": _r(implied_delta(forward, row["strike"], years, (bid + ask) / 2, side), 3), "bid": bid, "ask": ask}
        target = ref + d * p["target_r"] * risk
        chain["checks"] = quotes + rules
        chain["setup"] = {"kind": self._setup_kind(), "side": side, "level": _r(s["level"]), "candle": s["t"], "mother": s["mother_t"],
                          "stop_ref": _r(s["stop"]), "target_ref": _r(target), "risk_points": _r(risk), "ref": _r(ref)}
        a["scan"] = chain
        bad_quotes = [c["name"] for c in quotes if c["ok"] is False]
        bad_rules = [c["name"] for c in rules if c["ok"] is False]
        if bad_rules:
            chain["result"] = "Not taken: " + ", ".join(bad_rules + bad_quotes)
            self._mother_end(moment, s, "skipped", ", ".join(bad_rules), "skip")
            return
        if bad_quotes:
            chain["result"] = "Waiting for a good quote: " + ", ".join(bad_quotes)
            if s["retry_from"] is None:
                s["retry_from"] = moment.isoformat(timespec="seconds")
            elif (moment - datetime.fromisoformat(s["retry_from"])).total_seconds() > QUOTE_RETRY_SEC:
                chain["result"] = "Not taken: " + ", ".join(bad_quotes)
                self._mother_end(moment, s, "missed", f"no good option quote within {QUOTE_RETRY_SEC} s of the break: {', '.join(bad_quotes)}", "skip")
            return
        if s["retry_from"] is not None and (moment - datetime.fromisoformat(s["retry_from"])).total_seconds() > QUOTE_RETRY_SEC:
            self._mother_end(moment, s, "missed", f"no good option quote within {QUOTE_RETRY_SEC} s of the break", "skip")
            return
        plan = self._mother_plan(moment, ref, s["stop"], target, risk, ask, qty)
        plan["dir"] = d
        s.update(status="traded", why="")
        detail = {k: s[k] for k in ("t", "mother_t", "mother_high", "mother_low", "level", "stop", "number", "span_pct", "atr_x", "checks")}
        self._enter(moment, side, row, int(p["lots"]), ask, plan, {"setup": chain["setup"], "scan": chain, "mother": detail})
        chain["result"] = f"Bought {row['label']} at {ask:.2f}"

    # ------------------------------------------------------------------------------------------------------ orders
    def _enter(self, moment: datetime, side: str, row: dict, lots: int, fill: float, plan: dict, analysis: dict, note: str = "") -> None:
        a, state = self.a, self.state
        qty = lots * row["units"]
        stamp = moment.isoformat(timespec="seconds")
        cost = side_charges(fill, qty, True, self.p)
        position = {"id": state["next_id"], "symbol": self.plan["underlying"], "expiry": row["expiry"], "date": moment.date().isoformat(), "signal": _hhmm(moment),
                    "structure": 0, "side": side, "fill_ts": stamp, "exit_plan": plan, "analysis": analysis,
                    "legs": [{"key": row["key"], "label": row["label"], "segment": row["segment"], "action": "BUY", "type": side, "strike": row["strike"],
                              "expiry": row["expiry"], "underlying": self.plan["underlying"], "lots": lots, "qty": qty, "entry": float(fill),
                              "last": float(self._quote(row["key"])["ltp"] or fill), "entry_ts": stamp, "filled_at": "ask", "entry_cost": cost}]}
        state["next_id"] += 1
        state["open"].append(position)
        state["realized_today"] -= cost
        a["trades"] += 1
        a["machine"] = "OPEN"
        if plan["mode"] == "premium":
            detail = f"stop {plan['stop']:.2f}, " + (f"target {plan['target']:.2f}" if plan.get("target") is not None else "no fixed target") + (f", exit by {plan['deadline'][11:19]}" if plan.get("deadline") else "")
        else:
            detail = f"stop {self.plan['underlying']} {plan['stop_ref']:.2f}, " + (f"target {plan['target_ref']:.2f}" if plan.get("target_ref") is not None else "no fixed target") + (f", premium stop {plan['premium_stop']:.2f}" if plan["premium_stop"] else "")
        if plan.get("ladder"):
            detail += ", lock ladder " + ", ".join(f"{arm:.2f} (+{r:g}) locks {lock:.2f}" for arm, lock, r, _ in plan["ladder"])
        self.log(moment, "entry", f"Paper entry: BUY {lots} lot {row['label']} ({qty:g} qty) @ {fill:.2f}, {detail}" + (f" ({note})" if note else ""))
        self.resubscribe = self._keys(a["spot"] or a["ref"])

    def _exit(self, moment: datetime, position: dict, reason: str, use_last: bool = False, price: Optional[float] = None, stamp: Optional[str] = None) -> None:
        """Sell at the bid, or at `price` as of `stamp`: the candle price of a minute that had no ticks."""
        a, state, given = self.a, self.state, price
        stamp = stamp or moment.isoformat(timespec="seconds")
        for leg in position["legs"]:
            if "exit" in leg:
                continue
            bid = None if use_last else self._quote(leg["key"])["bid"]
            price = float(given or bid or leg["last"])
            cost = side_charges(price, leg["qty"], False, self.p)
            leg.update(exit=price, exit_ts=stamp, reason=reason, exit_cost=cost, exit_at="candle" if given else "bid" if bid else "ltp",
                       pnl=(price - leg["entry"]) * leg["qty"])
            state["realized_today"] += leg["pnl"] - cost
        gross = sum(l["pnl"] for l in position["legs"])
        costs = sum(l["entry_cost"] + l["exit_cost"] for l in position["legs"])
        state["open"] = [p for p in state["open"] if p is not position]
        state["closed"].append({**position, "exit_ts": stamp, "exit_reason": reason, "gross_pnl": round(gross, 2),
                                "costs": round(costs, 2), "net_pnl": round(gross - costs, 2)})
        leg = position["legs"][0]
        self.log(moment, "exit", f"Paper exit ({reason.replace('_', ' ')}): SELL {leg['label']} @ {leg['exit']:.2f}{f" at {stamp[11:16]}, while no ticks came" if given else ""}, net {gross - costs:,.2f}")
        if a:
            if not state["open"]:
                a["gap"] = None
            a["cooldown_until"] = (moment + timedelta(seconds=int(self.p.get("cooldown_sec", 0)))).isoformat(timespec="seconds")
            a["machine"] = "COOLDOWN" if a["cooldown_until"] > moment.isoformat(timespec="seconds") else "IDLE"
            if reason in ("daily_loss", "kill_switch"):
                a["machine"] = "HALTED"
            elif a["trades"] >= self.p["max_trades"]:
                self._halt(moment, f"{a['trades']} trades done today")
                a["machine"] = "HALTED"
            elif a["halted"]:
                a["machine"] = "HALTED"
            if state["open"]:
                a["machine"] = "OPEN"
        self.dirty = True

    def _premium_used(self) -> float:
        return float(sum(l["entry"] * l["qty"] for p in self.state["open"] for l in p["legs"] if "exit" not in l))

    def _manage(self, moment: datetime, key: str) -> None:
        if not self.state["open"] or not segment_open(self.segment, moment):
            return
        hold = self._gap_hold(moment)
        for position in list(self.state["open"]):
            if not hold or position["exit_plan"].get("exit_due"):
                self._manage_position(moment, key, position)
        if self.state["open"] and not hold and self._day_pnl() <= -self.p["daily_loss"]:
            self._halt(moment, "Daily loss limit reached")
            for position in list(self.state["open"]):
                self._exit(moment, position, "daily_loss")

    def _manage_position(self, moment: datetime, key: str, position: dict) -> None:
        a, p = self.a, self.p
        leg, plan = position["legs"][0], position["exit_plan"]
        reason = None
        if plan.get("exit_due") and key == leg["key"]:
            reason = plan["exit_due"]                 # its exit was reached while the app was closed: sold at the first live price
        elif plan["mode"] == "premium" and key == leg["key"]:
            if leg["last"] <= plan["stop"]:
                reason = "stop"
            elif plan.get("target") is not None and leg["last"] >= plan["target"]:
                reason = "target"
        if plan["mode"] == "underlying" and reason is None:
            d = plan["dir"]
            if key == a["keys"].get("ref") and a["ref"] is not None:
                ref = a["ref"]
                if plan["trail_at"] and not plan["trailed"] and (ref - plan["entry_ref"]) * d >= plan["trail_at"]:
                    plan.update(stop_before=plan["stop_ref"], stop_ref=plan["entry_ref"], trailed=True, trail_min=_hhmm(moment))
                    self.log(moment, "trail", f"{position['side']}: stop moved to entry {plan['entry_ref']:.2f}")
                if (ref - plan["stop_ref"]) * d <= 0:
                    reason = "stop"
                elif plan.get("target_ref") is not None and (ref - plan["target_ref"]) * d >= 0:
                    reason = "target"
            if reason is None and key == leg["key"] and plan["premium_stop"] and leg["last"] <= plan["premium_stop"]:
                reason = "premium_stop"
            if reason is None and key == leg["key"] and plan.get("loss_cap_price") and leg["last"] <= plan["loss_cap_price"]:
                reason = "loss_cap"
            if reason is None and key == leg["key"] and plan.get("lock_arm_price"):
                bid = self._quote(key)["bid"] or leg["last"]
                if not plan.get("locked") and bid >= plan["lock_arm_price"]:
                    plan.update(locked=True, lock_min=_hhmm(moment))
                    self.log(moment, "lock", f"{position['side']}: profit reached ₹{p['profit_lock_at']:g}; sells if it falls back to ₹{p['profit_lock_keep']:g} (option {plan['lock_price']:.2f})")
                elif plan.get("locked") and bid <= plan["lock_price"]:
                    reason = "profit_lock"
            if reason is None and key == leg["key"] and plan.get("profit_price"):
                bid = self._quote(key)["bid"]
                if (bid if bid else leg["last"]) >= plan["profit_price"]:
                    reason = "profit_book"            # the bid it sells at nets the rupee profit after charges
        if reason is None and key == leg["key"] and plan.get("ladder"):
            reason = self._ladder_tick(moment, position, self._quote(key)["bid"] or leg["last"])
        if reason:
            self._exit(moment, position, reason)

    def _ladder_tick(self, moment: datetime, position: dict, bid: float) -> Optional[str]:
        """Each step whose reach the option's bid has touched raises the lock; a bid back at the lock sells."""
        plan = position["exit_plan"]
        for arm, lock, reach, keep in plan["ladder"]:
            if bid >= arm and (plan["ladder_lock"] is None or lock > plan["ladder_lock"]):
                plan["ladder_lock"], plan["ladder_min"] = lock, _hhmm(moment)
                self.log(moment, "lock", f"{position['side']}: option reached {arm:.2f} (+{reach:g}); sells if it falls back to {lock:.2f} ("
                         + ("the entry" if keep == 0 else f"+{keep:g}") + ")")
        if plan["ladder_lock"] is not None and bid <= plan["ladder_lock"]:
            return "ladder_lock"
        return None

    def advance(self, moment: datetime) -> None:
        a, p = self.a, self.p
        if self.info is None or not a:
            return
        label = _hhmm(moment)
        finished = self._candle_clock(moment)        # minutes up to this time are over
        if a["forming"] and a["forming"]["t"] < _hhmm(finished):
            self._close_candle(moment)
        if self.state["open"]:
            self._gap_watch(moment)
            self._gap_check(moment)
        elif a.get("gap"):
            a["gap"] = None
        if self.algo in MOTHER_FAMILY:
            self._mother_history(moment)
        self._load_missed(moment)
        if self.algo in MOTHER_FAMILY:
            self._mother_bars(finished)
        if self.algo == "orb" and not a["orb"]["ready"] and _hhmm(finished) >= a["orb"]["end"] and segment_open(self.segment, moment):
            self._orb_finish(moment)
        for position in list(self.state["open"]):
            plan = position["exit_plan"]
            if not segment_open(self.segment, moment) or self._gap_hold(moment):
                continue
            silent = bool(a.get("gap")) and not a["gap"]["to"]            # the last bid is old: the price of the last candle or tick is used
            if label >= p["square_off"]:
                self._exit(moment, position, "square_off", use_last=silent)
            elif plan.get("deadline") and moment >= datetime.fromisoformat(plan["deadline"]):
                self._exit(moment, position, "time", use_last=silent)
        if a["machine"] == "COOLDOWN" and a["cooldown_until"] and moment >= datetime.fromisoformat(a["cooldown_until"]):
            a["machine"] = "HALTED" if a["halted"] else "IDLE"
            self.dirty = True
        if self.state["day"]:
            self.state["daily"][self.state["day"]] = round(self.state["realized_today"] + self.unrealized(), 2)

    # minutes without ticks (feed stopped, PC asleep, app restarted) while a position is open
    def _gap_open(self, moment: datetime, since: str, why: str) -> None:
        old = self.a.get("gap") or {}
        self.a["gap"] = {"from": since, "to": None, "through": old.get("through", ""), "checked": False, "tries": 0, "next": moment.isoformat(),
                         "hold": self._gap_until(moment)}
        self.log(moment, "feed", f"{why}: it is kept, and the minutes since {since[11:19]} are checked with the broker's candles")

    def _gap_watch(self, moment: datetime) -> None:
        """Notice that ticks stopped with a position open, by the clock or by the first tick after the stop."""
        last, gap, limit = self.last_any, self.a.get("gap"), self.p["feed_lost_sec"]
        if not self.state["open"] or last is None or last == self._gap_done or (moment - last).total_seconds() <= limit or not segment_open(self.segment, last):
            return
        if gap is None:
            self._gap_open(moment, last.isoformat(timespec="seconds"), f"No tick for {limit:g} s with a position open")
        elif gap["to"]:
            gap.update(to=None, checked=False, tries=0, next=moment.isoformat(), hold=self._gap_until(moment))

    def _gap_until(self, moment: datetime) -> str:
        """How long exits wait for the check: not at all when there is nothing to check with."""
        wait = GAP_HOLD_SEC if hasattr(self._broker, "intraday_candles") else 0
        return (moment + timedelta(seconds=wait)).isoformat()

    def _gap_hold(self, moment: datetime) -> bool:
        """True while the missed minutes are not checked yet, for a short time at most: what was reached first decides the exit."""
        gap = self.a.get("gap")
        return bool(gap) and not gap["checked"] and moment < datetime.fromisoformat(gap["hold"])

    def _gap_check(self, moment: datetime) -> None:
        gap, broker = self.a.get("gap"), self._broker
        if not gap or moment < datetime.fromisoformat(gap["next"]):
            return
        day = moment.date().isoformat()
        gap["tries"] += 1
        gap["next"] = (moment + timedelta(seconds=15 if not gap["checked"] else 45)).isoformat()
        self.dirty = True
        try:
            if broker is None or not hasattr(broker, "intraday_candles"):
                raise BrokerError("no candle source")
            rows = broker.intraday_candles(self.a["keys"]["ref"], day)
            options = {k: {c["t"]: c for c in broker.intraday_candles(k, day)} for k in {x["legs"][0]["key"] for x in self.state["open"]}}
        except BrokerError as exc:
            if gap["to"] and gap["tries"] >= GAP_TRIES or not hasattr(broker, "intraday_candles"):
                self._gap_done = self.last_any
                self.log(moment, "feed", f"The minutes without ticks could not be checked ({exc}). The position is kept and managed on live prices.")
                self.a["gap"] = None
            return
        rows = sorted((c for c in rows if c["t"] >= gap["from"][11:16] and c["t"] > gap["through"] and c["t"] < _hhmm(moment)
                       and (not gap["to"] or c["t"] <= gap["to"])), key=lambda c: c["t"])
        for c in rows:
            for position in list(self.state["open"]):
                if c["t"] > position["fill_ts"][11:16] and not position["exit_plan"].get("exit_due") and any(x is position for x in self.state["open"]):
                    self._gap_minute(moment, position, c, options[position["legs"][0]["key"]], day)
            if not self.state["open"]:
                return
            gap["through"] = c["t"]
        for position in self.state["open"]:
            leg = position["legs"][0]
            seen = [t for t in options[leg["key"]] if rows and t <= rows[-1]["t"]]
            if seen and not gap["to"]:
                leg["last"] = float(options[leg["key"]][max(seen)]["c"])
        gap["checked"] = True
        if gap["to"] and (gap["through"] >= gap["to"] or gap["tries"] >= GAP_TRIES):
            self.log(moment, "feed", f"The minutes {gap['from'][11:16]}-{gap['through'] or gap['to']} were checked: " + ("the exit is sold at the first live price" if any(x["exit_plan"].get("exit_due") for x in self.state["open"])
                     else "target and stop not reached, the position stays open"))
            self.a["gap"] = None
        elif gap["to"]:
            gap["next"] = (moment + timedelta(seconds=45)).isoformat()

    def _gap_past_day(self, moment: datetime, broker) -> None:
        """The app was closed, or the PC off, from a position's last tick until a later day: the rest of its day is checked with
        that day's candles, up to the square-off."""
        state, day = self.state, self.state["day"]
        ref = (self.a.get("keys") or {}).get("ref")
        if broker is None or not ref or not hasattr(broker, "historical_candles"):
            return
        since = (self.a.get("gap") or {}).get("from") or max([str(state.get("last_tick") or "")] + [p["fill_ts"] for p in state["open"]])
        start = max(since[11:16], (self.a.get("gap") or {}).get("through") or "") if since[:10] == day else ""

        def minutes(key: str) -> List[dict]:
            out = {}
            for r in broker.historical_candles(key, day, day) or []:
                if str(r[0])[:10] == day:
                    out[str(r[0])[11:16]] = {"t": str(r[0])[11:16], **{k: float(v) for k, v in zip("ohlc", r[1:5])}}
            return [out[t] for t in sorted(out)]

        try:
            rows = [c for c in minutes(ref) if c["t"] >= start]
            options = {k: {c["t"]: c for c in minutes(k)} for k in {p["legs"][0]["key"] for p in state["open"]}}
        except BrokerError as exc:
            self.log(moment, "feed", f"The candles of {day} could not be loaded ({exc})")
            return
        for c in rows:
            for position in list(state["open"]):
                if c["t"] > position["fill_ts"][11:16] and not position["exit_plan"].get("exit_due") and any(x is position for x in state["open"]):
                    self._gap_minute(moment, position, c, options[position["legs"][0]["key"]], day)
        for position in state["open"]:
            leg = position["legs"][0]
            seen = options[leg["key"]]
            if seen:
                leg["last"] = float(seen[max(seen)]["c"])

    def _gap_minute(self, moment: datetime, position: dict, c: dict, option: Dict[str, dict], day: str) -> None:
        """One missed minute: exits the position if one of its exits was reached. Same order and prices as the backtest: stop and
        target sell at the minute's option close, option price levels at the level, time exits at the open, less half the spread."""
        p, leg, plan, t = self.p, position["legs"][0], position["exit_plan"], c["t"]
        o = option.get(t)
        q = self._quote(leg["key"])
        half = max(0.0, (q["ask"] - q["bid"]) / 2) if q["bid"] and q["ask"] else 0.0
        before = [x for x in option if x <= t]
        close = o["c"] if o else option[max(before)]["c"] if before else None
        opens = o["o"] if o else close
        low, high = (o["l"], o["h"]) if o else (None, None)

        def sell(reason: str, px: Optional[float], stamp: str) -> None:
            if px is None:                                                 # no option candle: sold at the first live price
                plan["exit_due"] = reason
                self.log(moment, "feed", f"The {reason} was reached at {t} while no ticks came: selling at the first live price")
                return
            if reason == "daily_loss":
                self._halt(moment, "Daily loss limit reached")
            self._exit(moment, position, reason, price=round(max(px - half, 0.05), 2), stamp=f"{day}T{t}:{stamp}")
            if reason == "daily_loss":
                for other in self.state["open"]:
                    other["exit_plan"]["exit_due"] = "daily_loss"          # the day is over for the others too: sold at the first live price

        if t >= p["square_off"]:
            return sell("square_off", opens, "00")
        if plan.get("deadline") and f"{day}T{t}:00" >= plan["deadline"]:
            return sell("time", opens, "00")
        others = sum((x["legs"][0]["last"] - x["legs"][0]["entry"]) * x["legs"][0]["qty"] for x in self.state["open"] if x is not position)
        floors = [(leg["entry"] - (p["daily_loss"] + self.state["realized_today"] + others) / leg["qty"], "daily_loss")]
        floors += [(plan[k], r) for k, r in (("loss_cap_price", "loss_cap"), ("premium_stop", "premium_stop")) if plan.get(k)]
        floor, why = max(floors)
        floored = low is not None and low <= floor
        if plan["mode"] == "premium":
            if low is not None and low <= plan["stop"]:
                return sell("stop", min(plan["stop"], opens), "59")
            if floored:
                return sell(why, min(floor, opens), "59")
            if plan.get("ladder_lock") is not None and t > plan.get("ladder_min", "") and low is not None and low - half <= plan["ladder_lock"]:
                return sell("ladder_lock", min(plan["ladder_lock"] + half, opens), "59")
            if plan.get("target") is not None and high is not None and high >= plan["target"]:
                return sell("target", max(plan["target"], opens), "59")
            self._ladder_candle(position, t, high, half)
            return
        d, moved = plan["dir"], plan.get("trail_min") or ""
        far, near = (c["h"], c["l"]) if d > 0 else (c["l"], c["h"])
        stop = plan["stop_before"] if t < moved and "stop_before" in plan else plan["stop_ref"]
        if t != moved and (near - stop) * d <= 0:
            return sell(why, min(floor, opens), "59") if floored and close is not None and floor >= close else sell("stop", close, "59")
        armed = plan.get("lock_min") or ""
        if plan.get("locked") and t > armed and low is not None and low - half <= plan["lock_price"]:
            return sell("profit_lock", min(plan["lock_price"] + half, opens), "59")
        if floored:
            return sell(why, min(floor, opens), "59")
        if plan.get("profit_price") and high is not None and high - half >= plan["profit_price"]:
            return sell("profit_book", max(plan["profit_price"] + half, opens), "59")
        if plan.get("ladder_lock") is not None and t > plan.get("ladder_min", "") and low is not None and low - half <= plan["ladder_lock"]:
            return sell("ladder_lock", min(plan["ladder_lock"] + half, opens), "59")
        if plan.get("target_ref") is not None and (far - plan["target_ref"]) * d >= 0:
            return sell("target", close, "59")
        self._ladder_candle(position, t, high, half)
        if plan["trail_at"] and not plan["trailed"] and (far - plan["entry_ref"]) * d >= plan["trail_at"]:
            plan.update(stop_before=plan["stop_ref"], stop_ref=plan["entry_ref"], trailed=True, trail_min=t)
            self.log(moment, "trail", f"{position['side']}: stop moved to entry {plan['entry_ref']:.2f} (reached at {t}, while no ticks came)")
        if plan.get("lock_arm_price") and not plan.get("locked") and high is not None and high - half >= plan["lock_arm_price"]:
            plan.update(locked=True, lock_min=t)
            self.log(moment, "lock", f"{position['side']}: profit reached ₹{p['profit_lock_at']:g} at {t}, while no ticks came")

    def _ladder_candle(self, position: dict, t: str, high: Optional[float], half: float) -> None:
        """A feed gap: steps whose reach the option's candle high touched raise the lock from that minute."""
        plan = position["exit_plan"]
        if not plan.get("ladder") or high is None:
            return
        for arm, lock, reach, _ in plan["ladder"]:
            if high - half >= arm and (plan["ladder_lock"] is None or lock > plan["ladder_lock"]):
                plan["ladder_lock"], plan["ladder_min"] = lock, t

    def unrealized(self) -> float:
        return float(sum((l["last"] - l["entry"]) * l["qty"] for p in self.state["open"] for l in p["legs"] if "exit" not in l))

    def halt(self, moment: datetime, reason: str = "Kill switch") -> None:
        """Kill switch: close any open position at the bid and take no more entries today."""
        for position in list(self.state["open"]):
            self._exit(moment, position, "kill_switch")
        if self.a:
            self.a["halted"], self.a["machine"] = reason, "HALTED"
        self.log(moment, "halt", f"{reason}: positions closed, no more entries today")

    def stop(self, moment: datetime) -> None:
        for position in list(self.state["open"]):
            self._exit(moment, position, "session_stopped")
        self.log(moment, "stopped", "Algo test stopped")

    def square_off_leg(self, moment: datetime, position: dict, number: int, price: Optional[float]) -> float:
        """An algo position is one bought option: closing its leg closes the position at the bid; the test keeps running."""
        self._exit(moment, position, "manual_square_off")
        self.log(moment, "square_off", "Squared off by hand; the test keeps running for its next trade")
        return position["legs"][number]["exit"]

    def square_off(self, moment: datetime) -> bool:
        """Sell the open position at the bid now. Unlike the kill switch, the test keeps running and can take its next trade."""
        if not self.state["open"]:
            return False
        for position in list(self.state["open"]):
            self._exit(moment, position, "manual_square_off")
        self.log(moment, "square_off", "Squared off by hand; the test keeps running for its next trade")
        return True

    def update_params(self, changes: Dict[str, Any], moment: datetime) -> Dict[str, Any]:
        """Change exit and risk settings of a running test. An open position's rupee exits are re-priced at once."""
        unknown = set(changes) - EDITABLE
        if unknown:
            raise SpecError(f"These settings cannot be changed while the test runs: {', '.join(sorted(unknown))}")
        new = validate(self.algo, {**self.p, **changes}, self.segment)
        before = {k: self.p.get(k) for k in changes}
        self.p.clear()
        self.p.update(new)                                   # the plan holds this same dict, so the saved plan changes too
        for position in self.state["open"]:
            plan, leg = position["exit_plan"], position["legs"][0]
            if plan.get("mode") == "underlying":
                cap = loss_cap_points(leg["entry"], leg["qty"], self.p) if self.p.get("loss_cap") else None
                plan["loss_cap_price"] = round(leg["entry"] - cap, 2) if cap else None
                book = profit_points(leg["entry"], leg["qty"], self.p.get("profit_book") or 0.0, self.p)
                plan["profit_price"] = round(leg["entry"] + book, 2) if book else None
                plan["lock_arm_price"], plan["lock_price"] = profit_lock_prices(leg["entry"], leg["qty"], self.p)
                plan["locked"] = bool(plan.get("locked") and plan["lock_arm_price"])
        changed = ", ".join(f"{k} {before[k]} → {self.p[k]}" for k in changes if before[k] != self.p[k])
        if changed:
            self.log(moment, "settings", f"Settings changed: {changed}")
        if "max_losses" in changes and self.a.get("halted", "").endswith("losing trades today") and (not self.p["max_losses"] or self._losses_today(moment) < self.p["max_losses"]):
            self.a["halted"], self.a["machine"] = "", "IDLE"         # a higher limit of losing trades lets the day trade again
        if "max_trades" in changes and self.a.get("halted", "").endswith("trades done today") and self.a.get("trades", 0) < self.p["max_trades"]:
            self.a["halted"], self.a["machine"] = "", "IDLE"
        if "daily_loss" in changes and self.a.get("halted", "").startswith("Daily loss") and self._day_pnl() > -self.p["daily_loss"]:
            self.a["halted"], self.a["machine"] = "", "IDLE"         # a higher limit lets a halted day trade again
        self.dirty = True
        return dict(self.p)

    # ------------------------------------------------------------------------------------------------------ page
    def live_chain(self, moment: datetime) -> Optional[Dict[str, Any]]:
        """The option chain the algo watches, with the latest bid, ask, LTP and OI of every strike, and each strike marked
        by the scalper's filters (green passes, red fails) or the ORB's chosen in-the-money strikes."""
        a, p, info = self.a, self.p, self.info
        if info is None or not a:
            return None
        spot = a.get("spot") or a.get("ref")
        if spot is None:
            return {"rows": [], "atm": None, "spot": None, "expiry": info["expiry"], "note": "Waiting for the first price of the underlying"}
        atm = self._atm(spot)
        each = int(p.get("strikes_each_side") or p.get("chain_strikes") or 10)
        scale = info["units"] if p.get("volume_in_quantity", True) else 1.0
        cash = min(p["capital"], p["capital"] + self.state["realized_today"])
        forward = self._forward(atm, spot)
        years = years_to(self.segment, info["expiry"], moment)
        rows, pending = [], []
        itm = {"CE": None, "PE": None}
        if self.algo != "scalper":
            strikes = info["strikes"]
            at = strikes.index(atm)
            for side, step in (("CE", -1), ("PE", 1)):
                k = at + step * int(p["itm_strikes"])
                itm[side] = strikes[k] if 0 <= k < len(strikes) else None
        for strike in self._window(atm, each):
            item = {"strike": strike, "atm": strike == atm}
            for kind in ("CE", "PE"):
                row = info["chain"][strike].get(kind)
                if row is None:
                    continue
                q = self._quote(row["key"])
                start = a["oi_open"].get(row["key"])
                cell = {"bid": q["bid"], "ask": q["ask"], "ltp": q["ltp"], "oi": _r(q["oi"] / scale, 0) if q["oi"] is not None else None,
                        "oi_change": _r((q["oi"] - start) / scale, 0) if q["oi"] is not None and start is not None else None,
                        "volume": _r(q["volume"] / scale, 0) if q["volume"] is not None else None, "checks": {}}
                bid, ask = q["bid"], q["ask"]
                if self.algo == "scalper":
                    checks = cell["checks"]
                    checks["quote"] = bool(bid and ask and ask > bid)
                    if checks["quote"]:
                        lots = int(cash // (ask * row["units"]))
                        checks["spread"] = ask - bid <= p["max_spread"] + 1e-9
                        checks["lots"] = lots >= 1
                        vol, oi = cell["volume"], cell["oi"]
                        checks["volume"] = None if not p["min_volume"] or vol is None else vol >= p["min_volume"]
                        checks["oi"] = None if not p["min_oi"] or oi is None else oi >= p["min_oi"]
                        checks["delta"] = False
                        pending.append((cell, strike, kind, (bid + ask) / 2))
                        cell["lots"] = lots
                else:
                    cell["itm_pick"] = itm[kind] == strike
                    if bid and ask and ask > bid:
                        cell["spread_ok"] = 100.0 * (ask - bid) / ask <= p["max_spread_pct"]
                item[kind] = cell
            rows.append(item)
        if pending and forward > 0 and years > 0:
            # every delta in one vectorised implied-volatility solve, so the chain can be redrawn on each tick
            mids = np.array([m for _, _, _, m in pending])
            strikes_ = np.array([k for _, k, _, _ in pending])
            calls = np.array([kind == "CE" for _, _, kind, _ in pending])
            vols = black76.implied_vol(mids, forward, strikes_, years, calls)
            deltas = np.abs(black76.delta(forward, strikes_, years, vols, calls))
            for (cell, _, _, _), value in zip(pending, deltas):
                if np.isfinite(value):
                    cell["delta"] = round(float(value), 3)
                    cell["checks"]["delta"] = bool(p["delta_min"] <= value <= p["delta_max"])
        for item in rows:
            for kind in ("CE", "PE"):
                cell = item.get(kind)
                if cell is not None and self.algo == "scalper":
                    cell["ok"] = all(v is not False for v in cell["checks"].values())
        return {"rows": rows, "atm": atm, "spot": _r(spot), "expiry": info["expiry"], "each": each, "note": "", "forward": _r(forward),
                "filters": (f"Spread ≤ ₹{p['max_spread']:g}, delta {p['delta_min']:g}-{p['delta_max']:g}, volume ≥ {p['min_volume']:,.0f}, OI ≥ {p['min_oi']:,.0f}, "
                            f"₹{cash:,.0f} buys a lot" if self.algo == "scalper" else
                            f"{int(p['itm_strikes'])} strike(s) in the money, spread ≤ {p['max_spread_pct']:g}% of premium")}


def settings_rows(algo: str, p: Dict[str, Any]) -> List[List[str]]:
    """Every setting of the model as [group, label, value] for the page, in the order of the settings form."""
    out = []
    for group, key, label, kind, default, _ in ALGOS[algo]["params"]:
        v = p.get(key, default)
        if kind == "bool":
            text = "Yes" if v else "No"
        elif v is None or v == "" or v == []:
            text = "–"
        elif kind == "ladder":
            text = ", ".join(f"{r:g}:{k:g}" for r, k in v)
        elif isinstance(v, list):
            text = ", ".join(str(x) for x in v)
        elif isinstance(v, float):
            text = f"{v:g}"
        else:
            text = str(v)
        out.append([group, label, text])
    return out


def view(plan: dict, state: Dict[str, Any]) -> Dict[str, Any]:
    """What the page shows about an algo test: its state machine, today's counts and limits, the indicators, the opening
    range and the last scan of the option chain."""
    a, p = state.get("algo") or {}, plan["params"]
    out = {"algo": plan["algo"], "label": ALGOS[plan["algo"]]["label"], "underlying": plan["underlying"], "segment": plan["segment"],
           "machine": a.get("machine", "IDLE"), "halted": a.get("halted", ""), "trades": a.get("trades", 0), "max_trades": p["max_trades"],
           "daily_loss": p["daily_loss"], "realized_today": round(state.get("realized_today", 0.0), 2), "expiry": a.get("expiry", ""), "dte": a.get("dte"),
           "ref": a.get("ref"), "spot": a.get("spot"), "cooldown_until": a.get("cooldown_until"), "ind": a.get("ind", {}), "signal": a.get("signal"),
           "scan": a.get("scan"), "candles": len(a.get("candles", [])), "keys": a.get("keys", {}), "backfill": a.get("backfill"),
           "params": {k: p.get(k) for k in ("entry_start", "entry_end", "square_off", "capital", "profit_book", "profit_lock_at", "profit_lock_keep", "loss_cap", "daily_loss", "max_trades", "max_open", "max_losses")},
           "settings": settings_rows(plan["algo"], p)}
    if plan["algo"] == "scalper":
        per = p.get("trade_risk") or p["daily_loss"] / p["max_trades"]
        out["next_risk"] = round(min(per, p["daily_loss"] + state.get("realized_today", 0.0)), 2)
    orb = a.get("orb")
    if orb:
        out["orb"] = {k: orb.get(k) for k in ("start", "end", "high", "low", "width", "width_pct", "ready", "valid", "why", "false_breaks")}
        out["orb"]["sides"] = {side: {k: s.get(k) for k in ("phase", "level", "break_at", "pivot", "trigger", "checks", "weak")} for side, s in orb["sides"].items()}
    mo = a.get("mother")
    if mo:
        rss = plan["algo"] == "rss"
        out["mother"] = {"setups": mo["setups"][-12:], "rules": rss_rules_text(p) if rss else mother_rules_text(p), "kind": plan["algo"],
                         "bars": mo.get("bars", 0), "last_bar": mo.get("last"), "average": mo.get("average"), "history": mo["prior"] is not None}
    return out


def rss_rules_text(p: Dict[str, Any]) -> str:
    """The trade rules of an RSS inside candle zone test in one line."""
    edges = "body" if p["body_only"] else "high and low"
    parts = [f"{int(p['candle_min'])}-minute candles", f"box: {int(p['min_inside'])}+ inside candles by {edges}",
             f"breakout {edges} closes out within {int(p['wait_candles'])} candles of the box, else the mother is left"]
    if p["min_break_pct"]:
        parts.append(f"breakout candle ≥ {p['min_break_pct']:g}% of price")
    if p["min_break_atr"]:
        parts.append(f"breakout candle ≥ {p['min_break_atr']:g}× average")
    parts.append("stop at the other side of the box")
    if p["trail_breakeven_r"]:
        parts.append(f"stop moved to entry at 1:{p['trail_breakeven_r']:g}")
    parts.append(("no fixed target" if p.get("target_off") else f"target 1:{p['target_r']:g}") + (f" or EMA {int(p['ema_exit'])} exit" if p["ema_exit"] else ""))
    parts += ladder_text(p)
    if int(p.get("max_open") or 1) > 1:
        parts.append(f"up to {int(p['max_open'])} positions at once if capital covers them")
    return ", ".join(parts)


def mother_rules_text(p: Dict[str, Any]) -> str:
    """The trade rules of a mother candle test in one line."""
    by = int(p["break_by"])
    parts = [f"{int(p['candle_min'])}-minute candles", "breakout on candle 3" if by == 3 else f"breakout on candle 3 to {by}"]
    if p["min_break_pct"]:
        parts.append(f"breakout candle ≥ {p['min_break_pct']:g}% of price")
    if p["min_break_atr"]:
        parts.append(f"breakout candle ≥ {p['min_break_atr']:g}× average")
    if p.get("min_close_pct"):
        parts.append(f"close ≥ {p['min_close_pct']:g}% beyond the mother")
    if p["same_colour"]:
        parts.append("mother candle in the trade's colour")
    parts.append("stop at the middle of the breakout candle" if p["stop_basis"] == "half" else "stop at the other end of the breakout candle")
    if p["trail_breakeven_r"]:
        parts.append(f"stop moved to entry at 1:{p['trail_breakeven_r']:g}")
    parts.append(("no fixed target" if p.get("target_off") else f"target 1:{p['target_r']:g}") + (f" or EMA {int(p['ema_exit'])} exit" if p["ema_exit"] else ""))
    parts += ladder_text(p)
    if int(p.get("max_open") or 1) > 1:
        parts.append(f"up to {int(p['max_open'])} positions at once if capital covers them")
    return ", ".join(parts)


def live_shape(state: Dict[str, Any]) -> str:
    """Changes when the page must redraw beyond prices: a new signal or scan, a new state, a breakout phase, a halt."""
    a = state.get("algo") or {}
    orb = a.get("orb") or {}
    phases = ",".join(f"{k}:{s.get('phase')}" for k, s in (orb.get("sides") or {}).items())
    return f"{a.get('machine')}|{(a.get('scan') or {}).get('time')}|{(a.get('signal') or {}).get('time')}|{a.get('halted')}|{orb.get('ready')}|{phases}|{len(orb.get('false_breaks') or [])}" \
        + (("|" + ",".join(f"{s['t']}:{s['status']}" for s in a["mother"]["setups"][-12:]) + f"|{a['mother']['last_bar']}") if a.get("mother") else "")


def live_status(plan: dict, state: Dict[str, Any]) -> Dict[str, Any]:
    """The values of an algo test that change with every tick, pushed to its page."""
    a, p = state.get("algo") or {}, plan["params"]
    out = {"machine": a.get("machine", "IDLE"), "ref": a.get("ref"), "spot": a.get("spot"), "trades": a.get("trades", 0),
           "realized_today": round(state.get("realized_today", 0.0), 2), "ind": a.get("ind", {}), "halted": a.get("halted", ""),
           "forming": a.get("forming"), "last_tick": state.get("last_tick")}
    for position in state.get("open", []):
        plan_ = position.get("exit_plan") or {}
        out["exit_plan"] = {k: plan_.get(k) for k in ("mode", "stop", "target", "deadline", "stop_ref", "target_ref", "premium_stop", "trailed", "profit_price", "loss_cap_price", "lock_price", "locked", "ladder", "ladder_lock")}
    return out


def margin_status(plan: dict, state: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Bought options block their premium."""
    used = sum(l["entry"] * l["qty"] for p in state["open"] for l in p["legs"] if "exit" not in l)
    capital = plan["params"]["capital"]
    return {"margin_allocated": float(capital), "margin_used": round(used, 2), "margin_utilisation": round(100.0 * used / capital, 2) if capital else None,
            "margin_basis": "estimated"}
