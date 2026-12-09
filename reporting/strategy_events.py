"""Terminal results for paper-trading stages."""
from market_data.clock import log, now, print_status


def show_stage(stage, day, outcomes, *, persist=False):
    """Print each strategy and its (symbol, result) rows in one block."""
    title = f"{day} | {stage}"
    lines = []
    for strategy, rows in outcomes.items():
        lines.append(f"  {strategy} | {len(rows)} stock(s)")
        lines.extend(f"    {symbol:<16} {result}" for symbol, result in rows)
        if not rows:
            lines.append("    No stocks selected")
    if outcomes:
        details = "\n".join(lines)
        print_status(f"\n[{now():%H:%M:%S} IST] {title}\n{details}")
        if persist:
            log(f"{title}\n{details}", terminal=False)
