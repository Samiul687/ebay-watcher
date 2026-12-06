#!/usr/bin/env python3
"""
Generic eBay watcher (official Browse API) - runs any number of independent
searches defined in config.yaml, each with its own price range, keyword
filters, and poll interval, and sends a Telegram message for every new
matching listing.

Setup:
    pip install requests pyyaml

    Fill in config.yaml next to this script: Telegram bot token + chat id,
    eBay Developer App ID/Cert ID, and one or more entries under `searches:`.
    See the comments in config.yaml for what each field does.

Run:
    python ebay_watcher.py
"""

import os
import re
import sys
import html
import time
import json
import base64
import requests
import yaml
from collections import namedtuple

CURRENCY_SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€", "JPY": "¥"}

# eBay's standard condition IDs (stable across marketplaces/languages - the
# human-readable "condition" text eBay returns can come back in the
# seller's own language, e.g. "Nuovo"/"Neu" for cross-border listings, so
# matching on text isn't reliable). Lets config.yaml use plain names instead
# of memorising numeric IDs.
CONDITION_NAME_TO_ID = {
    "new": "1000",
    "new other": "1500",
    "open box": "1500",
    "new with defects": "1750",
    "certified refurbished": "2000",
    "excellent refurbished": "2010",
    "very good refurbished": "2020",
    "good refurbished": "2030",
    "seller refurbished": "2500",
    "like new": "2750",
    "used": "3000",
    "very good": "4000",
    "good": "5000",
    "acceptable": "6000",
    "for parts": "7000",
    "for parts or not working": "7000",
}


def resolve_condition_ids(values, field_name):
    resolved = []
    for v in values or []:
        s = str(v).strip()
        if s.isdigit():
            resolved.append(s)
        elif s.lower() in CONDITION_NAME_TO_ID:
            resolved.append(CONDITION_NAME_TO_ID[s.lower()])
        else:
            valid = ", ".join(sorted(set(CONDITION_NAME_TO_ID.keys())))
            raise SystemExit(f"Unknown condition '{v}' in {field_name}. Use a numeric id or one of: {valid}")
    return resolved

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("WATCHER_CONFIG", os.path.join(SCRIPT_DIR, "config.yaml"))
STATE_FILE = os.path.join(SCRIPT_DIR, "seen_listings.json")

EBAY_OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"

# A search's `deal_price` keeps a "lowest price seen so far" benchmark. Only
# listings we can trust as working, Buy It Now items may lower it or earn the
# NEW LOW banner. This list is a title-based safety net on top of eBay's own
# "for parts / not working" condition (id 7000), which is always ignored.
NOT_WORKING_WORDS = ["for parts", "spares", "faulty", "not working", "broken", "untested"]

# One listing that survived all of a search's filters. `in_window` means its
# price is inside min/max_price (a normal alert); `ratchet_ok` means it may
# lower the benchmark; `is_deal` means it's below the benchmark at run start.
Listing = namedtuple(
    "Listing",
    "item_id title link price_text image_url price in_window ratchet_ok is_deal",
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# --- `with_lens: true` ------------------------------------------------------
# For camera searches where a bare body isn't wanted. eBay has no "includes a
# lens" field, so this reads the title: it must show a lens (a focal length or
# range such as 18-55mm or 40mm, "kit lens", or "with/+/& ... lens") and must
# not say body only / no lens / without lens, nor read as a lens on its own
# (see LENS_ONLY). A title that doesn't say either way (e.g. just "Canon EOS
# 100D Camera") is skipped on purpose.
_LENS_RANGE = r"(?<!\d)\d{2,3}\s?[-–]\s?\d{2,3}(?:\s?mm\b|\s+(?:IS|STM|USM|II|III|lens|kit)\b)"
_LENS_PRIME = r"\b(?:22|24|28|35|40|50|85)\s?mm\b"
_LENS_KIT = r"\bkit\s+lens\b|\blens\s+kit\b"
_LENS_WORD = (
    r"(?:\bwith|\bw/|\+|&|\band|\bplus|\binc(?:l\.?|ludes?|luding)?)\s+(?:an?\s+|the\s+)?"
    r"(?:[\w\-./,]+\s+){0,3}lens(?:es)?\b(?!\s*(?:cap|cover|hood|strap|pouch|bag|filter|cloth|pen)\b)"
)
HAS_LENS = re.compile("|".join((_LENS_RANGE, _LENS_PRIME, _LENS_KIT, _LENS_WORD)), re.IGNORECASE)
BODY_ONLY = re.compile(
    r"body[\s\-]*only|only\s+(?:the\s+)?body|bare\s+body|no\s+lens|"
    r"without\s+(?:a\s+|the\s+|any\s+)?lens|w/?o\s+lens|less\s+lens|"
    r"lens(?:es)?\s+(?:not\s+included|excluded)|excl(?:uding|\.)?\s+lens",
    re.IGNORECASE,
)


# A lens misfiled in the camera category also names the camera and a focal
# length, so it must not read as a camera-plus-lens bundle: it starts with the
# lens ("CANON 15-45MM LENS ...") or says it's for/fits/is compatible with a
# camera ("lens for EOS M", "fits Canon EOS 6D").
LENS_ONLY = re.compile(
    r"^\W*(?:canon\s+)?(?:ef(?:-[sm])?\s+)?\d{2,3}(?:\s?[-–]\s?\d{2,3})?\s?mm\b"
    r"|\blens(?:es)?\s+(?:only|for)\b|\bfor\s+(?:the\s+)?(?:canon\s+)?eos\b"
    r"|\bfits?\s+(?:the\s+)?(?:canon\s+)?eos\b|\bcompatible\s+with\b",
    re.IGNORECASE,
)


def has_lens(title):
    return bool(HAS_LENS.search(title)) and not BODY_ONLY.search(title) and not LENS_ONLY.search(title)


def parse_deal_price(value, search_name):
    """deal_price is a starting benchmark number, "auto", or unset (feature off)."""
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() == "auto":
        return "auto"
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = None
    if isinstance(value, bool) or number is None or number <= 0:
        raise SystemExit(f"{search_name}.deal_price must be a positive number or 'auto', got {value!r}")
    return number


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    if not config or "searches" not in config or not config["searches"]:
        raise SystemExit(f"No searches defined in {CONFIG_PATH}.")

    # Secrets always come from the environment (never from config.yaml,
    # since that file is meant to be safe to commit to git). A `telegram:`
    # / `ebay:` block in the YAML is still honoured as a local-only
    # fallback if present, but env vars take priority.
    yaml_telegram = config.get("telegram", {})
    yaml_ebay = config.get("ebay", {})

    telegram_cfg = {
        "bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", yaml_telegram.get("bot_token")),
        "chat_id": os.environ.get("TELEGRAM_CHAT_ID", yaml_telegram.get("chat_id")),
    }
    ebay_cfg = {
        "app_id": os.environ.get("EBAY_APP_ID", yaml_ebay.get("app_id")),
        "cert_id": os.environ.get("EBAY_CERT_ID", yaml_ebay.get("cert_id")),
    }
    missing = [
        k for k, v in {**{f"telegram.{k}": v for k, v in telegram_cfg.items()},
                        **{f"ebay.{k}": v for k, v in ebay_cfg.items()}}.items()
        if not v
    ]
    if missing:
        raise SystemExit(
            "Missing config: " + ", ".join(missing) +
            ". Set them as environment variables (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, "
            "EBAY_APP_ID, EBAY_CERT_ID) or in config.yaml."
        )

    defaults = config.get("defaults", {})
    resolved = []
    for s in config["searches"]:
        if "name" not in s or "query" not in s:
            raise SystemExit("Every search needs at least 'name' and 'query'.")
        merged = {
            "marketplace": defaults.get("marketplace", "EBAY_US"),
            "currency": defaults.get("currency", "USD"),
            "poll_seconds": defaults.get("poll_seconds", 300),
            "min_price": None,
            "max_price": None,
            "item_location_country": None,
            "deal_price": None,
            "exclude_keywords": [],
            "require_keywords": [],
            "title_regex": None,
            "exclude_conditions": [],
            "include_conditions": [],
            "with_lens": False,
        }
        merged.update(s)
        merged["deal_price"] = parse_deal_price(merged["deal_price"], merged["name"])
        merged["_title_re"] = re.compile(merged["title_regex"], re.IGNORECASE) if merged["title_regex"] else None
        merged["exclude_conditions"] = resolve_condition_ids(merged["exclude_conditions"], f"{merged['name']}.exclude_conditions")
        merged["include_conditions"] = resolve_condition_ids(merged["include_conditions"], f"{merged['name']}.include_conditions")
        resolved.append(merged)

    return telegram_cfg, ebay_cfg, resolved


def title_matches(search, title):
    if search["_title_re"] and not search["_title_re"].search(title):
        return False
    lowered = title.lower()
    if any(w.lower() in lowered for w in search.get("exclude_keywords") or []):
        return False
    if any(w.lower() not in lowered for w in search.get("require_keywords") or []):
        return False
    if search.get("with_lens") and not has_lens(title):
        return False
    return True


# ---------------------------------------------------------------------------
# State: which listings we've already alerted on, and when each search was
# last actually run - both keyed by search name, both persisted to disk so
# they survive between runs. This matters a lot once this script is invoked
# fresh by a scheduler (cron / GitHub Actions) rather than left running:
# without a persisted last_checked, every search would look "due" on every
# single invocation, regardless of its configured poll_seconds.
# ---------------------------------------------------------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
        if isinstance(data, list):
            # stray file from the old single-search script (a flat list of
            # ids, no per-search structure) - nothing sensible to migrate,
            # start fresh rather than crash.
            return {}, {}, {}
        # migrate from the older flat {name: [ids]} format if found
        if "seen" not in data and "last_checked" not in data:
            return {name: set(ids) for name, ids in data.items()}, {}, {}
        seen = {name: set(ids) for name, ids in data.get("seen", {}).items()}
        last_checked = data.get("last_checked", {})
        # {search name: {"seed": number or "auto", "best": lowest price seen}}
        benchmarks = data.get("benchmarks", {})
        return seen, last_checked, benchmarks
    return {}, {}, {}


def save_state(seen, last_checked, benchmarks):
    with open(STATE_FILE, "w") as f:
        json.dump(
            {
                "seen": {name: list(ids) for name, ids in seen.items()},
                "last_checked": last_checked,
                "benchmarks": benchmarks,
            },
            f,
        )


# ---------------------------------------------------------------------------
# eBay
# ---------------------------------------------------------------------------

_token_cache = {"access_token": None, "expires_at": 0}


def get_access_token(ebay_cfg):
    if _token_cache["access_token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["access_token"]

    creds = f"{ebay_cfg['app_id']}:{ebay_cfg['cert_id']}".encode("utf-8")
    basic_auth = base64.b64encode(creds).decode("utf-8")

    resp = requests.post(
        EBAY_OAUTH_URL,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic_auth}",
        },
        data={
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        },
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()

    _token_cache["access_token"] = data["access_token"]
    _token_cache["expires_at"] = time.time() + int(data.get("expires_in", 7200)) - 60
    return _token_cache["access_token"]


def format_price(price_value, price_currency):
    if price_value is None:
        return "price unknown"
    symbol = CURRENCY_SYMBOLS.get(price_currency)
    return f"{symbol}{price_value}" if symbol else f"{price_value} {price_currency}"


def build_filter_string(search):
    """Combines all eBay `filter` query criteria into one comma-joined string."""
    parts = []

    lo, hi = search.get("min_price"), search.get("max_price")
    if search.get("_deal_enabled"):
        # A deal alert can sit above max_price, so don't let eBay cut those
        # off. With no benchmark yet (deal_price: auto, first look) we need
        # to see the whole market above the floor to establish one.
        benchmark = search.get("_benchmark")
        if benchmark is None:
            hi = None
        elif hi is not None:
            hi = max(hi, benchmark)
    if lo is not None or hi is not None:
        lo_s = "" if lo is None else str(lo)
        hi_s = "" if hi is None else str(hi)
        parts.append(f"price:[{lo_s}..{hi_s}]")
        parts.append(f"priceCurrency:{search['currency']}")

    if search.get("item_location_country"):
        parts.append(f"itemLocationCountry:{search['item_location_country']}")

    return ",".join(parts) if parts else None


def _search_request(token, search):
    # While establishing a benchmark, look at as much of the market as one
    # request allows (eBay's maximum is 200), not just the newest 50.
    establishing = search.get("_deal_enabled") and search.get("_benchmark") is None
    params = {
        "q": search["query"],
        "sort": "newlyListed",
        "limit": 200 if establishing else 50,
    }
    filter_string = build_filter_string(search)
    if filter_string:
        params["filter"] = filter_string
    if search.get("category_ids"):
        params["category_ids"] = search["category_ids"]

    return requests.get(
        EBAY_SEARCH_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": search["marketplace"],
        },
        params=params,
        timeout=20,
    )


def fetch_listings(ebay_cfg, search):
    """Returns the Listings that survive one search's filters.

    Normally that's just the ones inside min/max_price. When a deal benchmark
    is active (search["_deal_enabled"]) it also returns listings above
    max_price, flagged in_window=False, so run_search can use their prices.
    """
    token = get_access_token(ebay_cfg)
    resp = _search_request(token, search)

    if resp.status_code == 401:
        _token_cache["access_token"] = None
        token = get_access_token(ebay_cfg)
        resp = _search_request(token, search)

    resp.raise_for_status()
    data = resp.json()

    listings = []
    for item in data.get("itemSummaries", []):
        # eBay's own structured condition, not just title text - catches
        # e.g. "for parts / not working" regardless of how (or whether) the
        # seller mentioned it in the title, and works across languages.
        condition_id = str(item.get("conditionId"))
        if search["include_conditions"] and condition_id not in search["include_conditions"]:
            continue
        if condition_id in search["exclude_conditions"]:
            continue

        item_id = item.get("itemId")
        title = item.get("title", "")
        link = item.get("itemWebUrl")
        price = item.get("price") or {}
        price_value = price.get("value")
        price_currency = price.get("currency", search["currency"])

        # belt-and-braces client-side price floor. It also protects the deal
        # benchmark from junk (a £20 "box only" can't become the lowest price).
        value = float(price_value) if price_value is not None else None
        if value is not None and search.get("min_price") is not None and value < search["min_price"]:
            continue

        # belt-and-braces client-side location check
        if search.get("item_location_country"):
            item_country = (item.get("itemLocation") or {}).get("country")
            if item_country != search["item_location_country"]:
                continue

        price_text = format_price(price_value, price_currency)

        thumbnails = item.get("thumbnailImages") or []
        image_url = None
        if thumbnails:
            image_url = thumbnails[0].get("imageUrl")
        if not image_url:
            image_url = (item.get("image") or {}).get("imageUrl")

        if not (item_id and link and title_matches(search, title)):
            continue

        in_window = value is None or search.get("max_price") is None or value <= search["max_price"]

        # Only a working, fixed-price listing may lower the benchmark or earn
        # the banner: an auction's price can be a bid, and anything for parts
        # or faulty isn't a real price for the product.
        lowered = title.lower()
        ratchet_ok = (
            value is not None
            and "FIXED_PRICE" in (item.get("buyingOptions") or [])
            and condition_id != "7000"
            and not any(word in lowered for word in NOT_WORKING_WORDS)
        )
        benchmark = search.get("_benchmark")
        is_deal = bool(search.get("_deal_enabled")) and ratchet_ok and benchmark is not None and value < benchmark

        # Above max_price only matters when a benchmark is being tracked.
        if not in_window and not search.get("_deal_enabled"):
            continue

        listings.append(Listing(item_id, title, link, price_text, image_url, value, in_window, ratchet_ok, is_deal))
    return listings


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def send_telegram(telegram_cfg, text):
    url = f"https://api.telegram.org/bot{telegram_cfg['bot_token']}/sendMessage"
    payload = {
        "chat_id": telegram_cfg["chat_id"],
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    resp = requests.post(url, data=payload, timeout=20)
    resp.raise_for_status()


def send_telegram_photo(telegram_cfg, photo_url, caption):
    url = f"https://api.telegram.org/bot{telegram_cfg['bot_token']}/sendPhoto"
    payload = {
        "chat_id": telegram_cfg["chat_id"],
        "photo": photo_url,
        "caption": caption,
        "parse_mode": "HTML",
    }
    resp = requests.post(url, data=payload, timeout=20)
    resp.raise_for_status()


def format_listing_message(name, title, link, price_text, previous_low_text=None):
    banner = ""
    if previous_low_text:
        banner = f"🏆 <b>NEW LOW</b> · previous low {html.escape(previous_low_text)}\n"
    return (
        f"{banner}"
        f"🔔 <b>{html.escape(name)}</b>\n"
        f"<a href=\"{html.escape(link)}\">{html.escape(title)}</a>\n"
        f"🏷️ {html.escape(price_text)}"
    )


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def start_benchmark(search, benchmarks):
    """Returns this search's benchmark entry, or None when deal_price is off.

    deal_price is the starting point: a number, or "auto" to start from the
    cheapest working listing found. If you change it in config.yaml the
    benchmark resets to the new starting point.
    """
    start = search.get("deal_price")
    if start is None:
        return None
    entry = benchmarks.get(search["name"])
    if entry is None or entry.get("seed") != start:
        entry = {"seed": start, "best": None if start == "auto" else start}
        benchmarks[search["name"]] = entry
    return entry


def run_search(telegram_cfg, ebay_cfg, search, seen, first_run, benchmarks):
    name = search["name"]
    seen_ids = seen.setdefault(name, set())

    entry = start_benchmark(search, benchmarks)
    previous_low = entry["best"] if entry else None
    run_cfg = search
    if entry:
        run_cfg = dict(search, _deal_enabled=True, _benchmark=previous_low)

    listings = fetch_listings(ebay_cfg, run_cfg)
    for l in listings:
        # Alert on new listings inside the price window, and on anything
        # below the previous low, even one we'd seen at a higher price.
        if ((l.item_id not in seen_ids and l.in_window) or l.is_deal) and not first_run:
            low_text = format_price(f"{previous_low:.2f}", search["currency"]) if l.is_deal else None
            caption = format_listing_message(name, l.title, l.link, l.price_text, low_text)
            if l.image_url:
                # Photo message: just the item's own image plus our
                # caption - no eBay-authored title/description text
                # from a scraped link preview.
                send_telegram_photo(telegram_cfg, l.image_url, caption)
            else:
                send_telegram(telegram_cfg, caption)
            print(f"[{name}] Notified{' (NEW LOW)' if l.is_deal else ''}: {l.title} - {l.price_text}")
        if l.in_window or l.is_deal:
            seen_ids.add(l.item_id)

    # Lower the benchmark only after every alert went out, so a failed send
    # is retried next run instead of being swallowed.
    if entry:
        prices = [l.price for l in listings if l.ratchet_ok]
        if prices:
            lowest = min(prices)
            entry["best"] = lowest if entry["best"] is None else min(entry["best"], lowest)


def due_searches(searches, last_checked, now):
    due = []
    for s in searches:
        checked_at = last_checked.get(s["name"], 0)
        if now - checked_at >= s["poll_seconds"]:
            due.append(s)
    return due


def run_due_searches(telegram_cfg, ebay_cfg, searches, seen, last_checked, benchmarks):
    """Runs every search that's currently due, updating + saving state as it
    goes. Returns the list of search names that were actually run."""
    now = time.time()
    ran = []
    for search in due_searches(searches, last_checked, now):
        name = search["name"]
        first_run = name not in seen
        try:
            run_search(telegram_cfg, ebay_cfg, search, seen, first_run, benchmarks)
        except requests.RequestException as e:
            print(f"[{name}] Request failed, will retry next cycle: {e}")
        except (KeyError, ValueError) as e:
            print(f"[{name}] Unexpected eBay response, will retry next cycle: {e}")
        finally:
            # mark it checked either way, so one bad cycle doesn't tighten
            # the effective interval on the next attempt
            last_checked[name] = time.time()
            ran.append(name)
            save_state(seen, last_checked, benchmarks)
    return ran


def main():
    telegram_cfg, ebay_cfg, searches = load_config()
    seen, last_checked, benchmarks = load_state()
    once = "--once" in sys.argv or os.environ.get("WATCHER_ONCE") == "1"

    for s in searches:
        print(f"Watching '{s['query']}' ({s['marketplace']}) as '{s['name']}', every {s['poll_seconds']}s...")

    if once:
        ran = run_due_searches(telegram_cfg, ebay_cfg, searches, seen, last_checked, benchmarks)
        print(f"Done. Ran: {ran or '(none due yet)'}")
        return

    while True:
        run_due_searches(telegram_cfg, ebay_cfg, searches, seen, last_checked, benchmarks)
        now = time.time()
        next_due_in = min(
            (s["poll_seconds"] - (now - last_checked.get(s["name"], 0))) for s in searches
        )
        time.sleep(max(1.0, next_due_in))


if __name__ == "__main__":
    main()
