# Memecoin desk paper bot

Paper only: there is no wallet, key or order-sending code here.

    pip install requests pyyaml
    python -m desk.bot --minutes 60   # omit --minutes to run until Ctrl-C
    python -m desk.bot --status
    python -m pytest desk

- `filters.yaml`: the owner's entry filters, run in order. The first one that
  isn't green skips the coin. Data that can't prove a pass is not green. One
  exception, for paper mode only: top holders too busy to trace don't block a
  buy, and the log says how many there were.
- `risk.py`: entry size, daily cap, stop and time stop.
- `log.csv`: every coin looked at. Prices are SOL per token; `pnl_pct` is after
  pool fees, price impact and an assumed 0.0001 SOL per transaction.
- `shadow_log.csv`: shadow trades. When a coin passes SCOUT and SAFETY but CLUSTER
  skips it, the bot follows it with the same size, fills and exits, to show what
  the skip saved or cost. Nothing here touches the paper balance or a buy
  decision, and the daily cap is ignored so every such coin is measured. `VOID`
  means the bot was off, so the exit wasn't observed and isn't counted.
- `state.json`: the paper account (local, not in git). `--balance` sets the
  starting SOL on the first run only.

How the rules are applied:

- **Stop -12%** is measured on price alone, so the loss after costs is larger. It
  is checked about every 5 seconds, so a fast drop can land well past it.
- **Time stop**: from minute 20 on, exit whenever price is within 5% of entry.
  A coin up 5% or more is held.
- **Winners**: at +50% after costs, half is sold. The rest is sold once it falls
  20% from its high since then. That counts as a stop-out, so no re-entry that
  day. The final `SELL` row in the log gives the PnL of the whole trade.
- **Daily cap -8%**, measured against the current balance (about -7.4% of the
  day's opening balance), blocks new buys until 00:00 UTC. Open positions keep their
  own stops.
- **Slippage 3%, one retry**: a fill fails if the quote worsens by more than 3%
  within 2 seconds, twice. A failed exit is tried again on the next pass.
- **Unsellable**: no sell route for 5 minutes is booked as a total loss.

Limits: only pairs GeckoTerminal lists as new are seen, and each pool is judged
once. A run with `--minutes` stops scanning on time, then
watches open positions for up to 30 more minutes. Stops are not watched while
the bot is off. Holder data comes from
RugCheck and can lag. Bundle and copycat thresholds are at the top of
`checks.py`.
