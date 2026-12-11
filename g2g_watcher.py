"""
G2G Fortnite account watcher -> Discord webhook alert (prices shown in SEK)

Setup:
    pip install requests beautifulsoup4

Run:
    python g2g_watcher.py --test          # sends a test message to your Discord (checks webhook + ping)
    python g2g_watcher.py --dry-run       # one check: prints what it sees, sends nothing
    python g2g_watcher.py                 # run the watcher
    python g2g_watcher.py --once          # one real check, then exit (used by GitHub)
    python g2g_watcher.py --once --for 240  # keep checking for ~240 seconds, then exit (used by GitHub)
    python g2g_watcher.py --max 80        # same, but with a different max price for this run
"""
import json
from datetime import datetime, timezone
import os
import random
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup

# =====================================================================
#  SETTINGS
# =====================================================================
# Never write these here. They are read from GitHub secrets (environment variables).
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
DISCORD_USER_ID = os.environ.get("DISCORD_USER_ID", "").strip()

# --- price limit: you get pinged for any NEW listing at or below MAX_PRICE ---
MAX_PRICE = 60              # <<< CHANGE THIS any time (or run with: --max 80)
MIN_PRICE = 0               # optional: raise it to ignore suspiciously cheap listings
PRICE_CURRENCY = "USD"      # the currency MAX_PRICE / MIN_PRICE are in: "USD" or "SEK"
                            # (alerts always show the price in SEK either way)

# False = the first check only memorises what's already listed, and you're pinged
#         only for listings that show up AFTER that.
# True  = the first check also pings you for everything already listed under your max.
ALERT_EXISTING_ON_START = False

CHECK_EVERY = 60            # seconds between checks (a few random seconds get added)
MATCH_AGAINST = "title"     # "title" = listing name only, "card" = whole card (incl. seller name etc.)
FALLBACK_USD_SEK = 9.5      # only used if the exchange-rate lookup fails

# Each watch = one G2G search + its own name filters. Add as many as you like.
# A watch can also set its own "max_price" / "min_price" to override the global ones above.
# Word matching is a plain "contains" check: case-insensitive, "-" counts as a space,
# and fancy unicode letters (like 𝗚𝗔𝗟𝗔𝗫𝗬) are treated as normal letters.
WATCHES = [
    {
        "name": "Galaxy full access",
        "emoji": "🌌", "color": 0x9B59B6,           # shown on the Discord alert (purple)
        "webhook_env": "WEBHOOK_GALAXY",           # optional: own Discord channel (GitHub secret name); empty = main channel
        "query": "Galaxy skin",                    # what gets typed into G2G's search box
        "must_contain": ["galaxy", "full access"], # ALL of these must be in the listing name
        "any_of": [],                              # at least ONE of these (empty = no check), e.g. ["all platforms", "pc"]
        "must_not_contain": [],                    # NONE of these, e.g. ["abandoned", "ps4"]
    },
    {
        "name": "Ikonik",
        "emoji": "🎸", "color": 0xE74C3C,           # red
        "webhook_env": "WEBHOOK_IKONIK",
        "query": "Ikonik skin",
        "must_contain": ["ikonik", "full access"],
        "any_of": [],
        "must_not_contain": [],
    },
    {
        "name": "Black Knight full access",
        "emoji": "⚔️", "color": 0x3498DB,           # blue
        "webhook_env": "WEBHOOK_BLACKKNIGHT",
        "query": "Black Knight",
        "must_contain": ["black knight", "full access"],
        "any_of": [],
        "must_not_contain": [],
    },
    # {
    #     "name": "Renegade Raider",
    #     "emoji": "🪖", "color": 0x2ECC71,         # optional: emoji + colour (hex) for its alerts
    #     "webhook_env": "WEBHOOK_RENEGADE",       # optional: its own channel
    #     "query": "Renegade Raider",
    #     "max_price": 100,                        # overrides MAX_PRICE for this watch only
    #     "must_contain": ["renegade raider"],
    #     "any_of": ["full access"],
    #     "must_not_contain": ["banned"],
    # },
]
# =====================================================================

BASE = "https://www.g2g.com"
SEEN_FILE = Path("seen_offers.json")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
OFFER_LINK = 'a[href*="/categories/fn-account/offer/"]'
PRICE_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(USD|EUR|SEK|GBP|NOK|DKK|CAD|AUD|CHF)\b")
SOLD_RE = re.compile(r"(\d[\d,]*)\s+Sold\b")


# ---------------------------------------------------------------- helpers
def norm(s):
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"[\s\-_]+", " ", s).strip()


def fmt_sek(x):
    return f"{round(x):,}".replace(",", " ") + " kr"


_rates = {"ts": 0.0, "data": None}


def get_rates():
    """USD-based exchange rates, cached for an hour."""
    if _rates["data"] and time.time() - _rates["ts"] < 3600:
        return _rates["data"]
    sources = [
        ("https://open.er-api.com/v6/latest/USD", lambda j: j["rates"]),
        ("https://api.frankfurter.app/latest?from=USD", lambda j: {**j["rates"], "USD": 1.0}),
    ]
    for url, extract in sources:
        try:
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            rates = extract(r.json())
            if "SEK" in rates:
                _rates["ts"], _rates["data"] = time.time(), rates
                return rates
        except Exception as e:
            print("Exchange rate lookup failed:", url, e)
    return _rates["data"]  # stale rates (or None) if both failed


def convert(amount, src, dst):
    if src == dst:
        return amount
    rates = get_rates()
    if rates and src in rates and dst in rates:
        return amount / rates[src] * rates[dst]
    if (src, dst) == ("USD", "SEK"):
        return amount * FALLBACK_USD_SEK
    if (src, dst) == ("SEK", "USD"):
        return amount / FALLBACK_USD_SEK
    return None


# ---------------------------------------------------------------- scraping
def offer_id_from(link):
    return link["href"].rstrip("/").split("/")[-1]


def find_card(link, offer_id):
    """Climb from a link to the biggest element that contains only this one offer."""
    card = link
    while card.parent is not None:
        ids = {offer_id_from(a) for a in card.parent.select(OFFER_LINK)}
        if ids != {offer_id}:
            break
        card = card.parent
    return card


def fetch_offers(query):
    url = f"{BASE}/categories/fn-account?q={quote_plus(query)}&sort=lowest_price"
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    r.encoding = "utf-8"
    soup = BeautifulSoup(r.text, "html.parser")

    offers = {}
    for link in soup.select(OFFER_LINK):
        oid = offer_id_from(link)
        if oid in offers:
            continue
        card = find_card(link, oid)
        strings = [s for s in card.stripped_strings if not s.startswith("http")]
        text = " ".join(strings)
        found = PRICE_RE.findall(text)
        if not found or not strings:
            continue
        amount, cur = found[-1]  # the price sits at the end of the card

        # seller = text of the card's non-offer link(s)
        seller_parts = [
            t for a in card.select("a") if "/offer/" not in a.get("href", "")
            for t in a.stripped_strings
        ]
        seller_text = set(seller_parts)
        # listing title = longest text in the card, ignoring the seller and the price
        candidates = [s for s in strings if s not in seller_text and not PRICE_RE.fullmatch(s)]
        sold = SOLD_RE.search(text)

        offers[oid] = {
            "id": oid,
            "title": max(candidates or strings, key=len),
            "card": text,
            "amount": float(amount.replace(",", "")),
            "currency": cur,
            "seller": " ".join(seller_parts),
            "sold": sold.group(1) if sold else "",
            "is_new": any(s.lower() == "new listing" for s in strings),
            "url": f"{BASE}/categories/fn-account/offer/{oid}",
        }
    return list(offers.values())


# ---------------------------------------------------------------- filtering
def name_matches(watch, o):
    hay = norm(o["title"] if MATCH_AGAINST == "title" else o["card"])
    must = [norm(w) for w in watch.get("must_contain", [])]
    any_of = [norm(w) for w in watch.get("any_of", [])]
    banned = [norm(w) for w in watch.get("must_not_contain", [])]
    if not all(w in hay for w in must):
        return False
    if any_of and not any(w in hay for w in any_of):
        return False
    if any(w in hay for w in banned):
        return False
    return True


# ---------------------------------------------------------------- discord
def post_discord(content, embed=None, url=None):
    """Send one message. Retries if Discord says 'slow down'."""
    payload = {
        "content": content[:1900],
        # only ever ping YOU - a seller typing @everyone in a listing title can't trigger a mass ping
        "allowed_mentions": {"users": [DISCORD_USER_ID]} if DISCORD_USER_ID else {"parse": []},
    }
    if embed:
        payload["embeds"] = [embed]
    for _ in range(3):
        r = requests.post(url or WEBHOOK_URL, json=payload, timeout=10)
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 2))
            except Exception:
                wait = 2.0
            time.sleep(wait + 0.5)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Discord kept rate-limiting the webhook")


def notify(watch, o, sek):
    ping = f"<@{DISCORD_USER_ID}> " if DISCORD_USER_ID else ""
    emoji = watch.get("emoji", "🚨")
    fields = [{
        "name": "Price",
        "value": f"**{fmt_sek(sek)}**\n{o['amount']:,.2f} {o['currency']}",
        "inline": True,
    }]
    if o["seller"]:
        fields.append({"name": "Seller", "value": o["seller"][:200], "inline": True})
    if o["sold"]:
        fields.append({"name": "Sold", "value": o["sold"], "inline": True})
    embed = {
        "title": f"{emoji} {watch['name']}",
        "url": o["url"],                       # clicking the title opens the listing
        "description": f"{o['title'][:300]}\n\n[Open listing]({o['url']})",
        "color": watch.get("color", 0xE67E22),
        "fields": fields,
        "footer": {"text": "🆕 New listing" if o["is_new"] else "G2G"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    # the plain line is what shows in phone notifications and carries the @ping
    hook = os.environ.get(watch.get("webhook_env", ""), "").strip() or WEBHOOK_URL
    post_discord(f"{ping}{emoji} **{watch['name']}** - **{fmt_sek(sek)}**", embed, hook)
    time.sleep(1)  # stay under Discord's webhook rate limit if several hit at once


# ---------------------------------------------------------------- main loop
def load_seen():
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text())
    return {}


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(seen))


def run_cycle(seen, dry_run=False):
    pages = {}
    ok = True
    for watch in WATCHES:
        q = watch["query"]
        if q not in pages:
            if pages:
                time.sleep(2)
            try:
                pages[q] = fetch_offers(q)
            except Exception as e:
                print(f"[{watch['name']}] fetch failed: {e}")
                pages[q] = None
        offers = pages[q]
        if offers is None:
            ok = False
            continue

        max_price = watch.get("max_price", MAX_PRICE)
        min_price = watch.get("min_price", MIN_PRICE)
        base_key = f"__baseline__:{watch['name']}"
        first_run = (not dry_run) and (not ALERT_EXISTING_ON_START) and base_key not in seen
        baselined = 0

        if not offers:
            # Don't mark the baseline here: if G2G just blocked us, we don't want to
            # treat every existing listing as "new" once it starts working again.
            print(f"[{watch['name']}] no listings found (empty search, blocked, or page layout changed)")
            ok = False
            continue

        if dry_run:
            print(f"\n== {watch['name']} (max {max_price:g} {PRICE_CURRENCY}) ==")

        for o in offers:
            price = convert(o["amount"], o["currency"], PRICE_CURRENCY)
            sek = convert(o["amount"], o["currency"], "SEK")
            if price is None or sek is None:
                print(f"Skipping {o['url']}: can't convert {o['currency']}")
                continue
            name_ok = name_matches(watch, o)
            price_ok = min_price <= price <= max_price

            if dry_run:
                if name_ok and price_ok:
                    status = "✅ WOULD ALERT"
                else:
                    status = f"· name {'ok' if name_ok else 'no'} / price {'ok' if price_ok else 'no'}"
                print(
                    f"{status:<30} {fmt_sek(sek):>9} ({o['amount']:,.2f} {o['currency']})  "
                    f"{o['title'][:60]}  | {o['seller']}"
                )
                continue

            if not (name_ok and price_ok):
                continue
            key = f"{watch['name']}:{o['id']}"
            if first_run:
                seen[key] = o["amount"]
                baselined += 1
                continue
            if key in seen and o["amount"] >= seen[key]:
                continue  # already alerted at this price (or lower)
            notify(watch, o, sek)
            seen[key] = o["amount"]
            save_seen(seen)
            print("Alerted:", o["url"])

        if first_run:
            seen[base_key] = True
            save_seen(seen)
            print(
                f"[{watch['name']}] first check: {baselined} matching listing(s) already up, "
                "not pinging for those. You'll be pinged for new ones."
            )
    return ok


def run_session(seen, duration):
    """Check once, or keep checking every CHECK_EVERY seconds until `duration` seconds have passed.
    Returns True if at least one full check went through without problems."""
    deadline = time.time() + duration
    any_ok = False
    while True:
        try:
            if run_cycle(seen):
                any_ok = True
        except Exception as e:
            print("Error:", e)
        wait = CHECK_EVERY + random.uniform(0, 10)
        if time.time() + wait >= deadline:
            return any_ok
        time.sleep(wait)


def main():
    global MAX_PRICE
    if hasattr(sys.stdout, "reconfigure"):
        # stops Windows from crashing on emoji / fancy unicode in listing names
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if "--max" in sys.argv:
        try:
            MAX_PRICE = float(sys.argv[sys.argv.index("--max") + 1])
        except (IndexError, ValueError):
            sys.exit("Usage: python g2g_watcher.py --max 60")

    if "--dry-run" in sys.argv:
        if not run_cycle({}, dry_run=True):
            sys.exit(1)
        return
    if not WEBHOOK_URL:
        sys.exit("WEBHOOK_URL is not set (add it as a GitHub secret).")

    if "--test" in sys.argv:
        ping = f"<@{DISCORD_USER_ID}> " if DISCORD_USER_ID else ""
        post_discord(f"{ping}✅ G2G watcher test - if you see this, the webhook works.")
        print("Test message sent. Check your Discord channel.")
        return

    seen = load_seen()
    if "--once" in sys.argv:
        duration = 0
        if "--for" in sys.argv:
            try:
                duration = float(sys.argv[sys.argv.index("--for") + 1])
            except (IndexError, ValueError):
                sys.exit("Usage: python g2g_watcher.py --once --for 240")
        if not run_session(seen, duration):
            sys.exit(1)  # shows as a red X on GitHub
        return
    sek_max = convert(MAX_PRICE, PRICE_CURRENCY, "SEK")
    approx = f" (about {fmt_sek(sek_max)})" if sek_max is not None else ""
    print(f"Watching G2G, pinging for new listings up to {MAX_PRICE:g} {PRICE_CURRENCY}{approx}... (Ctrl+C to stop)")
    while True:
        try:
            run_cycle(seen)
        except Exception as e:
            print("Error:", e)
        time.sleep(CHECK_EVERY + random.uniform(0, 10))


if __name__ == "__main__":
    main()
