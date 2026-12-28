"""Run the real program with a pipe and talk to it like a browser would."""
import contextlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request

import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from webpipe.cli import __version__, host_allowed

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

    def ws(self, query="", **kwargs):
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


@pytest.mark.parametrize(("host", "allowed"), [
    ("localhost:8090", True), ("127.0.0.1", True), ("[::1]:8090", True),
    ("extra", True), ("", False), ("evil.example", False), ("127.0.0.1.evil.example", False),
    ("[bad", False),
])
def test_host_allowed(host, allowed):
    assert host_allowed(host, ["extra"]) is allowed


def test_version():
    output = subprocess.check_output([sys.executable, "-m", "webpipe", "--version"], text=True)
    assert output == f"webpipe {__version__}\n"
