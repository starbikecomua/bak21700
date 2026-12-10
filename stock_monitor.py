# -*- coding: utf-8 -*-
"""
NKON stock monitor — ScraperAPI edition.

ScraperAPI handles Cloudflare bypass with JS rendering from NL residential IPs.
No browser required locally. Works from any cloud/CI environment.

CLI:
  python stock_monitor.py               # monitor: check all + notify on change
  python stock_monitor.py --check-only  # print status, no Telegram
  python stock_monitor.py --simulate-stock
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
import tempfile
import urllib.parse
import urllib.request
import ssl
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=open(sys.stdout.fileno(), mode="w", encoding="utf-8", closefd=False),
)
log = logging.getLogger("nkon")

# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------
ORIGIN    = "https://www.nkon.nl"
ENV_FILE  = Path(".env")
STATE_DIR = Path(".monitor")

MAX_RETRIES   = 3
RETRY_DELAY_S = 30


@dataclass(frozen=True)
class Product:
    name:       str
    url:        str
    state_file: Path


PRODUCTS: list[Product] = [
    Product(
        name       = "BAK N21700CG 5000mAh 10.2A NO WRAP",
        url        = ORIGIN + "/ua/bak-n21700cg-5000mah-10-2a-no-wrap.html",
        state_file = STATE_DIR / "stock_no_wrap.txt",
    ),
    Product(
        name       = "BAK N21700CG 5000mAh 10.2A CLEAR WRAP",
        url        = ORIGIN + "/ua/bak-n21700cg-5000mah-10-2a-clear-wrap.html",
        state_file = STATE_DIR / "stock_clear_wrap.txt",
    ),
]


class Stock(str, Enum):
    IN_STOCK     = "IN_STOCK"
    OUT_OF_STOCK = "OUT_OF_STOCK"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def setting(name: str) -> str | None:
    value = os.environ.get(name)
    if value is not None:
        return value
    if os.environ.get("CI") or not ENV_FILE.is_file():
        return None
    prefix = name + "="
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
def send_telegram(message: str) -> None:
    token   = setting("TELEGRAM_BOT_TOKEN") or ""
    chat_id = setting("TELEGRAM_CHAT_ID") or ""
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise RuntimeError("Configure TELEGRAM_BOT_TOKEN.")
    if not re.fullmatch(r"-?[0-9]+", chat_id):
        raise RuntimeError("Configure numeric TELEGRAM_CHAT_ID.")

    body = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
    req  = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body, method="POST",
    )
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()

    with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Telegram rejected sendMessage (HTTP {resp.status}).")


# ---------------------------------------------------------------------------
# Stock state persistence
# ---------------------------------------------------------------------------
def record_stock(state_file: Path, current: Stock, notify: Callable) -> None:
    previous = None
    if state_file.exists():
        try:
            previous = Stock(state_file.read_text(encoding="utf-8").strip())
        except ValueError:
            pass
    if current == Stock.IN_STOCK and previous != Stock.IN_STOCK:
        notify()
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(current.value + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Stock detection from HTML
# ---------------------------------------------------------------------------
def _detect_stock_from_html(html: str, product: Product) -> Stock:
    has_oos = "Немає в наявності" in html or "Out of stock" in html

    # Check if add-to-cart button exists AND is not disabled
    import re as _re
    atc_match = _re.search(
        r'id=["\']product-addtocart-button["\'][^>]*>', html
    )
    has_atc_active = bool(atc_match) and "disabled" not in (atc_match.group(0) if atc_match else "")

    if has_oos:
        return Stock.OUT_OF_STOCK
    if has_atc_active:
        return Stock.IN_STOCK
    # Button present but disabled = out of stock
    if "product-addtocart-button" in html:
        return Stock.OUT_OF_STOCK
    raise RuntimeError(f"[{product.name}] Cannot determine stock status from HTML.")


# ---------------------------------------------------------------------------
# Catalog monitor — finds products under price threshold
# ---------------------------------------------------------------------------
CATALOG_URL = (
    ORIGIN + "/ua/rechargeable/li-ion/21700-20700-size.html"
    "?product_list_order=price"
    "&stock_availability%5B0%5D=%D0%B2+%D0%BD%D0%B0%D1%8F%D0%B2%D0%BD%D0%BE%D1%81%D1%82%D1%96"
    "&stock_availability%5B1%5D=%D0%BF%D0%BE%D0%BF%D0%B5%D1%80%D0%B5%D0%B4%D0%BD%D1%94+%D0%B7%D0%B0%D0%BC%D0%BE%D0%B2%D0%BB%D0%B5%D0%BD%D0%BD%D1%8F"
)
PRICE_THRESHOLD = 1.30   # EUR
CATALOG_STATE   = STATE_DIR / "catalog_notified.txt"


@dataclass(frozen=True)
class Catalog:
    name:       str
    base_url:   str
    threshold:  float
    state_file: Path


CATALOGS: list[Catalog] = [
    Catalog(
        name       = "21700/20700",
        base_url   = (
            ORIGIN + "/ua/rechargeable/li-ion/21700-20700-size.html"
            "?product_list_order=price"
            "&stock_availability%5B0%5D=%D0%B2+%D0%BD%D0%B0%D1%8F%D0%B2%D0%BD%D0%BE%D1%81%D1%82%D1%96"
            "&stock_availability%5B1%5D=%D0%BF%D0%BE%D0%BF%D0%B5%D1%80%D0%B5%D0%B4%D0%BD%D1%94+%D0%B7%D0%B0%D0%BC%D0%BE%D0%B2%D0%BB%D0%B5%D0%BD%D0%BD%D1%8F"
        ),
        threshold  = 1.30,
        state_file = STATE_DIR / "catalog_21700_notified.txt",
    ),
    Catalog(
        name       = "18650",
        base_url   = (
            ORIGIN + "/ua/rechargeable/li-ion/18650-size.html"
            "?product_list_order=price"
            "&stock_availability%5B0%5D=%D0%BF%D0%BE%D0%BF%D0%B5%D1%80%D0%B5%D0%B4%D0%BD%D1%94+%D0%B7%D0%B0%D0%BC%D0%BE%D0%B2%D0%BB%D0%B5%D0%BD%D0%BD%D1%8F"
            "&stock_availability%5B1%5D=%D0%B2+%D0%BD%D0%B0%D1%8F%D0%B2%D0%BD%D0%BE%D1%81%D1%82%D1%96"
        ),
        threshold  = 0.65,
        state_file = STATE_DIR / "catalog_18650_notified.txt",
    ),
]


@dataclass(frozen=True)
class CatalogItem:
    name:   str
    url:    str
    prices: list[float]

    @property
    def min_price(self) -> float:
        return min(self.prices)


def _parse_catalog_page(html: str) -> list[CatalogItem]:
    items = []
    seen_urls: set[str] = set()
    for block in re.findall(
        r'<li[^>]*class="[^"]*product-item[^"]*"[^>]*>(.*?)</li>', html, re.DOTALL
    ):
        link  = re.search(r'href="(https://www\.nkon\.nl/ua/[^"]+\.html)"', block)
        name  = re.search(r'class="product-item-link"[^>]*>(.*?)</a>', block, re.DOTALL)
        prices_raw = re.findall(r'data-price-amount="([^"]+)"', block)

        if not link or not prices_raw:
            continue

        url = link.group(1)
        if url in seen_urls:
            continue
        seen_urls.add(url)

        nm     = re.sub(r'\s+', ' ', name.group(1)).strip() if name else url.split('/')[-1]
        prices = [float(p) for p in prices_raw if p]

        # Only real battery cells — must have mAh in name
        if 'mah' not in nm.lower():
            continue

        items.append(CatalogItem(name=nm, url=url, prices=prices))
    return items


def check_catalog(catalog: Catalog) -> list[CatalogItem]:
    """Fetch pages 1 and 2, return items with min_price < catalog.threshold."""
    api_key = setting("SCRAPINGANT_KEY")
    if not api_key:
        raise RuntimeError("Configure SCRAPINGANT_KEY.")

    found: list[CatalogItem] = []
    seen_urls: set[str] = set()
    for page in [1, 2]:
        url = catalog.base_url + (f"&p={page}" if page > 1 else "")
        html = _fetch_via_scrapingant(url, api_key)
        items = _parse_catalog_page(html)
        log.info("Catalog [%s] page %d: %d items", catalog.name, page, len(items))
        for item in items:
            if item.url in seen_urls:
                continue
            seen_urls.add(item.url)
            if item.min_price < catalog.threshold:
                found.append(item)
                log.info("  CHEAP: %.2f EUR — %s", item.min_price, item.name)
        time.sleep(2)

    return found


def record_catalog(catalog: Catalog, cheap_items: list[CatalogItem]) -> None:
    """Send Telegram only for items not yet notified. Persist notified URLs."""
    notified: set[str] = set()
    if catalog.state_file.exists():
        notified = set(catalog.state_file.read_text(encoding="utf-8").splitlines())

    new_items = [i for i in cheap_items if i.url not in notified]

    for item in new_items:
        prices_str = " / ".join(f"{p:.2f} EUR" for p in sorted(item.prices))
        send_telegram(
            f"Дешевий товар на NKON (< {catalog.threshold} EUR)!\n"
            f"{item.name}\n"
            f"Ціна: {prices_str}\n"
            f"{item.url}"
        )
        log.info("Telegram sent for cheap item: %s", item.name)
        notified.add(item.url)

    # Keep only currently cheap URLs so we re-notify if price drops again
    still_cheap_urls = {i.url for i in cheap_items}
    notified = notified & still_cheap_urls

    catalog.state_file.parent.mkdir(parents=True, exist_ok=True)
    catalog.state_file.write_text("\n".join(sorted(notified)), encoding="utf-8")
def _fetch_via_scrapingant(url: str, api_key: str) -> str:
    from curl_cffi import requests as cf_requests

    params = {
        "url":               url,
        "x-api-key":         api_key,
        "browser":           "false",
        "return_page_source": "true",
    }
    api_url = "https://api.scrapingant.com/v2/general?" + urllib.parse.urlencode(params)

    for attempt in range(1, 4):
        r = cf_requests.get(api_url, timeout=60, impersonate="chrome131")
        if r.status_code == 200:
            return r.text
        log.warning("ScrapingAnt attempt %d/3 returned %d for %s",
                    attempt, r.status_code, url.split('/ua/')[1])
        if attempt < 3:
            time.sleep(20)

    raise RuntimeError(f"ScrapingAnt failed after 3 attempts for {url}.")


# ---------------------------------------------------------------------------
# Single session — checks all products
# ---------------------------------------------------------------------------
def _run_session() -> dict[Product, Stock]:
    api_key = setting("SCRAPINGANT_KEY")
    if not api_key:
        raise RuntimeError("Configure SCRAPINGANT_KEY in .env or as env var.")

    results: dict[Product, Stock] = {}
    for product in PRODUCTS:
        html   = _fetch_via_scrapingant(product.url, api_key)
        status = _detect_stock_from_html(html, product)
        results[product] = status
        log.info("[%s] %s", product.name, status.value)
        time.sleep(2)

    return results


# ---------------------------------------------------------------------------
# Public check (no outer retry — inner retry handles 500s)
# ---------------------------------------------------------------------------
def check_all() -> dict[Product, Stock]:
    return _run_session()


# ---------------------------------------------------------------------------
# Simulate stock (offline self-test)
# ---------------------------------------------------------------------------
def simulate_stock() -> None:
    sim_product = Product(name="TEST", url="", state_file=Path("unused"))

    with tempfile.TemporaryDirectory(prefix="nkon-sim-") as tmpdir:
        state_file    = Path(tmpdir) / "stock.txt"
        notifications: list[Stock] = []

        for expected, html in [
            (Stock.OUT_OF_STOCK, "<p>Немає в наявності</p>"),
            (Stock.IN_STOCK,     "<button id='product-addtocart-button'>Додати</button>"),
            (Stock.IN_STOCK,     "<button id='product-addtocart-button'>Додати</button>"),
        ]:
            actual = _detect_stock_from_html(html, sim_product)
            if actual != expected:
                raise AssertionError(f"Expected {expected}, got {actual}")
            record_stock(state_file, actual, lambda: notifications.append(actual))
            log.info("%s | notifications: %d", actual.value, len(notifications))

        if notifications != [Stock.IN_STOCK]:
            raise AssertionError(f"Expected one IN_STOCK notification, got: {notifications}")
        log.info("Simulation passed OK")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    args = sys.argv[1:]

    if args == ["--simulate-stock"]:
        simulate_stock()
        return

    if args not in ([], ["--check-only"]):
        raise SystemExit("Expected --check-only, --simulate-stock, or no arguments.")

    results = check_all()

    if args == ["--check-only"]:
        return

    for product, current in results.items():
        def _notify(p=product) -> None:
            send_telegram(f"Доступен к заказу на NKON!\n{p.name}\n{p.url}")
            log.info("Telegram notification sent for: %s", p.name)

        record_stock(product.state_file, current, _notify)

    # Catalog price monitor
    for catalog in CATALOGS:
        cheap = check_catalog(catalog)
        log.info("Catalog [%s]: %d cheap items found", catalog.name, len(cheap))
        record_catalog(catalog, cheap)


if __name__ == "__main__":
    main()
