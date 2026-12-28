"""Run the real program with a pipe and talk to it like a browser would."""
import argparse
import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from webpipe import cli
from webpipe.cli import App, History, __version__, allowed_host, parse_authority

TIMEOUT = 10


class Webpipe:
    def __init__(self, *args):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "webpipe", *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = self.proc.stderr.readline().decode()
        match = re.fullmatch(r"webpipe: http://(.+)/\n", line)
        assert match, line + self.proc.stderr.read().decode()
        self.host = match[1]

    def write(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def end(self):
        self.proc.stdin.close()

    def get(self, path, **headers):
        request = urllib.request.Request(f"http://{self.host}{path}", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()

    def send(self, *lines, host="127.0.0.1"):
        """Send a request as is and return the whole response, or b"" if there is none."""
        address, port = self.host.rsplit(":", 1)
        with socket.create_connection((address, int(port)), TIMEOUT) as sock:
            head = [lines[0], *([f"Host: {host}"] if host else []), *lines[1:]]
            sock.sendall("\r\n".join([*head, "", ""]).encode())
            return b"".join(iter(lambda: sock.recv(65536), b""))

    def ws(self, query="", **kwargs):
        kwargs.setdefault("origin", f"http://{self.host}")
        return connect(f"ws://{self.host}/ws{query}", open_timeout=TIMEOUT, **kwargs)


@pytest.fixture
def webpipe():
    with contextlib.ExitStack() as stack:
        def start(*args):
            pipe = Webpipe("--port", "0", *args)

            def stop():
                pipe.proc.kill()
                pipe.proc.wait()
                for file in (pipe.proc.stdin, pipe.proc.stdout, pipe.proc.stderr):
                    file.close()
            stack.callback(stop)
            return pipe
        yield start


def read_stream(ws):
    """Return (control messages, stream) up to the end of the input."""
    controls, stream, offset = [], b"", 0
    while True:
        message = ws.recv(timeout=TIMEOUT)
        if isinstance(message, bytes):
            stream += message
            offset += len(message)
            ws.send(str(offset))
            continue
        message = json.loads(message)
        controls.append(message)
        if message["type"] == "hello":
            offset = message["offset"]
        elif message["type"] == "skip":
            offset = message["to"]
        elif message["type"] == "eof":
            return controls, stream


def test_stream_arrives_live(webpipe):
    pipe = webpipe("--title", "build")
    with pipe.ws() as ws:
        hello = json.loads(ws.recv(timeout=TIMEOUT))
        assert (hello["type"], hello["title"], hello["offset"]) == ("hello", "build", 0)
        pipe.write(b"\x1b[31mone\x1b[0m\n")
        assert ws.recv(timeout=TIMEOUT) == b"\x1b[31mone\x1b[0m\n"
        pipe.write(b"two\n")
        assert ws.recv(timeout=TIMEOUT) == b"two\n"
        pipe.end()
        assert json.loads(ws.recv(timeout=TIMEOUT)) == {"type": "eof"}


def test_later_pages_get_everything(webpipe):
    pipe = webpipe()
    data = b"".join(b"line %d\n" % i for i in range(100_000))
    pipe.write(data)
    pipe.end()
    for _ in range(2):
        with pipe.ws() as ws:
            assert read_stream(ws)[1] == data


def test_reconnect_continues(webpipe):
    pipe = webpipe()
    pipe.write(b"0123456789")
    with pipe.ws() as ws:
        session = json.loads(ws.recv(timeout=TIMEOUT))["session"]
        assert ws.recv(timeout=TIMEOUT) == b"0123456789"
    pipe.end()
    with pipe.ws(f"?session={session}&offset=4") as ws:
        assert read_stream(ws)[1] == b"456789"
    with pipe.ws("?session=other&offset=4") as ws:
        assert read_stream(ws)[1] == b"0123456789"


def test_slow_page_skips_and_does_not_block(webpipe):
    pipe = webpipe("--buffer", "0.5", "--tee")
    total = 4 * 1024 * 1024
    with pipe.ws() as ws:
        assert json.loads(ws.recv(timeout=TIMEOUT))["type"] == "hello"
        # Nothing is acknowledged here, yet all input gets through.
        for _ in range(total // 65536):
            pipe.write(b"x" * 65535 + b"\n")
            assert len(pipe.proc.stdout.read(65536)) == 65536
        pipe.end()
        received, offset = 0, 0
        while True:
            message = ws.recv(timeout=TIMEOUT)
            if isinstance(message, bytes):
                received += len(message)
                offset += len(message)
                ws.send(str(offset))
            elif (message := json.loads(message))["type"] == "skip":
                assert message["from"] == offset
                offset = message["to"]
            else:
                assert message == {"type": "eof"}
                break
    assert offset == total
    assert received < total


def test_tee(webpipe):
    pipe = webpipe("--tee")
    pipe.write(b"copied\n")
    assert pipe.proc.stdout.readline() == b"copied\n"


def test_exit_after_last_page_closed(webpipe):
    pipe = webpipe("--exit")
    pipe.end()
    with pipe.ws() as ws:
        read_stream(ws)
        assert pipe.proc.poll() is None
    assert pipe.proc.wait(TIMEOUT) == 0


def test_sigterm_exits_cleanly(webpipe):
    pipe = webpipe()
    pipe.proc.terminate()
    assert pipe.proc.wait(TIMEOUT) == 0


def test_page_and_its_files(webpipe):
    pipe = webpipe()
    status, headers, page = pipe.get("/")
    assert status == 200
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    files = re.findall(r'(?:src|href)="([^":]+\.(?:js|css))"', page.decode())
    assert "app.js" in files and "vendor/xterm.js" in files
    for file in files:
        assert pipe.get("/" + file)[0] == 200, file


def test_raw(webpipe):
    pipe = webpipe("--tee")
    pipe.write(b"saved\n")
    pipe.proc.stdout.readline()
    with pipe.ws() as ws:       # wait until it is in the buffer
        ws.recv(timeout=TIMEOUT)
        ws.recv(timeout=TIMEOUT)
    assert pipe.get("/raw")[2] == b"saved\n"


@pytest.mark.parametrize("path", ["/../cli.py", "/vendor/../../cli.py", "/nope", "/vendor/LICENSE"])
def test_other_files_are_not_served(webpipe, path):
    assert webpipe().get(path)[0] == 404


def test_foreign_requests_are_refused(webpipe):
    pipe = webpipe("--allow-host", "Proxy.example")
    assert pipe.get("/raw", Host="evil.example")[0] == 403
    assert pipe.get("/raw", Host="proxy.example")[0] == 200
    with pytest.raises(InvalidStatus) as refused, pipe.ws(origin="http://evil.example"):
        pass
    assert refused.value.response.status_code == 403
    with pipe.ws(origin=f"http://{pipe.host}"):
        pass


@pytest.mark.parametrize(("text", "parsed"), [
    ("localhost:8090", ("localhost", 8090)), ("LocalHost.", ("localhost", None)),
    ("127.0.0.1", ("127.0.0.1", None)), ("[::1]:8090", ("::1", 8090)),
    ("[FE80:0::1%25eth0]", ("fe80::1", None)),
    ("", None), (":80", None), (".", None), ("a..b", None), ("localhost..", None),
    ("[bad", None), ("[::1", None), ("[bad]", None), ("::1", None),
    ("127.0.0.1%20.evil.test:8090", None), ("evil@localhost", None), ("localhost/evil", None),
    ("localhost?evil", None), ("localhost#evil", None), ("local\thost", None),
    ("evil.com\\@localhost", None),
    ("localhost:", None), ("localhost:abc", None), ("localhost:0", None),
    ("localhost:99999", None), ("localhost:80:80", None),
])
def test_parse_authority(text, parsed):
    assert parse_authority(text) == parsed


@pytest.mark.parametrize(("text", "parsed"), [
    ("Proxy.example.", ("proxy.example", None)),
    ("münchen.example", ("xn--mnchen-3ya.example", None)),
    ("https://proxy.example/", ("proxy.example", ("https", "proxy.example", 443))),
    ("http://proxy.example:81", ("proxy.example", ("http", "proxy.example", 81))),
])
def test_allow_host_values(text, parsed):
    assert allowed_host(text) == parsed


@pytest.mark.parametrize("text", [
    "", "*.example", "proxy.example:80", "ftp://proxy.example", "https://proxy.example/path",
    "https://", "a" * 70 + ".example",
])
def test_bad_allow_host_values(text):
    with pytest.raises(argparse.ArgumentTypeError):
        allowed_host(text)


def app(*allow_host, address=("127.0.0.1", 8090)):
    async def create():
        return App(argparse.Namespace(
            buffer=1, allow_host=[allowed_host(host) for host in allow_host]), address)
    return asyncio.run(create())


def test_trusted_host_names(monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "Box")
    for name, local, public in [
        ("localhost", True, True), ("127.0.0.1", True, True), ("::1", True, True),
        ("extra", True, True), ("box", False, True), ("box.local", False, False),
        ("evil.example", False, False), ("127.0.0.1.evil.example", False, False),
    ]:
        assert app("extra").host_allowed(name) is local, name
        assert app("extra", address=("0.0.0.0", 8090)).host_allowed(name) is public, name


@pytest.mark.parametrize(("allow", "origin", "host", "proto", "allowed"), [
    ([], "http://localhost:8090", "localhost:8090", "", True),
    ([], "http://localhost:8091", "localhost:8090", "", False),
    ([], "http://localhost", "localhost:8090", "", False),
    ([], "ftp://localhost:8090", "localhost:8090", "", False),
    ([], "//localhost:8090", "localhost:8090", "", False),
    ([], "http://localhost:8090/x", "localhost:8090", "", False),
    ([], "http://[", "localhost:8090", "", False),
    ([], "null", "localhost:8090", "", False),
    ([], "", "localhost:8090", "", False),
    # A tunnel from port 80
    ([], "http://localhost", "localhost", "", True),
    ([], "https://localhost", "localhost", "", False),
    # A proxy, normally with TLS
    (["p.example"], "https://p.example", "p.example", "", True),
    (["p.example"], "https://p.example:443", "p.example.", "", True),
    (["p.example"], "http://p.example", "p.example", "", False),
    (["p.example"], "http://p.example", "p.example", "http", True),
    (["p.example"], "https://p.example", "p.example", "http", False),
    (["p.example"], "https://p.example:8443", "p.example:8443", "https", True),
    (["p.example"], "https://p.example", "p.example:8443", "https", False),
    # An explicit origin, also if the proxy drops the port
    (["http://p.example"], "http://p.example", "p.example", "", True),
    (["http://p.example"], "https://p.example", "p.example", "https", False),
    (["https://p.example:8443"], "https://p.example:8443", "p.example", "", True),
    (["https://p.example:8443"], "https://p.example", "p.example", "", False),
])
def test_origins(allow, origin, host, proto, allowed):
    assert app(*allow).origin_allowed(origin, parse_authority(host), proto) is allowed


def test_websocket_needs_one_origin(webpipe):
    pipe = webpipe()
    with pytest.raises(InvalidStatus) as refused, pipe.ws(origin=None):
        pass
    assert refused.value.response.status_code == 403
    origin = f"Origin: http://{pipe.host}"
    assert b" 403 " in pipe.send("GET /ws HTTP/1.1", origin, origin, host=pipe.host)


def test_malformed_requests_are_refused_silently(webpipe):
    pipe = webpipe()
    for _ in range(50):     # an unread traceback for each would fill the pipe
        for request, status in [
            (["GET //[ HTTP/1.1"], 404), (["GET //[bad HTTP/1.1"], 404),
            (["GET /\0 HTTP/1.1"], 404), (["GET /" + "a/" * 3800 + "x HTTP/1.1"], 404),
            (["GET / HTTP/1.1", "Host: localhost"], 400),
            (["GET /ws HTTP/1.1", "Origin: http://["], 403),
        ]:
            response = pipe.send(*request)
            assert response.startswith(b"HTTP/1.1 %d " % status), request
            assert b"\r\nContent-Security-Policy: " in response
    assert b" 400 " in pipe.send("GET / HTTP/1.1", host="")
    pipe.proc.terminate()
    pipe.proc.wait(TIMEOUT)
    assert pipe.proc.stderr.read() == b""


def test_websocket_errors_have_our_headers(webpipe):
    pipe = webpipe()
    status, headers, _ = pipe.get("/ws", Origin=f"http://{pipe.host}")
    assert status == 426
    assert "Content-Security-Policy" in headers


def test_deep_paths_are_cheap(webpipe):
    pipe = webpipe()
    pipe.get("/")
    before = cpu_seconds(pipe)
    for _ in range(50):
        assert pipe.get("/" + "a/" * 3800 + "x")[0] == 404
    assert cpu_seconds(pipe) - before < 0.5     # it was 50 ms each


def cpu_seconds(pipe):
    with open(f"/proc/{pipe.proc.pid}/stat") as file:
        fields = file.read().rpartition(")")[2].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def test_symlinks_are_not_served(tmp_path, monkeypatch):
    (tmp_path / "secret").write_text("secret")
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("page")
    (web / "a.js").symlink_to(tmp_path / "secret")
    monkeypatch.setattr(cli, "WEB", web)
    assert set(cli.load_files()) == {"/index.html"}


def test_raw_headers(webpipe):
    pipe = webpipe()
    status, headers, _ = pipe.get("/raw")
    assert status == 200
    assert headers["Cache-Control"] == "private, no-store"
    assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "sandbox" in headers["Content-Security-Policy"]
    for site, expected in [("same-origin", 200), ("none", 200),
                           ("same-site", 403), ("cross-site", 403)]:
        assert pipe.get("/raw", **{"Sec-Fetch-Site": site})[0] == expected


def test_unread_downloads_are_limited(webpipe):
    pipe = webpipe("--tee")
    size = 8 * 1024 * 1024
    for _ in range(size // 65536):
        pipe.write(b"x" * 65536)
        pipe.proc.stdout.read(65536)
    address, port = pipe.host.rsplit(":", 1)
    with contextlib.ExitStack() as stack:
        for _ in range(20):
            sock = stack.enter_context(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.connect((address, int(port)))
            sock.sendall(f"GET /raw HTTP/1.1\r\nHost: {pipe.host}\r\n\r\n".encode())
        assert pipe.get("/ping")[0] == 200
        assert pipe.get("/raw")[0] == 503
        with open(f"/proc/{pipe.proc.pid}/status") as file:
            assert int(re.search(r"VmRSS:\s+(\d+) kB", file.read())[1]) < 150 * 1024
    deadline = time.monotonic() + TIMEOUT
    while pipe.get("/raw")[0] == 503:       # until those are gone
        assert time.monotonic() < deadline
        time.sleep(0.1)


def test_stalled_download_is_dropped(monkeypatch):
    monkeypatch.setattr(cli, "STALL_TIMEOUT", 0.01)

    class Transport:
        unsent = [30, 20, 10, 10]

        def get_write_buffer_size(self):
            return self.unsent.pop(0)

        def abort(self):
            closed.set()

    class Connection:
        transport = Transport()

        async def wait_closed(self):
            await closed.wait()

    async def check():
        await asyncio.wait_for(App.watch_download(None, Connection()), TIMEOUT)

    closed = asyncio.Event()
    asyncio.run(check())
    assert Transport.unsent == []


def test_connections_are_limited(webpipe):
    pipe = webpipe()
    address, port = pipe.host.rsplit(":", 1)
    with contextlib.ExitStack() as stack:
        socks = [stack.enter_context(socket.create_connection((address, int(port)), TIMEOUT))
                 for _ in range(cli.MAX_CONNECTIONS + 10)]
        for sock in socks[-10:]:
            with contextlib.suppress(ConnectionResetError):
                assert sock.recv(1) == b""
    deadline = time.monotonic() + TIMEOUT
    while True:     # it recovers
        try:
            assert pipe.get("/ping")[0] == 200
            break
        except OSError:
            assert time.monotonic() < deadline
            time.sleep(0.1)


def test_pages_are_limited(webpipe):
    pipe = webpipe()
    with contextlib.ExitStack() as stack:
        for _ in range(cli.MAX_CLIENTS):
            stack.enter_context(pipe.ws()).recv(timeout=TIMEOUT)
        with pytest.raises(InvalidStatus) as refused, pipe.ws():
            pass
        assert refused.value.response.status_code == 503
        assert pipe.get("/")[0] == 200


def test_exit_when_page_was_closed_before_the_end(webpipe):
    pipe = webpipe("--exit")
    with pipe.ws() as ws:
        ws.recv(timeout=TIMEOUT)
    pipe.end()
    assert pipe.proc.wait(TIMEOUT) == 0


def test_exit_waits_for_a_first_page_and_all_others(webpipe):
    pipe = webpipe("--exit")
    pipe.end()
    with pytest.raises(subprocess.TimeoutExpired):
        pipe.proc.wait(3.5)
    with pipe.ws() as ws:
        with pipe.ws() as other:
            read_stream(other)
        read_stream(ws)
        with pytest.raises(subprocess.TimeoutExpired):
            pipe.proc.wait(3.5)
    with pipe.ws() as ws:       # a reload
        read_stream(ws)
    assert pipe.proc.wait(TIMEOUT) == 0


@pytest.mark.parametrize("limit", [1024, 65536, 1024 * 1024])
def test_history_keeps_most_of_the_limit(limit):
    async def check():
        history = History(limit)
        for _ in range(3 * limit // 1000 + 1):
            await history.append(b"x" * 999 + b"\n")
        assert limit // 2 < len(history.buf) <= limit
    asyncio.run(check())


@pytest.mark.parametrize("args", [
    ["--buffer", "nan"], ["--buffer", "inf"], ["--buffer", "1e308"], ["--buffer", "0"],
    ["--buffer", "1e-9"], ["--scrollback", "-1"], ["--scrollback", "99999999999"],
    ["--allow-host", ""], ["--bind", ""], ["--bind", "0"], ["--bind", "0x0"],
    ["--bind", "a" * 70 + ".example"], ["--port", "99999"],
])
def test_bad_arguments(args):
    result = subprocess.run([sys.executable, "-m", "webpipe", *args], input=b"",
                            capture_output=True, timeout=TIMEOUT)
    assert result.returncode
    assert result.stderr and b"Traceback" not in result.stderr


def shell(command, **kwargs):
    """Start webpipe from a shell, for its redirections, and wait until it is up."""
    proc = subprocess.Popen(["sh", "-c", command.replace("WEBPIPE", f"exec {sys.executable} "
                             "-m webpipe --port 0")], stderr=subprocess.PIPE, **kwargs)
    return proc, re.search(r"http://(.+)/", proc.stderr.readline().decode())[1]


@pytest.mark.parametrize(("command", "expected"), [
    ("WEBPIPE --tee >/dev/full", b"data\n"),
    ("WEBPIPE --tee >&-", b"data\n"),
    ("WEBPIPE 0>/dev/null", b""),
])
def test_broken_stdio_still_serves_everything(command, expected):
    proc, host = shell(command, stdin=subprocess.PIPE)
    with proc.stderr, proc.stdin:
        try:
            if expected:
                proc.stdin.write(expected)
            proc.stdin.close()
            with connect(f"ws://{host}/ws", origin=f"http://{host}") as ws:
                assert read_stream(ws)[1] == expected
        finally:
            proc.kill()
            proc.wait()


def test_non_blocking_stdin(webpipe):
    read, write = os.pipe()
    os.set_blocking(read, False)
    proc, host = shell("WEBPIPE", stdin=read)
    os.close(read)
    with proc.stderr:
        try:
            with connect(f"ws://{host}/ws", origin=f"http://{host}") as ws:
                ws.recv(timeout=TIMEOUT)
                os.write(write, b"late\n")
                assert ws.recv(timeout=TIMEOUT) == b"late\n"
        finally:
            os.close(write)
            proc.kill()
            proc.wait()


def test_closed_stdin():
    result = subprocess.run(["sh", "-c", f"{sys.executable} -m webpipe <&-"],
                            capture_output=True, timeout=TIMEOUT)
    assert result.returncode == 2
    assert b"stdin is closed" in result.stderr


def test_open_without_xdg_open(webpipe, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    pipe = webpipe("--open")
    assert b"could not open the browser" in pipe.proc.stderr.readline()
    assert pipe.get("/ping")[0] == 200


def test_page_url():
    assert cli.page_url(("127.0.0.1", 80)) == "http://127.0.0.1:80/"
    assert cli.page_url(("fe80::2%eth0", 80, 0, 2)) == "http://[fe80::2%25eth0]:80/"


def test_version():
    output = subprocess.check_output([sys.executable, "-m", "webpipe", "--version"], text=True)
    assert output == f"webpipe {__version__}\n"
