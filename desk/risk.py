"""The owner's RISK rules. Only the owner changes these."""

SIZE = 0.02
STOP = -0.12
TIME_STOP_MINUTES = 20
TIME_STOP_MOVE = 0.05
DAILY_LOSS_CAP = -0.08


def size_entry(balance, day_pnl):
    """Entry size in lamports, rounded down so it is never more than 2%."""
    if day_pnl <= DAILY_LOSS_CAP * balance:
        return 0  # daily cap hit: no new buys until the next UTC day
    return int(balance * SIZE)


def should_exit(entry, price, minutes_in):
    change = (price - entry) / entry
    if change <= STOP:
        return "STOP"
    if minutes_in >= TIME_STOP_MINUTES and abs(change) < TIME_STOP_MOVE:
        return "TIME"
    return None
