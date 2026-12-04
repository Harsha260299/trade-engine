"""Rank the eligible pool and retain every rejection."""


def rank(rows, cfg):
    eligible = [row for row in rows if not row["rejection_reasons"]]

    def order(row):
        relative = row["relative_strength_5d"]
        return (-row["total_score"], -row["setup_strength"], -row["volume_ratio"],
                relative is None, -relative if relative is not None else 0,
                abs(row["ema_extension_atr"]), row["symbol"])

    for position, row in enumerate(sorted(eligible, key=order), 1):
        row["rank"] = position
        if position <= cfg.max_picks:
            row["status"] = "SELECTED"
        else:
            row["status"] = "REJECTED"
            row["rejection_reasons"] = ["OUTSIDE_TOP_PICKS"]
    return rows
