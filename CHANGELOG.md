# Changelog

## Unreleased

Changes that may need action:

- This machine's name is only accepted in the URL with `--bind`, and its `.local`
  name only with `--allow-host`.
- WebSockets need an `Origin` header. Behind a proxy on the default port it has to
  be https, unless there is an `X-Forwarded-Proto` header or
  `--allow-host http://NAME`.
- Needs websockets 17.4, which fixes a denial of service. The Debian package
  still accepts version 15, as Debian and Ubuntu have no newer one.

Security:

- Limit connections, pages, request headers and downloads, and drop stalled ones.
- Compare the whole origin, and refuse malformed Host and Origin headers.
- Serve the page from memory: no more slow lookups of long paths or races with
  symlinks.
- Other websites can't trigger downloads of the buffer, and browsers don't cache it.
- Malformed requests no longer cause tracebacks, and an unread stderr no longer
  stops the server.
- Links show their target and ask before they open.

Fixes:

- `--exit` also works if the last page was closed before the input ended.
- Clear, and starting again on the same port, reset colors and modes that the
  output has set. "New run" no longer overwrites older output.
- `--tee` failing, a non-blocking stdin or a missing xdg-open no longer break the page.
- Refuse unusable values of `--buffer`, `--scrollback`, `--allow-host` and `--bind`.
- Small buffers no longer end up empty.

## 0.1.0

First release as a project of its own.

- Shows stdin live in the browser, in an xterm.js terminal, on any number of pages.
- Follow mode, search and less-like keys.
- Reconnects by itself and continues when webpipe is started again on the same port.
- Listens on localhost only by default and refuses requests from other websites.
