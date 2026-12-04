"""Summarize forward-test outcomes using the recorded paper fills."""
from collections import Counter, defaultdict
from statistics import mean, median


def metrics(rows):
    closed = [row for row in rows if row["status"] == "CLOSED"]
    gross = [row["gross_pnl_pct"] for row in closed]
    net = [row["net_pnl_pct"] for row in closed]
    adverse = [row["maximum_adverse_movement_pct"] for row in closed
               if "maximum_adverse_movement_pct" in row]
    return {
        "selected": len(rows),
        "closed": len(closed),
        "status_counts": dict(Counter(row["status"] for row in rows)),
        "net_win_pct": 100 * sum(row["net_pnl"] > 0 for row in closed) / len(net) if net else None,
        "average_gross_return_pct": mean(gross) if gross else None,
        "median_gross_return_pct": median(gross) if gross else None,
        "average_net_return_pct": mean(net) if net else None,
        "median_net_return_pct": median(net) if net else None,
        "net_pnl_inr": round(sum(row["net_pnl"] for row in closed), 2),
        "total_costs_inr": round(sum(row["total_cost"] for row in closed), 2),
        "maximum_adverse_movement_pct": min(adverse, default=None),
        "adverse_data_count": len(adverse),
    }


def report(records):
    rows = []
    grouped = defaultdict(list)
    for record in records:
        conf = record["config"]
        bands = conf["score_bands"]
        for row in record["stocks"]:
            if row["status"] == "REJECTED":
                continue
            rows.append(row)
            daily = row["daily_indicators"]
            adx = daily["adx"]
            low, high = conf["adx_min"], conf["adx_strong"]
            grouped["primary_setup", row["primary_setup"]].append(row)
            for match in row["setup_details"]:
                grouped["detected_setup", match["label"]].append(row)
            if adx > low:
                grouped["daily_adx_any_above", f">{low}"].append(row)
            if adx > high:
                grouped["daily_adx_any_above", f">{high}"].append(row)
            adx_band = f"≤{low}" if adx <= low else f"({low}, {high}]" if adx <= high else f">{high}"
            grouped["daily_adx_band", adx_band].append(row)
            trend = "bullish" if daily["supertrend_bullish"] else "bearish"
            grouped["daily_supertrend", trend].append(row)
            legacy = {True: "above_9_pct", False: "at_or_below_9_pct", None: "unavailable"}
            grouped["legacy_30_day_momentum", legacy[row["legacy_momentum_above_9pct"]]].append(row)
            boundaries = [value for value in bands if row["total_score"] >= value]
            lower = max(boundaries, default=None)
            upper = min((value for value in bands if row["total_score"] < value), default=None)
            band = f"<{upper}" if lower is None else f"{lower}+" if upper is None else f"{lower}–{upper - 1}"
            grouped["score_band", band].append(row)
    summary = {
        "sessions_recorded": len(records),
        "sessions_screened": sum(record["screen_status"] == "SCREENED" for record in records),
        "overall": metrics(rows),
    }
    for (group, label), selections in sorted(grouped.items()):
        summary.setdefault(group, {})[label] = metrics(selections)
    return summary
