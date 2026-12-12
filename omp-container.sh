#!/bin/sh
# Compatibility entry for existing clones and the previous public raw URL.
if [ -f "$0" ] && [ -f "$(dirname "$0")/setup" ]; then
    exec sh "$(dirname "$0")/setup" "$@"
fi
set -eu
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
curl -fsSL https://raw.githubusercontent.com/xpluspro/agent-setup/main/setup -o "$tmp"
sh "$tmp" "$@"
