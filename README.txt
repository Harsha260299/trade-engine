BTST paper trading (read-only data, no real orders)

Use the existing `trading-ml312` Conda environment.

ONE-TIME SETUP
1. Install Python 3.10 or newer, then in this folder run:
       pip install -r requirements.txt
2. In this folder's .env, set GROWW_DATA_API_KEY and
   GROWW_DATA_TOTP_SECRET. A manually refreshed token can be set as
   GROWW_ACCESS_TOKEN. Set SHEET_ID if you use the trade sheet.
3. The universe folder contains Nifty 50, Nifty Bank, Nifty Midcap 150,
   and Nifty 100. See universe/README.txt for the index order.
4. For the Google Sheet: save the service account key here as
   service_account.json and share the spreadsheet with its email.
5. Test the Groww connection with python run.py check.

DAILY USE
Run python run.py from this folder and leave the window open. The default
runs the existing momentum, MACD and regime options schedule. You can
enable other portfolios from the same launcher. When multiple portfolios
are enabled, they share the Groww connection and live quote budget.

    python run.py strategies
    python run.py report
    python run.py run --strategy closing-strength
    python run.py run --strategy options --strategy closing-strength
    python run.py run --strategy cash-equity --split-ledger split_factors.json

Repeat --strategy to select any combination. For manual options tasks,
use python run.py prepare, python run.py select, python run.py entry
or python run.py exit. The select command accepts --test for test picks.
Use python run.py sync to update the Local Log trade ledger in Google Sheets.

MINUTE STATUS

The options terminal lists open paper contracts at startup and reports
exits as they occur. Identical contracts and exit results are grouped across
strategy variants. After settlement it reports the trade_log.csv update,
including pending or unavailable exits. Periodic watch diagnostics go to
output/run.log. Other portfolios display updates when their status changes.
Use the status command for the detailed per-strategy snapshot. Each variant
is an independent paper strategy, so the same stock can count in more than
one variant's capital. Amounts exclude fees.

    python run.py status
    python run.py status --strategy options --strategy closing-strength
    python run.py status --sync

With SHEET_ID and service_account.json configured, the engine refreshes
the latest snapshot each minute in the Minute Status tab. Closing Strength
and Cash Equity use their own Minute Status tabs. The terminal confirms
the Local Log sync after the exit and any trailing comparison results are
saved and uploaded.

Options history collection checkpoints its progress and collected data in
output/prepared.json. The preparation object reports the status, symbols
checked, total symbols and last update time. A partial cache is available
for inspection while the screener waits for a completed preparation.

Momentum and MACD history preparation caches completed daily candles.
At 3:20 PM IST, selection uses each stock's latest completed one-minute
close available by the start of the scan for momentum, MACD and day
change. A manual `select --test` uses the same rule at the time it runs.
The screen records the start and end times of the candle used for each
stock. If an eligible stock has no same-session price by the cutoff,
the momentum and MACD selection is skipped. Paper
entry quotes are collected from 3:25 PM IST. Exits run the next session
and the options sheet updates automatically.

ADDING AN OPTIONS STRATEGY

Put one Python file in strategies/options/ and export a tuple called
STRATEGIES. The runner discovers it on startup. Use a unique, stable ID
because it becomes part of each paper trade key. Priority Fill, Pooled
Top 5 and NIFTY 100 priority each have their own file there. Their shared
momentum code builds the existing fixed-stop, no-fixed-stop and MACD
variants.

For example, create strategies/options/top_day_change.py:

    from strategies.option_strategy import OptionStrategy
    from strategies.stop_loss import with_stop_loss
    from strategies.trailing_stop_loss import with_trailing_stop_loss

    def select(rows):
        eligible = [row for row in rows if 0 < (row["lot_size"] or 0) <= 10_000]
        ranked = sorted(eligible, key=lambda row: (-row["day_change"], row["symbol"]))
        return [{**row, "strategy_details": {"day_change": row["day_change"]}}
                for row in ranked[:5]]

    strategy = OptionStrategy("DAY_CHANGE_5", "Top 5 Day Change", select)
    STRATEGIES = (with_trailing_stop_loss(with_stop_loss(strategy)),)

Selectors receive the shared cutoff rows and return selected rows with
their original fields. Add a JSON-serializable strategy_details mapping
for any metrics or reasons to preserve with each pick. The default
source is the completed one-minute screen. Set source="regime" to use
the shared ranked 15-minute screen used by the regime strategies.

The wrappers can be used independently or together. The fixed wrapper
enables the existing morning 10% stop. The trailing wrapper enables the
10–11 AM ATM call comparison for trades held to the normal 10:00 AM
exit. It records that result in a separate return column.

Run python run.py strategies to confirm discovery and python run.py
select --test to write test picks. Selections and entries are logged by
strategy ID in output/run.log. The picks CSV and paper trade log carry
the wrapper flags and any strategy_details. The status command shows
the discovered strategies, and report summarizes recorded options
trades by strategy ID.

CLOSING STRENGTH

On each verified session the engine prepares prior-session cash candles
from 8:00 AM IST. It starts afternoon setup at 3:05 PM, takes the 3:10 PM
market and 3:15 PM depth snapshots, and uses eligible 3:25 PM bid/ask
quotes for paper entry. The next-session stop watch starts at 9:16 AM.
Time exits start at 10:00 AM with a 10:10 AM deadline. Each paper entry
creates five independent variants with their own exit tracking.

Put these input files in config/closing_strength:

- calendar.json with start and through dates, a holidays array of ISO
  dates, and verified set to true after checking the exchange calendar.
  Ensure coverage includes at least 60 prior sessions and the next session.
- nifty200.csv with 200 unique NSE symbols in a Symbol column.
- sectors.csv with Symbol and SectorIndex columns.
- events.json with checked_on (entry date), target_date (exit date),
  excluded_symbols (array of NSE symbols), and verified set to true
  after checking events that require an exclusion.

The local universe/nifty50.csv supplies market breadth unless the Closing
Strength input folder has its own nifty50.csv. An existing standalone
data folder next to this project is recognized if config/closing_strength
is absent. The engine uses its verified calendar and event inputs before
the corresponding work can run.

Closing Strength saves paper.sqlite and CSV exports for trades, runs
and audit data under output/closing_strength/. If a standalone
../state/paper.sqlite exists, it continues to use that database and its
history cache. Run python run.py closing-strength export to rebuild
those CSVs from SQLite. The same command accepts prepare, afternoon
and morning for manual operation within the normal market windows.

EIGHT POOLED TOP 5 STRATEGIES

The default options schedule also runs the eight P5_TREND/P5_LIQUIDITY
variants. The existing P5 is the 30-day momentum comparison. The new
portfolios pool Nifty 50, Nifty 100 and Nifty Midcap 150 and share the
15-minute scan through 15:00 IST. Entry uses Groww market depth for the
exact ATM call in the 15:25 window. The next-session 10:00 snapshot
records the bid or an Unfilled at 10:00 result.

The new variants use the verified events.json in the Closing Strength
input folder described above. Missing or expired event inputs mark the
session Data unavailable. Set the quote age, spread cap and planned
lots in config/options.py. The paper default is one lot, with support
for up to three.

The trade log and Local Log include the signal, rank, depth and actual
paper quantity. The output/pooled_session_YYYY-MM-DD.json audit includes
each strategy's candidate and pick counts, data gaps and liquidity
rejections, including successful No Trade sessions.

FIVE REGIME STRATEGIES

Automatic mode starts gathering the regime data shortly after 3:10 PM
IST. It uses completed 15-minute candles through 3:00 PM and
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
Enter. Ctrl+C also works. The script prints "Paper engine stopped."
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

Scheduled NSE closures are listed in config/market_holidays.txt. Add dates from
new exchange circulars there and restart the script. The Groww key does
not supply the holiday calendar. The script checks for current cash and
F&O trading before opening or closing paper trades. If the session is
unconfirmed, it leaves exits open and checks again. For a past unlisted
closure, it checks completed daily candles before carrying a trade to
the next confirmed session.

Keep the laptop on, online and the lid open.
Results: output/trade_log.csv and the "Local Log" tab of your sheet.
Log of each day: output/run.log

CASH-EQUITY BTST ENGINE

Start the cash-equity portfolio before the 3:15 PM IST candle cutoff and
leave it running through the next session's 10:00 AM exit. It begins
preparing history at 8:00 AM IST.

    python run.py run --strategy cash-equity --split-ledger split_factors.json
    python run.py report

The default universe combines the project's NIFTY 50, NIFTY BANK,
NIFTY MIDCAP 150 and NIFTY 100 files and deduplicates symbols.
Add --nifty50-only to restrict the run to the NIFTY 50 file.
Set thresholds, ranking weights, paper capital and estimated cash
delivery charges in config/cash_equity.py. The default targets
INR 10,000 per selection, rounded down with a minimum of one share.

The 3:20 PM decision uses the previous session's completed daily
history and today's completed 3:00–3:15 PM candle. A confirmed bullish
setup, seven points and no confirmed bearish exclusion qualify a stock
for ranking. Up to five stocks are selected. A fresh exchange trade
price within the entry window supplies each paper entry. A fresh 10 AM
trade price supplies the exit when available. The completed 9:45–10:00
candle close is the fallback, and both sources are labeled in the audit.
Keep config/market_holidays.txt current with NSE cash exchange closures.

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
