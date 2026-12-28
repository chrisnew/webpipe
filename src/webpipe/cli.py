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
import re
import resource
import secrets
import select
import signal
import socket
import subprocess
import sys
import threading
from concurrent.futures import CancelledError
from pathlib import Path
from urllib.parse import parse_qs

# Browsers send some 20 headers. This bounds what an unfinished request can hold.
os.environ["WEBSOCKETS_MAX_NUM_HEADERS"] = "64"

from websockets.asyncio.server import ServerConnection, serve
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
MAX_CONNECTIONS = 256   # of any kind; more are dropped
MAX_CLIENTS = 100       # pages
MAX_DOWNLOADS = 4       # of /raw at once, each holds a copy of the buffer
MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024  # in all of them; one is always possible
STALL_TIMEOUT = 15      # seconds without progress until a download is dropped
MIN_BUFFER, MAX_BUFFER = 0.001, 16 * 1024   # MB
MAX_SCROLLBACK = 1_000_000
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
SECURITY_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": CSP,
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
DEFAULT_PORTS = {"http": 80, "https": 443}
AUTHORITY = re.compile(     # [IPv6%zone]:port or name:port
    r"(?:\[([0-9a-f:.]+)(?:%[\w.~%-]+)?\]|([\w.-]+))(?::([0-9]{1,5}))?", re.ASCII)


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
            newline = self.buf.find(b"\n", cut, cut + min(CHUNK, self.limit // 4))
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


def parse_authority(text):
    """Split HOST[:PORT] into (name, port or None), or return None if it is malformed."""
    match = AUTHORITY.fullmatch(text.lower())
    if not match:
        return None
    ipv6, name, port = match.groups()
    if port is not None and not 0 < (port := int(port)) < 65536:
        return None
    if ipv6:
        try:
            return str(ipaddress.IPv6Address(ipv6)), port
        except ValueError:
            return None
    name = name.removesuffix(".")
    return (name, port) if all(name.split(".")) else None


def allowed_host(text):
    """Parse --allow-host into (name, origin or None)."""
    scheme, is_url, rest = text.rpartition("://")
    scheme = scheme.lower()
    try:
        parsed = parse_authority(rest.removesuffix("/").encode("idna").decode())
    except UnicodeError:
        parsed = None
    if not parsed or (is_url and scheme not in DEFAULT_PORTS):
        raise argparse.ArgumentTypeError(f"not a host name or http(s) URL without path: {text!r}")
    name, port = parsed
    if is_url:
        return name, (scheme, name, port or DEFAULT_PORTS[scheme])
    if port:
        raise argparse.ArgumentTypeError(f"to include a port, use http(s)://{text}")
    return name, None


def is_ip(name):
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def load_files():
    """Read the page into memory, so that requests never get near the file system."""
    return {"/" + file.relative_to(WEB).as_posix(): (file.read_bytes(), TYPES[file.suffix])
            for file in WEB.rglob("*")
            if file.suffix in TYPES and file.is_file() and not file.is_symlink()}


class Connection(ServerConnection):
    """Counts connections from the start, also those that never send a request."""
    open = 0
    limit = MAX_CONNECTIONS

    def connection_made(self, transport):
        super().connection_made(transport)
        Connection.open += 1
        if Connection.open > self.limit:
            transport.abort()

    def connection_lost(self, exc):
        Connection.open -= 1
        super().connection_lost(exc)


class App:
    def __init__(self, args, address=("127.0.0.1", DEFAULT_PORT)):
        self.args = args
        self.history = History(int(args.buffer * 1024 * 1024))
        self.session = secrets.token_hex(8)     # tells a page it reconnected to a new run
        self.clients = set()
        self.clients_changed = asyncio.Event()
        self.had_client = False
        self.downloads = {}                     # task watching it -> size
        self.files = load_files()
        self.files["/"] = self.files["/index.html"]

        # Any name whose DNS an attacker controls could be pointed here (DNS
        # rebinding), so trust as few as possible. IP addresses are safe.
        self.port = address[1]
        self.names = {name for name, _ in args.allow_host}
        self.origins = {origin for _, origin in args.allow_host if origin}
        self.own_names = {"localhost"}
        if not ipaddress.ip_address(address[0]).is_loopback:
            self.own_names.add(socket.gethostname().lower())    # page_url() shows it

    def respond(self, status, body=b"", ctype="text/plain; charset=utf-8", **extra):
        headers = {
            "Content-Type": ctype,
            "Content-Length": str(len(body)),
            "Connection": "close",
            **SECURITY_HEADERS,
            **{key.replace("_", "-"): value for key, value in extra.items()},
        }
        return Response(status.value, status.phrase, Headers(headers), body)

    def host_allowed(self, name):
        return is_ip(name) or name in self.own_names or name in self.names

    def origin_allowed(self, origin, host, forwarded_proto=None):
        """Whether an Origin header is that of our own page, requested from `host`."""
        scheme, _, rest = origin.lower().partition("://")
        parsed = parse_authority(rest)
        if scheme not in DEFAULT_PORTS or not parsed:
            return False
        origin = (scheme, parsed[0], parsed[1] or DEFAULT_PORTS[scheme])

        name, port = host
        if configured := {known for known in self.origins if known[1] == name}:
            return origin in configured
        # A page can't set X-Forwarded-Proto, only a proxy can.
        if forwarded_proto in DEFAULT_PORTS:
            expected = forwarded_proto
        elif port:
            expected = scheme       # only one of them can be on that port
        elif name in self.names and self.port != 80:
            expected = "https"      # the default port isn't ours, so there is a proxy
        else:
            expected = "http"
        return origin == (expected, name, port or DEFAULT_PORTS[expected])

    def process_request(self, connection, request):
        headers = request.headers
        hosts = headers.get_all("Host")
        host = parse_authority(hosts[0]) if len(hosts) == 1 else None
        if not host:
            return self.respond(http.HTTPStatus.BAD_REQUEST, b"Bad Host header\n")
        if not self.host_allowed(host[0]):
            return self.respond(http.HTTPStatus.FORBIDDEN,
                                b"Unknown host name; start webpipe with --allow-host NAME\n")
        method = getattr(request, "method", "GET")  # older websockets only accept GET
        if method not in ("GET", "HEAD"):
            return self.respond(http.HTTPStatus.METHOD_NOT_ALLOWED, b"Method not allowed\n",
                                Allow="GET, HEAD")
        path = request.path.partition("?")[0]
        if path == "/ws":
            # Browsers let any website open a WebSocket to localhost, so check.
            # They always send an Origin; if it is missing, a proxy removed it.
            origins = headers.get_all("Origin")
            proto = ",".join(headers.get_all("X-Forwarded-Proto")).partition(",")[0]
            if len(origins) != 1 or not self.origin_allowed(
                    origins[0], host, proto.strip().lower()):
                return self.respond(
                    http.HTTPStatus.FORBIDDEN,
                    b"Cross-origin request refused; behind a proxy, see --allow-host\n")
            if len(self.clients) >= MAX_CLIENTS:
                return self.respond(http.HTTPStatus.SERVICE_UNAVAILABLE, b"Too many pages\n")
            return None
        if path == "/raw":
            response = self.raw(connection, headers, method)
        elif path == "/ping":
            response = self.respond(http.HTTPStatus.OK)
        elif path in self.files:
            response = self.respond(http.HTTPStatus.OK, *self.files[path])
        else:
            response = self.respond(http.HTTPStatus.NOT_FOUND, b"Not found\n")
        if method == "HEAD":
            response.body = b""
        return response

    def process_response(self, connection, request, response):
        """Add our headers to the errors that websockets responds with by itself."""
        if response.status_code != http.HTTPStatus.SWITCHING_PROTOCOLS:
            for key, value in SECURITY_HEADERS.items():
                if key not in response.headers:
                    response.headers[key] = value

    def raw(self, connection, headers, method):
        # Other websites can't read this, but could trigger downloads. "none" is
        # the user, e.g. with a bookmark.
        site = headers.get_all("Sec-Fetch-Site")
        if site and site not in (["same-origin"], ["none"]):
            return self.respond(http.HTTPStatus.FORBIDDEN, b"Cross-origin request refused\n")
        size = len(self.history.buf)
        extra = {
            "Content_Length": str(size),
            "Content_Disposition": 'attachment; filename="webpipe.log"',
            "Content_Security_Policy": "sandbox; default-src 'none'",
            "Cache_Control": "private, no-store",
            "Accept_Ranges": "none",
        }
        if method == "HEAD":
            return self.respond(http.HTTPStatus.OK, **extra)
        if self.downloads and (len(self.downloads) >= MAX_DOWNLOADS
                               or sum(self.downloads.values()) + size > MAX_DOWNLOAD_BYTES):
            return self.respond(http.HTTPStatus.SERVICE_UNAVAILABLE,
                                b"Too many downloads, try again later\n", Retry_After="5")
        task = asyncio.create_task(self.watch_download(connection))
        self.downloads[task] = size
        task.add_done_callback(self.downloads.pop)
        return self.respond(http.HTTPStatus.OK, bytes(self.history.buf), **extra)

    async def watch_download(self, connection):
        """Return once it is closed, which is enforced when it makes no progress."""
        unsent = None
        while True:
            try:
                return await asyncio.wait_for(connection.wait_closed(), STALL_TIMEOUT)
            except TimeoutError:
                before, unsent = unsent, connection.transport.get_write_buffer_size()
                if unsent == before:
                    connection.transport.abort()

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
        query = parse_qs(ws.request.path.partition("?")[2])
        if query.get("session") == [self.session]:
            try:
                client.offset = min(max(int(query["offset"][0]), 0), self.history.end)
            except (KeyError, ValueError):
                pass
        client.acked = client.offset
        self.clients.add(client)
        self.had_client = True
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
                    client.acked = min(max(client.acked, int(message)), client.offset)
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
            warn("no input yet. Many programs hold back output going to a pipe; "
                 "try their option\n         (tcpdump -l, grep --line-buffered, python -u) "
                 "or stdbuf -oL. Or is sudo asking for a password?")

    async def wait_done(self):
        """Return once stdin has ended and the last page was closed (--exit).

        Without any page so far, wait for one: nobody has seen the output yet.
        """
        while not self.history.eof:
            await self.history.changed.wait()
        while True:
            self.clients_changed.clear()
            if self.had_client and not self.clients:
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


def warn(message):
    print(f"webpipe: {message}", file=sys.stderr, flush=True)


class StderrHandler(logging.Handler):
    """Drops messages while nobody reads our stderr, as waiting would stop the server."""

    def emit(self, record):
        try:
            if select.select([], [2], [], 0)[1]:
                # A writable pipe has room for this much.
                os.write(2, (self.format(record) + "\n").encode(errors="replace")[-4096:])
        except (OSError, ValueError):
            pass


def read_available():
    while True:
        try:
            return os.read(0, CHUNK)
        except BlockingIOError:     # whoever shares our stdin made it non-blocking
            select.select([0], [], [])


def write_stdout(data):
    # Not sys.stdout: its lock would block exiting while the reader of our
    # output is stalled.
    rest = memoryview(data)
    while rest:
        try:
            rest = rest[os.write(1, rest):]
        except BlockingIOError:
            select.select([], [1], [])


def read_stdin(loop, history, tee):
    """Runs in a thread, because stdin may be a regular file, which can't be polled."""
    def call(coro):
        # Waiting for the result keeps a fast producer from flooding the loop.
        asyncio.run_coroutine_threadsafe(coro, loop).result()

    try:
        try:
            while data := read_available():
                call(history.append(data))
                if tee:
                    try:
                        write_stdout(data)
                    except OSError as e:
                        tee = False
                        if e.errno != errno.EPIPE:
                            warn(f"--tee stopped, cannot write to stdout: {e.strerror}")
        except OSError as e:
            warn(f"cannot read stdin: {e.strerror}")
        call(history.finish())
    except (RuntimeError, CancelledError):
        pass    # the loop is shutting down


def listen(bind, port):
    """Listen on the given port, or on the first free one from DEFAULT_PORT."""
    family, kind, proto, _, address = socket.getaddrinfo(
        bind, None, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)[0]
    if ipaddress.ip_address(address[0]).is_unspecified and not is_ip(bind):
        # "", 0 or 0x0. Don't expose the stream to the network by accident.
        raise OSError(errno.EINVAL, "to listen on all addresses, use 0.0.0.0 or ::")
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


def page_url(address):
    host, port = address[:2]
    if ipaddress.ip_address(host).is_unspecified:
        host = socket.gethostname()
    elif ":" in host:
        host = "[" + host.replace("%", "%25") + "]"
    return f"http://{host}:{port}/"


def open_page(url):
    """Runs in a thread, as xdg-open may only return when the browser is closed."""
    try:
        status = subprocess.run(["xdg-open", url], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True).returncode
        if status:
            warn(f"could not open the browser, xdg-open failed with status {status}")
    except OSError as e:
        warn(f"could not open the browser: xdg-open: {e.strerror}")


def connection_limit():
    """Stay below the limit of open files, which is hard to recover from."""
    files = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    if files == resource.RLIM_INFINITY:
        return MAX_CONNECTIONS
    return max(1, min(MAX_CONNECTIONS, files - 32))


async def run(args, sock):
    address = sock.getsockname()
    app = App(args, address)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    Connection.limit = connection_limit()
    server = await serve(app.handler, sock=sock, process_request=app.process_request,
                         process_response=app.process_response, create_connection=Connection,
                         compression=None, max_size=1024, open_timeout=5, close_timeout=1)
    url = page_url(address)
    warn(url)
    if args.open:
        threading.Thread(target=open_page, args=(url,), daemon=True).start()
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


def buffer_size(text):
    value = float(text)
    if not MIN_BUFFER <= value <= MAX_BUFFER:   # also refuses nan
        raise argparse.ArgumentTypeError(f"must be between {MIN_BUFFER} and {MAX_BUFFER}")
    return value


def scrollback_size(text):
    value = int(text)
    if not 0 <= value <= MAX_SCROLLBACK:
        raise argparse.ArgumentTypeError(f"must be between 0 and {MAX_SCROLLBACK}")
    return value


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
                        help="exit when stdin has ended and the last page was closed; waits "
                             "for a first page (default: serve until Ctrl-C)")
    parser.add_argument("--buffer", type=buffer_size, default=16, metavar="MB",
                        help="output kept for pages opened later (default: %(default)s)")
    parser.add_argument("--scrollback", type=scrollback_size, default=50000, metavar="LINES",
                        help="lines kept in the page (default: %(default)s)")
    parser.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                        type=allowed_host, help="accept this host name in the URL as well, or "
                        "with http(s)://NAME[:PORT] only pages from there. IP addresses and "
                        "localhost always work, this machine's name does with --bind")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args()
    try:
        if os.isatty(0):
            parser.error("nothing is piped in; try: ping localhost | webpipe")
        os.fstat(0)
    except OSError:
        parser.error("stdin is closed")
    for fd in (1, 2):   # if closed, the next socket would take its place and get our output
        try:
            os.fstat(fd)
        except OSError:
            os.open(os.devnull, os.O_WRONLY)

    logging.basicConfig(handlers=[StderrHandler()])
    # Port scanners and half-open browser connections aren't worth a traceback.
    logging.getLogger("websockets.server").addFilter(
        lambda record: record.getMessage() != "opening handshake failed")
    try:
        sock = listen(args.bind, args.port)
    except (OSError, OverflowError, UnicodeError) as e:
        sys.exit(f"webpipe: cannot listen on {args.bind}: {e}")
    asyncio.run(run(args, sock))


if __name__ == "__main__":
    main()
