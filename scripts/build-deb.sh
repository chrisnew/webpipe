#!/bin/sh
# Build dist/webpipe_VERSION_all.deb. Needs only dpkg-deb.
set -eu
cd "$(dirname "$0")/.."
version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' src/webpipe/cli.py)
[ -n "$version" ]
SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}
export SOURCE_DATE_EPOCH

umask 022
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
chmod 755 "$root"
app=$root/usr/share/webpipe
doc=$root/usr/share/doc/webpipe
mkdir -p "$app" "$doc" "$root/usr/bin" "$root/DEBIAN" dist

# cli.py finds web/ next to the file that the symlink points to.
cp -r src/webpipe/web "$app/"
install -m 755 src/webpipe/cli.py "$app/cli.py"
ln -s ../share/webpipe/cli.py "$root/usr/bin/webpipe"
find "$app/web" -type f -exec chmod 644 {} +
{
    cat LICENSE
    printf '\n--- xterm.js, in /usr/share/webpipe/web/vendor ---\n\n'
    cat src/webpipe/web/vendor/LICENSE
} > "$doc/copyright"
gzip -9n < CHANGELOG.md > "$doc/changelog.gz"

cat > "$root/DEBIAN/control" <<EOF
Package: webpipe
Version: $version
Architecture: all
Maintainer: Christian R <github@chrisnew.de>
Installed-Size: $(du -sk "$root/usr" | cut -f1)
Depends: python3 (>= 3.11), python3-websockets (>= 13)
Recommends: xdg-utils
Section: utils
Priority: optional
Homepage: https://github.com/chrisnew/webpipe
Description: show piped output live in the browser
 Serves whatever is piped into it as a web page with a terminal emulator,
 with colours, scrollback and search, to any number of browsers at once.
EOF
dpkg-deb --root-owner-group --build "$root" "dist/webpipe_${version}_all.deb"
