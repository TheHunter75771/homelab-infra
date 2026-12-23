#!/usr/bin/env bash
# One sha256 over the web app's source files (paths and contents), without build output.
set -euo pipefail
cd "$1"
find . \( -path ./node_modules -o -path ./.next \) -prune -o \
  -type f ! -name .source-stamp ! -name next-env.d.ts ! -name '*.tsbuildinfo' -print0 \
  | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
