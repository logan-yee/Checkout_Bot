"""Minimal HTTP/HTTPS forward proxy (no dependencies).

Run one on each machine/VPS you control to give the bot a distinct exit IP.
Supports CONNECT (HTTPS tunnelling) and plain HTTP, with optional Basic auth.

    python proxy_server.py --port 8888 --user bot --password changeme

Then add "http://bot:changeme@<that machine's IP>:8888" to `proxies` in config.toml.

Several exit IPs on one machine (each must be assigned to this machine):

    python proxy_server.py --port 8888 --user bot --password changeme \
        --source-ip 203.0.113.10 --source-ip 203.0.113.11 --source-ip 2001:db8::2

Port 8888 exits via the first IP, 8889 via the second, and so on.
"""

import argparse
import asyncio
import base64
import logging
import socket
from urllib.parse import urlsplit

log = logging.getLogger("proxy")


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def read_head(reader: asyncio.StreamReader) -> tuple[str, list[str]]:
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    return lines[0], [l for l in lines[1:] if l]


async def forward_body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, headers: list[str]):
    """Copy one request body (Content-Length or chunked) and nothing past it."""
    def value(name):
        return next((h.split(":", 1)[1].strip() for h in headers
                     if h.lower().startswith(name + ":")), "")

    if "chunked" in value("transfer-encoding").lower():
        while True:
            size_line = await reader.readuntil(b"\r\n")
            writer.write(size_line)
            size = int(size_line.split(b";")[0].strip(), 16)
            if size == 0:
                # trailers (if any) end with an empty line
                while (line := await reader.readuntil(b"\r\n")) != b"\r\n":
                    writer.write(line)
                writer.write(b"\r\n")
                return
            writer.write(await reader.readexactly(size + 2))  # data + CRLF
    elif n := int(value("content-length") or 0):
        writer.write(await reader.readexactly(n))


def make_handler(auth: str | None, source_ip: str | None = None):
    def connect(host, port):
        if not source_ip:
            return asyncio.open_connection(host, port)
        fam = socket.AF_INET6 if ":" in source_ip else socket.AF_INET
        return asyncio.open_connection(host, port, family=fam, local_addr=(source_ip, 0))

    async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter):
        peer = client_w.get_extra_info("peername")
        try:
            request_line, headers = await read_head(client_r)
            method, target, version = request_line.split(" ", 2)

            if auth:
                got = next((h.split(":", 1)[1].strip() for h in headers
                            if h.lower().startswith("proxy-authorization:")), "")
                if got != f"Basic {auth}":
                    client_w.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                                   b"Proxy-Authenticate: Basic realm=\"proxy\"\r\n"
                                   b"Content-Length: 0\r\n\r\n")
                    await client_w.drain()
                    client_w.close()
                    return
            headers = [h for h in headers if not h.lower().startswith(("proxy-authorization:", "proxy-connection:"))]

            if method == "CONNECT":
                host, port = target.rsplit(":", 1)
                up_r, up_w = await connect(host, int(port))
                client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_w.drain()
                log.info("%s %s %s via %s", peer[0], method, target, source_ip or "default")
                await asyncio.gather(pipe(client_r, up_w), pipe(up_r, client_w))
                return

            # Plain HTTP: forward exactly one request, then close both sides. Piping the
            # client connection through raw would send any later keep-alive request
            # unrewritten (Proxy-Authorization included) to this first request's host.
            u = urlsplit(target)
            host, port = u.hostname, u.port or 80
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            headers = [h for h in headers if not h.lower().startswith(("connection:", "keep-alive:"))]
            up_r, up_w = await connect(host, port)
            log.info("%s %s %s via %s", peer[0], method, target, source_ip or "default")
            up_w.write(f"{method} {path} {version}\r\n".encode("latin-1"))
            for h in headers + ["Connection: close"]:
                up_w.write(f"{h}\r\n".encode("latin-1"))
            up_w.write(b"\r\n")
            await forward_body(client_r, up_w, headers)
            await up_w.drain()

            status, resp_headers = await read_head(up_r)
            resp_headers = [h for h in resp_headers
                            if not h.lower().startswith(("connection:", "keep-alive:"))]
            client_w.write(f"{status}\r\n".encode("latin-1"))
            for h in resp_headers + ["Connection: close"]:
                client_w.write(f"{h}\r\n".encode("latin-1"))
            client_w.write(b"\r\n")
            await pipe(up_r, client_w)  # upstream closes after the response
            up_w.close()
        except Exception as e:
            log.debug("error from %s: %s", peer, e)
            try:
                client_w.close()
            except Exception:
                pass

    return handle


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8888)
    ap.add_argument("--user")
    ap.add_argument("--password")
    ap.add_argument("--source-ip", action="append",
                    help="Local IP to send outbound traffic from. Repeat for several; "
                         "each gets its own port: --port, --port+1, ...")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(message)s")

    auth = None
    if args.user:
        auth = base64.b64encode(f"{args.user}:{args.password or ''}".encode()).decode()
    elif args.host != "127.0.0.1":
        log.warning("No --user/--password set: anyone who can reach this port can use the proxy.")

    sources = args.source_ip or [None]
    servers = []
    for i, ip in enumerate(sources):
        port = args.port + i
        servers.append(await asyncio.start_server(make_handler(auth, ip), args.host, port))
        log.info("Proxy listening on %s:%d -> exits via %s", args.host, port, ip or "default route")
    await asyncio.gather(*(s.serve_forever() for s in servers))

if __name__ == "__main__":
    asyncio.run(main())
