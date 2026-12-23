import csv

import pytest

from desk import checks
from desk import bot
from desk.bot import Desk, FEE_LAMPORTS, LAMPORTS, run, ShadowBook
from desk.checks import Candidate, compare, evaluate, load_filters
from desk.risk import should_exit, size_entry
from desk.sources import DataUnavailable, NoRoute, WSOL

SUPPLY = 1_000_000_000_000_000
DAY = 1_797_940_800  # 2026-12-22T12:00:00Z


class Fake:
    """A coin that passes everything. Tests break one thing at a time."""

    def __init__(self):
        self.info = {"supply": str(SUPPLY), "decimals": 6, "mintAuthority": None, "freezeAuthority": None}
        self.lp_left = 0
        self.rug = {
            "creator": "dev",
            "creatorBalance": 0,
            "knownAccounts": {},
            "topHolders": [{"owner": "POOL", "amount": SUPPLY // 5}] + [{"owner": f"w{i}", "amount": SUPPLY * (30 - i) // 2000} for i in range(10)],
            "markets": [{"pubkey": "POOL", "mintLP": "LP", "lp": {"reserveSupply": 1000}}],
        }
        self.pairs, self.busy, self.funders = [], set(), {}
        self.launch_txs = 1
        self.sim = (None, 995, 1000)
        self.price = 1e-3  # lamports per raw token
        self.error, self.calls = None, []
        self.pools = [pool()]

    def new_pools(self, page=1):
        return self.pools

    def report(self, mint):
        self.calls.append("report")
        return self.rug

    def mint_info(self, mint):
        if self.error:
            raise self.error
        return self.info

    def token_supply(self, mint):
        return self.lp_left

    def same_ticker(self, ticker):
        return self.pairs

    def signatures(self, address, before=None):
        self.calls.append("signatures")
        if address == "MINT":
            return [{"slot": 9, "signature": "x"}] + [{"slot": 1, "signature": "x"}] * self.launch_txs
        return [{"slot": 1, "signature": address}] * (1000 if address in self.busy else 3)

    def transaction(self, wallet):
        info = {"source": self.funders.get(wallet, "f-" + wallet), "destination": wallet}
        return {"transaction": {"message": {"accountKeys": [{"pubkey": "x"}], "instructions": [{"programId": checks.SYSTEM_PROGRAM, "parsed": {"info": info}}]}}}

    def quote(self, sell, buy, amount, slippage_bps=300):
        if self.error:
            raise self.error
        return {"outAmount": str(int(amount / self.price if sell == WSOL else amount * self.price))}

    def simulate_sell(self, holder, mint, amount):
        return self.sim


def pool(**kw):
    return {"pool": "POOL", "mint": "MINT", "ticker": "NEW", "dex": "pumpswap", "liquidity": 9000.0, **kw}


@pytest.fixture
def fake():
    return Fake()


@pytest.fixture
def desk(fake, tmp_path):
    d = Desk(fake, 10, tmp_path / "state.json", tmp_path / "log.csv", clock=lambda: d.now, sleep=lambda s: None)
    d.now = DAY
    return d


@pytest.fixture
def shadow(desk, fake, tmp_path):
    desk.shadow = ShadowBook(fake, 10, tmp_path / "s.json", tmp_path / "s.csv", clock=desk.clock, sleep=desk.sleep)
    return desk.shadow


def rows(desk):
    return list(csv.DictReader(desk.log_file.open()))


def verdict(fake, **kw):
    return evaluate(Candidate(fake, pool(**kw), LAMPORTS // 5), load_filters())


def test_good_coin_is_all_green(fake):
    assert verdict(fake) == (True, "SCOUT, SAFETY and CLUSTER green (all top holders traced)")


def test_rules_compare_at_the_boundary():
    assert compare(25, "<= 25") and not compare(25.01, "<= 25")
    assert compare(8000, ">= 8000") and not compare(7999, ">= 8000")
    assert compare(100, 100) and not compare(99.9, 100)


def test_bonding_curve_coin_has_no_lp(fake):
    fake.rug["markets"][0].update(mintLP=checks.SYSTEM_PROGRAM, lp={"reserveSupply": 1})
    ok, reason = verdict(fake, dex="pump-fun")
    assert not ok and "bonding curve" in reason and fake.calls == []


def test_filters_must_be_complete(tmp_path):
    f = tmp_path / "f.yaml"
    f.write_text(checks.FILTERS_FILE.read_text().replace('  - top10_pct:        "<= 25"     # SAFETY\n', ""))
    with pytest.raises(ValueError):
        load_filters(f)


@pytest.mark.parametrize(
    "expected, change",
    [
        ("mint_authority", lambda f: f.info.update(mintAuthority="a")),
        ("freeze_authority", lambda f: f.info.update(freezeAuthority="a")),
        ("lp_burned_pct", lambda f: setattr(f, "lp_left", 1)),
        ("top10_pct", lambda f: f.rug["topHolders"].append({"owner": "whale", "amount": SUPPLY // 4})),
        ("dev_wallet_pct", lambda f: f.rug.update(creatorBalance=SUPPLY * 6 // 100)),
        ("dev_wallet_pct", lambda f: f.rug.update(creator=None)),
        ("sell_sim", lambda f: setattr(f, "sim", (None, 980, 1000))),
        ("sell_sim", lambda f: setattr(f, "sim", ("custom program error", 0, 1000))),
        ("sell_sim", lambda f: f.info.update(extensions=[{"extension": "permanentDelegate"}])),
        ("bundled_wallets", lambda f: f.rug.update(graphInsidersDetected=3)),
        ("bundled_wallets", lambda f: setattr(f, "launch_txs", 4)),
        ("bundled_wallets", lambda f: f.funders.update(w1="boss", w7="boss")),
        ("bundled_wallets", lambda f: [h.update(amount=SUPPLY // 100) for h in f.rug["topHolders"][1:4]]),
        ("bundled_wallets", lambda f: f.busy.add("w3")),
        ("copycat_ticker", lambda f: f.pairs.append({"baseToken": {"symbol": "$new", "address": "OLD"}, "volume": {"h24": 500_000}})),
    ],
)
def test_one_red_skips(fake, expected, change):
    change(fake)
    ok, reason = verdict(fake)
    assert not ok and f"[{expected}]" in reason


def test_unindexed_pool_liquidity_is_looked_up(fake):
    fake.pool_liquidity = lambda pool: 8000.0
    assert verdict(fake, liquidity=None)[0]
    fake.pool_liquidity = lambda pool: 7000.0
    assert not verdict(fake, liquidity=None)[0]


def test_cheapest_check_stops_first(fake):
    assert not verdict(fake, liquidity=7999.0)[0]
    assert not verdict(fake, dex="raydium")[0]
    assert not verdict(fake, dex="pump-fun", liquidity=None)[0]
    assert fake.calls == []


def test_buy_is_two_percent_then_stop_and_no_reentry(desk, fake):
    desk.scan()
    p = desk.state["positions"]["MINT"]
    assert p["cost"] == LAMPORTS // 5 + FEE_LAMPORTS
    fake.price *= 0.89
    desk.watch()
    assert "MINT" in desk.state["positions"]
    fake.price *= 0.98
    desk.watch()
    assert not desk.state["positions"] and [r["verdict"] for r in rows(desk)] == ["BUY", "SELL"]
    assert float(rows(desk)[1]["pnl_pct"]) == pytest.approx(-12.9, abs=0.2)
    desk.consider(pool(pool="POOL2") | {"pool": "POOL"})
    assert "no re-entry" in rows(desk)[-1]["reason"]
    desk.now += 86400
    assert desk.risk("MINT")[0] > 0


def test_untraceable_wallets_pass_in_paper_mode_only(desk, fake):
    fake.busy.update({"w3", "w4"})
    assert not verdict(fake)[0]
    desk.scan()
    assert rows(desk)[0]["verdict"] == "BUY" and "not traceable for 2 of 10" in rows(desk)[0]["reason"]


def test_shared_funder_still_blocks_in_paper_mode(desk, fake):
    fake.busy.add("w3")
    fake.funders.update(w1="boss", w7="boss")
    desk.scan()
    assert "2 top holders funded by boss" in rows(desk)[0]["reason"]


def test_launch_slot_is_found_up_to_twenty_thousand_transactions_back(fake):
    def history(pages):
        left = [[{"slot": 9, "signature": "x"}] * 1000] * (pages - 1) + [[{"slot": 1, "signature": "x"}] * 4]
        real = Fake().signatures
        fake.signatures = lambda address, before=None: left.pop(0) if address == "MINT" else real(address)

    history(20)
    assert "4 transactions in the launch slot" in verdict(fake)[1]
    history(21)
    assert "too long" in verdict(fake)[1]


def test_never_averages_down(desk):
    desk.scan()
    desk.consider(pool())
    assert "never average down" in rows(desk)[-1]["reason"]


@pytest.mark.parametrize("factor, minutes, held", [(1.04, 19, True), (1.04, 20, False), (1.06, 20, True), (0.94, 20, True)])
def test_time_stop(desk, fake, factor, minutes, held):
    desk.scan()
    fake.price *= factor
    desk.now += minutes * 60
    desk.watch()
    assert ("MINT" in desk.state["positions"]) is held


def test_sells_half_at_fifty_percent_then_trails_the_rest(desk, fake):
    desk.scan()
    tokens = desk.state["positions"]["MINT"]["tokens"]
    fake.price *= 1.49
    desk.watch()
    assert desk.state["positions"]["MINT"]["tokens"] == tokens
    fake.price *= 1.52 / 1.49
    desk.watch()
    assert desk.state["positions"]["MINT"]["tokens"] == tokens - tokens // 2
    desk.now += 3600
    fake.price *= 2 / 1.52  # new high at 2x
    desk.watch()
    fake.price *= 0.81
    desk.watch()
    assert "MINT" in desk.state["positions"] and len(rows(desk)) == 2
    fake.price *= 0.98
    desk.watch()
    assert [r["verdict"] for r in rows(desk)] == ["BUY", "SELL HALF", "SELL"]
    # Half at 1.52x, half at 2 * 0.81 * 0.98 = 1.5876x.
    pnl = float(rows(desk)[-1]["pnl_pct"])
    assert pnl == pytest.approx(100 * ((1.52 + 1.5876) / 2 - 1), abs=0.3)
    assert float(rows(desk)[-1]["exit_price"]) / float(rows(desk)[-1]["entry_price"]) == pytest.approx(1.5538, abs=0.001)
    assert desk.equity() == pytest.approx(10 * LAMPORTS + pnl / 100 * (LAMPORTS // 5 + FEE_LAMPORTS), abs=20_000)
    assert "no re-entry" in desk.risk("MINT")[1]


def test_missed_half_sale_changes_nothing(desk, fake):
    desk.scan()
    before = desk.state["cash"]
    fake.price *= 1.6
    desk.fill = lambda *a: None
    desk.watch()
    assert desk.state["cash"] == before and desk.state["positions"]["MINT"]["trail_peak"] is None


def test_daily_loss_cap_blocks_entries_until_tomorrow(desk):
    desk.risk("X")
    desk.state["cash"] = int(desk.state["cash"] * 0.92)
    assert "daily loss cap" in desk.risk("X")[1]
    desk.now += 86400
    assert desk.risk("X")[0] > 0


def test_size_entry():
    assert size_entry(1000, 0) == 20
    assert size_entry(1000, -79) == 20
    assert size_entry(1000, -80) == 0
    assert size_entry(1049, 0) == 20  # rounds down, never above 2%


def test_should_exit():
    assert should_exit(100, 88, 1) == "STOP" and should_exit(100, 88.1, 1) is None
    assert should_exit(100, 104, 20) == "TIME" and should_exit(100, 104, 19.9) is None
    assert should_exit(100, 105, 20) is None and should_exit(100, 95, 20) is None


def test_stop_ignores_trading_costs(desk, fake):
    desk.scan()
    desk.state["positions"]["MINT"]["cost"] = int(desk.state["positions"]["MINT"]["cost"] * 1.03)
    fake.price *= 0.89  # 11% price drop, about 14% down after costs
    desk.watch()
    assert "MINT" in desk.state["positions"]


def test_executor_gives_up_after_one_retry(desk, fake):
    quotes = iter([100, 96, 100, 96, 100, 100])
    fake.quote = lambda *a, **k: {"outAmount": next(quotes)}
    assert desk.fill(WSOL, "MINT", 1) is None
    assert next(quotes) == 100


def test_unsellable_coin_becomes_a_total_loss(desk, fake):
    desk.scan()
    fake.error = NoRoute("x")
    desk.watch()
    desk.now += 300
    desk.watch()
    assert rows(desk)[-1]["pnl_pct"] == "-100.00"


def test_outage_never_closes_or_buys(desk, fake):
    desk.scan()
    fake.error = DataUnavailable("x")
    desk.watch()
    assert "MINT" in desk.state["positions"]
    for _ in range(4):
        desk.consider(pool(pool="POOL2"), desk.retry.get("POOL2", (0, 0))[1])
    assert "data unavailable" in rows(desk)[-1]["reason"]


def test_state_survives_restart_and_pools_are_logged_once(desk, fake):
    desk.scan()
    again = Desk(fake, 99, desk.state_file, desk.log_file, clock=lambda: DAY)
    assert again.state["positions"].keys() == {"MINT"}
    again.scan()
    assert len(rows(again)) == 1


def test_token_text_cannot_become_a_formula_or_new_row(desk):
    desk.log("=HYPERLINK(1)\nBUY", "MINT", "SKIP", "SCOUT")
    assert rows(desk)[0]["ticker"] == "'=HYPERLINK(1) BUY"


def test_shadow_follows_a_cluster_skip_without_touching_the_paper_account(desk, shadow, fake):
    fake.rug["graphInsidersDetected"] = 3
    cash = desk.state["cash"]
    desk.scan()
    assert [r["verdict"] for r in rows(desk)] == ["SKIP"]
    assert rows(shadow)[0]["mode"] == "SHADOW" and rows(shadow)[0]["verdict"] == "BUY"
    fake.price *= 0.87
    desk.watch()
    shadow.watch()
    assert float(rows(shadow)[1]["pnl_pct"]) < -12
    assert desk.state["cash"] == cash and not desk.state["positions"] and len(rows(desk)) == 1
    assert desk.risk("MINT")[0] > 0  # a shadow stop-out doesn't change paper decisions


@pytest.mark.parametrize(
    "change",
    [
        lambda f: None,  # a real paper buy
        lambda f: f.info.update(mintAuthority="a"),  # a SAFETY skip
        lambda f: f.pools[0].update(liquidity=10.0),  # a SCOUT skip
    ],
)
def test_shadow_ignores_everything_else(desk, shadow, fake, change):
    change(fake)
    desk.scan()
    assert len(rows(desk)) == 1 and not shadow.log_file.exists()


def test_shadow_price_outage_does_not_retry_or_relog_the_coin(desk, shadow, fake):
    fake.rug["graphInsidersDetected"] = 3
    shadow.fill = lambda *a: (_ for _ in ()).throw(DataUnavailable("x"))
    desk.scan()
    desk.scan()
    assert len(rows(desk)) == 1 and not desk.retry
    assert [r["verdict"] for r in rows(shadow)] == ["SKIP"]


def test_shadow_held_while_the_bot_was_off_is_voided(desk, shadow, fake):
    fake.rug["graphInsidersDetected"] = 3
    desk.scan()
    shadow.watch()
    desk.now += 3600
    fake.price *= 5
    shadow.watch()
    assert rows(shadow)[-1]["verdict"] == "VOID" and shadow.state["closed"] == []


def test_timed_run_keeps_watching_until_positions_close(desk, shadow, fake, monkeypatch):
    monkeypatch.setattr(bot, "WATCH_SECONDS", 0.01)
    monkeypatch.setattr(bot, "SCAN_SECONDS", 0.01)
    fake.rug["graphInsidersDetected"] = 3
    watch, count = shadow.watch, []

    def later():
        count.append(1)
        if len(count) == 50:
            fake.price *= 0.5
        watch()

    shadow.watch = later
    run(desk, 0.001)
    assert len(count) >= 50 and not shadow.state["positions"]
