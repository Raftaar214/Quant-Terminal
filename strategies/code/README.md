# Write a strategy in Python, C, C++ or Java

Your program reads lines from standard input and writes lines to standard output. It receives each minute only after that minute has closed, so it cannot see future prices. Flush output after every line.

## Lines your program receives

| Line | Meaning |
|---|---|
| `PARAM name value` | A custom parameter from the Backtest page, sent before `READY` |
| `READY` | All parameters have been sent |
| `DAY date symbol expiry dte lot_size` | A new trading day |
| `BAR hh:mm spot forward atm straddle atm_iv` | A minute has closed. Missing values are `NaN` |
| `ENDDAY` | The trading day has ended |
| `STOP` | Exit your program |

## Lines your program sends after each `BAR`

| Line | Reply | Meaning |
|---|---|---|
| `QUOTE 25000 CE` | `PRICE last high delta` | Latest price of a contract |
| `STRIKE delta 20 CE` | `STRIKE 25200` or `STRIKE -1` | Find a strike. Rules: `delta`, `premium`, `atm` (strikes from ATM), `points` (points from ATM), `straddle` (% of straddle) |
| `SELL CE 25200 1` | none | Add a leg: action, type, strike, lots |
| `ENTER` or `ENTER 2.0` | `ID n` | Place the legs, optionally with a stop at 2 times the premium on sold legs |
| `EXIT` or `EXIT reason` | none | Close all open trades at the next minute's open |
| `NEXT` | none | Finished with this minute. Always send this |

Orders fill at the open of the next minute, with the same slippage, costs, stops and daily loss limit as every other backtest. Reply to each `BAR` within 10 seconds.

Starter files are in the `templates` folder.
