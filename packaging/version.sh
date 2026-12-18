#!/bin/sh
# Prints the version of this checkout, from the names of its commits. The newest
# commit named like 2.6 gives 2.6. Each commit after the first one with that
# name adds one: 2.6+1, 2.6+2. A source tarball has no git, so it has a VERSION
# file instead.
#
# usage: version.sh [--release]
#   --release  fail if there are uncommitted changes, since they have no version
set -eu
cd "$(dirname "$0")/.."
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    if [ -f VERSION ]; then
        cat VERSION
        exit 0
    fi
    echo "version.sh: this is not a git checkout, and there is no VERSION file" >&2
    exit 1
fi
commits=$(git log --first-parent --format='%H %s')
name=$(printf '%s\n' "$commits" | awk 'NF == 2 && $2 ~ /^[0-9]+(\.[0-9]+)+$/ { print $2; exit }')
if [ -z "$name" ]; then
    echo "version.sh: no commit is named like a version, such as 2.6" >&2
    exit 1
fi
first=$(printf '%s\n' "$commits" | awk -v name="$name" 'NF == 2 && $2 == name { first = $1 } END { print first }')
after=$(git rev-list --first-parent --count "$first..HEAD")
version=$name
[ "$after" -eq 0 ] || version=$name+$after
if [ "${1:-}" = --release ] && [ -n "$(git status --porcelain)" ]; then
    echo "version.sh: commit your changes first. Uncommitted work has no version; the last commit is $version." >&2
    exit 1
fi
echo "$version"
