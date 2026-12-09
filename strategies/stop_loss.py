"""Attach the existing fixed morning stop to an options strategy."""
from dataclasses import replace

from config.options import STOP_LOSS
from execution.charges import round_half_up


def with_stop_loss(strategy):
    return replace(strategy, stop_loss=True)


def stop_loss_level(entry_premium):
    return round_half_up((1 - STOP_LOSS) * entry_premium)
