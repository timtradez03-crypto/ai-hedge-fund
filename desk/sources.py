"""Read-only market and chain data. Nothing here can sign or send a transaction."""

import threading
import time

import requests

WSOL = "So11111111111111111111111111111111111111112"
GECKO = "https://api.geckoterminal.com/api/v2"
DEXSCREENER = "https://api.dexscreener.com"
JUPITER = "https://lite-api.jup.ag/swap/v1"
RUGCHECK = "https://api.rugcheck.xyz/v1"
RPC = "https://api.mainnet-beta.solana.com"

# Minimum seconds between requests to each free API.
SPACING = {GECKO: 12.0, DEXSCREENER: 0.3, JUPITER: 1.1, RUGCHECK: 1.0, RPC: 0.35}


class DataUnavailable(Exception):
    """The answer could not be fetched. Never the same thing as a pass."""


class NoRoute(Exception):
    """Jupiter answered, and there is no way to make this swap."""


class Sources:
    def __init__(self):
        self._local = threading.local()
        self._lock = threading.Lock()
        self._next = dict.fromkeys(SPACING, 0.0)

    def _wait(self, base):
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next[base])
            self._next[base] = at + SPACING[base]
        time.sleep(at - now)

    def _request(self, base, path="", params=None, body=None, attempts=3):
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
        error = "no attempt made"
        for attempt in range(attempts):
            self._wait(base)
            try:
                r = self._local.session.request("POST" if body is not None else "GET", base + path, params=params, json=body, timeout=15)
                if r.status_code == 200:
                    return r.json()
                error = f"HTTP {r.status_code}"
                if r.status_code == 400 and base == JUPITER:
                    code = str((r.json() or {}).get("errorCode", ""))
                    if code in ("NO_ROUTES_FOUND", "COULD_NOT_FIND_ANY_ROUTE", "TOKEN_NOT_TRADABLE"):
                        raise NoRoute(code)
                if r.status_code not in (429, 500, 502, 503, 504):
                    break
            except (requests.RequestException, ValueError) as e:
                error = type(e).__name__
            if attempt + 1 < attempts:
                time.sleep((15 if base == GECKO else 2) * (attempt + 1))
        raise DataUnavailable(f"{base.split('/')[2]}: {error}")

    def rpc(self, method, *params):
        out = self._request(RPC, body={"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)})
        if "result" not in out:
            raise DataUnavailable(f"rpc {method}: {str(out.get('error'))[:120]}")
        return out["result"]

    def new_pools(self, page=1):
        out = self._request(GECKO, "/networks/solana/new_pools", {"include": "base_token,dex", "page": page})
        tokens = {x["id"]: x["attributes"] for x in out.get("included", []) if x.get("type") == "token"}
        pools = []
        for p in out.get("data", []):
            base_id = p["relationships"]["base_token"]["data"]["id"]
            reserve = p["attributes"].get("reserve_in_usd")
            pools.append(
                {
                    "pool": p["attributes"]["address"],
                    "mint": base_id.split("_", 1)[1],
                    "ticker": tokens.get(base_id, {}).get("symbol") or p["attributes"]["name"].rsplit(" / ", 1)[0],
                    "dex": p["relationships"]["dex"]["data"]["id"],
                    "liquidity": float(reserve) if reserve is not None else None,
                }
            )
        return pools

    def pool_liquidity(self, pool):
        pairs = self._request(DEXSCREENER, f"/latest/dex/pairs/solana/{pool}").get("pairs") or []
        usd = (pairs[0].get("liquidity") or {}).get("usd") if pairs else None
        if usd is None:
            raise DataUnavailable("pool liquidity not indexed yet")
        return float(usd)

    def report(self, mint):
        return self._request(RUGCHECK, f"/tokens/{mint}/report")

    def same_ticker(self, ticker):
        return self._request(DEXSCREENER, "/latest/dex/search", {"q": ticker}).get("pairs") or []

    def mint_info(self, mint):
        value = self.rpc("getAccountInfo", mint, {"encoding": "jsonParsed"})["value"]
        try:
            return value["data"]["parsed"]["info"]
        except (TypeError, KeyError):
            raise DataUnavailable("mint account not readable") from None

    def token_supply(self, mint):
        return int(self.rpc("getTokenSupply", mint)["value"]["amount"])

    def signatures(self, address, before=None):
        opts = {"limit": 1000}
        if before:
            opts["before"] = before
        return self.rpc("getSignaturesForAddress", address, opts)

    def transaction(self, signature):
        tx = self.rpc("getTransaction", signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0})
        if tx is None:
            raise DataUnavailable("transaction not found")
        return tx

    def quote(self, sell, buy, amount, slippage_bps=300):
        params = {"inputMint": sell, "outputMint": buy, "amount": int(amount), "slippageBps": slippage_bps}
        return self._request(JUPITER, "/quote", params)

    def simulate_sell(self, holder, mint, amount):
        """Simulate a real holder selling `amount`. Returns (error, lamports received, lamports quoted).

        The transaction is unsigned and only ever passed to simulateTransaction.
        """
        quote = self.quote(mint, WSOL, amount)
        swap = self._request(JUPITER, "/swap", body={"quoteResponse": quote, "userPublicKey": holder, "wrapAndUnwrapSol": True})
        opts = {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "processed"}
        value = self.rpc("simulateTransaction", swap["swapTransaction"], opts)["value"]
        if value.get("err"):
            return str(value["err"])[:100], 0, int(quote["outAmount"])
        if not value.get("preBalances") or not value.get("postBalances"):
            raise DataUnavailable("simulation returned no balances")
        # Account 0 is the fee payer, which is the holder.
        return None, value["postBalances"][0] - value["preBalances"][0] + int(value["fee"]), int(quote["outAmount"])
