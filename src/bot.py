"""Checkout bot for a Shopify test/dev store.

Adds configured items to the cart and completes Shopify's one-page checkout
using the Bogus Gateway test card. Each run can go through a different proxy
from config.toml so IP-based countermeasures can be tested.

Usage:
    python bot.py                      # uses config.toml
    python bot.py -c other.toml --runs 5 --concurrency 2 --headed
"""

import argparse
import asyncio
import itertools
import json
import os
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Page, TimeoutError as PWTimeout, async_playwright

# Shopify Bogus Gateway test card. "1" = approved, "2" = declined, "3" = gateway error.
# Hardcoded on purpose: this bot only pays with the test gateway.
BOGUS_CARD = {"number": "1", "name": "Bogus Gateway", "expiry": "12 / 30", "cvv": "123"}


@dataclass
class Result:
    run: int
    proxy: str
    ok: bool
    seconds: float
    url: str = ""
    error: str = ""
    steps: list = field(default_factory=list)


def load_config(path: str) -> dict:
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg["store_url"] = cfg["store_url"].rstrip("/")
    if "YOUR-STORE" in cfg["store_url"]:
        sys.exit("Set store_url in your config first.")
    return cfg


def playwright_proxy(url: str | None):
    if not url:
        return None
    p = urlsplit(url)
    proxy = {"server": f"{p.scheme}://{p.hostname}:{p.port}"}
    if p.username:
        proxy["username"] = p.username
        proxy["password"] = p.password or ""
    return proxy


def redact(url: str | None) -> str:
    if not url:
        return "direct"
    p = urlsplit(url)
    return f"{p.hostname}:{p.port}"


async def fill_if_present(page: Page, selector: str, value: str, timeout=3000):
    loc = page.locator(selector).first
    try:
        await loc.wait_for(state="visible", timeout=timeout)
    except PWTimeout:
        return False
    await loc.fill(value)
    return True


async def select_if_present(page: Page, selector: str, value: str, timeout=3000):
    loc = page.locator(selector).first
    try:
        await loc.wait_for(state="visible", timeout=timeout)
    except PWTimeout:
        return False
    await loc.select_option(value)
    return True


async def fill_card_field(page: Page, iframe_prefix: str, input_name: str, value: str):
    frame = page.frame_locator(f'iframe[name^="{iframe_prefix}"]')
    field_ = frame.locator(f'input[name="{input_name}"]')
    await field_.wait_for(state="visible", timeout=20000)
    await field_.click()
    await field_.press_sequentially(value, delay=30)


async def unlock_store(page: Page, cfg: dict):
    if not cfg.get("store_password"):
        return
    await page.goto(cfg["store_url"] + "/password")
    pw = page.locator('input[type="password"]').first
    if await pw.count():
        await pw.fill(cfg["store_password"])
        await pw.press("Enter")
        await page.wait_for_load_state("domcontentloaded")


async def add_to_cart(page: Page, cfg: dict):
    base = cfg["store_url"]
    await page.goto(base + "/")
    items = []
    for item in cfg["items"]:
        variant_id = item.get("variant_id")
        if not variant_id:
            product = await page.evaluate(
                "async (u) => (await fetch(u)).json()", f"{base}/products/{item['handle']}.js"
            )
            available = [v for v in product["variants"] if v.get("available")]
            if not available:
                raise RuntimeError(f"No available variant for {item['handle']}")
            variant_id = available[0]["id"]
        items.append({"id": int(variant_id), "quantity": int(item.get("quantity", 1))})

    resp = await page.evaluate(
        """async (items) => {
            const r = await fetch('/cart/add.js', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                body: JSON.stringify({items}),
            });
            return {status: r.status, body: await r.text()};
        }""",
        items,
    )
    if resp["status"] != 200:
        raise RuntimeError(f"cart/add failed ({resp['status']}): {resp['body'][:200]}")


async def fill_checkout(page: Page, cfg: dict):
    c = cfg["customer"]
    await page.goto(cfg["store_url"] + "/checkout")
    await page.wait_for_load_state("domcontentloaded")

    await fill_if_present(page, 'input[name="email"], input#email', c["email"], timeout=20000)
    await select_if_present(page, 'select[name="countryCode"]', c["country"])
    await fill_if_present(page, 'input[name="firstName"]', c["first_name"])
    await fill_if_present(page, 'input[name="lastName"]', c["last_name"])
    await fill_if_present(page, 'input[name="address1"]', c["address1"])
    await page.keyboard.press("Escape")  # close address autocomplete if it opened
    await fill_if_present(page, 'input[name="city"]', c["city"])
    await select_if_present(page, 'select[name="zone"]', c["province"])
    await fill_if_present(page, 'input[name="postalCode"]', c["postal_code"])
    await fill_if_present(page, 'input[name="phone"]', c.get("phone", ""), timeout=1000)

    # Shipping rates load after the address; Shopify auto-selects the first one.
    try:
        await page.locator('input[name="shipping_methods"], [data-shipping-method]').first.wait_for(
            timeout=15000
        )
    except PWTimeout:
        pass  # digital products / local pickup have no shipping step


async def pay(page: Page):
    await fill_card_field(page, "card-fields-number", "number", BOGUS_CARD["number"])
    await fill_card_field(page, "card-fields-expiry", "expiry", BOGUS_CARD["expiry"])
    await fill_card_field(page, "card-fields-verification_value", "verification_value", BOGUS_CARD["cvv"])
    try:
        await fill_card_field(page, "card-fields-name", "name", BOGUS_CARD["name"])
    except PWTimeout:
        pass

    await page.locator('#checkout-pay-button, button:has-text("Pay now"), button:has-text("Complete order")').first.click()
    await page.wait_for_url("**/thank*you**", timeout=60000)


async def checkout_once(browser, cfg: dict, run: int, proxy_url: str | None) -> Result:
    start = time.monotonic()
    res = Result(run=run, proxy=redact(proxy_url), ok=False, seconds=0)
    ctx = await browser.new_context(proxy=playwright_proxy(proxy_url))
    page = await ctx.new_page()
    page.set_default_timeout(20000)
    try:
        for name, step in [
            ("unlock", lambda: unlock_store(page, cfg)),
            ("add_to_cart", lambda: add_to_cart(page, cfg)),
            ("checkout_form", lambda: fill_checkout(page, cfg)),
            ("pay", lambda: pay(page)),
        ]:
            await step()
            res.steps.append(name)
        res.ok = True
        res.url = page.url
    except Exception as e:  # report and keep going with other runs
        res.error = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
        res.url = page.url
        shots = Path(cfg["run"].get("screenshot_dir", "screenshots"))
        shots.mkdir(parents=True, exist_ok=True)
        try:
            await page.screenshot(path=str(shots / f"run{run}-fail.png"), full_page=True)
        except Exception:
            pass
    finally:
        res.seconds = round(time.monotonic() - start, 1)
        await ctx.close()
    return res


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.toml")
    ap.add_argument("--runs", type=int)
    ap.add_argument("--concurrency", type=int)
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    run_cfg = cfg.setdefault("run", {})
    runs = args.runs or run_cfg.get("runs", 1)
    concurrency = args.concurrency or run_cfg.get("concurrency", 1)
    delay = run_cfg.get("delay_seconds", 0)
    headless = not args.headed and run_cfg.get("headless", True)

    proxies = cfg.get("proxies") or run_cfg.get("proxies") or [None]
    proxy_cycle = itertools.cycle(proxies)
    queue: asyncio.Queue = asyncio.Queue()
    for i in range(1, runs + 1):
        queue.put_nowait((i, next(proxy_cycle)))

    results: list[Result] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless, executable_path=os.environ.get("CHROMIUM_PATH") or None
        )

        async def worker():
            while not queue.empty():
                run, proxy_url = queue.get_nowait()
                r = await checkout_once(browser, cfg, run, proxy_url)
                results.append(r)
                status = "OK  " if r.ok else "FAIL"
                print(f"[{status}] run {r.run} via {r.proxy} in {r.seconds}s"
                      + (f" - {r.error}" if r.error else ""), flush=True)
                if delay:
                    await asyncio.sleep(delay)

        await asyncio.gather(*(worker() for _ in range(concurrency)))
        await browser.close()

    results.sort(key=lambda r: r.run)
    ok = sum(r.ok for r in results)
    print(f"\n{ok}/{len(results)} checkouts succeeded")
    Path("results.json").write_text(json.dumps([r.__dict__ for r in results], indent=2))


if __name__ == "__main__":
    asyncio.run(main())
