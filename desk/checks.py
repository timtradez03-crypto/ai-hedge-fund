"""SCOUT, SAFETY and CLUSTER: the owner's filters, run in order, first non-green stops.

A check returns (status, reason). UNKNOWN means the data can't prove a pass, and
is treated like red. DataUnavailable means a fetch failed and may be retried.
"""

from collections import Counter
from pathlib import Path

import yaml

from desk.sources import DataUnavailable, NoRoute, WSOL

GREEN, RED, UNKNOWN = "green", "red", "unknown"
FILTERS_FILE = Path(__file__).with_name("filters.yaml")

MAX_TAX = 0.01
SYSTEM_PROGRAM = "11111111111111111111111111111111"
# Token-2022 extensions that cannot block or tax a sale.
HARMLESS_EXTENSIONS = {"metadataPointer", "tokenMetadata", "groupPointer", "groupMemberPointer", "tokenGroup", "tokenGroupMember", "mintCloseAuthority"}

# How "bundled" and "already ran" are measured. The owner's rules name these
# patterns without numbers, so these thresholds are the desk's reading of them.
SAME_SLOT_TXS = 4  # successful transactions in the launch slot, creation included
SAME_SIZE_WALLETS = 3  # holders whose balances match within SAME_SIZE_TOLERANCE
SAME_SIZE_TOLERANCE = 0.001
SHARED_FUNDER_WALLETS = 2
TRACED_WALLETS = 20
MINT_HISTORY_PAGES = 20  # of 1,000 transactions each
RAN_VOLUME_24H = 100_000
RAN_FDV, RAN_LIQUIDITY = 1_000_000, 50_000


class Candidate:
    """One pool, with data fetched once and only when a check needs it."""

    def __init__(self, sources, pool, position_lamports, paper=False):
        self.sources, self.pool, self.position_lamports = sources, pool, position_lamports
        self.paper = paper  # only paper mode lets untraceable wallets through CLUSTER
        self.mint = pool["mint"]
        self.passed = set()  # names of the filters that came back green
        self._mint_info = self._report = None

    @property
    def mint_info(self):
        if self._mint_info is None:
            self._mint_info = self.sources.mint_info(self.mint)
        return self._mint_info

    @property
    def supply(self):
        supply = int(self.mint_info["supply"])
        if supply <= 0:
            raise DataUnavailable("mint supply is zero")
        return supply

    @property
    def report(self):
        if self._report is None:
            report = self.sources.report(self.mint)
            if not report.get("topHolders") or not report.get("markets"):
                raise DataUnavailable("RugCheck has not indexed holders or market yet")
            self._report = report
        return self._report

    @property
    def holders(self):
        """[(owner, amount)] largest first, without the liquidity pools."""
        known = self.report.get("knownAccounts") or {}
        pools = {k for k, v in known.items() if (v or {}).get("type") == "AMM"} | {self.pool["pool"]}
        totals = Counter()
        for h in self.report["topHolders"]:
            if h.get("owner") not in pools:
                totals[h.get("owner")] += int(h["amount"])
        return totals.most_common()


def compare(value, rule):
    """Apply a rule such as '<= 25' or a plain number, which means exactly that."""
    parts = str(rule).split()
    op, limit = parts if len(parts) == 2 else ("==", parts[0])
    limit = float(limit)
    return {"<=": value <= limit, ">=": value >= limit, "==": value == limit}[op]


def numeric(value, rule, label):
    return (GREEN if compare(value, rule) else RED), f"{label} {value:.1f}, need {rule}"


def liquidity_usd(c, rule):
    if c.pool["dex"] not in ("pump-fun", "pumpswap"):
        return RED, f"out of scope ({c.pool['dex']})"
    if c.pool["liquidity"] is None and c.pool["dex"] == "pumpswap":
        c.pool["liquidity"] = c.sources.pool_liquidity(c.pool["pool"])
    if c.pool["liquidity"] is None:
        return UNKNOWN, "liquidity not reported"
    return numeric(c.pool["liquidity"], rule, "liquidity USD")


def _authority(name):
    def check(c, rule):
        if name not in c.mint_info:
            return UNKNOWN, f"{name} not reported"
        return (GREEN, "revoked") if c.mint_info[name] is None else (RED, f"{name} still active")

    return check


def lp_burned_pct(c, rule):
    if c.pool["dex"] == "pump-fun":
        return RED, "still on the bonding curve, no LP to burn"
    market = next((m for m in c.report["markets"] if m.get("pubkey") == c.pool["pool"]), None)
    reserve = int(((market or {}).get("lp") or {}).get("reserveSupply") or 0)
    if not market or market.get("mintLP") in (None, "", SYSTEM_PROGRAM) or reserve <= 0:
        raise DataUnavailable("LP data not indexed yet")
    left = c.sources.token_supply(market["mintLP"])
    return numeric(100 * max(0, reserve - left) / reserve, rule, "LP burned %")


def top10_pct(c, rule):
    return numeric(100 * sum(a for _, a in c.holders[:10]) / c.supply, rule, "top-10 holders %")


def dev_wallet_pct(c, rule):
    if not c.report.get("creator"):
        return UNKNOWN, "dev wallet not identified"
    held = max(int(c.report.get("creatorBalance") or 0), dict(c.holders).get(c.report["creator"], 0))
    return numeric(100 * held / c.supply, rule, "dev wallet %")


def sell_sim(c, rule):
    for ext in c.mint_info.get("extensions") or []:
        name = ext.get("extension")
        if name == "transferFeeConfig":
            state = ext["state"]
            bps = max(int(state[k]["transferFeeBasisPoints"]) for k in ("olderTransferFee", "newerTransferFee"))
            if bps > MAX_TAX * 10_000:
                return RED, f"transfer tax {bps / 100:.1f}%"
        elif name not in HARMLESS_EXTENSIONS:
            return RED, f"token extension {name} can block or tax a sale"
    try:
        amount = int(c.sources.quote(WSOL, c.mint, c.position_lamports)["outAmount"])
        sellers = [owner for owner, held in c.holders if held >= amount][:4]
        best, failure = None, "no holder large enough to simulate"
        for seller in sellers:
            try:
                error, received, quoted = c.sources.simulate_sell(seller, c.mint, amount)
            except DataUnavailable as e:
                failure = str(e)
                continue
            if error:
                failure = error
                continue
            # Price moves between quote and simulation, so take the best of a few.
            tax = max(0.0, 1 - received / quoted)
            best = tax if best is None else min(best, tax)
            if best <= MAX_TAX:
                return GREEN, f"sell simulation tax {best:.1%}"
    except NoRoute as e:
        return RED, f"no sell route ({e})"
    if best is not None:
        return RED, f"sell simulation tax {best:.1%}"
    return UNKNOWN, f"sell simulation failed: {failure}"


def _launch_slot_txs(c):
    """Successful transactions in the slot the mint was created, or None if too far back."""
    history, before = [], None
    for _ in range(MINT_HISTORY_PAGES):
        page = c.sources.signatures(c.mint, before)
        history += page
        if len(page) < 1000:
            if not history:
                raise DataUnavailable("no mint history")
            first = history[-1]["slot"]
            return sum(1 for s in history if s["slot"] == first and not s.get("err"))
        before = page[-1]["signature"]
    return None


def _funder(c, wallet):
    """Who first funded `wallet`. None if its history is too long to reach the start."""
    history = c.sources.signatures(wallet)
    if len(history) >= 1000 or not history:
        return None
    message = c.sources.transaction(history[-1]["signature"])["transaction"]["message"]
    for ix in message["instructions"]:
        info = (ix.get("parsed") or {}).get("info") if isinstance(ix.get("parsed"), dict) else None
        if ix.get("programId") == SYSTEM_PROGRAM and info and wallet in (info.get("destination"), info.get("newAccount")):
            return info.get("source")
    payer = message["accountKeys"][0]["pubkey"]
    return payer if payer != wallet else None


def bundled_wallets(c, rule):
    if c.report.get("insiderNetworks") or c.report.get("graphInsidersDetected"):
        return RED, "RugCheck found an insider network"
    amounts = [a for _, a in c.holders[:20]]
    for a in amounts:
        same = sum(1 for b in amounts if abs(a - b) <= SAME_SIZE_TOLERANCE * a)
        if same >= SAME_SIZE_WALLETS:
            return RED, f"{same} holders with matching balances ({100 * a / c.supply:.2f}% each)"
    launch = _launch_slot_txs(c)
    if launch is not None and launch >= SAME_SLOT_TXS:
        return RED, f"{launch} transactions in the launch slot"
    funders, untraced = Counter(), 0
    for wallet, _ in c.holders[:TRACED_WALLETS]:
        funder = _funder(c, wallet)
        if funder is None:
            untraced += 1
            continue
        funders[funder] += 1
        if funders[funder] >= SHARED_FUNDER_WALLETS:
            return RED, f"{funders[funder]} top holders funded by {funder}"
    if launch is None:
        return UNKNOWN, "mint history too long to check the launch slot"
    if untraced:
        reason = f"funding source not traceable for {untraced} of {min(TRACED_WALLETS, len(c.holders))} top holders"
        return (GREEN if c.paper else UNKNOWN), reason
    return GREEN, "all top holders traced"


def _normal(ticker):
    return "".join(ch for ch in ticker.upper() if ch.isalnum())


def copycat_ticker(c, rule):
    ticker = _normal(c.pool["ticker"])
    if not ticker:
        return UNKNOWN, "ticker has no letters or digits to compare"
    pairs = c.sources.same_ticker(c.pool["ticker"])
    for p in pairs:
        base = p.get("baseToken") or {}
        if base.get("address") == c.mint or _normal(base.get("symbol") or "") != ticker:
            continue
        volume = (p.get("volume") or {}).get("h24") or 0
        liquidity = (p.get("liquidity") or {}).get("usd") or 0
        if volume >= RAN_VOLUME_24H or ((p.get("fdv") or 0) >= RAN_FDV and liquidity >= RAN_LIQUIDITY):
            return RED, f"same ticker already ran on {p.get('chainId')} ({base.get('address')})"
    return GREEN, "no earlier runner with this ticker"


# filter name -> (agent, check, accepted rule values; None means a number)
CHECKS = {
    "liquidity_usd": ("SCOUT", liquidity_usd, None),
    "mint_authority": ("SAFETY", _authority("mintAuthority"), "revoked"),
    "freeze_authority": ("SAFETY", _authority("freezeAuthority"), "revoked"),
    "lp_burned_pct": ("SAFETY", lp_burned_pct, None),
    "top10_pct": ("SAFETY", top10_pct, None),
    "dev_wallet_pct": ("SAFETY", dev_wallet_pct, None),
    "sell_sim": ("SAFETY", sell_sim, "pass"),
    "bundled_wallets": ("CLUSTER", bundled_wallets, "none"),
    "copycat_ticker": ("CLUSTER", copycat_ticker, False),
}


def load_filters(path=FILTERS_FILE):
    """Read the owner's filters. Refuse to start on anything missing or not understood."""
    config = yaml.safe_load(Path(path).read_text())
    filters = [next(iter(f.items())) for f in config["filters"]]
    names = [n for n, _ in filters]
    if sorted(names) != sorted(CHECKS):
        raise ValueError(f"filters.yaml must list each of these once: {', '.join(CHECKS)}")
    for name, rule in filters:
        accepted = CHECKS[name][2]
        if accepted is None:
            compare(0.0, rule)
        elif rule != accepted:
            raise ValueError(f"{name}: {rule!r} is not supported, expected {accepted!r}")
    if config.get("verdict") != {"all_green": "send_to_risk", "any_red": "skip_and_log"}:
        raise ValueError("filters.yaml has an unsupported verdict section")
    return filters


def stopped_by_cluster_only(candidate):
    """Every SCOUT and SAFETY filter was green, and a CLUSTER one was not."""
    return candidate.passed >= {n for n, c in CHECKS.items() if c[0] != "CLUSTER"} and candidate.passed != set(CHECKS)


def evaluate(candidate, filters):
    """(all green?, reason). Stops at the first filter that isn't green."""
    note = ""
    for name, rule in filters:
        agent, check, _ = CHECKS[name]
        status, reason = check(candidate, rule)
        if status != GREEN:
            return False, f"{agent} {status} [{name}]: {reason}"
        candidate.passed.add(name)
        if name == "bundled_wallets":
            note = reason
    return True, f"SCOUT, SAFETY and CLUSTER green ({note})"
