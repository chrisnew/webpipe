#!/bin/sh
# Fetch the xterm.js files listed in web/vendor/VERSIONS from npm. Nothing is
# changed unless all of them match their integrity hash, which this prints:
#   npm view @xterm/xterm@VERSION dist.integrity
set -eu
cd "$(dirname "$0")/../src/webpipe/web/vendor"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/out"

fail() {
    echo "vendor.sh: $*" >&2
    exit 1
}

# Write one file of the package to stdout, so that nothing gets extracted.
member() {
    tar -xzOf "$tmp/package.tgz" "package/$1" > "$tmp/member"
    [ -s "$tmp/member" ] || fail "$package has no $1"
    cat "$tmp/member"
}

grep '^@' VERSIONS > "$tmp/packages" || fail "no packages in VERSIONS"
while read -r package version integrity rest; do
    name=${package#@xterm/}
    case $name in ''|*[!a-z0-9-]*) fail "bad package name: $package" ;; esac
    case $version in ''|*[!a-z0-9.-]*) fail "bad version of $package: $version" ;; esac
    case $integrity in sha512-?*) ;; *) fail "$package has no sha512 integrity hash" ;; esac
    [ -z "$rest" ] || fail "unexpected text after $package: $rest"

    curl -fsS --retry 3 "https://registry.npmjs.org/$package/-/$name-$version.tgz" \
        -o "$tmp/package.tgz"
    actual=sha512-$(openssl dgst -sha512 -binary "$tmp/package.tgz" | openssl base64 -A)
    [ "$actual" = "$integrity" ] || fail "$package $version has integrity $actual"

    # The source maps aren't shipped, so don't make browsers look for them.
    member "lib/$name.js" > "$tmp/js"
    sed '/^\/\/# sourceMappingURL=/d' "$tmp/js" > "$tmp/out/$name.js"
    if [ "$name" = xterm ]; then
        member css/xterm.css > "$tmp/out/xterm.css"
        member LICENSE > "$tmp/out/LICENSE"
    fi
done < "$tmp/packages"
cp "$tmp/out/"* .
