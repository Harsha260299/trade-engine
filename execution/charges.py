"""Paper transaction charge estimates."""
import math


BROKERAGE_PER_ORDER = 20
STT_SELL = 0.0015
NSE_TXN = 0.0003503
SEBI = 0.000001
IPFT = 0.000005
STAMP_BUY = 0.00003
GST = 0.18

OPTION_FEE_COLUMNS = {
    "brokerage": "Brokerage per lot (₹, buy + sell)",
    "stt": "STT per lot (₹)",
    "exchange": "NSE transaction charges per lot (₹)",
    "sebi": "SEBI turnover charges per lot (₹)",
    "ipft": "IPFT per lot (₹)",
    "stamp": "Stamp duty per lot (₹)",
    "gst": "GST per lot (₹)",
    "total_charges": "Total charges per lot (₹)",
}


def option_costs(buy_turnover, sell_turnover, orders):
    turnover = buy_turnover + sell_turnover
    return {
        "brokerage": orders * BROKERAGE_PER_ORDER,
        "stt": sell_turnover * STT_SELL,
        "exchange": turnover * NSE_TXN,
        "sebi": turnover * SEBI,
        "ipft": turnover * IPFT,
        "stamp": buy_turnover * STAMP_BUY,
    }


def round_half_up(value, places=2):
    factor = 10 ** places
    return math.floor(value * factor + 0.5) / factor


def charges(buy, sell, lot, *, lots_traded=1, executed_orders=2):
    """Calculate NSE CE/PE charges on the whole trade and report per lot.

    Paper trades use one lot and one order on each side. For multiple lots,
    supply the traded lot count and the total number of executed orders.
    """
    if lot < 1 or lots_traded < 1 or executed_orders < 2:
        raise ValueError("A round trip needs a positive lot size and count and at least two orders")
    quantity = lot * lots_traded
    fees = option_costs(buy * quantity, sell * quantity, executed_orders)
    fees["gst"] = GST * (fees["brokerage"] + fees["exchange"] + fees["sebi"] + fees["ipft"])
    fees["total_charges"] = sum(fees.values())
    return {column: fees[key] / lots_traded for key, column in OPTION_FEE_COLUMNS.items()}


def net_result(buy, sell, lot):
    """(net P&L per lot, net return) or (None, None) without a price."""
    if buy is None or sell is None:
        return None, None
    net = (sell - buy) * lot - charges(buy, sell, lot)["Total charges per lot (₹)"]
    return net, net / (buy * lot)


def equity_charges(buy, sell, fees):
    """Estimate brokerage and cash-delivery charges for the two paper fills."""
    def brokerage(value):
        return min(max(fees.brokerage_rate * value, fees.brokerage_min), fees.brokerage_max,
                   fees.brokerage_cap_rate * value)

    turnover = buy + sell
    amounts = {
        "brokerage": brokerage(buy) + brokerage(sell),
        "exchange": turnover * fees.exchange,
        "sebi": turnover * fees.sebi,
        "ipft": turnover * fees.ipft,
        "depository": fees.depository_fee + (fees.broker_dp_fee if sell >= fees.broker_dp_min_sale else 0),
        "stt": turnover * fees.stt,
        "stamp_duty": buy * fees.stamp_buy,
    }
    amounts["gst"] = fees.gst * sum(amounts[key] for key in ("brokerage", "exchange", "sebi", "ipft", "depository"))
    return {name: round(value, 2) for name, value in amounts.items()}


def raw_option_result(entry, exit_price, lot):
    """Unrounded totals for Closing Strength's profit-lock thresholds."""
    buy = entry * lot
    sell = exit_price * lot
    fees = option_costs(buy, sell, orders=2)
    fees["gst"] = GST * sum(fees[key] for key in ("brokerage", "exchange", "sebi", "ipft"))
    fees["total_charges"] = sum(fees.values())
    fees["gross_pnl"] = sell - buy
    fees["net_pnl"] = fees["gross_pnl"] - fees["total_charges"]
    return fees
