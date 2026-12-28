#!/usr/bin/python3
"""Show whatever is piped into stdin in a web page, live, in an xterm.js terminal.

    journalctl -f | webpipe
    make 2>&1 | webpipe --tee --open

Needs the websockets library. The page and xterm.js are served from web/ next to
this file, so it works offline. It also runs directly from a checkout.
"""
import argparse
import asyncio
import errno
import http
import ipaddress
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
from concurrent.futures import CancelledError
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

__version__ = "0.1.0"

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8"}
DEFAULT_PORT = 8090
CHUNK = 64 * 1024
WINDOW = 1024 * 1024    # bytes sent to a browser but not yet rendered by it
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")


class History:
    """The most recent `limit` bytes of the stream, addressed by absolute offset.

    Browsers each read from here at their own pace, so a slow one neither blocks
    the pipe nor makes memory grow; it skips ahead if it falls too far behind.
    """

    def __init__(self, limit):
        self.limit = limit
        self.buf = bytearray()
        self.base = 0           # absolute offset of buf[0]
        self.eof = False
        self.changed = asyncio.Event()

    @property
    def end(self):
        return self.base + len(self.buf)

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    async def append(self, data):
        self.buf += data
        if len(self.buf) > self.limit:
            # Trim a bit extra so this doesn't run for every chunk, and cut after
            # a newline if there is one nearby.
            cut = len(self.buf) - self.limit * 9 // 10
            newline = self.buf.find(b"\n", cut, cut + CHUNK)
            if newline >= 0:
                cut = newline + 1
            del self.buf[:cut]
            self.base += cut
        self.notify()

    async def finish(self):
        self.eof = True
        self.notify()

    def read(self, offset):
        start = offset - self.base
        return bytes(self.buf[start:start + CHUNK])


def host_allowed(host, extra):
    """Refuse unknown Host names, so a DNS-rebinding website can't read the stream."""
    try:
        name = (urlsplit("//" + host).hostname or "").rstrip(".")
    except ValueError:
        return False
    try:
        ipaddress.ip_address(name.split("%")[0])
        return True
    except ValueError:
        pass
    own = socket.gethostname().lower()
    return name in {"localhost", own, own.split(".")[0] + ".local", *extra}


class App:
    def __init__(self, args):
        self.args = args
        self.history = History(int(args.buffer * 1024 * 1024))
        self.session = secrets.token_hex(8)     # tells a page it reconnected to a new run
        self.clients = set()
        self.clients_changed = asyncio.Event()

    def respond(self, status, body=b"", ctype="text/plain; charset=utf-8", **extra):
        headers = Headers({
            "Content-Type": ctype,
            "Content-Length": str(len(body)),
            "Cache-Control": "no-cache",
            "Connection": "close",
            "Content-Security-Policy": CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        })
        for key, value in extra.items():
            headers[key.replace("_", "-")] = value
        return Response(status.value, status.phrase, headers, body)

    def process_request(self, connection, request):
        host = request.headers.get("Host", "")
        if not host_allowed(host, self.args.allow_host):
            return self.respond(http.HTTPStatus.FORBIDDEN,
                                b"Unknown host name; start webpipe with --allow-host NAME\n")
        path = urlsplit(request.path).path
        if path == "/ws":
            # Browsers let any website open a WebSocket to localhost, so check.
            origin = request.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != host.lower():
                return self.respond(http.HTTPStatus.FORBIDDEN, b"Cross-origin request refused\n")
            return None
        if path == "/ping":
            return self.respond(http.HTTPStatus.OK)
        if path == "/raw":
            return self.respond(http.HTTPStatus.OK, bytes(self.history.buf),
                                Content_Disposition='attachment; filename="webpipe.log"')
        file = (WEB / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
        if file.is_relative_to(WEB) and file.suffix in TYPES and file.is_file():
            return self.respond(http.HTTPStatus.OK, file.read_bytes(), TYPES[file.suffix])
        return self.respond(http.HTTPStatus.NOT_FOUND, b"Not found\n")

    async def send_stream(self, ws, client):
        history = self.history
        while True:
            await client.in_flight_below(WINDOW)
            if client.offset < history.base:
                # Let it finish first: skipping resets the in-flight count, and
                # a fast producer would otherwise flood the browser.
                await client.in_flight_below(1)
            changed = history.changed
            base = history.base
            if client.offset < base:
                skip = {"type": "skip", "from": client.offset, "to": base}
                client.offset = client.acked = base
                await ws.send(json.dumps(skip))
            elif data := history.read(client.offset):
                client.offset += len(data)
                await ws.send(data)
            elif history.eof:
                await ws.send('{"type": "eof"}')
                return
            else:
                await changed.wait()

    async def handler(self, ws):
        """Binary frames carry the stream, JSON text frames everything else.

        The browser answers with the absolute offset it has rendered so far.
        """
        client = Client()
        query = parse_qs(urlsplit(ws.request.path).query)
        if query.get("session") == [self.session]:
            try:
                client.offset = min(max(int(query["offset"][0]), 0), self.history.end)
            except (KeyError, ValueError):
                pass
        client.acked = client.offset
        self.clients.add(client)
        self.clients_changed.set()
        sender = None
        try:
            await ws.send(json.dumps({
                "type": "hello", "session": self.session, "offset": client.offset,
                "received": self.history.end,
                "title": self.args.title, "scrollback": self.args.scrollback}))
            sender = asyncio.create_task(self.send_stream(ws, client))
            async for message in ws:
                try:
                    client.acked = max(client.acked, int(message))
                except ValueError:
                    continue
                client.ack_event.set()
        except ConnectionClosed:
            pass
        finally:
            if sender:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            self.clients.discard(client)
            self.clients_changed.set()

    async def hint_if_silent(self):
        await asyncio.sleep(5)
        if not self.history.end and not self.history.eof:
            print("webpipe: no input yet. Many programs hold back output going to a pipe; "
                  "try their option\n         (tcpdump -l, grep --line-buffered, python -u) "
                  "or stdbuf -oL. Or is sudo asking for a password?",
                  file=sys.stderr, flush=True)

    async def wait_done(self):
        """Return once stdin has ended and the last page was closed (--exit)."""
        while not self.history.eof:
            await self.history.changed.wait()
        seen = False
        while True:
            self.clients_changed.clear()
            seen = seen or bool(self.clients)
            if seen and not self.clients:
                try:    # a page that is only being reloaded comes back quickly
                    await asyncio.wait_for(self.clients_changed.wait(), 3)
                except TimeoutError:
                    return
            else:
                await self.clients_changed.wait()


class Client:
    def __init__(self):
        self.offset = 0         # sent up to here
        self.acked = 0          # rendered up to here
        self.ack_event = asyncio.Event()

    async def in_flight_below(self, limit):
        while self.offset - self.acked >= limit:
            self.ack_event.clear()
            await self.ack_event.wait()


def read_stdin(loop, history, tee):
    """Runs in a thread, because stdin may be a regular file, which can't be polled."""
    def call(coro):
        # Waiting for the result keeps a fast producer from flooding the loop.
        asyncio.run_coroutine_threadsafe(coro, loop).result()

    try:
        while data := os.read(0, CHUNK):
            if tee:
                try:
                    # Not sys.stdout: its lock would block exiting while the
                    # reader of our output is stalled.
                    rest = memoryview(data)
                    while rest:
                        rest = rest[os.write(1, rest):]
                except BrokenPipeError:
                    tee = False
                    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
            call(history.append(data))
        call(history.finish())
    except (RuntimeError, CancelledError):
        pass    # the loop is shutting down


def listen(bind, port):
    """Listen on the given port, or on the first free one from DEFAULT_PORT."""
    family, kind, proto, _, address = socket.getaddrinfo(
        bind, None, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)[0]
    for candidate in [port] if port is not None else range(DEFAULT_PORT, DEFAULT_PORT + 20):
        sock = socket.socket(family, kind, proto)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((address[0], candidate, *address[2:]))
            sock.listen(100)
            return sock
        except OSError as e:
            sock.close()
            if e.errno != errno.EADDRINUSE or port is not None:
                raise
    raise OSError(errno.EADDRINUSE, f"no free port from {DEFAULT_PORT}")


def page_url(sock):
    host, port = sock.getsockname()[:2]
    if ipaddress.ip_address(host.split("%")[0]).is_unspecified:
        host = socket.gethostname()
    elif ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/"


async def run(args, sock):
    app = App(args)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    server = await serve(app.handler, sock=sock, process_request=app.process_request,
                         compression=None, max_size=1024, close_timeout=1)
    url = page_url(sock)
    print(f"webpipe: {url}", file=sys.stderr, flush=True)
    if args.open:
        subprocess.Popen(["xdg-open", url], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    threading.Thread(target=read_stdin, args=(loop, app.history, args.tee),
                     daemon=True).start()
    hint = asyncio.create_task(app.hint_if_silent())
    waits = [asyncio.create_task(stop.wait())]
    if args.exit:
        waits.append(asyncio.create_task(app.wait_done()))
    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    for task in [hint, *waits]:
        task.cancel()

    server.close()
    try:    # browsers may hold idle connections open, so don't wait for those
        await asyncio.wait_for(server.wait_closed(), 1.5)
    except TimeoutError:
        pass


def main():
    parser = argparse.ArgumentParser(
        prog="webpipe", description="Show stdin live in a web page with an xterm.js terminal.")
    parser.add_argument("-p", "--port", type=int,
                        help=f"port (default: first free one from {DEFAULT_PORT})")
    parser.add_argument("-b", "--bind", default="127.0.0.1", metavar="ADDR",
                        help="address to listen on (default: %(default)s); anyone who can "
                             "reach it can read the stream")
    parser.add_argument("-t", "--title", default="webpipe", help="page title")
    parser.add_argument("-o", "--open", action="store_true", help="open the page in the browser")
    parser.add_argument("-T", "--tee", action="store_true", help="also copy stdin to stdout")
    parser.add_argument("-x", "--exit", action="store_true",
                        help="exit when stdin has ended and the last page was closed "
                             "(default: serve until Ctrl-C)")
    parser.add_argument("--buffer", type=float, default=16, metavar="MB",
                        help="output kept for pages opened later (default: %(default)s)")
    parser.add_argument("--scrollback", type=int, default=50000, metavar="LINES",
                        help="lines kept in the page (default: %(default)s)")
    parser.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                        type=str.lower, help="accept this host name in the URL as well; IP "
                        "addresses, localhost and this machine's name always work")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args()
    if sys.stdin.isatty():
        parser.error("nothing is piped in; try: ping localhost | webpipe")
    if args.buffer <= 0:
        parser.error("--buffer must be positive")

    # Port scanners and half-open browser connections aren't worth a traceback.
    logging.getLogger("websockets.server").addFilter(
        lambda record: record.getMessage() != "opening handshake failed")
    try:
        sock = listen(args.bind, args.port)
    except (OSError, OverflowError) as e:
        sys.exit(f"webpipe: cannot listen on {args.bind}: {e}")
    asyncio.run(run(args, sock))


if __name__ == "__main__":
    main()
