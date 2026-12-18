#!/bin/sh
# Build bbcp for Linux servers, with nothing to install there. The results work
# on any distribution. Needs rustup, with its musl targets, and zig.
#
# usage: build-static.sh <output folder>
# The builds carry the version of the commit they are made from, so this
# refuses uncommitted changes. RELEASE=<version> overrides that, for testing.
# Without rustup or zig here, it builds in Docker, with packaging/build/Dockerfile.
set -eu
output=${1:?usage: build-static.sh <output folder>}
release=${RELEASE:-$("$(dirname "$0")/../packaging/version.sh" --release)}
case "$release" in
    *[!0-9.+]*|"") echo "build-static.sh: not a version: $release" >&2; exit 1;;
esac
if [ -z "${BBCP_IN_CONTAINER:-}" ] && ! { command -v rustup && command -v zig; } >/dev/null 2>&1; then
    command -v docker >/dev/null || { echo "build-static.sh: rustup and zig are required, or Docker to build without them" >&2; exit 1; }
    echo "build-static.sh: no rustup or zig here, so this builds in Docker"
    mkdir -p "$output"
    output=$(cd "$output" && pwd)
    root=$(cd "$(dirname "$0")/.." && pwd)
    mkdir -p "$root/build/static"
    docker build -q -t bbcptui-build "$root/packaging/build" >/dev/null
    # The output folder has a place of its own, since it can be outside the checkout.
    exec docker run --rm --user "$(id -u):$(id -g)" -e HOME=/cache -e CARGO_HOME=/cache/cargo \
        -e RELEASE="$release" -e BBCP_IN_CONTAINER=1 \
        -v "$root:/src" -v "$root/build/static:/cache" -v "$output:/out" -w /src \
        bbcptui-build sh bbcp-rs/build-static.sh /out
fi
export BBCP_VERSION="17.12.00.00.0.3-$release"
mkdir -p "$output"
output=$(cd "$output" && pwd)
cd "$(dirname "$0")"
for tool in rustup zig; do
    command -v "$tool" >/dev/null || { echo "build-static.sh: $tool is required" >&2; exit 1; }
done
wrappers=$(mktemp -d)
trap 'rm -rf "$wrappers"' EXIT
# Another installation of Rust, such as Homebrew's, has no musl libraries.
RUSTC=$(rustup which rustc)
cargo=$(rustup which cargo)
export RUSTC
export RUSTFLAGS="-C linker=rust-lld -C linker-flavor=ld.lld -C link-self-contained=yes"
export CRATE_CC_NO_DEFAULTS=1
printf '#!/bin/sh\nexec zig ar "$@"\n' > "$wrappers/ar"
chmod +x "$wrappers/ar"
for machine in x86_64 aarch64; do
    target=$machine-unknown-linux-musl
    rustup target add "$target"
    # zig is only the C compiler, for zstd.
    printf '#!/bin/sh\nexec zig cc -target %s-linux-musl "$@"\n' "$machine" > "$wrappers/cc-$machine"
    chmod +x "$wrappers/cc-$machine"
    name=$(echo "$target" | tr - _)
    export "CC_$name=$wrappers/cc-$machine" "AR_$name=$wrappers/ar"
    export "CFLAGS_$name=-O3 -fPIC -fno-sanitize=all"
    "$cargo" build --release --target "$target"
    cp "target/$target/release/bbcp" "$output/linux-$machine.new"
    mv "$output/linux-$machine.new" "$output/linux-$machine"
done
echo "$release" > "$output/VERSION"
ls -l "$output"
"$output/linux-$(uname -m)" -# 2>/dev/null || true
