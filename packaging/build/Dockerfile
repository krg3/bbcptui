# What builds bbcp without tools on this computer: the static Linux builds for
# servers (bbcp-rs/build-static.sh, when rustup or zig is missing here), and
# the Windows version (packaging/windows/build.sh). Rust with the musl and
# MinGW targets, zig as the C compiler for musl, NSIS for the installer, and
# tools for the icon.
FROM rust:1-bookworm
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
        gcc-mingw-w64-x86-64 binutils-mingw-w64-x86-64 nsis librsvg2-bin icoutils python3 python3-pip unzip \
        >/dev/null && rm -rf /var/lib/apt/lists/*
RUN rustup target add x86_64-pc-windows-gnu x86_64-unknown-linux-musl aarch64-unknown-linux-musl
RUN python3 -m pip install --quiet --break-system-packages ziglang==0.17.1 \
    && printf '#!/bin/sh\nexec python3 -m ziglang "$@"\n' > /usr/local/bin/zig && chmod +x /usr/local/bin/zig
ENV CC_x86_64_pc_windows_gnu=x86_64-w64-mingw32-gcc AR_x86_64_pc_windows_gnu=x86_64-w64-mingw32-ar \
    CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER=x86_64-w64-mingw32-gcc
