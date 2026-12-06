#!/usr/bin/env bash
# Fail unless every architecture in a Mach-O binary runs on macOS MAX or older.
# Usage: packaging/check_min_macos.sh BINARY MAX     e.g. packaging/check_min_macos.sh flackey-update-helper 12.0
#
# Reads the minimum the linker wrote into the binary (LC_BUILD_VERSION's minos, or the older
# LC_VERSION_MIN_MACOSX), so it catches a compiler, SDK or flag change that moves it, not only an edit to
# the compile line. A binary with no minimum recorded fails too.
set -euo pipefail

bin="$1" max="$2"
name="$(basename "$bin")"
archs="$(lipo -archs "$bin")"
[[ -n "$archs" ]] || { echo "error: $name has no architectures" >&2; exit 1; }
for arch in $archs; do
  minos="$(vtool -arch "$arch" -show-build "$bin" 2>/dev/null | awk '$1 == "minos" {print $2; exit}')"
  [[ -n "$minos" ]] || minos="$(otool -arch "$arch" -l "$bin" | awk '/LC_VERSION_MIN_MACOSX/ {getline; getline; print $2; exit}')"
  if [[ -z "$minos" ]]; then
    echo "error: $name ($arch) records no minimum macOS" >&2
    exit 1
  fi
  if [[ "$(printf '%s\n%s\n' "$minos" "$max" | sort -V | tail -1)" != "$max" ]]; then
    echo "error: $name ($arch) needs macOS $minos, newer than $max" >&2
    exit 1
  fi
  echo "    $name $arch minos $minos <= $max"
done
