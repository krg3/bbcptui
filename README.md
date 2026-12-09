# bbcptui

A Midnight Commander–inspired dual-pane file browser for [bbcp](https://github.com/eeertekin/bbcp). Browse local and SSH directories, mark files or entire directories, and queue copies to the other pane. bbcp runs the transfers while the browser stays open.

## Build and run

On Linux, install Python 3.10 or later with curses, a C/C++ toolchain, GNU Make, and development libraries for OpenSSL and zlib. On Debian or Ubuntu, the build packages are `build-essential libssl-dev zlib1g-dev`.

```sh
make
./bbcptui ~/source ~/destination
```

Both panes default to the current directory. The left pane is local, and SSH endpoints open in the right pane. The launcher prefers the bundled executable and falls back to `bbcp` on PATH. Use `--bbcp /path/to/bbcp` to specify a different executable.

| Key | Action |
| --- | --- |
| Tab, Shift+Tab | Cycle forward or backward through the file panes and queue |
| Arrows, Enter | Navigate and open directories |
| Ctrl+F | Filter filenames in the focused file pane as you type |
| Ctrl+T | Toggle the remote directory cache |
| Insert or Space | Mark or unmark the current row and move to the next |
| F2 | Go to a directory or open an SSH endpoint on the right |
| F3 | Preview a local file |
| F5 | Queue the marked items or the selected item |
| F4 | Switch focus between the file browser and the queue pane |
| Ctrl+K, Ctrl+L | Toggle the queue pane or live log pane |
| Shift+S, Shift+P | Start the queue or pause after the active transfer |
| F6, F7 | Rename a local item or create a local directory |
| F8 | Permanently delete selected or marked items after confirmation |
| H, F9 | Toggle hidden files or refresh both panes |
| ? or F1 | Open the full shortcut reference and SSH examples |
| F10 or q | Quit |
| F11 or O | Options: folder transfers, compression, verify, and theme |
| F12 or S | Open saved servers from the browser |

**Ctrl+F** filters the focused pane by a case-insensitive filename substring. Use **Up** and **Down** to select a match, **Insert** to mark it, **F5** to queue a copy, or **Enter** or **Right Arrow** to open a directory. **Enter** on a file keeps the filter, **Tab** keeps it and moves focus, and **Esc** clears it. Each pane keeps its filter until you change directories or clear it. While a filter is active, **F5** only queues items shown in the filtered list.

Marked rows display an asterisk. In a file pane, **F8** deletes the selected item or visible marked items after you confirm. This works on local and SSH files, and deletes directories recursively.

The bottom area shows the queue on the left and the live transfer log on the right. The log follows the active job while you browse and the selected job when the queue has focus. **Ctrl+K** toggles the queue and **Ctrl+L** toggles the log. The visible pane fills the bottom area when the other is hidden. The app saves both visibility settings.

For directory transfers, the queue and log show how many files have finished out of the total bbcp indexed. The log also shows bbcp's speed and percent-complete messages for the current file when available.

The queue appears when work is pending or running. After it drains, the log keeps the latest output visible until you hide it with **Ctrl+L**. Double-click the log to open the full captured output. Press **F4** with the queue enabled to review finished jobs and earlier errors. The queue and its output live in memory for the current session.

When jobs are listed and the queue is enabled in the layout, **Tab** moves from the right file pane into the queue. With queue focus, select a pending job and press **1–4** to set its priority. The queue starts higher priorities first and uses arrival order to break ties. New jobs start at priority **1**. Press **5** to interrupt the active transfer and run the selected job immediately, even while the queue is paused. A paused queue stays paused after that job. Interrupted jobs remain listed for manual retry, and partial destination files may need attention before retrying.

Press **C** to cancel the active job and pause the queue, **Enter** to see the selected job's output, **R** to retry a failed, cancelled, or interrupted job. **Delete** and **F8** remove an inactive job from the queue. Refresh the file browser with F9 to see newly transferred files.

## Mouse controls

Click a file or directory to select it, right-click to mark or unmark it, and double-click a directory to open it. Click shortcut labels to run their actions, including **Copy**, **Start**, **Pause**, **Options**, and **Servers**. In the queue, click a job to select it, click a priority number to assign it, or double-click a job to see its output.

Mouse support is enabled when the terminal supports it. Run `./bbcptui --no-mouse` to keep mouse input with the terminal, for example when selecting terminal text.

## Preferences and saved servers

On first launch, bbcptui creates `~/.config/bbcptui/bbcptui.conf` if it is missing. The file stores the transfer options, the selected theme, each file pane's hidden-file setting, queue and log visibility, and saved server profiles. In **F11** Options, select a row and press **Enter** or **Left**/**Right** to change it. Changes are saved immediately. The theme can be Blue, Dracula, or Solarized. Terminals with fewer than 256 colors use simplified palettes.

Open **F12** to manage servers. Press **A** to add a server or **E** to edit the selected one. The form asks for the username, the server's hostname or IP address, the remote path, and an optional display name. Leave the username blank to use the one from your SSH configuration. The remote path must be a full path such as `/data/incoming`, or start with `~`. The form expands `~/` to the user's home folder, `/home/<username>` (or `/root` for root), and `~name/` to `/home/name`. A `~` path needs a username, and servers that keep home folders elsewhere need the full path. Use **Tab** and **Shift+Tab** to move between fields, and press **Enter** on the last field or **F2** to save. If a field is invalid, the form moves to it and explains the problem. Press **Delete** to remove the selected profile. Press **Enter** to open that endpoint in the right pane. Profiles store the endpoint and display name. SSH handles authentication through your existing configuration.

## Transfer options

Open **F11** to change how new jobs transfer. A job uses the settings in effect when you queue it, and its log starts with a `Mode:` line that shows them.

| Option | Choices | Default |
| --- | --- | --- |
| Folder transfers | **Stream** or **Per file** | Stream |
| bbcp for files over | **1**, **4**, **16**, **64**, or **256** MiB | 16 MiB |
| Compression | **On** or **Off** | On |
| Verify | **Off**, **In transit**, or **Full** | In transit |
| Network streams | **4**, **8**, **16**, **32**, or **64** | 32 |

**Folder transfers.** Stream sends a queued folder in up to three steps:

1. **Scanning.** bbcptui lists the files larger than the **bbcp for files over** size on the source host.
2. **Streaming.** Everything else, including every folder, symlink, and empty folder, goes as a single `tar` archive through bbcp's named-pipe mode (`-N io`). The queue shows how many files the receiving side has extracted.
3. **Copying large files.** bbcp copies the large files into their folders in one run (`-d` and `-I`), and the queue counts them against the total.

bbcp's recursive copy requests files one at a time and waits a network round trip for each. Streaming avoids that wait, which makes the largest difference for many small files on high-latency links. Large files never go through `tar`. On a link with a 250 ms round trip, bbcp spent about 2 seconds of overhead per file, which matters little for large files. Both hosts need `tar`, `sh`, and `base64`. A streamed folder that fails partway must be copied again, and partial files may remain at the destination. **Per file** uses bbcp's recursive copy and shows progress against the total file count. Single files always use bbcp directly.

**Compression.** On adds `-c 1` (zlib level 1 in bbcp). It helps on slow links with compressible data. On fast links or with data that is already compressed, turn it off to save CPU.

**Verify.** In transit adds `-E c32c`, so bbcp checks every block with CRC32C and fails the transfer on a mismatch. Full does the same and then hashes every file with `sha256sum` on both hosts and compares the results. The queue shows **Verifying**, then **Verified** or **Verify failed**. A failed check lists the files that differ or are missing in the job's log. Both hosts need `sha256sum`, `find`, `sort`, and `xargs`.

**Network streams.** Each transfer uses this many parallel TCP connections (`-s`) with a 4 MiB window each (`-w 4m`). bbcp's defaults of 4 streams and a 128 KiB window limit throughput on links with high round-trip time. On links that drop packets, each TCP connection slows sharply after a loss, so more streams recover much of the lost throughput. The kernel can cap the window at `net.core.rmem_max` and `net.core.wmem_max`.

## Remote directory cache

Press **Ctrl+T** to toggle caching. It is on by default, and bbcptui keeps any saved choice. When enabled, revisiting a remote directory uses its cached listing for up to five minutes. The pane title shows `[cached]` when a listing was reused. The cache holds up to 128 listings in memory for the current session. **F9** always fetches a fresh listing. Remote deletions and uploads invalidate the affected cached listings.

## SSH transfers

```sh
./bbcptui ~/source user@server.example:/data/incoming
```

Use a DNS name or an IPv4 address that both endpoints can resolve or reach. Configure SSH authentication and known hosts before connecting, and make sure the remote machine has GNU `find` for browsing. SSH runs in batch mode.

On connection, bbcptui looks for an executable `~/.bbcp` and then for `bbcp` on the remote PATH. It runs the candidate with `-#` and checks the version prefix used by the bundled bbcp. If neither is compatible and `~/.bbcp` is absent, bbcptui can upload the local executable over SFTP to a matching Linux system and CPU architecture. It tests the uploaded binary on the remote machine before installing it at `~/.bbcp`. An existing file or symlink at that path is preserved. Use `--no-remote-install` to check compatibility without uploading.

If a server already has a 14.04 executable at `~/.bbcp`, move it aside or install a compatible 17.12 executable remotely before reconnecting. The app preserves existing remote files. Browsing remains available if the bbcp check or upload fails. Install a compatible bbcp on the remote PATH or at `~/.bbcp` if the local build cannot run there, then press **F9** to check again. The actual transfer still uses bbcp's direct TCP data connection. For uploads and downloads involving a single remote machine, bbcptui uses the configured SSH host as the data listener.

If bbcp reports insufficient space, check free blocks and inodes on the **destination** filesystem with `df -h /destination/path` and `df -i /destination/path`, running them on the receiving host. The bundled build reports the destination path and the block or inode shortage, and handles filesystems that do not report inode counts. A pre-existing remote bbcp executable needs the updated build to report those details when it is the receiver.

Local destination conflicts fail the job. Remote destination conflicts follow bbcp's default behavior, including merging into an existing directory during a recursive copy. The TUI does not enable forced overwrites. Review any partial files after cancelling or retrying a transfer.

## Linux packages

All packages install `bbcptui` on PATH and include a private copy of bbcp. The package version is 1.5 on Debian, 1.5-1 on Arch, and 1.5-1 for RPM. All bundle bbcp 17.12.00.00.0.

- **Debian 13 (amd64)**. Install the built package with `sudo apt install ./bbcptui_1.5_amd64.deb`. To rebuild on Debian, install `build-essential debhelper libssl-dev zlib1g-dev libnsl-dev` and run `dpkg-buildpackage -b -us -uc` from this checkout. The build writes the package one directory above the checkout.
- **Arch Linux (x86_64)**. With `base-devel` available, run `makepkg -s` from this checkout. Install the result with `sudo pacman -U ./bbcptui-1.5-1-x86_64.pkg.tar.zst`.

### RPM packages

Use the RPM for your release and install it with `sudo dnf install ./<package>.rpm`. Fedora 44 and 45 use the `.fc44` and `.fc45` builds. CentOS Stream, RHEL, and Rocky Linux use the Enterprise Linux build for their major version, `.el9` or `.el10`. The EL9 build uses Python 3.12.

To rebuild on the target distribution, install `rpm-build gcc-c++ make openssl-devel zlib-devel redhat-rpm-config` and Python 3.12 on EL9 or Python 3 on Fedora and EL10. Fedora 45 also requires `add-determinism` and `linkdupes`. From the checkout, run

```sh
make rpm-source
rpmbuild -ba --define "_sourcedir $PWD/dist" packaging/rpm/bbcptui.spec
```

The binary packages are platform-specific. The bundled source includes a NetLogger notice granting reproduction for non-commercial purposes. The bbcptui checkout does not declare a license for the TUI itself.

## Upstream source

`vendor/bbcp` contains bbcp 17.12.00.00.0 from the [University of Arizona archive](https://ava.genome.arizona.edu/pub/bbcp-17.12.00.00.0.tar.gz), which records revision `2fbc563b6c8b16623c4064cf4da95642dc2e3453`. The original archive has SHA-256 `e9a66c9fd1c0533535a7b61bff0fe8b1d93d2afda9cf3e11551905eda9893e5a`. The vendor tree includes the LGPL-3.0 text and its GPL-3.0 companion. Local changes preserve loopback copies, fix destination space checks, and validate file specifications against the transfer format.
