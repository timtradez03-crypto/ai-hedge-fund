"""Paper-trading bot for the memecoin desk.

    python -m desk.bot --minutes 60     # scan and paper trade for an hour
    python -m desk.bot --status         # show the paper account

It has no wallet, key or order-sending code. Fills are live Jupiter quotes, so
they include pool fees and price impact.
"""

import argparse
import csv
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import threading
import time

from desk.checks import Candidate, evaluate, load_filters, stopped_by_cluster_only
from desk.risk import should_exit, size_entry, SIZE, STOP
from desk.sources import DataUnavailable, NoRoute, Sources, WSOL

HERE = Path(__file__).parent
LAMPORTS = 1_000_000_000

# Profit-taking and EXECUTOR rules. Only the owner changes these.
TAKE_HALF = 0.50
TRAIL = 0.20
SLIPPAGE = 0.03
RETRIES = 1

FEE_LAMPORTS = 100_000  # assumed network + priority fee per transaction
LATENCY_SECONDS = 2  # assumed gap between deciding and landing
SCAN_SECONDS = 20
WATCH_SECONDS = 5
UNSELLABLE_SECONDS = 300
WIND_DOWN_SECONDS = 30 * 60  # after a timed run, keep watching open positions this long
SHADOW_GAP_SECONDS = 120
DATA_ATTEMPTS, DATA_RETRY_SECONDS = 4, 45


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def clean(text):
    """Token text is untrusted: one short printable line, never a spreadsheet formula."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(text))[:200]
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


class Desk:
    mode = "PAPER"
    shadow = None  # optional ShadowBook

    def __init__(self, sources, balance_sol=10.0, state_file=HERE / "state.json", log_file=HERE / "log.csv", clock=time.time, sleep=time.sleep):
        self.sources, self.clock, self.sleep = sources, clock, sleep
        self.state_file, self.log_file = Path(state_file), Path(log_file)
        self.filters = load_filters()
        self.lock = threading.RLock()
        self.retry = {}  # pool address -> (pool, attempts, next try)
        if self.state_file.exists():
            self.state = json.loads(self.state_file.read_text())
        else:
            cash = int(balance_sol * LAMPORTS)
            self.state = {"start": cash, "cash": cash, "day": "", "day_start": cash, "positions": {}, "stopped": {}, "seen": {}, "closed": []}

    # --- records

    def save(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state))
        os.replace(tmp, self.state_file)

    def log(self, ticker, mint, verdict, reason, entry="", exit_="", pnl=""):
        new = not self.log_file.exists()
        with self.log_file.open("a", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            if new:
                w.writerow(["time_utc", "mode", "ticker", "mint", "verdict", "reason", "entry_price", "exit_price", "pnl_pct"])
            w.writerow([utc(self.clock()).strftime("%Y-%m-%dT%H:%M:%SZ"), self.mode, clean(ticker), clean(mint), verdict, clean(reason), entry, exit_, pnl])
        if not reason.startswith("SCOUT"):
            print(f"{utc(self.clock()):%H:%M:%S} {self.mode} {verdict} {clean(ticker)}: {clean(reason)} {pnl}", flush=True)

    # --- RISK

    def equity(self):
        return self.state["cash"] + sum(p["value"] for p in self.state["positions"].values())

    def roll_day(self):
        today = utc(self.clock()).date().isoformat()
        if self.state["day"] != today:
            self.state["day"], self.state["day_start"] = today, self.equity()
            self.state["stopped"] = {m: d for m, d in self.state["stopped"].items() if d == today}
            cutoff = self.clock() - 86400
            self.state["seen"] = {k: t for k, t in self.state["seen"].items() if t > cutoff}

    def risk(self, mint):
        """(position size in lamports, or 0, and the reason)."""
        with self.lock:
            self.roll_day()
            if mint in self.state["positions"]:
                return 0, "RISK red: already holding, never average down"
            if mint in self.state["stopped"]:
                return 0, "RISK red: stopped out today, no re-entry"
            day_pnl = self.equity() - self.state["day_start"]
            size = size_entry(self.equity(), day_pnl)
            if not size:
                return 0, f"RISK red: daily loss cap hit ({day_pnl / self.state['day_start']:.1%} today)"
            if size + FEE_LAMPORTS > self.state["cash"]:
                return 0, "RISK red: not enough free cash"
            return size, "RISK green"

    # --- EXECUTOR (paper)

    def fill(self, sell, buy, amount):
        """Output amount, or None if both tries miss by more than the slippage limit."""
        for _ in range(1 + RETRIES):
            expected = int(self.sources.quote(sell, buy, amount)["outAmount"])
            self.sleep(LATENCY_SECONDS)
            got = int(self.sources.quote(sell, buy, amount)["outAmount"])
            if got >= expected * (1 - SLIPPAGE):
                return got
        return None

    def enter(self, pool, reason):
        mint, ticker = pool["mint"], pool["ticker"]
        size, why = self.risk(mint)
        if not size:
            return self.log(ticker, mint, "SKIP", why)
        try:
            tokens = self.fill(WSOL, mint, size)
            if tokens is None:
                return self.log(ticker, mint, "SKIP", "EXECUTOR: slippage above 3% twice")
            value = int(self.sources.quote(mint, WSOL, tokens)["outAmount"]) - FEE_LAMPORTS
        except NoRoute as e:
            return self.log(ticker, mint, "SKIP", f"EXECUTOR: no route ({e})")
        cost = size + FEE_LAMPORTS
        if value / cost - 1 <= STOP:
            return self.log(ticker, mint, "SKIP", f"RISK red: selling straight back would lose {1 - value / cost:.1%}, past the stop")
        entry = size / LAMPORTS / (tokens / 10 ** pool["decimals"])
        with self.lock:
            self.state["cash"] -= cost
            now = self.clock()
            self.state["positions"][mint] = {"ticker": ticker, "tokens": tokens, "decimals": pool["decimals"], "cost": cost, "entry": entry, "opened": now, "mark": value, "value": value, "peak": value, "banked": 0, "sold": 0, "trail_peak": None, "no_route_since": None}
            self.log(ticker, mint, "BUY", f"{reason}, {why}; size {size / LAMPORTS:.4f} SOL", f"{entry:.12f}")
            self.save()

    def sell_half(self, mint, half, proceeds, value, net):
        """Bank half at the profit target. The rest is then held on the trailing stop."""
        with self.lock:
            p = self.state["positions"][mint]
            self.state["cash"] += proceeds
            rest = value * (p["tokens"] - half) // p["tokens"]
            p["banked"], p["sold"], p["tokens"] = proceeds, half, p["tokens"] - half
            p["value"] = p["trail_peak"] = rest
            price = (proceeds + FEE_LAMPORTS) / LAMPORTS / (half / 10 ** p["decimals"])
            self.log(p["ticker"], mint, "SELL HALF", f"up {net:.1%}, half sold for {proceeds / LAMPORTS:.4f} SOL, rest trails by {TRAIL:.0%}; PnL is on the final SELL", f"{p['entry']:.12f}", f"{price:.12f}")
            self.save()

    def close(self, mint, proceeds, reason, stopped):
        with self.lock:
            p = self.state["positions"].pop(mint)
            self.state["cash"] += proceeds
            if stopped:
                self.state["stopped"][mint] = utc(self.clock()).date().isoformat()
            total = proceeds + p.get("banked", 0)
            tokens = p["tokens"] + p.get("sold", 0)
            fees = FEE_LAMPORTS * (bool(proceeds) + bool(p.get("banked")))
            pnl = total / p["cost"] - 1
            peak = p["peak"] / p["cost"] - 1
            self.state["closed"].append(round(pnl, 6))
            exit_price = (total + fees) / LAMPORTS / (tokens / 10 ** p["decimals"])  # average over both sales
            self.log(p["ticker"], mint, "SELL", f"{reason}; peak {peak:+.1%}", f"{p['entry']:.12f}", f"{exit_price:.12f}", f"{100 * pnl:.2f}")
            self.save()

    def watch(self):
        """Apply the stop, time stop, profit target and trailing stop to every open position."""
        with self.lock:
            self.roll_day()
            mints = list(self.state["positions"])
        for mint in mints:
            p = self.state["positions"][mint]
            try:
                value = int(self.sources.quote(mint, WSOL, p["tokens"])["outAmount"]) - FEE_LAMPORTS
                with self.lock:
                    p["value"], p["no_route_since"] = value, None
                    p["peak"] = max(p["peak"], value + p.get("banked", 0))
                    trailing = p.get("trail_peak") is not None
                    if trailing:
                        p["trail_peak"] = max(p["trail_peak"], value)
                    self.save()
                net = value / p["cost"] - 1
                # Same position, same sell quote, so this is the change in price.
                entry, price = p["mark"] + FEE_LAMPORTS, value + FEE_LAMPORTS
                minutes = (self.clock() - p["opened"]) / 60
                verdict = should_exit(entry, price, minutes)
                if trailing:
                    # The trailing stop always sits above the stop and the time stop.
                    if value > p["trail_peak"] * (1 - TRAIL):
                        continue
                    reason, stopped = f"trailing stop, {1 - value / p['trail_peak']:.1%} below the high", True
                elif net >= TAKE_HALF:
                    half = p["tokens"] // 2
                    out = self.fill(mint, WSOL, half)
                    if out is not None:
                        self.sell_half(mint, half, max(0, out - FEE_LAMPORTS), value, net)
                    continue
                elif verdict == "STOP":
                    reason, stopped = f"stop at {STOP:.0%}, price moved {price / entry - 1:.1%}", True
                elif verdict == "TIME":
                    reason, stopped = f"time stop after {minutes:.0f} min, price moved {price / entry - 1:+.1%}", False
                else:
                    continue
                out = self.fill(mint, WSOL, p["tokens"])
                if out is not None:
                    self.close(mint, max(0, out - FEE_LAMPORTS), reason, stopped)
                # A missed exit is tried again on the next pass, at the price then.
            except NoRoute:
                with self.lock:
                    p["no_route_since"] = p["no_route_since"] or self.clock()
                    p["value"] = 0
                    self.save()
                if self.clock() - p["no_route_since"] >= UNSELLABLE_SECONDS:
                    self.close(mint, 0, "unsellable, no route for 5 min", True)
            except DataUnavailable as e:
                print(f"{utc(self.clock()):%H:%M:%S} WARNING no price for {clean(p['ticker'])}, stop not checked: {e}", flush=True)

    # --- SCOUT -> SAFETY -> CLUSTER

    def consider(self, pool, attempts=0):
        candidate = Candidate(self.sources, pool, int(self.equity() * SIZE), paper=True)
        shadow_reason = None
        try:
            ok, reason = evaluate(candidate, self.filters)
            if ok:
                self.enter({**pool, "decimals": int(candidate.mint_info["decimals"])}, reason)
            else:
                self.log(pool["ticker"], pool["mint"], "SKIP", reason)
                if self.shadow and stopped_by_cluster_only(candidate):
                    shadow_reason = reason
        except DataUnavailable as e:
            if attempts + 1 < DATA_ATTEMPTS:
                self.retry[pool["pool"]] = (pool, attempts + 1, self.clock() + DATA_RETRY_SECONDS)
                return
            self.log(pool["ticker"], pool["mint"], "SKIP", f"data unavailable after {DATA_ATTEMPTS} tries: {e}")
        self.retry.pop(pool["pool"], None)
        with self.lock:
            self.state["seen"][pool["pool"]] = self.clock()
            self.save()
        if shadow_reason:
            self.shadow.follow({**pool, "decimals": int(candidate.mint_info["decimals"])}, candidate.position_lamports, shadow_reason)

    def scan(self):
        for pool, attempts, due in list(self.retry.values()):
            if due <= self.clock():
                self.consider(pool, attempts)
        fresh = {}
        first_scan = not self.state["seen"]
        for page in range(1, 6):
            pools = self.sources.new_pools(page)
            new = [p for p in pools if p["pool"] not in self.state["seen"] and p["pool"] not in self.retry]
            fresh.update((p["pool"], p) for p in new)
            if first_scan or len(new) < len(pools) or not pools:
                break
        # Most liquid first, so a real candidate doesn't wait behind the rest.
        for pool in sorted(fresh.values(), key=lambda p: -(p["liquidity"] or 0)):
            self.consider(pool)
        return len(fresh)

    def summary(self):
        with self.lock:
            s, closed = self.state, self.state["closed"]
            lines = [f"PAPER equity {self.equity() / LAMPORTS:.4f} SOL ({self.equity() / s['start'] - 1:+.2%}), cash {s['cash'] / LAMPORTS:.4f}, {len(closed)} closed, {sum(p > 0 for p in closed)} winners"]
            lines += [f"  open {clean(p['ticker'])}: {(p['value'] + p.get('banked', 0)) / p['cost'] - 1:+.1%}" for p in s["positions"].values()]
            return "\n".join(lines)


class ShadowBook(Desk):
    """What the exit rules would have returned on coins only CLUSTER stopped.

    Same quotes, fills and exits as the paper account, but its own log and
    state. It never touches the paper balance and never affects a buy decision.
    The daily cap is ignored so that every such coin gets measured.
    """

    mode = "SHADOW"

    def risk(self, mint):
        with self.lock:
            self.roll_day()
            if mint in self.state["positions"]:
                return 0, "already followed"
            if mint in self.state["stopped"]:
                return 0, "stopped out today, no re-entry"
            return self.size, "not a paper buy"

    def follow(self, pool, size, reason):
        self.size = size
        try:
            self.enter(pool, reason)
        except DataUnavailable as e:
            self.log(pool["ticker"], pool["mint"], "SKIP", f"no price to follow: {e}")

    def watch(self):
        """Void anything held while the bot was off: its exits were not observed."""
        with self.lock:
            now = self.clock()
            if now - self.state.get("watched", now) > SHADOW_GAP_SECONDS:
                for mint in list(self.state["positions"]):
                    p = self.state["positions"].pop(mint)
                    self.log(p["ticker"], mint, "VOID", "bot was off, exit not observed, not counted", f"{p['entry']:.12f}")
            self.state["watched"] = now
            self.save()
        super().watch()

    def summary(self):
        with self.lock:
            closed = self.state["closed"]
            average = f", average {sum(closed) / len(closed):+.2%} per trade" if closed else ""
            lines = [f"SHADOW {len(closed)} closed, {sum(p > 0 for p in closed)} winners{average}"]
            lines += [f"  following {clean(p['ticker'])}: {(p['value'] + p.get('banked', 0)) / p['cost'] - 1:+.1%}" for p in self.state["positions"].values()]
            return "\n".join(lines)


def run(desk, minutes=None):
    stop, no_scan = threading.Event(), threading.Event()
    books = [desk] + ([desk.shadow] if desk.shadow else [])
    crash = []

    def loop(step, seconds, done):
        try:
            while not done.is_set():
                try:
                    step()
                except DataUnavailable as e:
                    print(f"WARNING {step.__name__}: {e}", flush=True)
                done.wait(seconds)
        except Exception as e:  # stop both loops: never scan while exits are unwatched
            crash.append(e)
            no_scan.set()
            stop.set()

    threads = [threading.Thread(target=loop, args=a) for a in [(b.watch, WATCH_SECONDS, stop) for b in books] + [(desk.scan, SCAN_SECONDS, no_scan)]]
    for t in threads:
        t.start()
    try:
        stop.wait(minutes * 60 if minutes else None)
        no_scan.set()
        threads[-1].join()  # let a buy in progress finish
        deadline = time.monotonic() + WIND_DOWN_SECONDS
        if any(b.state["positions"] for b in books) and not crash:
            print(f"Scanning finished. Watching open positions for up to {WIND_DOWN_SECONDS // 60} more minutes.", flush=True)
        while any(b.state["positions"] for b in books) and time.monotonic() < deadline and not stop.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    no_scan.set()
    stop.set()
    for t in threads:
        t.join()
    for b in books:
        print(b.summary())
    if desk.state["positions"]:
        print("WARNING: open paper positions are not watched while the bot is stopped.")
    if crash:
        raise crash[0]


def open_desk(balance):
    sources = Sources()
    desk = Desk(sources, balance)
    desk.shadow = ShadowBook(sources, balance, HERE / "shadow_state.json", HERE / "shadow_log.csv")
    return desk


def main():
    parser = argparse.ArgumentParser(description="Memecoin desk paper trader. Never sends a transaction.")
    parser.add_argument("--minutes", type=float, help="how long to run (default: until Ctrl-C)")
    parser.add_argument("--balance", type=float, default=10.0, help="starting paper balance in SOL, used on the first run only")
    parser.add_argument("--status", action="store_true", help="show the paper account and exit")
    args = parser.parse_args()
    if args.balance <= 0:
        parser.error("--balance must be positive")
    if args.status:
        desk = open_desk(args.balance)
        return print(desk.summary() + "\n" + desk.shadow.summary())
    with open(HERE / "bot.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("the bot is already running")
        run(open_desk(args.balance), args.minutes)


if __name__ == "__main__":
    main()
