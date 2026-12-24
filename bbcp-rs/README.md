# bbcp in Rust

A rewrite of [bbcp](../vendor/bbcp) 17.12. It takes the same options and prints the same messages. Between two copies of this version, it uses protocol 2, which is encrypted, sends many files at once, and adapts to the network. If either end is the original C++ program, it uses the original protocol and warns that the copy is not encrypted.

## Build and test

```sh
cargo build --release
cargo test
```

To also test every mix of old and new programs, point `BBCP_REFERENCE` at a C++ build. The tests use `python3`, `nc`, and `touch`.

```sh
BBCP_REFERENCE=/path/to/original/bbcp cargo test --release
```

On macOS the vendored C++ cannot connect until `bbcp_NetAddr::Set` in `bbcp_NetAddr.C` sets `addrSize = rP->ai_addrlen` after copying the resolved address.

zstd is the only C code, so a build needs a C compiler. A static Linux binary also needs the musl target: `cargo build --release --target x86_64-unknown-linux-musl`. To build that on macOS, set `CC_x86_64_unknown_linux_musl` to a script that runs `zig cc -target x86_64-linux-musl "$@"`, and link with `rust-lld`.

To use it from bbcptui, run `./bbcptui --bbcp bbcp-rs/target/release/bbcp`.

## How a copy works

The process you start (`control.rs`) runs one agent on each host, over ssh if the host is remote. It sends each agent its options on standard input. The first agent prints the port it listens on, and the second connects to it.

The steps below are protocol 1. Protocol 2 replaces them after the agents have started.

1. The two agents log in and agree on window and buffer sizes (`session.rs`).
2. The sink asks for the file list, decides what to copy, and requests one file at a time (`sink.rs`, `source.rs`).
3. Each file passes through a chain of threads joined by bounded queues (`flow.rs`). The source reads, checksums, compresses, and sends (`send.rs`). The sink receives, decompresses, checksums, and writes (`recv.rs`). Each data stream has its own thread at both ends (`link.rs`).
4. Any failure stops the whole chain and closes the streams, which tells the other side.

`wire.rs` holds the protocol 1 frame and file list formats. Changing it breaks compatibility with installed copies of bbcp.

## Protocol 2

The code is in `src/v2`.

**Choosing the protocol.** The control process gives each agent a random key over ssh, after the end of the original arguments, where 17.12 does not look. An agent that understands it says so in its port line, also over ssh. Nothing about the version is decided on the network, so nobody there can force a copy back to protocol 1. `-X 2` fails if either end is older. `-X 1` uses the original protocol.

**Encryption.** Every connection runs a Noise handshake (`Noise_NNpsk0_25519_AESGCM_SHA256`) with that key. This covers file contents, names, and commands. Altered data closes the stream.

**Getting around firewalls.** The code is in `src/v2/route.rs` and `src/relay.rs`. The agent that connects tries the listener's port first. If that is refused, or does not work within 1.5 seconds, it also tries:

| Route | How |
| --- | --- |
| Punching | It prints a pair of ports, which the control process passes to the listener over ssh. Both agents then connect to each other from these ports at once (TCP simultaneous open), so each firewall sees an outgoing connection. The listener takes the other side's address from `SSH_CONNECTION`. Three pairs are tried. A router that changes the port of outgoing connections defeats this. |
| ssh | After 5 more seconds, or as soon as punching has failed, the control process runs `bbcp RLY port` on the remote host over ssh, and joins that with the local agent. The control connection and the first stream use the command from `-S` or `-T` as it is, so that a login it shares (`ControlPath`) starts the copy at once. Every other stream gets a login of its own with `-oControlPath=none`, because streams in one connection would share its speed. If that fails, they use the shared one too. At most 8 streams are used. Logins still starting when the copy ends are ended. |

The first route that completes the encrypted handshake is kept for all streams. `--path` allows only one of them. A listener that can do this says `Routes: 1` in its port line. With older versions, only the direct route is used. Protocol 1 has no other routes.

**Remembering the route.** The connecting agent prints `300 Route: n` with the route it kept. The control process notes punching or ssh for that pair of hosts in `$XDG_STATE_HOME/bbcp/routes` (`~/.local/state`, or `%LOCALAPPDATA%` on Windows) for a week, and a direct connection removes the note. The next copy between them passes the route as the last field of the offer, and the connecting agent starts it at once, without the 1.5 or 6.5 seconds of waiting. The direct route is still tried alongside, and wins if the port has been opened since.

**Starting quickly.** Data travels only on streams, never on the control connection, so they are opened as early as possible. A listener that says `Early: 1` in its port line takes streams before the control connection, with every handshake in a thread of its own. When the direct route is expected, the connecting agent then opens 8 streams together with the control connection. Otherwise it opens them as soon as the control connection is there. The source does not wait for a first ping either: the handshake took about one round trip, which is its first measurement. On a link with a 267 ms round trip, a small copy to a server with an open port takes 2.2 seconds instead of 2.8, and through a blocked port, once the route is remembered, 2.8 seconds instead of 4.6 with punching or 13 through ssh.

**Connections.** One connection carries control messages. The others carry blocks, each marked with its file and offset. The sink confirms every block it has written. If a stream fails or makes no progress for 10 seconds or more, its unconfirmed blocks go out on others and a new stream replaces it. Losing the control connection ends the copy.

**Adapting.** The source measures the confirmed rate in rounds of about six round trips, and adjusts:

| Setting | How |
| --- | --- |
| Streams | Starts with 8, 16, or 32 depending on the round trip. Doubles while that helps. Then it keeps trying a few more or a few less, and keeps a change that makes the copy faster. Steps shrink while trials fail, down to one stream or 8%, and grow again while they succeed, up to half the streams. `-s` sets the most to use, 64 by default. |
| Block size | 64 KiB to 1 MiB, about a quarter of a second of each stream. |
| Compression | With `-c`, zstd level 0 to 9. Goes up while the network is the limit and down while streams wait for data. Data that does not compress is skipped. |

Rounds in which the streams had to wait for the disk, or in which the whole path stalled, do not count. `-V` prints every round.

**Files.** A file is written as `name.bbcp-part` and renamed when it is complete, so `-f` keeps the old file until then. `-a` records which parts have arrived and continues from there. `-E type=` reads the finished file back from disk.

These options use protocol 1: `-R`, `-u`, and `-E type=` with a pipe or `/dev/null`.

## Differences from 17.12

Behavior that was clearly broken now works:

- `-^` omits empty directories. The original rejects it.
- `-a` with `-c` resumes correctly. The original writes the rest of the file at offset 0.
- `-c` works with `-E %type=` and with `-e -E type=`.
- `-r` accepts an absolute path with a trailing slash.
- `-d` accepts a path with spaces, if both ends are this version.
- `-p` applies directory modes and times after the contents are copied, so read-only directories work.
- `-t` accepts the suffixes `s`, `m`, and `h`. The original reads `1m` as 1048576 seconds.
- `-r` creates a tree that only contains empty directories.
- A 32-bit `a32` checksum prints as 8 digits, not 16.

Changed on purpose:

- Names containing `..` lose everything up to the last `..`, so a source cannot write outside the target directory.
- A failed login is ignored instead of ending the copy, so a port scan cannot interrupt it.
- The login token is 128 random bits. The original derives 32 bits from the time and process id.
- An unreadable directory is reported. The original leaves it out silently.
- Agents exit, and stop any `-N` program, as soon as the control process dies.
- Standard output of a `-N o` program goes to standard error, because standard output carries bbcp's own replies.
- Opening streams to a 17.12 listener is reliable. Its connection queue holds 8, and on slow links the original loses some of bbcptui's default 32 streams and times out. This version limits how many wait at once and checks that each one arrived.
- The streams only wait for each other when the sink has to write in order.
- The one second pause after each copy is gone.
- Exit codes for failures are more specific, such as the exit code of a `-N` program.

Not supported: NetLogger output (`-L` is accepted and ignored), and rsh fallback.

## License

LGPL-3.0-or-later, like the original, which is copyright 2002-2017 by the Board of Trustees of the Leland Stanford, Jr., University and was written by Andrew Hanushevsky. See `COPYING.LESSER` and `COPYING`.
