#!/usr/bin/env bash
set -euo pipefail
if [[ "$(go version 2>/dev/null || true)" == 'go version go1.25.5 linux/amd64' ]]; then exit 0; fi
[[ "$(uname -sm)" == 'Linux x86_64' ]]
archive="$LC_STATE/go1.25.5.linux-amd64.tar.gz"
curl -fsSL https://go.dev/dl/go1.25.5.linux-amd64.tar.gz -o "$archive"
echo "9e9b755d63b36acf30c12a9a3fc379243714c1c6d3dd72861da637f336ebb35b  $archive" | sha256sum -c -
tar -xzf "$archive" -C "$LC_STATE"
