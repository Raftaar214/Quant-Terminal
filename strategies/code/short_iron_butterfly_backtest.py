#!/usr/bin/env python3
"""
Short Iron Butterfly — backtest-ready strategy (NIFTY options)

Strategy (matches the Sensibull screen):
    NIFTY spot (top-left price)  ->  ATM = spot rounded to nearest strike step (50)
    B  ATM - width  PE      (hedge, "Hedge 200")
    S  ATM          PE
    S  ATM          CE
    B  ATM + width  CE      (hedge)
    Example: spot 25418.05 -> ATM 25400 -> B 25200 PE / S 25400 PE / S 25400 CE / B 25600 CE
    Net credit 162.65 pts x lot 65 = 10,572 ; max loss = (200 - 162.65) x 65 = 2,428

Execution order for live/paper: BUY hedges first, then SELL the ATM legs (lower margin).

Data the backtest needs (1-min or 5-min candles are fine):
    opts : DataFrame [ts, expiry, strike, opt, close]     opt in {"CE","PE"}
    spot : DataFrame [ts, spot]                            NIFTY index price

Usage:
    python short_iron_butterfly_backtest.py --selftest
    python short_iron_butterfly_backtest.py --demo                    # synthetic data, logic check only
    python short_iron_butterfly_backtest.py --opts opts.parquet --spot spot.parquet
        [--width 200 --entry-dte 6 --entry-time 09:20 --exit-time 15:20
         --target-pct 0.5 --sl-pct 1.0 --slippage 0.5 --lots 1]

Requires: numpy, pandas, scipy (demo only), pyarrow (only if you load parquet)
"""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd


# =========================================================================== #
# 1. Config
# =========================================================================== #
@dataclass
class Config:
    underlying: str = "NIFTY"
    strike_step: int = 50           # NIFTY strikes are 50 apart
    wing_width: int = 200           # "Hedge 200" in the screenshot
    lots: int = 1
    lot_size: int = 65              # 162.65 x 65 = 10,572 (premium on screen)

    entry_dte: int = 6              # calendar days before expiry (screenshot: 17 Nov -> 23 Nov)
    entry_time: str = "09:20"       # first candle at/after this time on the entry day
    exit_time: str = "15:20"        # on expiry day

    target_pct: float | None = None  # exit when profit >= pct x net credit (e.g. 0.5), None = off
    sl_pct: float | None = None      # exit when loss   >= pct x net credit (e.g. 1.0), None = off

    slippage: float = 0.0           # points per leg per side
    brokerage_per_order: float = 20.0  # Rs per order (each leg entry/exit = 1 order)
    settle_intrinsic: bool = True   # at the expiry-day exit, settle at intrinsic value (cash settled)


# =========================================================================== #
# 2. Legs / pricing helpers
# =========================================================================== #
@dataclass
class Leg:
    side: str            # "B" or "S"
    strike: int
    opt: str             # "CE" / "PE"
    lots: int = 1
    price: float = float("nan")   # entry price (fill)

    @property
    def sign(self) -> int:
        return 1 if self.side == "B" else -1

    @property
    def key(self) -> tuple[int, str]:
        return (self.strike, self.opt)


def round_to_step(x: float, step: int) -> int:
    return int(math.floor(x / step + 0.5)) * step


def build_legs(cfg: Config, spot: float) -> list[Leg]:
    """Spot -> ATM -> the 4 legs, in the same order as the Strategy Builder rows."""
    atm = round_to_step(spot, cfg.strike_step)
    w = cfg.wing_width
    return [
        Leg("B", atm - w, "PE", cfg.lots),
        Leg("S", atm,     "PE", cfg.lots),
        Leg("S", atm,     "CE", cfg.lots),
        Leg("B", atm + w, "CE", cfg.lots),
    ]


def execution_order(legs: list[Leg]) -> list[Leg]:
    """Buys first (hedges), then sells."""
    return sorted(legs, key=lambda l: 0 if l.side == "B" else 1)


def payoff_expiry(legs: list[Leg], S, lot_size: int):
    S = np.asarray(S, dtype=float)
    out = np.zeros_like(S)
    for l in legs:
        intr = np.maximum(S - l.strike, 0) if l.opt == "CE" else np.maximum(l.strike - S, 0)
        out += l.sign * l.lots * (intr - l.price)
    return out * lot_size


def strategy_metrics(legs: list[Leg], lot_size: int) -> dict:
    """Credit, max profit/loss and breakevens — brute force over a price grid."""
    credit_pts = sum(-l.sign * l.lots * l.price for l in legs)
    ks = [l.strike for l in legs]
    S = np.unique(np.concatenate([np.linspace(min(ks) * 0.8, max(ks) * 1.2, 200001), ks]))
    pnl = payoff_expiry(legs, S, lot_size)
    idx = np.where(np.sign(pnl[:-1]) * np.sign(pnl[1:]) < 0)[0]
    be = [S[i] - pnl[i] * (S[i + 1] - S[i]) / (pnl[i + 1] - pnl[i]) for i in idx]
    return {
        "credit_pts": credit_pts,
        "premium": credit_pts * lot_size,
        "max_profit": float(pnl.max()),
        "max_loss": float(pnl.min()),
        "breakevens": be,
    }


# =========================================================================== #
# 3. Backtest
# =========================================================================== #
def _prep(opts: pd.DataFrame, spot: pd.DataFrame):
    o = opts.copy()
    o["ts"] = pd.to_datetime(o["ts"])
    o["expiry"] = pd.to_datetime(o["expiry"]).dt.normalize()
    o["strike"] = o["strike"].astype(int)
    o = o.drop_duplicates(["ts", "expiry", "strike", "opt"], keep="last")
    s = spot.copy()
    s["ts"] = pd.to_datetime(s["ts"])
    s = s.drop_duplicates("ts", keep="last").set_index("ts")["spot"].sort_index()
    return o, s


def run_backtest(cfg: Config, opts: pd.DataFrame, spot: pd.DataFrame):
    o, spot_s = _prep(opts, spot)
    entry_td = pd.Timedelta(hours=int(cfg.entry_time[:2]), minutes=int(cfg.entry_time[3:]))
    exit_td = pd.Timedelta(hours=int(cfg.exit_time[:2]), minutes=int(cfg.exit_time[3:]))

    trades, skipped = [], []

    for expiry, g in o.groupby("expiry"):
        P = g.pivot(index="ts", columns=["strike", "opt"], values="close").sort_index().ffill()
        days = sorted(P.index.normalize().unique())
        entry_day_target = expiry - pd.Timedelta(days=cfg.entry_dte)
        cand = [d for d in days if entry_day_target <= d <= expiry]
        if not cand:
            skipped.append((expiry, "no trading day on/after entry date"))
            continue
        day = cand[0]
        in_day = P.index[(P.index >= day + entry_td) & (P.index < day + pd.Timedelta(days=1))]
        if len(in_day) == 0:
            skipped.append((expiry, "no candle at/after entry time"))
            continue
        entry_ts = in_day[0]

        spot_at = spot_s.reindex(P.index, method="ffill")
        spot_entry = float(spot_at.loc[entry_ts])
        legs = build_legs(cfg, spot_entry)
        if any(l.key not in P.columns for l in legs):
            skipped.append((expiry, "strikes missing in data"))
            continue
        entry_px = np.array([P.loc[entry_ts, l.key] for l in legs], dtype=float)
        if np.isnan(entry_px).any():
            skipped.append((expiry, "NaN price at entry"))
            continue

        signs = np.array([l.sign * l.lots for l in legs], dtype=float)
        slip = cfg.slippage
        entry_fill = entry_px + np.array([l.sign for l in legs]) * slip   # buy pays more, sell gets less
        for l, p in zip(legs, entry_fill):
            l.price = float(p)

        credit_pts = float(-(signs * entry_fill).sum() / 1.0)            # lots already in signs
        credit_amt = credit_pts * cfg.lot_size
        width_amt = cfg.wing_width * cfg.lots * cfg.lot_size
        max_profit, max_loss = credit_amt, credit_amt - width_amt          # max_loss is negative

        # ---- walk forward ------------------------------------------------- #
        exit_moment = expiry + exit_td
        ts_idx = P.index[(P.index >= entry_ts) & (P.index <= exit_moment)]
        prices = P.loc[ts_idx, [l.key for l in legs]].to_numpy(dtype=float)
        pnl = ((prices - entry_fill) * signs).sum(axis=1) * cfg.lot_size

        hit = None
        if cfg.target_pct is not None:
            w = np.where(pnl[1:] >= cfg.target_pct * credit_amt)[0]
            if len(w):
                hit = (w[0] + 1, "TARGET")
        if cfg.sl_pct is not None:
            w = np.where(pnl[1:] <= -cfg.sl_pct * credit_amt)[0]
            if len(w) and (hit is None or w[0] + 1 < hit[0]):
                hit = (w[0] + 1, "STOPLOSS")
        if hit is None:
            hit = (len(ts_idx) - 1, "TIME")
        i, reason = hit
        exit_ts = ts_idx[i]

        # ---- exit fills --------------------------------------------------- #
        on_expiry_day = exit_ts.normalize() == expiry
        if reason == "TIME" and on_expiry_day and cfg.settle_intrinsic:
            S_x = float(spot_at.loc[exit_ts])
            exit_fill = np.array(
                [max(S_x - l.strike, 0) if l.opt == "CE" else max(l.strike - S_x, 0) for l in legs],
                dtype=float,
            )
            n_exit_orders = 0                                             # cash settled, no exit order
            reason = "EXPIRY"
        else:
            exit_fill = prices[i] - np.array([l.sign for l in legs]) * slip  # sell longs lower, buy shorts higher
            n_exit_orders = len(legs)

        gross = float(((exit_fill - entry_fill) * signs).sum() * cfg.lot_size)
        costs = cfg.brokerage_per_order * (len(legs) + n_exit_orders)

        trades.append(
            {
                "expiry": expiry.date(),
                "entry_ts": entry_ts,
                "exit_ts": exit_ts,
                "spot_entry": spot_entry,
                "atm": round_to_step(spot_entry, cfg.strike_step),
                "legs": " | ".join(f"{l.side} {l.strike}{l.opt}" for l in legs),
                "credit_pts": credit_pts,
                "credit_amt": credit_amt,
                "max_profit": max_profit,
                "max_loss": max_loss,
                "exit_reason": reason,
                "gross_pnl": gross,
                "costs": costs,
                "net_pnl": gross - costs,
                "mfe": float(pnl[: i + 1].max()),
                "mae": float(pnl[: i + 1].min()),
            }
        )

    return pd.DataFrame(trades), skipped


def summarize(tr: pd.DataFrame) -> dict:
    if tr.empty:
        return {"trades": 0}
    net = tr["net_pnl"]
    eq = net.cumsum()
    wins, losses = net[net > 0], net[net <= 0]
    return {
        "trades": len(tr),
        "total_net_pnl": round(float(net.sum()), 2),
        "win_rate_%": round(100 * len(wins) / len(tr), 1),
        "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
        "profit_factor": round(float(wins.sum() / abs(losses.sum())), 2) if losses.sum() != 0 else float("inf"),
        "max_drawdown": round(float((eq - eq.cummax()).min()), 2),
        "worst_trade": round(float(net.min()), 2),
        "best_trade": round(float(net.max()), 2),
    }


# =========================================================================== #
# 4. Self-test (checks the logic against the Sensibull screenshot)
# =========================================================================== #
def selftest():
    cfg = Config()
    legs = build_legs(cfg, 25418.05)
    assert [(l.side, l.strike, l.opt) for l in legs] == [
        ("B", 25200, "PE"), ("S", 25400, "PE"), ("S", 25400, "CE"), ("B", 25600, "CE"),
    ], "leg construction differs from screenshot"
    assert [l.side for l in execution_order(legs)] == ["B", "B", "S", "S"], "buys must execute first"

    for l, p in zip(legs, [92.80, 170.05, 197.45, 112.05]):
        l.price = p
    m = strategy_metrics(legs, cfg.lot_size)

    assert abs(m["credit_pts"] - 162.65) < 1e-9, m
    assert round(m["premium"]) == 10572, m
    assert round(m["max_profit"]) == 10572, m
    assert round(m["max_loss"]) == -2428, m
    # closed-form check: breakevens of an iron fly are ATM +/- credit
    assert abs(m["breakevens"][0] - (25400 - 162.65)) < 0.05, m
    assert abs(m["breakevens"][1] - (25400 + 162.65)) < 0.05, m
    assert abs(m["max_loss"] / m["max_profit"]) - 0.23 < 0.005       # risk/reward 0.23
    # rounding edge cases
    assert round_to_step(25424.9, 50) == 25400 and round_to_step(25425.0, 50) == 25450
    print("SELFTEST OK")
    print(f"  legs        : {' | '.join(f'{l.side} {l.strike}{l.opt}' for l in legs)}")
    print(f"  net credit  : {m['credit_pts']:.2f} pts = {m['premium']:,.0f}")
    print(f"  max profit  : {m['max_profit']:+,.0f}   max loss: {m['max_loss']:+,.0f}")
    print(f"  breakevens  : {m['breakevens'][0]:,.2f}  /  {m['breakevens'][1]:,.2f}")


# =========================================================================== #
# 5. Synthetic demo data (only to prove the code runs; results are meaningless)
# =========================================================================== #
def make_demo_data(seed: int = 7, spot0: float = 25418.05, iv: float = 0.14, r: float = 0.065, bar_min: int = 5):
    from scipy.stats import norm

    rng = np.random.default_rng(seed)
    expiries = pd.to_datetime(["2026-10-19", "2026-10-26", "2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"])
    days = pd.bdate_range("2026-10-12", "2026-11-23")
    intraday = pd.timedelta_range("09:15:00", "15:25:00", freq=f"{bar_min}min")
    ts_all = pd.DatetimeIndex([d + t for d in days for t in intraday])

    dt = bar_min / (375 * 252)
    rets = rng.normal(-0.5 * iv**2 * dt, iv * math.sqrt(dt), len(ts_all))
    S_all = spot0 * np.exp(np.cumsum(rets))
    spot = pd.DataFrame({"ts": ts_all, "spot": S_all})

    strikes = np.arange(round_to_step(spot0, 50) - 2500, round_to_step(spot0, 50) + 2501, 50)
    frames = []
    for E in expiries:
        m = (ts_all >= E - pd.Timedelta(days=7)) & (ts_all <= E + pd.Timedelta(hours=15, minutes=30))
        ts, S = ts_all[m], S_all[m]
        T = np.maximum(np.asarray((E + pd.Timedelta(hours=15, minutes=30) - ts).total_seconds()) / (365 * 86400), 1e-9)
        Sg, Kg, Tg = S[:, None], strikes[None, :], T[:, None]
        d1 = (np.log(Sg / Kg) + (r + 0.5 * iv**2) * Tg) / (iv * np.sqrt(Tg))
        d2 = d1 - iv * np.sqrt(Tg)
        ce = Sg * norm.cdf(d1) - Kg * np.exp(-r * Tg) * norm.cdf(d2)
        pe = Kg * np.exp(-r * Tg) * norm.cdf(-d2) - Sg * norm.cdf(-d1)
        for arr, name in ((ce, "CE"), (pe, "PE")):
            px = np.maximum(np.round(arr / 0.05) * 0.05, 0.05)
            frames.append(
                pd.DataFrame(
                    {
                        "ts": np.repeat(ts, len(strikes)),
                        "expiry": E,
                        "strike": np.tile(strikes, len(ts)),
                        "opt": name,
                        "close": px.ravel(),
                    }
                )
            )
    return pd.concat(frames, ignore_index=True), spot


def validate_trades(cfg: Config, tr: pd.DataFrame):
    """Sanity bounds that must hold for any correct short iron butterfly run."""
    tol = cfg.slippage * 8 * cfg.lot_size * cfg.lots + 1.0
    for _, t in tr.iterrows():
        assert t["atm"] == round_to_step(t["spot_entry"], cfg.strike_step), "ATM not nearest strike to spot"
        assert t["max_profit"] > 0 and t["max_loss"] < 0, "credit must be positive and below wing width"
        assert t["gross_pnl"] <= t["max_profit"] + tol, f"gross pnl above max profit: {t.to_dict()}"
        assert t["gross_pnl"] >= t["max_loss"] - tol, f"gross pnl below max loss: {t.to_dict()}"
        assert t["exit_ts"] >= t["entry_ts"], "exit before entry"
    print("  validation OK: ATM = nearest strike, P&L within [max loss, max profit] for every trade")


# =========================================================================== #
def load(path: str) -> pd.DataFrame:
    return pd.read_parquet(path) if path.endswith(".parquet") else pd.read_csv(path)


def main():
    ap = argparse.ArgumentParser(description="Short iron butterfly backtest")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--demo", action="store_true", help="run on synthetic data (logic check only)")
    ap.add_argument("--opts"); ap.add_argument("--spot")
    ap.add_argument("--width", type=int); ap.add_argument("--lots", type=int)
    ap.add_argument("--entry-dte", type=int); ap.add_argument("--entry-time"); ap.add_argument("--exit-time")
    ap.add_argument("--target-pct", type=float); ap.add_argument("--sl-pct", type=float)
    ap.add_argument("--slippage", type=float)
    ap.add_argument("--out", default="sib_trades.csv")
    a = ap.parse_args()

    if a.selftest:
        selftest()
        return

    cfg = Config()
    for arg, field_ in [("width", "wing_width"), ("lots", "lots"), ("entry_dte", "entry_dte"),
                        ("entry_time", "entry_time"), ("exit_time", "exit_time"),
                        ("target_pct", "target_pct"), ("sl_pct", "sl_pct"), ("slippage", "slippage")]:
        if getattr(a, arg) is not None:
            setattr(cfg, field_, getattr(a, arg))

    if a.demo:
        opts, spot = make_demo_data()
        print("Running on SYNTHETIC data — results are not meaningful, this only checks the logic.")
    elif a.opts and a.spot:
        opts, spot = load(a.opts), load(a.spot)
    else:
        ap.error("give --demo, --selftest, or both --opts and --spot")

    trades, skipped = run_backtest(cfg, opts, spot)
    if trades.empty:
        print("No trades. Skipped:", skipped)
        return
    pd.set_option("display.width", 200, "display.max_columns", 20)
    print(trades[["expiry", "entry_ts", "spot_entry", "atm", "credit_pts", "exit_reason", "gross_pnl", "net_pnl"]]
          .to_string(index=False))
    print("\nSummary:")
    for k, v in summarize(trades).items():
        print(f"  {k:<15}{v}")
    if skipped:
        print("\nSkipped expiries:", skipped)
    if a.demo:
        validate_trades(cfg, trades)
    trades.to_csv(a.out, index=False)
    print(f"\nTrades saved -> {a.out}")


if __name__ == "__main__":
    main()
