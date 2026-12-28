#!/bin/sh
# Print the version, which has to be in cli.py exactly once.
set -eu
cd "$(dirname "$0")/.."
version=$(sed -n 's/^__version__ = //p' src/webpipe/cli.py)
echo "$version" | grep -qxE '"[0-9]+(\.[0-9]+)*"' && [ "$(echo "$version" | wc -l)" -eq 1 ] || {
    echo "version.sh: cannot tell the version from: $version" >&2
    exit 1
}
echo "$version" | tr -d '"'
