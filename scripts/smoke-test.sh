#!/bin/sh
# Check that an installed webpipe serves its input and its page. Needs curl.
set -eu
webpipe=${1:-webpipe}
port=${2:-18090}
"$webpipe" --version
echo hello | "$webpipe" --port "$port" &
trap 'kill $! 2>/dev/null || true' EXIT

url=http://127.0.0.1:$port
curl -fsS --retry 20 --retry-delay 1 --retry-connrefused "$url/ping"
[ "$(curl -fsS "$url/raw")" = hello ]
curl -fsS "$url/" | grep -q '<div id="terminal">'
curl -fsS "$url/vendor/xterm.js" -o /dev/null
echo ok
