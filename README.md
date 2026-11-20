# Quant Terminal

Vectorised options backtesting and live tick paper trading on your own computer.

Instruments: NIFTY, SENSEX and MCX Crude Oil, Natural Gas, Gold, Gold Mini, Silver and Silver Mini. Any instrument can be ticked for any strategy on the Backtest and Forward test pages. An instrument the strategy does not list uses the sizing of the strategy's first instrument.

MCX trades 09:00 to 23:30 while the US is on summer time and 09:00 to 23:55 in winter. Lot sizes and strike steps are in `config/instruments.json`. Check them against your broker's current contract specifications.

## Start

Double-click `start.bat`, or run:

```bash
python -m app.main
```

The app opens at this computer's network address, such as `http://192.168.1.20:8010`. The address and access key appear in the app window and on the Settings page.

Other devices on the same network must enter the access key. Windows Firewall may ask you to allow Python the first time. Do not expose this port to the internet, because the app holds broker details and can run code files.

## Add your data

Copy 1-minute candles into `data/options/<SYMBOL>/` and `data/spot/<SYMBOL>/`. ORB on futures also needs `data/futures/<SYMBOL>/`. The accepted formats are in [data/README.md](data/README.md). Without these files a backtest stops with **Data not found**.

## Project layout

| Folder | Contents |
|---|---|
| `app/` | Backtest engine, data checks, paper trading, brokers and web API |
| `web/` | The web app |
| `strategies/json/` | Strategy JSON files: 0DTE v2 v32, v38 and Short Iron Butterfly |
| `strategies/py/` | Strategy Python files |
| `strategies/code/` | Your code strategies, starter files and the command guide |
| `data/` | Your candle files |
| `config/instruments.json` | Lot sizes, strike steps and session times |
| `source_files/` | The original code you supplied |
| `runtime/` | Results, settings, data cache and encrypted broker details |
| `tests/` | Automated checks |

## Backtest parameters

The Backtest page offers four strategy types:

- **Scheduled entries:** time windows, several structures, legs by delta, premium, % of straddle, strikes or points from ATM.
- **Opening range breakout:** range, timeframe, direction, option or future, buffer, signal stop, premium stop, target, trailing stop, reversal and trades a day.
- **Premium trigger:** sell when the ATM straddle rises from its low, with maximum sales and a day stop or target.
- **My code:** your own Python, C, C++ or Java program, with any custom parameters you add.

All types share per-leg, combined, rupee and credit stops, moved stops, delta exits, targets, time exits, daily loss limit, ATM IV filter, entry days, expiry choice, margin rules, slippage and costs.

GIFT Nifty conversion and reversion strategies are not supported because they need GIFT Nifty candles.

## Saving strategies

A backtest runs only from a saved strategy. Save settings under a name, such as `delta 0dte`. If you change the settings and save again, the app creates `delta 0dte v2`, then `delta 0dte v3`, as separate JSON files in `strategies/json/`. Earlier versions are never overwritten.

Backtest costs are read-only on the Backtest page. Change them on the Settings page.

## Code strategies

Open **Code strategies**, then write code or upload a `.py`, `.c`, `.cpp` or `.java` file. Python works straight away. C needs `gcc`, C++ needs `g++`, and Java needs a JDK with `javac` and `java`. The commands are in [strategies/code/README.md](strategies/code/README.md). A file must use these commands. A standalone script that asks for command-line inputs cannot run here. `strategies/code/templates/short_iron_butterfly.py` is a ready example.

Code files run on this computer with your Windows account, so only run code you trust.

## How backtests work

- A signal uses prices up to the close of its minute. The order fills at the open of the next available minute, within the fill wait.
- Per-leg stops trigger inside a bar. A moved stop becomes active on the bar after the decay is confirmed.
- Combined stops, targets, delta exits and the daily loss limit are decided at a bar close and fill at the next open.
- Costs are a percentage of traded value on each side. Legs settled at expiry pay no exit cost.

| Segment | Buy | Sell |
|---|---|---|
| Equity delivery | 0.118800% | 0.103800% |
| Futures | 0.004525% | 0.054685% |
| Options | 0.072130% | 0.192130% |

Option legs use the options rates and ORB futures use the futures rates. No strategy type trades equity delivery yet.

On a day when NIFTY and SENSEX both expire, a portfolio strategy splits size and capital equally between them, which can produce fractional lots.

## Forward testing

Forward tests connect to the Upstox or Angel One live tick feed and apply the backtest rules to each tick. Fills are simulated. The app has no order placement code, so no trade reaches your broker.

- Per-leg and moved stops fill at the tick that reaches them, so a live fill can be worse than the exact stop price used in a backtest.
- Signals, combined stops, targets, delta exits and the daily loss limit are decided when a minute closes, and fill on the first tick of a later minute.
- If ticks stop arriving, the page shows a warning and fills wait for the next tick.
- ORB on futures can be backtested but not forward tested.
- **Manual forward test** starts a ready-made structure without saving a strategy file: short or long straddle, strangle, iron butterfly, butterfly (calls), or delta neutral. Choose the instruments, entry time, days to expiry, exit, lots, capital, distance from ATM or delta, stop loss and target. By default it enters at 09:20 on expiry day and settles at the market close.
- **Strategy builder** trades up to 8 legs as one paper trade, with the broker selected in Settings (Upstox or Angel One). Press **Download instrument file** once; **Refresh instrument file** downloads the latest list and deletes the previous file.
  - **Ready-made:** choose the instrument (segment, any symbol in the file, any expiry), a group (Bullish, Bearish, Neutral, Others) and a strategy such as Short Straddle, Short Iron Butterfly, Short Strangle, Short Iron Condor, spreads, ratios, butterflies, condors, synthetics, jade lizards, Long Straddle, Strip or Strap. The legs it would execute fill the table at today's ATM strike. **Shift** moves every strike by one strike step, **Width** sets the distance between the inner strikes (two steps at a time), **Hedge** how far the bought wings sit beyond them, and **Multiplier** scales every leg's lots. NIFTY defaults are width 400 and hedge 200, as on Sensibull.
  - **Legs:** each row has the segment, symbol, CE, PE, FUT or EQ, expiry, strike, live ask, bid and LTP, buy or sell, lot size, lots, quantity (1 lot of NIFTY is 65, of MCX natural gas 1250), token and a Price used for the analysis. The price follows the LTP until you type one; **Reset prices** returns every leg to the LTP.
  - **Analysis** (updates as prices stream): max profit and max loss (or Unlimited) with their share of margin, breakevens, risk / reward, probability of profit, time value and intrinsic value (against the futures price), standalone margin and funds, margin on expiry day, premium, ATM IV, days to expiry, and a payoff graph on expiry and today with plus and minus one and two standard deviations. Checked against Sensibull for eight NIFTY strategies: max profit, max loss, breakevens and risk / reward match exactly, POP within 2.5 points, margin and funds within 1.5%.
  - **Execute paper trade** fills buys at the ask and sells at the bid while every leg's market is open; otherwise all legs wait and fill at their first live prices once all their markets are trading. All legs exit together on a rupee stop loss or target, at an exit time, at expiry, or when you stop it.
- **Delete** removes a forward test and all its paper trades from the database. A running test stops first.

NSE and BSE options trade 09:15 to 15:40 from 3 August 2026, after a pre-open from 09:00. Hold to expiry settles on the last bar of the session unless the strategy sets an earlier settle time.

Broker details are encrypted in `runtime/brokers.enc`, and the key is protected by your Windows account.

## Reports and margin

Each backtest result and each forward test has a **Download Excel report** button. The workbook has a summary with all performance figures, charts of cumulative P&L, drawdown and monthly P&L, daily and monthly P&L sheets, the tradebook, every leg, open positions for forward tests, and the strategy settings.

Margin used comes from the strategy's margin per quantity, per lot or per structure. A strategy with only a fixed capital gets an estimate, labelled (estimated), built like exchange margin (SPAN plus exposure): the largest loss of the whole position, premiums included, for any expiry price within plus or minus `price_scan` of the underlying (9.15% for NIFTY and SENSEX, fitted to Sensibull), plus `exposure_rate` (2% for index options) on every sold option and `expiry_day_exposure_rate` (another 2%) on its expiry day. Open positions are margined at today's prices, so margin rises as expiry nears and premiums shrink. Legs of different expiries on one underlying offset each other, except on the near leg's expiry day. Set the rates for each instrument in `config/instruments.json`. Utilisation is margin used divided by the strategy's capital, or by the day's margin allocation. None of these figures is your broker's margin calculation.

LTP, best bid, best ask, P&L and margin stream to the forward test page and the leg builder over a websocket on every tick. Upstox instruments stream in full mode (indices in LTP mode); Angel One streams in SnapQuote mode. When the market is closed, one quote request shows the last bid, ask and LTP. Subscriptions follow what is in use: adding legs subscribes only the new tokens, removing legs or closing the strategy builder unsubscribes the tokens nothing else needs, and stopping or deleting a forward test releases its tokens. A token shared by a running test and the builder stays subscribed until both are done. MCX quantity per lot comes from `config/mcx_multipliers.json`, because both brokers' MCX lot size fields are unreliable.

## Run the checks

```bash
python -m pytest
```
