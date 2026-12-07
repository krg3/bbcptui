# bbcptui

A Midnight Commander–inspired dual-pane file browser for [bbcp](https://github.com/eeertekin/bbcp). Browse local and SSH directories, mark files or entire directories, and queue copies to the other pane. bbcp runs the transfers while the browser stays open.

## Build and run

On Linux, install Python 3.10 or later with curses, a C/C++ toolchain, GNU Make, and development libraries for OpenSSL and zlib. On Debian or Ubuntu, the build packages are `build-essential libssl-dev zlib1g-dev`.

```sh
make
./bbcptui ~/source ~/destination
```

Both panes default to the current directory. The launcher prefers the bundled executable and falls back to `bbcp` on PATH. Use `--bbcp /path/to/bbcp` to specify a different executable.

| Key | Action |
| --- | --- |
| Tab | Switch panes |
| Arrows, Enter | Navigate and open directories |
| Insert or Space | Mark or unmark a file or directory |
| F2 | Go to a directory or SSH endpoint |
| F3 | Preview a local file |
| F5 | Queue the marked items or the selected item |
| F4 | Open the queue or return to the browser |
| F6, F7 | Rename a local item or create a local directory |
| F8, F9 | Toggle hidden files or refresh both panes |
| F1, F10 | Help or quit |

In the queue, press **S** to run pending jobs in order, **P** to pause after the current job, or **C** to cancel the active job and pause the queue. Press **Enter** for the selected job's output, **R** to put a failed or cancelled job back in the pending state, and **Delete** to remove an inactive job. The queue lives in memory for the current session. Refresh the browser with F9 after a transfer to see the new files.

## SSH transfers

```sh
./bbcptui ~/source user@server.example:/data/incoming
```

Use a DNS name or an IPv4 address that both endpoints can resolve or reach. Install bbcp on the remote PATH, ensure the remote machine has GNU `find`, and configure SSH authentication and known hosts before opening the browser. SSH runs in batch mode. bbcp uses a direct TCP data connection in addition to SSH, so the listening endpoint must accept connections from the other endpoint. For uploads and downloads involving a single remote machine, the TUI selects that remote machine as the listener.

Local destination conflicts fail the job. Remote destination conflicts follow bbcp's default behavior, including merging into an existing directory during a recursive copy. The TUI does not enable forced overwrites. Review any partial files after cancelling or retrying a transfer.

## Upstream source

`vendor/bbcp` contains upstream revision `64af83266da5ebb3fdc2f012ac7f5ce0230bc648` and its GPL-3.0 license. The bundled build uses loopback for local-to-local transfers and rejects filenames that cannot be encoded by bbcp's transfer protocol.
