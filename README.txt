BTST paper trading (read-only data, no real orders)

Use the existing `trading-ml312` Conda environment.

ONE-TIME SETUP
1. Install Python 3.10 or newer, then in this folder run:
       pip install -r requirements.txt
2. Rename env.example to .env and fill in your Groww DATA key
   (never the trading key) and, for the sheet, the spreadsheet ID.
3. The universe folder contains Nifty 50, Nifty Bank, Nifty Midcap 150,
   and Nifty 100. See universe/README.txt for the index order.
4. For the Google Sheet: save the service account key here as
   service_account.json and share the spreadsheet with its email.
5. Test once:  python btst_trade.py check

DAILY USE
Click Run on btst_trade.py (or: python btst_trade.py) and leave the
window open. Morning preparation caches completed daily candles through
the previous session. At 3:20 PM IST, it ranks stocks using today's last
completed one-minute close by 3:00 PM IST for 30-day momentum, MACD and
day change. The screen records the candle used for each stock. If an
eligible stock has no same-session price by the cutoff, the run skips
the momentum and MACD selection. Paper entry quotes are collected from
3:25 PM IST. Exits run
the next session, and the sheet updates automatically.

FIVE REGIME STRATEGIES

Automatic mode starts gathering the regime data shortly after 3:00 PM
IST. It uses completed 15-minute candles through the 3:00 PM cutoff and
ranks each setup at 3:20 PM. Each strategy has its own trade ID and can
select up to five stocks. It uses the normal paper entry, exit, fees and
expiry rules, including the 10% option stop-loss.

- Strong Bull Trend: close above EMA20, EMA20 above EMA50, EMA20 rising.
- Breakout Regime: close above the highest high of the prior 20 sessions.
- High-Volume Regime: close above the prior close and cumulative volume
  at least 1.5 times the prior 20 sessions' average at the same cutoff.
- Gap Up Continuation: positive opening gap, session low above the prior
  close, and at least 75% of the gap retained at the cutoff.
- Gap + VWAP: positive opening gap and close above session VWAP, with
  VWAP higher at 3:00 PM than at 2:30 PM. VWAP uses each 15-minute bar's
  typical price (high, low and close average) weighted by its volume.

All five screens require F&O eligibility, a lot size up to 10,000 and
close strength of at least 0.85. Stocks map to their first matching
benchmark in this order, NIFTY 50, NIFTY 100, NIFTY MIDCAP 150. The common
ranking weights are 35% for 20-session excess return over that index,
25% for close strength, 20% for relative volume, 10% for breakout, and
5% each for RSI (55–70) and ADX (>20 with +DI above -DI). Relative return,
close strength and volume use percentile ranks across eligible names.

The screen CSV records the metrics and rank inputs. The daily regimes
JSON lists stocks excluded for missing data, including incomplete volume
history or an unavailable benchmark. If the scan misses the entry window,
the regular momentum and MACD entry can still run. These are paper-test
settings. No earnings-calendar feed is configured.

Indicator references

- Fidelity EMA, RSI and directional movement guides
  https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/ema
  https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/RSI
  https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/DMI
- Charles Schwab on volume and breakouts
  https://www.schwab.com/learn/story/trading-volume-as-market-indicator
- TradingView's same-time cumulative relative-volume methodology
  https://www.tradingview.com/support/solutions/43000705489-relative-volume-at-time/
- CMT Association's published opening-gap research
  https://cmtassociation.org/wp-content/uploads/2020/06/jota67_2013.pdf#page=6
- Charles Schwab's VWAP reference
  https://toslc.thinkorswim.com/center/reference/Tech-Indicators/studies-library/V-Z/VWAP

RUNNING AND STOPPING

To stop the script, focus its Windows terminal, type quit, and press
Enter. Ctrl+C also works. The script prints "Quit successful. Thank you!"
when it stops at the next safe point after any current API call.
Saved open paper trades can resume when you run it again.

For open paper trades, the script subscribes to option LTP and market
depth before the 9:15 AM stop watch. It uses REST quotes when stream
data is missing and records the trigger time and observed exit bid.
The terminal shows how many trade rows it loaded and reports stop hits,
pending bids, and data coverage every 30 seconds during each watch.

The 10–11 AM ATM CE trailing stop net return % column is a separate
comparison for trades with a normal 10:00 AM exit. From 10:00 AM, an
observed best bid at least 3% above the entry premium activates a 1% trail
from the highest observed bid. The script polls REST quotes if depth
updates are unavailable. If started late, it watches from the first
observed bid. A restart before 11:00 AM can resume from the saved peaks and
exits. Trades still in the comparison use the last bid observed within
five seconds of 11:00 AM. Missing cutoff bids leave the return blank.
The log syncs the column to Local Log, and
output/trailing_exit_YYYY-MM-DD.json records the bids and reasons.
Typing quit between 10:00 and 11:00 AM ends any open trailing
comparisons using bids observed within five seconds before the command.
Their results are saved to trade_log.csv before shutdown. Quitting
before 10:00 AM keeps saved paper trades open for the next run.

To resume open paper trades, start the script by 9:05 AM IST on the next
session. It reads output/trade_log.csv and updates the same rows in the
Google Sheet by trade key. New entries are appended to the Local Log tab.

Scheduled NSE closures are listed in market_holidays.txt. Add dates from
new exchange circulars there and restart the script. The Groww key does
not supply the holiday calendar. The script checks for current cash and
F&O trading before opening or closing paper trades. If the session is
unconfirmed, it leaves exits open and checks again. For a past unlisted
closure, it checks completed daily candles before carrying a trade to
the next confirmed session.

Keep the laptop on, online and the lid open.
Results: output/trade_log.csv and the "Local Log" tab of your sheet.
Log of each day: output/run.log

btst_select.py is a helper used by btst_trade.py. Do not run it yourself.

CASH-EQUITY BTST ENGINE

This is a separate Groww market-data paper runner. Start it in the
trading-ml312 environment before the 3:15 PM IST candle cutoff and leave
it running through the next session's 10:00 AM exit. It begins preparing
history at 8:00 AM IST and supports Ctrl+C to stop.

    python -m btst_engine.main run --split-ledger split_factors.json
    python -m btst_engine.main report

The default universe combines the project's NIFTY 50, NIFTY BANK,
NIFTY MIDCAP 150 and NIFTY 100 files and deduplicates symbols.
Add --nifty50-only to restrict the run to the NIFTY 50 file.
Set thresholds, ranking weights, paper capital and estimated cash
delivery charges in btst_engine/config.py. The default targets
INR 10,000 per selection, rounded down with a minimum of one share.

The 3:20 PM decision uses the previous session's completed daily
history and today's completed 3:00–3:15 PM candle. A confirmed bullish
setup, seven points and no confirmed bearish exclusion qualify a stock
for ranking. Up to five stocks are selected. A fresh exchange trade
price within the entry window supplies each paper entry. A fresh 10 AM
trade price supplies the exit when available. The completed 9:45–10:00
candle close is the fallback, and both sources are labeled in the audit.
Keep market_holidays.txt current with NSE cash exchange closures.

For raw Groww candles, supply a split ledger with verified coverage for
the configured equities. The ledger must span the 100 daily sessions
used by the engine through the decision date, and through the exit date
for overnight P&L. Use the NSE corporate-actions export to verify
coverage and factors. Groww's candle documentation does not specify
split adjustment.

    https://www.nseindia.com/companies-listing/corporate-filings-actions
    https://groww.in/trade-api/docs/python-sdk/backtesting
    https://groww.in/pricing

The JSON fields are coverage_start and coverage_end (ISO dates),
symbols (a list of covered NSE symbols or ["*"] for verified full
market coverage), and splits (a list of events). Each event has
symbol, ex_date and price_factor. A 2-for-1 split has a price_factor of
0.5. An empty splits list means the range was checked and contains no
applicable splits. Update the file as coverage or factors change.
Use --provider-adjusted only if both candle intervals are verified as
split-adjusted through the decision date. Add --split-ledger in that
mode to account for splits during the overnight holding period.

Each session writes a separate output/btst_engine/session_YYYY-MM-DD.json
audit containing the configuration, ranked selections, rejected stocks,
indicator values, score components, paper fills and fee estimates. The
report groups outcomes by setup, daily ADX, Supertrend, score and the
legacy momentum comparison. The legacy 9% threshold is recorded for
comparison only. Adverse movement uses the completed bars inside the
holding period and the recorded entry and exit prices.
