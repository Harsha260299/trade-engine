"""Settings for the cash-equity paper engine."""
from dataclasses import dataclass, field
from datetime import time, timedelta

from config.settings import N100, OUT_DIR, UNIVERSES

BAR = timedelta(minutes=15)
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
OUTPUT = OUT_DIR / "btst_engine"


@dataclass(frozen=True)
class Fees:
    brokerage_rate: float = 0.001
    brokerage_min: float = 5
    brokerage_max: float = 20
    brokerage_cap_rate: float = 0.025
    stt: float = 0.001
    stamp_buy: float = 0.00015
    exchange: float = 0.0000307
    sebi: float = 0.000001
    ipft: float = 0.000001
    gst: float = 0.18
    depository_fee: float = 3.50
    broker_dp_fee: float = 16.50
    broker_dp_min_sale: float = 100


@dataclass(frozen=True)
class ScoreWeights:
    setup: int = 3
    daily_ema_alignment: int = 2
    daily_above_ema: int = 1
    daily_bullish_dmi: int = 1
    daily_adx_strength: int = 1
    daily_adx_rising: int = 1
    daily_supertrend: int = 1
    intraday_above_ema: int = 1
    volume_moderate: int = 1
    volume_high: int = 2
    relative_strength_positive: int = 1
    relative_strength_high: int = 2
    close_strength: int = 1
    extended_price: int = -2

    @property
    def maximum(self):
        points = vars(self)
        shared = {"volume_moderate", "volume_high", "relative_strength_positive",
                  "relative_strength_high"}
        return (sum(max(value, 0) for key, value in points.items() if key not in shared)
                + max(self.volume_moderate, self.volume_high, 0)
                + max(self.relative_strength_positive, self.relative_strength_high, 0))


@dataclass(frozen=True)
class Config:
    # Preserve the universe used by the current project, including pooled NIFTY 100.
    universes: tuple = field(default_factory=lambda: (*UNIVERSES, (N100, "nifty100.csv")))
    benchmark: str = "NIFTY"
    signal_cutoff: time = time(15, 15)
    entry: time = time(15, 20)
    entry_window_seconds: int = 45
    exit: time = time(10)
    exit_quote_window_seconds: int = 10
    max_quote_age_seconds: int = 5
    publish_delay_seconds: int = 5
    prepare_from: time = time(8)
    request_timeout_seconds: float = 5
    requests_per_second: float = 4
    workers: int = 10
    daily_sessions: int = 100
    volume_sessions: int = 20
    ema_fast: int = 20
    ema_slow: int = 50
    dmi_period: int = 14
    adx_period: int = 14
    trend_atr_period: int = 10
    trend_multiplier: float = 3
    atr_period: int = 14
    rsi_period: int = 14
    adx_min: float = 20
    adx_strong: float = 25
    adx_rising_sessions: int = 3
    relative_sessions: int = 5
    relative_high: float = 0.02
    impulse_candles: tuple = (2, 5)
    pullback_candles: tuple = (1, 4)
    impulse_atr: float = 1
    retracement: tuple = (0.25, 0.60)
    breakout_lookback: int = 10
    continuation_volume: float = 1.2
    swing_span: int = 2
    swing_lookback: int = 40
    breakout_atr: float = 0.1
    breakout_volume: float = 1.2
    retest_candles: int = 5
    retest_atr: float = 0.25
    bollinger_period: int = 20
    bollinger_deviations: float = 2
    compression_lookback: int = 60
    compression_percentile: float = 0.20
    expansion_atr: float = 1.2
    expansion_volume: float = 1.5
    rejection_wick_multiple: float = 1.5
    rejection_close_strength: float = 0.65
    rejection_volume_preference: float = 1
    close_strength: float = 0.70
    warning_lookback: int = 5
    bearish_close_strength: float = 0.35
    bearish_confirmation_volume: float = 1.2
    extension_atr: float = 2
    moderate_volume: float = 1.2
    high_volume: float = 1.5
    minimum_score: int = 7
    max_picks: int = 5
    paper_capital_per_stock: float = 10_000
    score_bands: tuple = (7, 10, 13)
    weights: ScoreWeights = field(default_factory=ScoreWeights)
    fees: Fees = field(default_factory=Fees)

    def __post_init__(self):
        if not SESSION_OPEN < self.signal_cutoff < self.entry < SESSION_CLOSE:
            raise ValueError("Require session open < signal cutoff < entry < session close")
        if not SESSION_OPEN < self.exit < SESSION_CLOSE:
            raise ValueError("Exit must be within the regular session")
        for cutoff in (self.signal_cutoff, self.exit):
            if cutoff.minute % 15 or cutoff.second or cutoff.microsecond:
                raise ValueError("Signal and exit cutoffs must align with 15-minute bars")
        if not 1 <= self.max_picks <= 5 or self.paper_capital_per_stock <= 0:
            raise ValueError("Require 1–5 picks and positive paper capital")
        if (min(self.entry_window_seconds, self.exit_quote_window_seconds, self.max_quote_age_seconds,
                self.request_timeout_seconds, self.requests_per_second, self.workers,
                self.adx_rising_sessions, self.relative_sessions, self.swing_span,
                self.ema_fast, self.ema_slow, self.dmi_period, self.adx_period,
                self.atr_period, self.trend_atr_period, self.rsi_period,
                self.retest_candles, self.warning_lookback, self.bollinger_period,
                self.compression_lookback, self.breakout_lookback) <= 0
                or not 0 <= self.compression_percentile <= 1):
            raise ValueError("Indicator, history and timing settings are out of range")
        if not 0 <= self.minimum_score <= self.weights.maximum:
            raise ValueError("Minimum score is outside the configured score range")
        warmup = max(self.ema_slow, self.ema_fast, self.atr_period + 1, self.rsi_period + 1,
                     self.trend_atr_period + 1, self.relative_sessions,
                     self.dmi_period + self.adx_period + self.adx_rising_sessions)
        intraday_warmup = max(warmup, self.bollinger_period + self.compression_lookback + 1,
                              self.swing_lookback + self.retest_candles + self.swing_span)
        if (self.daily_sessions < warmup or self.volume_sessions * 25 < intraday_warmup
                or self.volume_sessions < 1):
            raise ValueError("Increase history for the configured indicators and patterns")


DEFAULTS = Config()
