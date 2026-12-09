"""Attach the existing 10–11 AM ATM call trailing comparison."""
from dataclasses import replace


def with_trailing_stop_loss(strategy):
    return replace(strategy, trailing_stop_loss=True)
