#!/usr/bin/env bash
# Fail unless every architecture in a Mach-O binary runs on macOS MAX or older.
# Usage: packaging/check_min_macos.sh BINARY|FOLDER MAX     e.g. packaging/check_min_macos.sh Flackey.app 12.0
#
# Given a folder, checks every Mach-O file in it and names each one that fails, not only the first. A folder
# with no Mach-O file in it fails: that is a wrong path, not a bundle that passed.
#
# Reads the minimum the linker wrote into the binary (LC_BUILD_VERSION's minos, or the older
# LC_VERSION_MIN_MACOSX), so it catches a compiler, SDK, wheel or flag change that moves it, not only an edit
# to the compile line. A binary with no minimum recorded fails too.
set -euo pipefail

target="$1" max="$2"

# check FILE NAME -- non-zero if any architecture needs more than $max. Every failing path returns
# explicitly: `set -e` is off inside a function whose result is tested.
check() {
  local bin="$1" name="$2" archs arch minos bad=0
  archs="$(lipo -archs "$bin")" || archs=""
  [[ -n "$archs" ]] || { echo "error: $name has no architectures" >&2; return 1; }
  for arch in $archs; do
    minos="$(vtool -arch "$arch" -show-build "$bin" 2>/dev/null | awk '$1 == "minos" && !v {v = $2} END {print v}')" || minos=""
    [[ -n "$minos" ]] || minos="$(otool -arch "$arch" -l "$bin" | awk '/LC_VERSION_MIN_MACOSX/ && !v {getline; getline; v = $2} END {print v}')" || minos=""
    if [[ -z "$minos" ]]; then
      echo "error: $name ($arch) records no minimum macOS" >&2
      bad=1
    elif [[ "$(printf '%s\n%s\n' "$minos" "$max" | sort -V | tail -1)" != "$max" ]]; then
      echo "error: $name ($arch) needs macOS $minos, newer than $max" >&2
      bad=1
    else
      echo "    $name $arch minos $minos <= $max"
    fi
  done
  return "$bad"
}

if [[ ! -d "$target" ]]; then
  check "$target" "$(basename "$target")"
  exit
fi

count=0 failed=0
while IFS= read -r -d '' f; do
  [[ "$(file -b "$f")" == Mach-O* ]] || continue
  count=$((count + 1))
  # Only the failures are worth a line each here; a bundle has about a hundred files that pass.
  check "$f" "${f#"$target"/}" >/dev/null || failed=$((failed + 1))
done < <(find "$target" -type f -print0)
if (( count == 0 )); then
  echo "error: no Mach-O file in $target" >&2
  exit 1
fi
if (( failed != 0 )); then
  echo "error: $failed of $count Mach-O files in $(basename "$target") do not run on macOS $max" >&2
  exit 1
fi
echo "    all $count Mach-O files in $(basename "$target") run on macOS $max"
