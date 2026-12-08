#!/usr/bin/env python3
"""
TCG Deals bot: finds cards to buy on TCGplayer and resell on eBay.
Runs on GitHub Actions and writes docs/deals.json for the web app.
Keys come from GitHub Secrets (EBAY_CLIENT_ID, EBAY_CLIENT_SECRET).
"""
import base64
import csv
import json
import os
import pathlib
import re
import statistics
import sys
import time
from datetime import date

import requests
from datetime import datetime, timezone
from urllib.parse import quote_plus


def load_env(filename: str = "ebay_keys.env"):
    """Load KEY=VALUE lines from a file next to this script (no extra packages)."""
    base = pathlib.Path(__file__).parent if "__file__" in globals() else pathlib.Path(".")
    f = base / filename
    if not f.exists():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

# ----------------------------- CONFIG ---------------------------------
GAMES = {1: "Magic", 2: "Yu-Gi-Oh", 3: "Pokemon"}  # TCGCSV category IDs

RECENT_SETS = 30          # newest N sets per game (0 = all sets; thousands of requests)
MIN_TCG_PRICE = 15.00     # ignore cheap cards (fees eat the margin)
MAX_TCG_PRICE = 300.00
TOP_N_PER_GAME = 100      # eBay API has daily call limits, so only check the top N
MIN_PROFIT = 5.00         # dollars, after fees and shipping
MIN_MARGIN = 0.15         # profit / total buy cost
MAX_MARGIN = 1.50        # above this is almost always a bad match; skip it
MIN_COMPS = 3             # eBay listings needed to trust a price

EBAY_FEE_RATE = 0.1325    # check your category's current final value fee
EBAY_FEE_FIXED = 0.30
TCG_SHIP_IN = 1.50        # what you pay to receive a card (varies by seller)


def ship_out(price: float) -> float:
    """What you pay to ship a sold card (plain envelope vs bubble mailer)."""
    return 1.50 if price < 20 else 4.50


# Listings with these words are not comparable to a raw near-mint single.
BAD_WORDS = re.compile(
    r"\b(proxy|custom|reprint|fake|replica|lot|bundle|psa|bgs|cgc|sgc|graded|"
    r"damaged|heavily played|hp|poor|digital|code|sleeve|binder|playmat|"
    r"japanese|korean|chinese|german|french|italian|spanish|portuguese)\b",
    re.I,
)

TCGCSV = "https://tcgcsv.com/tcgplayer"
CACHE = pathlib.Path("cache")
CACHE.mkdir(exist_ok=True)
HEADERS = {"User-Agent": "tcg-ebay-arbitrage-personal/0.1"}


# ----------------------------- TCGCSV ---------------------------------
def get_json(url: str, cache_name: str | None = None):
    """GET JSON, caching per day so reruns don't hammer TCGCSV."""
    if cache_name:
        f = CACHE / f"{date.today()}_{cache_name}.json"
        if f.exists():
            return json.loads(f.read_text())
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    data = r.json()
    if cache_name:
        f.write_text(json.dumps(data))
    time.sleep(0.1)
    return data


def load_candidates(cat_id: int):
    """Return TCGplayer singles worth checking on eBay."""
    groups = get_json(f"{TCGCSV}/{cat_id}/groups", f"{cat_id}_groups")["results"]
    groups.sort(key=lambda g: g.get("publishedOn") or "", reverse=True)
    if RECENT_SETS:
        groups = groups[:RECENT_SETS]

    out = []
    for g in groups:
        gid = g["groupId"]
        try:
            prods = get_json(f"{TCGCSV}/{cat_id}/{gid}/products", f"{cat_id}_{gid}_p")["results"]
            prices = get_json(f"{TCGCSV}/{cat_id}/{gid}/prices", f"{cat_id}_{gid}_pr")["results"]
        except requests.RequestException as e:
            print(f"  skip set {g.get('name')}: {e}")
            continue

        by_id = {p["productId"]: p for p in prods}
        for pr in prices:
            p = by_id.get(pr["productId"])
            low = pr.get("lowPrice")
            if not p or low is None or not (MIN_TCG_PRICE <= low <= MAX_TCG_PRICE):
                continue
            ext = {e["name"]: e["value"] for e in p.get("extendedData", [])}
            number = ext.get("Number")
            if not number:  # no card number -> probably sealed product, skip
                continue
            out.append(
                {
                    "game": GAMES[cat_id],
                    "set": g["name"],
                    "name": p["name"],
                    "clean_name": p.get("cleanName") or p["name"],
                    "number": number,
                    "printing": pr.get("subTypeName", ""),
                    "tcg_low": low,
                    "tcg_market": pr.get("marketPrice") or low,
                    "url": p.get("url", ""),
                }
            )
    out.sort(key=lambda c: c["tcg_market"], reverse=True)
    return out[:TOP_N_PER_GAME]


# ------------------------------ eBay ----------------------------------
class Ebay:
    def __init__(self, client_id: str, secret: str):
        self.auth = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        self.token = None
        self.expires = 0

    def _token(self) -> str:
        if self.token and time.time() < self.expires - 60:
            return self.token
        r = requests.post(
            "https://api.ebay.com/identity/v1/oauth2/token",
            headers={
                "Authorization": f"Basic {self.auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            },
            timeout=30,
        )
        if not r.ok:
            raise RuntimeError(f"eBay login failed ({r.status_code}): {r.text}")
        j = r.json()
        self.token, self.expires = j["access_token"], time.time() + j["expires_in"]
        return self.token

    def search(self, query: str, limit: int = 50):
        r = requests.get(
            "https://api.ebay.com/buy/browse/v1/item_summary/search",
            headers={
                "Authorization": f"Bearer {self._token()}",
                "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
            },
            params={
                "q": query,
                "category_ids": "183454",  # CCG Individual Cards
                "filter": "buyingOptions:{FIXED_PRICE}",
                "sort": "price",
                "limit": limit,
            },
            timeout=30,
        )
        r.raise_for_status()
        time.sleep(0.2)
        return r.json().get("itemSummaries", [])


def comparable_price(card: dict, items: list):
    """Median of the cheapest few matching listings, plus how many matched."""
    words = [w for w in re.split(r"\W+", card["clean_name"].lower()) if len(w) > 2]
    prices = []
    for it in items:
        title = it.get("title", "")
        if BAD_WORDS.search(title):
            continue
        t = title.lower()
        if not all(w in t for w in words):
            continue
        try:
            prices.append(float(it["price"]["value"]))
        except (KeyError, ValueError):
            continue
    if len(prices) < MIN_COMPS:
        return None, len(prices)
    prices.sort()
    # Drop the very cheapest (often mislabeled/damaged), take the next few.
    window = prices[1:6] if len(prices) > MIN_COMPS else prices
    return statistics.median(window), len(prices)


def profit(buy: float, sell: float):
    cost = buy + TCG_SHIP_IN
    net = sell * (1 - EBAY_FEE_RATE) - EBAY_FEE_FIXED - ship_out(sell)
    return net - cost, (net - cost) / cost


# ------------------------------ main ----------------------------------
def main():
    cid, sec = os.getenv("EBAY_CLIENT_ID"), os.getenv("EBAY_CLIENT_SECRET")
    if not cid or not sec:
        print("Set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET first.")
        return
    ebay = Ebay(cid, sec)
    try:
        ebay._token()
        print("eBay login OK")
    except RuntimeError as e:
        print(f"\n{e}\n\nFix the eBay keys first, then run again.")
        return

    results = []
    for cat_id, game in GAMES.items():
        print(f"\n== {game}: loading TCGplayer prices ==")
        cards = load_candidates(cat_id)
        print(f"  {len(cards)} candidates; checking eBay...")
        for c in cards:
            q = f"{c['clean_name']} {c['number'].split('/')[0]}"
            try:
                items = ebay.search(q)
            except requests.RequestException as e:
                print(f"  eBay error on {q!r}: {e}")
                continue
            sell, n = comparable_price(c, items)
            if sell is None:
                continue
            p, m = profit(c["tcg_low"], sell)
            if p >= MIN_PROFIT and MIN_MARGIN <= m <= MAX_MARGIN:
                qs = quote_plus(q)
                results.append({**c, "ebay_price": round(sell, 2), "comps": n,
                                "profit": round(p, 2), "margin": round(m, 3),
                                "ebay_url": f"https://www.ebay.com/sch/i.html?_nkw={qs}",
                                "ebay_sold_url": f"https://www.ebay.com/sch/i.html?_nkw={qs}&LH_Sold=1&LH_Complete=1"})

    results.sort(key=lambda r: r["profit"], reverse=True)

    out_dir = pathlib.Path("docs")
    out_dir.mkdir(exist_ok=True)
    (out_dir / "deals.json").write_text(json.dumps({
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "deals": results,
    }, indent=1))

    if results:
        with open("opportunities.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=results[0].keys())
            w.writeheader()
            w.writerows(results)

    print(f"\n{len(results)} opportunities (saved to docs/deals.json)\n")
    for r in results[:25]:
        print(f"{r['game']:9} {r['name'][:38]:38} {r['set'][:22]:22} "
              f"buy ${r['tcg_low']:>6.2f}  sell ~${r['ebay_price']:>6.2f}  "
              f"profit ${r['profit']:>6.2f} ({r['margin']:.0%})  comps={r['comps']}")

    hook = os.getenv("DISCORD_WEBHOOK")
    if hook and results:
        lines = [f"**{r['name']}** ({r['set']}): buy ${r['tcg_low']} -> sell ~${r['ebay_price']}, "
                 f"profit ${r['profit']}" for r in results[:10]]
        requests.post(hook, json={"content": "\n".join(lines)[:1900]}, timeout=15)


if __name__ == "__main__":
    main()
