"""Closing Strength fixed stop, trailing stop and net-profit lock rules."""
import math
from decimal import Decimal

from execution.charges import raw_option_result
from market_data.closing_strength_data import at, positive, require
from market_data.quote_manager import trade_timestamp
from risk.profiles import NO_STOP, PROFIT_LOCK_50, PROFIT_LOCK_75, TRAILING_STOP


def opening_gap(entry, opening):
    require(positive(entry) and positive(opening), 'Invalid opening/entry premium')
    e = Decimal(str(entry))
    o = Decimal(str(opening))
    return (float((o / e - 1) * 100), o <= e * Decimal('0.90'))


def opening_observation(q, t, d, entry):
    last = trade_timestamp(q)
    require(last is not None and at(d, 9, 15) <= last <= t, 'No confirmed current-session option trade')
    opening = float(q['ohlc']['open'])
    gap, trigger = opening_gap(entry, opening)
    return dict(opening_premium=opening, opening_gap_pct=gap, opening_gap_trigger=trigger, opening_observed_at=t.isoformat(), opening_last_trade_at=last.isoformat())


def bid_for_net_profit(entry, lot, target):
    intercept = raw_option_result(entry, 0, lot)['net_pnl']
    slope = raw_option_result(entry, 1, lot)['net_pnl'] - intercept
    require(slope > 0, 'Invalid fee model slope')
    return (target - intercept) / slope


def update_protection(details, strategy, entry, lot, bid, qty, t):
    """Persist observations and ratchet thresholds; never unlatch an exit."""
    is_sl = strategy != NO_STOP
    if is_sl:
        fixed = float(Decimal(str(entry)) * Decimal('0.90'))
        details.setdefault('current_trailing_sl', fixed)
        details.setdefault('profit_lock_activated', False)
    if bid is None or not positive(bid):
        if is_sl and details.get('opening_gap_trigger') is True and (not details.get('stop_trigger_reason')):
            details.update(stop_trigger_reason='OPENING_GAP_SL', stop_trigger_at=t.isoformat(), stop_threshold=details['current_trailing_sl'], stop_trigger_bid=None)
        return
    bid = float(bid)
    if qty is not None and math.isfinite(float(qty)) and (float(qty) >= lot):
        net = raw_option_result(entry, bid, lot)['net_pnl']
        details['highest_premium'] = max(details.get('highest_premium', bid), bid)
        details['lowest_premium'] = min(details.get('lowest_premium', bid), bid)
        details['peak_net_profit'] = max(details.get('peak_net_profit', net), net)
        if strategy in (TRAILING_STOP, PROFIT_LOCK_50, PROFIT_LOCK_75) and (not details.get('stop_trigger_reason')) and (not details.get('opening_gap_trigger')):
            peak = details['highest_premium']
            peak_net = details['peak_net_profit']
            if strategy == TRAILING_STOP:
                active = Decimal(str(peak)) >= Decimal(str(entry)) * Decimal('1.10')
                candidate = float(Decimal(str(peak)) * Decimal('0.95'))
            else:
                active = peak_net >= 0.1 * entry * lot
                retention = 0.5 if strategy == PROFIT_LOCK_50 else 0.75
                candidate = bid_for_net_profit(entry, lot, retention * peak_net)
            if active:
                if not details['profit_lock_activated']:
                    details.update(profit_lock_activated=True, activation_timestamp=t.isoformat())
                details['current_trailing_sl'] = max(details['current_trailing_sl'], candidate)
    if is_sl and (not details.get('stop_trigger_reason')):
        threshold = details['current_trailing_sl']
        if details.get('opening_gap_trigger') is True:
            reason = 'OPENING_GAP_SL'
        elif Decimal(str(bid)) <= Decimal(str(threshold)):
            reason = {TRAILING_STOP: 'TRAILING_SL', PROFIT_LOCK_50: 'PROFIT_LOCK_50', PROFIT_LOCK_75: 'PROFIT_LOCK_75'}.get(strategy, 'CONTINUOUS_SL') if details.get('profit_lock_activated') else 'CONTINUOUS_SL'
        else:
            reason = None
        if reason:
            details.update(stop_trigger_reason=reason, stop_trigger_at=t.isoformat(), stop_threshold=threshold, stop_trigger_bid=bid)
