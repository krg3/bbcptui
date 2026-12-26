# bbcptui

A file manager for copying to and from linux servers with [bbcp](https://github.com/eeertekin/bbcp). Terminal user interface or GUI, your choice. It is laid out like FileZilla, with your files on the left, the server on the right, and transfers below. The keybindings follow Midnight Commander.

## Build and run

On Linux, install Python 3.10 or later with curses, a C/C++ toolchain, GNU Make, and development libraries for OpenSSL and zlib. On Debian or Ubuntu, the build packages are `build-essential libssl-dev zlib1g-dev`.

```sh
make
./bbcp-tui
```
##Keys and Usage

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
./bbcp-gui
```

Installed packages add it to the application menu. The window follows FileZilla, with a quickconnect bar, message log, directory trees, file lists, and a transfer queue. Sites, bookmarks, history, and transfer options are shared with the terminal version.

It uses the toolkit of the desktop: Qt on KDE, LXQt, and macOS, and GTK on GNOME, Xfce, Cinnamon, MATE, and similar ones. If that one is not installed, it uses the other. Choose one yourself with `--toolkit qt` or `--toolkit gtk`.

| System | GTK 4.10 or later | Qt 6 |
| --- | --- | --- |
| Debian, Ubuntu | `python3-gi gir1.2-gtk-4.0` | `python3-pyside6.qtwidgets python3-pyside6.qtsvg` |
| Fedora | `python3-gobject gtk4` | `python3-pyside6` |
| Arch | `python-gobject gtk4` | `pyside6` |
| macOS and others | | `make gui-env` |

`make gui-env` installs Qt in `.venv` inside this folder. The app finds it there by itself.

On a Mac, `make remote-bbcp macos` builds a self-contained `bbcp.app` and the disk image `dist/bbcptui-<version>-macos-<machine>.dmg`. Like the other packages, it is made from a commit, and takes its version from the names of the commits. `RELEASE=<version>` builds uncommitted changes for testing. The Linux builds that the app uploads to servers need `rustup` and `zig`, or Docker. The app runs on the same type of processor and at least the macOS version that the Python on the building Mac is made for. It is not signed by a registered developer, so on another Mac, right-click it and choose **Open** the first time, or allow it in System Settings under **Privacy & Security**.

- **Transfers.** Double-click a file, drag it to the other list, or use **Upload** and **Download** from the context menu. These start at once. **Add Files to Queue** waits for **Process Queue** (Ctrl+P). **Pause Transfers** freezes the running copy, and continues it from there when you click it again. After a minute, bbcp is ended and started again on resume, so a long pause or a connection lost meanwhile does not fail the copy. Files that were sent are skipped, and a partial file continues where it was. bbcp keeps its notes for that in `~/.bbcp-restart` on servers. Before copying, the app compares the selection with the destination, with everything in folders, by names and sizes. It copies what is missing and leaves files of the same size alone. Files that are there in another size, or unfinished, are listed with a check for each: overwrite all, keep all, or choose one by one. Unfinished ones are checked already. You can also drop files from other programs on a list.
- **Opening files.** **Open** in the context menu of a local file opens it with the application your desktop uses for that type of file.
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

Type the first letters of a name to jump to it in the window. The same letter again goes to the next match. To find a name by any part of it, press / or Ctrl+F and type: the list jumps to the first match as you type. Enter or F3 goes to the next one, Shift+Enter to the one before, and Esc closes the find bar. It turns red when no name matches.

## Servers

Connections use `ssh` with your own keys and configuration. Passwords are not supported. If SSH does not know a server, the app shows the fingerprint of its key and asks whether to trust it. If the key is different from the saved one, it warns you, because somebody could be intercepting the connection, and replaces the saved key only if you say so. It saves keys in your own `known_hosts` and keeps the previous file as `known_hosts.old`. The app logs in once per server and shares that connection, which keeps browsing quick on distant servers. Server folders open in the background, and listings are reused for five minutes. **Ctrl+R** reads them again.

Servers need GNU `find` for browsing. On connection, the app looks for `~/.bbcp` and for `bbcp` on the PATH, and uses whichever has the higher version. If there is neither, it uploads one as `~/.bbcp`. Use `--no-remote-install` to only check.

The app keeps a `~/.bbcp` that it uploaded up to date. If its own bbcp is newer, it puts that one there and keeps the old one as `~/.bbcp.old`. It never replaces a newer bbcp, or one that somebody else put there. For those, **Update bbcp on Server** asks first and keeps every older copy, as `~/.bbcp.old`, `~/.bbcp.old.1`, and so on.

After an upload, the app compares the SHA-256 of the file on the server with its own and writes it to `~/.bbcp.sha256`. Each time it connects, it checks `~/.bbcp` against that record and refuses to run a copy that has changed. This catches damaged or half-finished uploads and a replaced file. It cannot protect against somebody who controls the server, since the server runs the check. The server needs `sha256sum`, `shasum`, or `openssl` for it.

The uploaded program has to match the server. Run `make remote-bbcp` once to build it for Linux on x86_64 and ARM. This uses [rustup](https://rustup.rs) and [zig](https://ziglang.org) if you have both, and otherwise builds in Docker with `packaging/build/Dockerfile`. The results run on any distribution. Without them, the app can only upload its own bbcp, from a Linux computer to a server with the same type of processor.

File contents travel over bbcp's own connections, not through ssh. They are encrypted if both sides have protocol 2 from [bbcp-rs](bbcp-rs/README.md). bbcp connects to the server's SSH host name on a port from 5031 to 5039. If a firewall blocks that, it finds another way by itself:

1. Both sides connect to each other at the same moment, which the firewall takes for an outgoing connection. This is as fast as an open port, and works with most firewalls and many routers.
2. If that fails too, the data goes through up to eight SSH connections. This works wherever you can log in, but is usually slower.

This adds a few seconds to the start of the first copy. bbcp remembers for a week which way worked between two hosts, so the next copies start with it at once, while still trying the open port in case it has been opened since. The notes are in `~/.local/state/bbcp/routes`. Both sides need a recent bbcp. The log says if a server has an older one. **Server > Update bbcp on Server** in the window, or **Shift+U** in the terminal version, puts the one that comes with the app there and keeps the old file as `~/.bbcp.old`.

If bbcp reports insufficient space, check the free blocks and inodes of the destination with `df -h` and `df -i` on that host.

## Settings

Settings, sites, and bookmarks are in `~/.config/bbcptui/bbcptui.conf`. Change settings with **F11**. The themes are Blue, Dracula, and Solarized.

## From the command line

`bbcp-cli` copies like scp, without a window or the terminal interface:

```sh
bbcp-cli big.iso user@host:/srv/isos/
bbcp-cli -r photos prod:backup/          # prod: a site saved in the app
bbcp-cli 'user@host:logs/*.gz' .
bbcp-cli user@host:/data/a.bin other@box:/data/  # from server to server
```

It shows one line with the percentage, the speed, and the time left, and prints only problems when it is not in a terminal. Paths on a server start in the home folder, and `~` and wildcards work there. Files that are there are replaced, unless you pass `-n`. A copy that stopped continues where it was when you run it again.

Sites saved in the app work by name, with their port and key. What you leave out comes from the app's settings: the number of streams, compression, and checks. `-s`, `-C`, `-E`, `-l` (a speed such as `50M`, not Kbit/s as with scp), `-P` (the ssh port), and `-i` (a key) change them for one copy. Like the app, it puts bbcp on servers that do not have it.

Logins stay open for ten minutes, in `/tmp/bbcp-cli-<uid>`, so the next copy to the same server does not log in again. `bbcp-cli --help` lists all options. In the Mac app, run `/Applications/bbcp.app/Contents/MacOS/bbcp --cli`, or link to that program under the name `bbcp-cli`:

```sh
sudo ln -s /Applications/bbcp.app/Contents/MacOS/bbcp /usr/local/bin/bbcp-cli
```

## Watched folders

bbcptui can watch folders on your computer and copy or move every new file in them to a server. A separate program, `bbcp-watch`, does this in the background. It also works while the app is closed, and starts when you log in. Manage it with **Transfer > Watched Folders** in the window, with **W** in the terminal version, or with the command:

```sh
bbcp-watch add ~/Outbox user@host:/srv/incoming --move
bbcp-watch start
bbcp-watch status
```

`bbcp-watch --help` lists the other commands. In the Mac app, the same commands follow `/Applications/bbcp.app/Contents/MacOS/bbcp --watcher`. On Windows, use the window; Task Scheduler starts the watcher at login, as the task `bbcptui\Watcher`.

- **When a file is sent.** The operating system reports changes, so the program sleeps until something happens. A file is sent when it has not changed for 10 seconds and no program of yours has it open for writing. Network drives are read every 10 seconds instead, because changes by other computers are not reported. Set a longer wait for files that other computers write slowly.
- **What is ignored.** Hidden files, links, and names of unfinished downloads such as `*.part`. Files that were in the folder before you added it stay as they are, unless you choose otherwise.
- **Copy or move.** Move deletes a file only after the SHA-256 sums on both sides match and if it did not change meanwhile. Subfolders are kept, and those that a move empties are deleted.
- **On the server.** Files get their names when they are complete, so other programs never see half of one. Until then they are in `.bbcp-incoming` in the remote folder. Large files continue where they stopped after a break.
- **Files that exist.** If the server has a file with the same name and other contents, both stay as they are and you get a report. `--overwrite` replaces it.
- **Problems.** The program tries again after 30 seconds, and then less often, up to every 30 minutes. `bbcp-watch retry` does it at once, and `bbcp-watch log` shows what happened.

Nobody can answer questions in the background. Connect to a server in the app once, so that SSH knows it, and use a key without a passphrase or one that an agent has unlocked. On Linux, run `loginctl enable-linger` if it should also work while you are logged out.

### Reports

```sh
bbcp-watch email --from bbcp@example.com --to you@example.com --server smtp.example.com --user you
bbcp-watch test
```

Mail lists each file with its size, duration, average speed, and start and end times. Files that were sent together share these. Several transfers in a row make one mail. STARTTLS on port 587 is the default, and `--security TLS` uses port 465. The certificate has to be valid, and the program never falls back to an unprotected connection. `--when Problems` leaves out successful transfers.

The password is in `~/.config/bbcptui/watch.conf`, which only you can read. To keep it elsewhere, use `--password-command` with a command that prints it, such as `security find-generic-password -w -s bbcp-mail` on a Mac.

Short reports can also go through ntfy, Telegram, Slack, Discord, and [many others](https://github.com/caronc/apprise/wiki) with Apprise:

```sh
bbcp-watch services ntfy://my-topic
```

These services see the names of your files.

## Transfer options

Open **F11** to change how new copies are made. Each copy keeps the settings it was added with.

| Option | Choices | Default |
| --- | --- | --- |
| New copies | **Start at once** or **Wait for F9** | Start at once |
| Folders | **Stream** or **Per file** | Stream |
| Large files | **1**, **4**, **16**, **64**, or **256** MiB | 16 MiB |
| Compression | **On** or **Off** | On |
| Verify | **Off**, **In transit**, or **Full** | In transit |
| Streams | **4**, **8**, **16**, **32**, or **64** | 64 |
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

**Streams.** With protocol 2, this is the most parallel connections to use. bbcp starts with 8, 16, or 32, depending on how far away the server is, and keeps trying a few more or a few less during the copy. It keeps a change if the copy gets faster, so it follows a link that gets busier or quieter. Copies through ssh use at most 8. With protocol 1, each transfer uses this many (`-s`) with a 4 MiB window each (`-w 4m`). bbcp's defaults of 4 streams and a 128 KiB window limit throughput on links with high round-trip time. On links that drop packets, each TCP connection slows sharply after a loss, so more streams recover much of the lost throughput. The kernel can cap the window at `net.core.rmem_max` and `net.core.wmem_max`.

## Versions

The version comes from the names of the commits: a commit named `2.6` is version 2.6, and each commit after the first one with that name adds one, as 2.6+1 and 2.6+2. `make version` prints it. The builds of bbcp carry it, so `bbcp -#` shows `17.12.00.00.0.3-2.6`. Peers only compare the first 11 characters, so older versions of bbcp still work with them.

`make remote-bbcp` and the packages are only made from a commit, since uncommitted changes have no version. The packages also check that the builds of bbcp are from that commit, and the Debian package that `debian/changelog` has an entry for the version. When you make a release, name the commit with the new version and add that entry in the same commit.

`make sign` signs the packages of the current version in `dist`. It writes their SHA-256 to `dist/bbcptui-<version>.sha256` and signs that as `bbcptui-<version>.sha256.asc`, with the key in `keys/private`. That key has no passphrase and is not in git, so keep a copy of it somewhere safe: anyone with it can sign as you. Its public half is `keys/public/bbcptui-signing-key.asc`. To check the packages, import that and run `gpg --verify bbcptui-<version>.sha256.asc && sha256sum -c bbcptui-<version>.sha256`.

## Linux packages

All packages install `bbcp-tui`, `bbcp-gui`, `bbcp-cli`, and `bbcp-watch` on PATH and include a private copy of bbcp. This is the Rust version, [bbcp-rs](bbcp-rs/README.md), as a static build that needs no libraries. Commit your changes, then run `make remote-bbcp` before you build any of them. It also makes the builds for servers.

- **Debian 13 or later (amd64)**. Install the built package with `sudo apt install ./bbcptui_<version>_amd64.deb`. To rebuild on Debian, install `build-essential debhelper` and run `dpkg-buildpackage -b -us -uc` from this checkout. The build writes the package one directory above the checkout.
- **Arch Linux (x86_64)**. With `base-devel` available, run `makepkg -s` from this checkout. Install the result with `sudo pacman -U ./bbcptui-<version>-x86_64.pkg.tar.zst`.

### RPM packages

Use the RPM for your release and install it with `sudo dnf install ./<package>.rpm`. Fedora 44 and 45 use the `.fc44` and `.fc45` builds. CentOS Stream, RHEL, and Rocky Linux use the Enterprise Linux build for their major version, `.el9` or `.el10`. The EL9 build uses Python 3.12.

To rebuild on the target distribution, install `rpm-build make redhat-rpm-config` and Python 3.12 on EL9 or Python 3 on Fedora and EL10. Fedora 45 also requires `add-determinism` and `linkdupes`. From the checkout, run

```sh
make rpm-source
rpmbuild -ba --define "_sourcedir $PWD/dist" dist/bbcptui.spec
```

The binary packages are platform-specific.

## License

bbcptui is licensed under the GNU General Public License, version 3 (`GPL-3.0-only`). See [LICENSE.md](LICENSE.md). The bbcp engine, [bbcp-rs](bbcp-rs/README.md), keeps the license of bbcp, the GNU Lesser General Public License, version 3 or later.

## Windows

The Windows version, for Windows 10 and 11 on x64, is the GUI only. Run the installer, `bbcptui-<version>-windows-x64-setup.exe`. It installs into `%LOCALAPPDATA%\Programs\bbcptui`, adds bbcptui to the Start menu, and lists it under **Installed apps** for uninstalling. Your settings stay in `.config\bbcptui` in your user folder. The installer is not signed with a certificate that Windows knows, so SmartScreen warns about it: choose **More info**, then **Run anyway**.

Windows has no SSH that the app could share connections with, so this version logs in with its own, [Paramiko](https://www.paramiko.org/). It reads the same files as OpenSSH: `.ssh\config`, `.ssh\known_hosts`, and the keys in `.ssh` in your user folder. It also uses the keys of an SSH agent, the **OpenSSH Authentication Agent** service of Windows or Pageant. It has no password login, so:

1. Choose **Server > SSH Keys…** and click **Create Key**. This makes `.ssh\id_ed25519` without a passphrase. Windows lets only you read your user folder.
2. Choose the server, enter your password for it, and click **Put Key on Server**. The password is used once and not saved. Or give the public key to whoever runs the server, with **Copy Public Key**.

bbcp runs `bbcptui-ssh.exe` where it would run ssh, so that its connections go through the same logins. Folders are copied file by file, since streaming them needs tar and a shell here. Comparing copies with SHA-256 and listing their files happen in Python on the Windows side.

Watched folders work as on Linux. Task Scheduler runs the watcher when you log in, and starts it again a minute after it fails. Network drives are read every 10 seconds.

To build the installer on Linux, you need Docker. Commit your changes, run `make remote-bbcp`, then `make windows`. This builds bbcp and the small programs that start the app with MinGW, brings Python from python.org with the packages in `packaging/windows/requirements.txt`, and checks all of these against their SHA-256. It writes `dist/bbcptui-<version>-windows-x64-setup.exe`, which `make sign` includes. After a change of `packaging/windows/requirements.in`, run `UPDATE=1 packaging/windows/build.sh` to pin the packages again.

## Upstream source

`vendor/bbcp` contains bbcp 17.12.00.00.0 from the [University of Arizona archive](https://ava.genome.arizona.edu/pub/bbcp-17.12.00.00.0.tar.gz), which records revision `2fbc563b6c8b16623c4064cf4da95642dc2e3453`. The original archive has SHA-256 `e9a66c9fd1c0533535a7b61bff0fe8b1d93d2afda9cf3e11551905eda9893e5a`. The vendor tree includes the LGPL-3.0 text and its GPL-3.0 companion. Local changes preserve loopback copies, fix destination space checks, and validate file specifications against the transfer format.
