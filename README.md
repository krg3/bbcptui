# bbcptui

A terminal file manager for copying to and from servers with [bbcp](https://github.com/eeertekin/bbcp). It is laid out like FileZilla, with your files on the left, the server on the right, and transfers below. The keys follow Midnight Commander.

## Build and run

On Linux, install Python 3.10 or later with curses, a C/C++ toolchain, GNU Make, and development libraries for OpenSSL and zlib. On Debian or Ubuntu, the build packages are `build-essential libssl-dev zlib1g-dev`.

```sh
make
./bbcptui
```

For a window instead, see [Graphical version](#graphical-version).

You can name a local folder and a server to open, as in `./bbcptui ~/source user@server.example:/data`. A second local folder instead of a server makes it a local file manager.

The launcher uses the bundled `bbcp`, then a release build in [bbcp-rs](bbcp-rs/README.md), then a build in `vendor/bbcp`, and then `bbcp` on PATH. Use `--bbcp /path/to/bbcp` for a different one.

## Getting started

1. Press **F2** for the Site Manager. Enter a host and press **Enter** to save it, and again to connect.
2. Mark files with **Insert** or **Space**, or by pattern with **+**.
3. Press **F5** to copy them to the folder in the other pane. Files marked together travel as one transfer.

Copies start at once. Press **F9** to stop the queue, so that new copies wait, and again to start it. A copy that is running when you stop the queue finishes first. **C** cancels it.

| Key | Action |
| --- | --- |
| F1 | Help with every key |
| F2 | Site Manager |
| F3 | View a file |
| F4 | Go to a folder, or to `user@host:/folder` |
| F5 | Copy to the other pane |
| F6, F7, F8 | Rename, make a folder, delete after confirming |
| F9 | Start or stop the queue |
| F10 | Quit |
| F11 | Options |
| Tab | Move between the local pane, the server pane, and the transfers |
| Insert, +, -, * | Mark, mark by pattern, unmark by pattern, invert |
| / | Filter names as you type |
| T | Sort by name, size, or date |
| . | Show or hide hidden files |
| B | Bookmarks |
| Ctrl+R, Ctrl+D | Refresh, disconnect |
| Ctrl+K, Ctrl+L | Show or hide the transfers, show the log |

In a file pane, the digits **1** to **9** and **0** also work as F1 to F10, for keyboards that use the function keys for something else. Viewing, renaming, making folders, and deleting work on both sides.

The mouse works if the terminal supports it. Double-click a folder to open it or a file to copy it, right-click to mark, and click tabs, column headings, and key names. Use `--no-mouse` to select text in the terminal instead.

## Graphical version

```sh
./bbcptui --gui
```

`bbcptui-gui` does the same, and installed packages add it to the application menu. The window follows FileZilla, with a quickconnect bar, message log, directory trees, file lists, and a transfer queue. Sites, bookmarks, history, and transfer options are shared with the terminal version.

It uses the toolkit of the desktop: Qt on KDE, LXQt, and macOS, and GTK on GNOME, Xfce, Cinnamon, MATE, and similar ones. If that one is not installed, it uses the other. Choose one yourself with `--toolkit qt` or `--toolkit gtk`.

| System | GTK 4.10 or later | Qt 6 |
| --- | --- | --- |
| Debian, Ubuntu | `python3-gi gir1.2-gtk-4.0` | `python3-pyside6.qtwidgets python3-pyside6.qtsvg` |
| Fedora | `python3-gobject gtk4` | `python3-pyside6` |
| Arch | `python-gobject gtk4` | `pyside6` |
| macOS and others | | `make gui-env` |

`make gui-env` installs Qt in `.venv` inside this folder. The app finds it there by itself.

On a Mac, `make macos` builds a self-contained `bbcp.app` and a disk image in `dist`. It needs `rustup` and `zig` for the Linux builds that the app uploads to servers. The app runs on the same type of processor and at least the macOS version that the Python on the building Mac is made for. It is not signed by a registered developer, so on another Mac, right-click it and choose **Open** the first time, or allow it in System Settings under **Privacy & Security**.

- **Transfers.** Double-click a file, drag it to the other list, or use **Upload** and **Download** from the context menu. These start at once. **Add Files to Queue** waits for **Process Queue** (Ctrl+P). If the target exists, the app asks whether to overwrite or skip it. You can also drop files from other programs on a list.
- **Comparing.** Directory Comparison (Ctrl+O) marks what only one side has in red, and files with different sizes in yellow. Synchronized Browsing (Ctrl+Y) opens the same folders on both sides.
- **Differences from FileZilla.** There is no password login, search, or tabs for several servers. One transfer runs at a time, and bbcp gives it several connections.

## Sites and bookmarks

The Site Manager lists your servers with their bookmarks. Each site has a host, port, user, private key, remote folder, local folder, and comment. Only the host is required. Blank fields use your SSH configuration, and a blank remote folder opens your home folder there. Press **N** for a new site, **E** to edit, **C** to copy, and **Delete** to remove.

A bookmark saves the two folders that are open. Press **B**, then **A** to add one. Opening it connects to its server if needed.

A private key is for servers that need a certain one. The app then offers only that key and any that your SSH configuration names for the host. Leave it blank to let SSH choose as usual. Keys must be in OpenSSH format and readable only by you. If a key has a passphrase, unlock it first with `ssh-add`, because the app does not ask for it.

## Transfers and history

The bottom pane has four tabs. Use the left and right arrows to change between them.

- **Queue** shows progress, speed, and the time left. **1** to **4** set the priority of a waiting copy, highest first. **5** interrupts the running copy and starts the selected one.
- **Failed** shows the reason. **R** tries again, without files that already arrived.
- **Completed** shows when each copy finished, how long it took, and its speed. **R** repeats one.
- **Log** shows what the app did and the output of the running copy.

**Enter** shows the details and output of any copy. The last 500 are kept in `~/.local/state/bbcptui/history.jsonl`.

Files that the other side already has are not copied, and the app says so. Only the graphical version can overwrite them, after asking. After you cancel or lose a copy, check for partial files before trying again.

## Servers

Connections use `ssh` with your own keys and configuration. Passwords are not supported, and the app never accepts a host key by itself. If SSH does not know a server, the app shows the fingerprint of its key and asks whether to trust it. If the key is different from the saved one, it warns you, because somebody could be intercepting the connection, and replaces the saved key only if you say so. It saves keys in your own `known_hosts` and keeps the previous file as `known_hosts.old`. The app logs in once per server and shares that connection, which keeps browsing quick on distant servers. Server folders open in the background, and listings are reused for five minutes. **Ctrl+R** reads them again.

Servers need GNU `find` for browsing. On connection, the app looks for `~/.bbcp` and then for `bbcp` on the PATH, and checks its version. If there is neither, it uploads one as `~/.bbcp`. It never replaces a file that is there. Use `--no-remote-install` to only check.

The uploaded program has to match the server. Run `make remote-bbcp` once to build it for Linux on x86_64 and ARM. This needs [rustup](https://rustup.rs) and [zig](https://ziglang.org), and the results run on any distribution. Without them, the app can only upload its own bbcp, from a Linux computer to a server with the same type of processor.

File contents travel over bbcp's own connections, not through ssh. They are encrypted if both sides have protocol 2 from [bbcp-rs](bbcp-rs/README.md). The server must be reachable by its SSH host name on the port that bbcp chooses, normally 5031 to 5039.

If bbcp reports insufficient space, check the free blocks and inodes of the destination with `df -h` and `df -i` on that host.

## Settings

Settings, sites, and bookmarks are in `~/.config/bbcptui/bbcptui.conf`. Change settings with **F11**. The themes are Blue, Dracula, and Solarized.

## Transfer options

Open **F11** to change how new copies are made. Each copy keeps the settings it was added with.

| Option | Choices | Default |
| --- | --- | --- |
| New copies | **Start at once** or **Wait for F9** | Start at once |
| Folders | **Stream** or **Per file** | Stream |
| Large files | **1**, **4**, **16**, **64**, or **256** MiB | 16 MiB |
| Compression | **On** or **Off** | On |
| Verify | **Off**, **In transit**, or **Full** | In transit |
| Streams | **4**, **8**, **16**, **32**, or **64** | 32 |
| Speed limit | A speed such as **10** (MiB/s) or **500K**, or blank | Unlimited |
| SSH agent socket | A path, or blank to let SSH choose | Blank |

**Speed limit.** This applies to every copy that starts after you set it, and a running copy keeps its speed. The limit covers the file contents that bbcp sends. In the window, **Transfer > Limit Speed** turns it on and off and keeps the number.

**SSH agent socket.** Set this if a password manager or another agent holds your keys, such as `~/.bitwarden-ssh-agent.sock`. Apps that start from the Dock or an application menu often do not see the `SSH_AUTH_SOCK` from your shell.

**Folders.** Stream sends a folder in up to three steps:

1. **Scanning.** bbcptui lists the files larger than the **Large files** size on the source host.
2. **Streaming.** Everything else, including every folder, symlink, and empty folder, goes as a single `tar` archive through bbcp's named-pipe mode (`-N io`). The queue shows how many files the receiving side has extracted.
3. **Copying large files.** bbcp copies the large files into their folders in one run (`-d` and `-I`), and the queue counts them against the total.

bbcp's recursive copy requests files one at a time and waits a network round trip for each. Streaming avoids that wait, which makes the largest difference for many small files on high-latency links. Large files never go through `tar`. On a link with a 250 ms round trip, bbcp spent about 2 seconds of overhead per file, which matters little for large files. Both hosts need `tar`, `sh`, and `base64`. A streamed folder that fails partway must be copied again, and partial files may remain at the destination. **Per file** uses bbcp's recursive copy. If both sides have protocol 2, it sends many files at once, shows progress for the whole folder, and never leaves a partial file under its final name. Files that are not in a folder always use bbcp directly.

**Compression.** On adds `-c 1` (zlib level 1 in bbcp). It helps on slow links with compressible data. On fast links or with data that is already compressed, turn it off to save CPU.

**Verify.** In transit adds `-E c32c`, so bbcp checks every block with CRC32C and fails the transfer on a mismatch. Full does the same and then hashes every file with `sha256sum` on both hosts and compares the results. The queue shows **Verifying**, then **Verified** or **Verify failed**. A failed check lists the files that differ or are missing in the job's log. Both hosts need `sha256sum`, `find`, `sort`, and `xargs`.

**Streams.** With protocol 2, this is the most parallel connections to use, and bbcp finds the best number by itself. With protocol 1, each transfer uses this many (`-s`) with a 4 MiB window each (`-w 4m`). bbcp's defaults of 4 streams and a 128 KiB window limit throughput on links with high round-trip time. On links that drop packets, each TCP connection slows sharply after a loss, so more streams recover much of the lost throughput. The kernel can cap the window at `net.core.rmem_max` and `net.core.wmem_max`.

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
