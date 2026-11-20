# Put your candle files here

Use one folder per instrument: NIFTY, SENSEX, CRUDEOIL, NATURALGAS, GOLD, GOLDM, SILVER or SILVERM. For MCX instruments, put the near-month futures price in the `spot` folder, because MCX options are written on futures.

Backtests stop with "Data not found" until these folders contain 1-minute candles.

```
data/
  options/
    NIFTY/    any number of .csv or .parquet files
    SENSEX/
  spot/
    NIFTY/
    SENSEX/
  futures/     only needed for ORB on futures
    NIFTY/
    SENSEX/
```

## Option files

| Needed | Accepted column names |
|---|---|
| Timestamp | `ts`, `timestamp`, `datetime`, `date_time`, or separate `date` and `time` |
| Expiry | `expiry`, `expiry_date`, `expirydate`, `exp`, `expiry_dt` |
| Strike | `strike`, `strike_price`, `strikeprice` |
| CE or PE | `opt_type`, `option_type`, `optiontype`, `opt`, `right`, `cp`, `instrument_type` (CE, C, CALL, PE, P, PUT) |
| Prices | `open`, `high`, `low`, `close` |
| Optional | `volume`, `oi`, `delta` |

## Spot files

Timestamp plus `close` (or `spot`, `ltp`, `price`).

Times must be India time. If a file has no 09:15 bar and starts at 09:16, the app treats it as labelled by bar end and shifts it back one minute. Open the Data page and choose **Check files** to see any problems found.
