# Shopify test-store checkout bot

Python 3.11+ and Playwright. Adds items to the cart and completes Shopify's one-page
checkout using the **Bogus Gateway** test card (hardcoded, so it only works on a store
with test payments enabled). Each run can exit through a different proxy you host.

## Setup
    pip install -r requirements.txt
    playwright install chromium
    cp config.example.toml config.toml   # then fill in store_url, items, proxies

Store side: Settings > Payments > enable "(for testing) Bogus Gateway".

## Run
    python bot.py                         # uses run settings from config.toml
    python bot.py --runs 10 --concurrency 3
    python bot.py --headed                # watch the browser

Prints one line per run (OK/FAIL, proxy, time), writes `results.json`, and saves a
full-page screenshot to `screenshots/` for each failed run.

## Local mock store (no Shopify needed)
`mock_store.py` copies the parts of Shopify the bot uses (product JSON, cart, one-page checkout
with card iframes, Bogus Gateway, thank-you page). No dependencies.

    python mock_store.py --port 8000                 # optional: --password letmein
    # in config.toml: store_url = "http://<IP>:8000", items handle = "example-product"
    python bot.py --runs 5

Products: `example-product` (first variant sold out, to check variant picking) and `limited-drop`.
The store's console logs every request with the source IP, and each order is appended to
`orders.jsonl` with its IP and user agent, so you can see which proxy exit placed it.
Use a non-loopback IP for store_url (e.g. the machine's LAN IP) if you run the proxy with
`--source-ip`, so traffic goes out of the IP you picked.

## Proxies
Run `proxy_server.py` on each machine/VPS you control (one exit IP per machine):

    python proxy_server.py --port 8888 --user bot --password <something>

Open that port in the machine's firewall, then list each one in `proxies` in config.toml.
Runs rotate through the list round robin. Leave the list empty to go direct.

### Several exit IPs from one machine
Pass each IP assigned to the machine with `--source-ip`. Each gets its own port:

    python proxy_server.py --port 8888 --user bot --password <pw> \
        --source-ip 203.0.113.10 --source-ip 203.0.113.11 --source-ip 2001:db8::10

    proxies = ["http://bot:<pw>@<host>:8888", "http://bot:<pw>@<host>:8889", "http://bot:<pw>@<host>:8890"]

A whole checkout run stays on one IP, so the session doesn't switch addresses partway through.

The IPs must be assigned to the machine's network interface (check with `ip addr`). Ways to get them:
- **VPS (easiest):** most providers (Hetzner, DigitalOcean, Vultr, Linode) give each server a free
  IPv6 /64, or sell extra IPv4s for about $1-3/month each. Add them with
  `sudo ip addr add <ip>/<prefix> dev eth0` (or in the provider's netplan config so they persist).
- **IPv6 at home:** if your ISP gives you a /64 prefix, you can add more addresses from it the same way.
  Only works if your store's countermeasures see IPv6 (Shopify supports IPv6).
- **Home IPv4:** you normally have only one public IPv4, so extra local IPs won't show up as
  different addresses. Use a VPS for that.

## Notes
- Selectors target Shopify's current one-page checkout. If Shopify changes field names,
  the failure screenshot shows where it stopped; adjust `fill_checkout` / `pay` in bot.py.
- Bogus card number `1` = approved, `2` = declined, `3` = gateway error (edit `BOGUS_CARD`
  to test failure handling).
