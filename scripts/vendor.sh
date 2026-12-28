#!/bin/sh
# Fetch the xterm.js files listed in web/vendor/VERSIONS from npm.
set -eu
cd "$(dirname "$0")/../src/webpipe/web/vendor"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

grep '^@xterm/' VERSIONS | while read -r package version; do
    name=${package#@xterm/}
    mkdir "$tmp/$name"
    curl -fsS --retry 3 "https://registry.npmjs.org/$package/-/$name-$version.tgz" \
        -o "$tmp/$name.tgz"
    tar -xzf "$tmp/$name.tgz" -C "$tmp/$name" --strip-components=1
    # The source maps aren't shipped, so don't make browsers look for them.
    sed '/^\/\/# sourceMappingURL=/d' "$tmp/$name/lib/$name.js" > "$name.js"
    if [ "$name" = xterm ]; then
        cp "$tmp/$name/css/xterm.css" xterm.css
        cp "$tmp/$name/LICENSE" LICENSE
    fi
done
