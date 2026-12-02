"""Local mock of a Shopify store for testing bot.py without a real store.

Copies the parts of Shopify the bot touches: /products/<handle>.js, /cart/add.js,
/checkout -> one-page checkout with card fields in iframes, Bogus Gateway payment,
and a thank-you page. Every request is logged with its source IP, and each order is
appended to orders.jsonl with the IP it came from, so you can see which proxy exit was used.

    python mock_store.py --port 8000              # then store_url = "http://<this machine's IP>:8000"
    python mock_store.py --port 8000 --password letmein   # adds a storefront password page

Bogus Gateway: card "1" = approved, "2" = declined, "3" = gateway error, anything else = rejected.
"""

import argparse
import html
import json
import logging
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("store")

PRODUCTS = {
    "example-product": {
        "id": 1001, "title": "Example Product", "handle": "example-product",
        "variants": [
            {"id": 40001, "title": "Small", "price": 2500, "available": False},
            {"id": 40002, "title": "Medium", "price": 2500, "available": True},
            {"id": 40003, "title": "Large", "price": 2500, "available": True},
        ],
    },
    "limited-drop": {
        "id": 1002, "title": "Limited Drop", "handle": "limited-drop",
        "variants": [{"id": 40010, "title": "Default", "price": 9900, "available": True}],
    },
}
VARIANTS = {v["id"]: (p, v) for p in PRODUCTS.values() for v in p["variants"]}

CARTS: dict[str, list] = {}       # cart token -> [{"id", "quantity"}]
CHECKOUTS: dict[str, dict] = {}   # checkout token -> {"cart", "status"}
LOCK = threading.Lock()
STATE = {"password": None, "orders_file": "orders.jsonl", "order_no": 1000}

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font-family:sans-serif;max-width:640px;margin:2em auto}}input,select{{display:block;margin:.4em 0;padding:.4em;width:100%}}
iframe{{border:1px solid #ccc;height:42px;width:100%}}button{{padding:.8em 2em;margin-top:1em}}</style></head>
<body><h1>{title}</h1>{body}</body></html>"""

CARD_FIELD = """<!doctype html><html><body style="margin:0">
<input name="{name}" autocomplete="off" placeholder="{label}" style="width:100%;height:38px;border:0;padding:0 8px;box-sizing:border-box">
</body></html>"""


def money(cents):
    return f"${cents / 100:.2f}"


def checkout_html(token, cart):
    lines = "".join(
        f"<li>{html.escape(VARIANTS[i['id']][0]['title'])} - {html.escape(VARIANTS[i['id']][1]['title'])}"
        f" x {i['quantity']}</li>" for i in cart)
    total = sum(VARIANTS[i["id"]][1]["price"] * i["quantity"] for i in cart)
    sfx = secrets.token_hex(4)
    iframes = "".join(
        f'<iframe name="card-fields-{f}-{sfx}" src="/card-field?f={f}"></iframe>'
        for f in ["number", "expiry", "verification_value", "name"])
    body = f"""
<ul>{lines}</ul><p>Total: {money(total)}</p>
<h2>Contact</h2><input id="email" name="email" placeholder="Email">
<h2>Delivery</h2>
<select name="countryCode"><option value="CA">Canada</option><option value="US">United States</option></select>
<input name="firstName" placeholder="First name"><input name="lastName" placeholder="Last name">
<input name="address1" placeholder="Address"><input name="city" placeholder="City">
<select name="zone"><option value="ON">Ontario</option><option value="QC">Quebec</option><option value="BC">British Columbia</option>
<option value="NY">New York</option><option value="CA">California</option></select>
<input name="postalCode" placeholder="Postal code"><input name="phone" placeholder="Phone">
<h2>Shipping method</h2>
<label><input type="radio" name="shipping_methods" value="standard" checked style="display:inline;width:auto"> Standard $0.00</label>
<h2>Payment</h2>{iframes}
<p id="err" style="color:#b00"></p>
<button id="checkout-pay-button" type="button">Pay now</button>
<script>
const v = n => (document.querySelector(`[name="${{n}}"]`) || {{}}).value || "";
const card = f => {{ const fr = [...document.querySelectorAll('iframe')].find(x => x.name.startsWith('card-fields-' + f + '-'));
  return fr.contentDocument.querySelector('input').value; }};
document.getElementById('checkout-pay-button').onclick = async () => {{
  const body = {{email: v('email'), countryCode: v('countryCode'), firstName: v('firstName'), lastName: v('lastName'),
    address1: v('address1'), city: v('city'), zone: v('zone'), postalCode: v('postalCode'), phone: v('phone'),
    shipping: v('shipping_methods'),
    card: {{number: card('number'), expiry: card('expiry'), cvv: card('verification_value'), name: card('name')}}}};
  const r = await fetch('/checkouts/cn/{token}/complete', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(body)}});
  const j = await r.json();
  if (j.ok) location.href = '/checkouts/cn/{token}/thank-you'; else document.getElementById('err').textContent = j.error;
}};
</script>"""
    return PAGE.format(title="Checkout", body=body)


class Handler(BaseHTTPRequestHandler):
    server_version = "MockShopify/1.0"

    def log_message(self, fmt, *args):
        pass  # we log ourselves, with the source IP up front

    # ---- helpers ----
    def ip(self):
        return self.client_address[0]

    def cookie(self, name):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c[name].value if name in c else None

    def send(self, status, body, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        log.info("%-15s %s %s -> %d", self.ip(), self.command, self.path, status)

    def json(self, status, obj, headers=None):
        self.send(status, json.dumps(obj), "application/json", headers)

    def redirect(self, location, headers=None):
        self.send(302, "", headers={"Location": location, **(headers or {})})

    def body_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def locked(self):
        if not STATE["password"] or self.cookie("storefront_digest") == "ok":
            return False
        path = urlsplit(self.path).path
        return path not in ("/password",)

    # ---- routes ----
    def do_GET(self):
        path = urlsplit(self.path).path
        if self.locked():
            return self.redirect("/password")

        if path == "/password":
            return self.send(200, PAGE.format(title="Password", body=
                '<form method="post" action="/password"><input type="password" name="password">'
                '<button>Enter</button></form>'))
        if path == "/":
            items = "".join(f'<li><a href="/products/{h}">{html.escape(p["title"])}</a></li>'
                            for h, p in PRODUCTS.items())
            return self.send(200, PAGE.format(title="Mock Store", body=f"<ul>{items}</ul>"))
        if path.startswith("/products/") and path.endswith(".js"):
            p = PRODUCTS.get(path[len("/products/"):-3])
            return self.json(200, p) if p else self.json(404, {"status": 404, "description": "Not found"})
        if path.startswith("/products/"):
            p = PRODUCTS.get(path[len("/products/"):])
            if not p:
                return self.send(404, "Not found")
            return self.send(200, PAGE.format(title=html.escape(p["title"]), body="<pre>" +
                             html.escape(json.dumps(p, indent=2)) + "</pre>"))
        if path == "/cart.js":
            return self.json(200, {"items": CARTS.get(self.cookie("cart") or "", [])})
        if path == "/cart":
            return self.send(200, PAGE.format(title="Cart", body="<pre>" + html.escape(
                json.dumps(CARTS.get(self.cookie("cart") or "", []))) + "</pre>"))
        if path == "/checkout":
            cart = CARTS.get(self.cookie("cart") or "")
            if not cart:
                return self.redirect("/cart")
            token = secrets.token_hex(12)
            with LOCK:
                CHECKOUTS[token] = {"cart": [dict(i) for i in cart], "status": "open", "cart_token": self.cookie("cart")}
            return self.redirect(f"/checkouts/cn/{token}")
        if path == "/card-field":
            f = parse_qs(urlsplit(self.path).query).get("f", ["number"])[0]
            label = {"number": "Card number", "expiry": "MM / YY", "verification_value": "CVV",
                     "name": "Name on card"}.get(f, f)
            return self.send(200, CARD_FIELD.format(name=html.escape(f), label=label))
        if path.startswith("/checkouts/cn/"):
            parts = path.split("/")
            co = CHECKOUTS.get(parts[3])
            if not co:
                return self.send(404, "Checkout not found")
            if len(parts) > 4 and parts[4] == "thank-you":
                if co["status"] != "paid":
                    return self.redirect(f"/checkouts/cn/{parts[3]}")
                return self.send(200, PAGE.format(title="Thank you!",
                                 body=f"<p>Order #{co['order_no']} confirmed.</p>"))
            return self.send(200, checkout_html(parts[3], co["cart"]))
        return self.send(404, "Not found")

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/password":
            n = int(self.headers.get("Content-Length", 0))
            pw = parse_qs(self.rfile.read(n).decode()).get("password", [""])[0]
            if pw == STATE["password"]:
                return self.redirect("/", {"Set-Cookie": "storefront_digest=ok; Path=/"})
            return self.redirect("/password")
        if self.locked():
            return self.json(401, {"error": "password required"})

        if path == "/cart/add.js":
            data = self.body_json()
            items = data.get("items") or [{"id": data.get("id"), "quantity": data.get("quantity", 1)}]
            for i in items:
                pv = VARIANTS.get(int(i["id"]))
                if not pv:
                    return self.json(404, {"status": 404, "description": "Cannot find variant"})
                if not pv[1]["available"]:
                    return self.json(422, {"status": 422, "description": "Sold out"})
            token = self.cookie("cart") or secrets.token_hex(12)
            with LOCK:
                cart = CARTS.setdefault(token, [])
                for i in items:
                    cart.append({"id": int(i["id"]), "quantity": int(i.get("quantity", 1))})
            return self.json(200, {"items": items}, {"Set-Cookie": f"cart={token}; Path=/"})

        if path.startswith("/checkouts/cn/") and path.endswith("/complete"):
            token = path.split("/")[3]
            co = CHECKOUTS.get(token)
            if not co or co["status"] != "open":
                return self.json(404, {"ok": False, "error": "Checkout not found or already paid"})
            data = self.body_json()
            missing = [k for k in ("email", "firstName", "lastName", "address1", "city", "postalCode") if not data.get(k)]
            if missing:
                return self.json(200, {"ok": False, "error": "Missing: " + ", ".join(missing)})
            number = data.get("card", {}).get("number", "").replace(" ", "")
            if number == "2":
                return self.json(200, {"ok": False, "error": "Card declined (Bogus Gateway)"})
            if number == "3":
                return self.json(200, {"ok": False, "error": "Gateway error (Bogus Gateway)"})
            if number != "1":
                return self.json(200, {"ok": False, "error": "Only Bogus Gateway test cards are accepted"})
            with LOCK:
                STATE["order_no"] += 1
                co.update(status="paid", order_no=STATE["order_no"])
                CARTS.pop(co.get("cart_token") or "", None)
                order = {"order": STATE["order_no"], "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                         "ip": self.ip(), "email": data["email"], "items": co["cart"],
                         "user_agent": self.headers.get("User-Agent", "")}
                with open(STATE["orders_file"], "a") as f:
                    f.write(json.dumps(order) + "\n")
            log.info("%-15s ORDER #%d placed (%s)", self.ip(), order["order"], data["email"])
            return self.json(200, {"ok": True, "order": order["order"]})

        return self.json(404, {"error": "Not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--password", help="require a storefront password, like a dev store")
    ap.add_argument("--orders-file", default="orders.jsonl")
    args = ap.parse_args()
    STATE["password"] = args.password
    STATE["orders_file"] = args.orders_file
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    log.info("Mock store on http://%s:%d (products: %s)", args.host, args.port, ", ".join(PRODUCTS))
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
