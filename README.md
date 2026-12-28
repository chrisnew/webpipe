# webpipe

Show piped output live in the browser, in a real terminal emulator
([xterm.js](https://xtermjs.org/)), with colours, scrollback and search.

![tcpdump running in a terminal, with the same output live in a browser window](docs/screenshot.png)

```sh
journalctl -f | webpipe --open
make 2>&1 | webpipe --tee --title build     # also keep it in the terminal
```

It prints its URL, `http://127.0.0.1:8090/` or the next free port, and serves
until Ctrl-C, also after the input has ended. With `--exit` it quits once the
last page is closed, or waits for a first one if there was none. See `webpipe --help` for the rest.

## Install

Get the files from the [latest release](https://github.com/chrisnew/webpipe/releases/latest).

**Debian 13+, Ubuntu 26.04+:**

```sh
sudo apt install ./webpipe_*_all.deb
```

**Anything else with Python 3.11+**, using [pipx](https://pipx.pypa.io/) or
[uv](https://docs.astral.sh/uv/):

```sh
pipx install ./webpipe-*-py3-none-any.whl
uv tool install ./webpipe-*-py3-none-any.whl
```

Don't `pip install webpipe`: that name belongs to an unrelated project on PyPI.

Releases have a build attestation, which the GitHub CLI can check:

```sh
gh attestation verify webpipe_*_all.deb --repo chrisnew/webpipe \
    --signer-workflow chrisnew/webpipe/.github/workflows/release.yml
```

## In the page

- It follows the output while at the bottom. Scrolling up holds the position;
  "Follow", `G` or End goes back.
- Keys as in less: `j` `k` space `b` `g` `G`, `/` or Ctrl+F to search, `n` `N`.
- Save downloads what the server still has buffered. Clear only affects that page,
  and also resets the terminal, in case the output has messed it up.
- Links ask before they open, and show where they really lead to.
- It reconnects by itself. Starting webpipe again on the same port continues in
  the open page, below a "new run" line.

## Good to know

- **Nothing arrives and the page says "waiting for input":** the program is
  probably holding back its output, as many do when writing to a pipe. Use its
  option for that (`tcpdump -l`, `grep --line-buffered`, `python -u`) or
  `stdbuf -oL`.
- Many programs also drop colours. Use `--color=always` or the like, or give
  them a terminal, which solves both: `script -qfc 'make' /dev/null | webpipe`.
- The server keeps the last 16 MB (`--buffer`) and the page 50000 lines
  (`--scrollback`). A slow page never blocks the pipe; it skips ahead and says so.

## Security

**There is no password and no TLS.** webpipe listens on localhost only by
default. With `-b 0.0.0.0` or `-b ::`, everyone who can reach the port can read
along. To watch from another machine, prefer a tunnel:

```sh
ssh -L 8090:localhost:8090 host
```

Any website open in your browser can send requests to localhost, so webpipe
refuses WebSockets from other origins and unknown host names. IP addresses and
`localhost` always work, and with `-b` also the name of this machine.
`--allow-host` adds a name, e.g. `--allow-host box.local`. Only add names whose
DNS you trust: whoever controls it can let a website read the stream.

It limits connections (256, of which 100 pages) and simultaneous downloads (4),
but has no limits per client, so anyone who can reach it can use those up. With
`--exit`, they can also keep it running or end it.

The output itself is not trusted, but known bugs in xterm.js let it freeze the
page ([#1](https://github.com/chrisnew/webpipe/issues/1)). The server and the
pipe aren't affected.

The Debian package uses the system's python3-websockets. Before version 17.4,
clients can make that use up memory
([GHSA-6m5v-9gmr-5665](https://github.com/advisories/GHSA-6m5v-9gmr-5665)), so
don't combine it with `-b` on untrusted networks.

### Behind a reverse proxy

Leave webpipe on localhost, and pass the `Host` and `Origin` headers on
unchanged, because the checks above depend on them. Caddy does that by default;
nginx needs this:

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
server {
    listen 443 ssl;
    server_name pipe.example;
    location / {
        proxy_pass http://127.0.0.1:8090;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $http_host;   # not $host, which lacks the port
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Then name the origin that browsers use, which is also the strictest check:

```sh
journalctl -f | webpipe --allow-host https://pipe.example
```

With only a name, webpipe goes by `X-Forwarded-Proto`, or else expects HTTPS.
Never remove the `Origin` header or add CORS headers. The proxy also has to do
the authentication, if you want any.

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e . --group dev
pytest
ruff check
```

`src/webpipe/cli.py` also runs directly, given python3-websockets, and a symlink
to it in `PATH` works too. It reads the files in `web/` when it starts.

xterm.js is checked in under `src/webpipe/web/vendor/`, so there is no
JavaScript build. To update it, edit `VERSIONS` there, with the hashes from
`npm view @xterm/xterm@VERSION dist.integrity`, and run `scripts/vendor.sh`.

To release, set `__version__` in `src/webpipe/cli.py`, add a section to
`CHANGELOG.md`, commit, and push a tag:

```sh
git tag -a v0.2.0 -m "webpipe 0.2.0" && git push origin main v0.2.0
```

CI then tests it, builds the packages and publishes the release.

## License

[MIT](LICENSE). The bundled xterm.js is
[MIT-licensed](src/webpipe/web/vendor/LICENSE) by its authors.
