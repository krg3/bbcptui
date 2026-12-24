HELP = """THE SCREEN

Your computer is on the left and the server is on the right. Transfers are at the bottom, on four tabs: the queue, what failed, what completed, and a log.

Start with F2, the Site Manager. Add a site and press Enter to connect. F5 copies the marked or selected items to the folder in the other pane. Copies start at once, unless the queue is stopped.

On a keyboard without easy function keys, press the digits 1 to 9 and 0 in a file pane instead of F1 to F10.

FUNCTION KEYS

F1 or ?       This help
F2 or S       Site Manager
F3            View a file
F4 or G       Go to a folder, or to user@host:/folder
F5            Copy to the other pane
F6            Rename
F7            Make a folder
F8            Delete, after asking
F9            Start or stop the queue
F10 or Q      Quit
F11 or O      Options

FILE PANES

Tab           Next pane: local, server, transfers
Enter, Right  Open a folder
Left, Backspace  Go to the folder above
Insert, Space, Ctrl+T  Mark an item
+ and -       Mark or unmark by pattern, such as *.iso
*             Invert the marks on files
/ or Ctrl+F   Filter by name as you type. Esc clears it.
T             Change the order: name, size, date. You can also click a heading, and click it again to reverse.
. or H        Show or hide hidden files
B or Ctrl+B   Bookmarks, which are pairs of folders
Ctrl+R        Read both folders again
Ctrl+D        Disconnect
Shift+U       Update bbcp on the server to the one that comes with this program
W             Watched folders, whose new files go to a server by themselves

TRANSFERS

F9            Start or stop the queue. A copy that is running finishes first.
Shift+S, Shift+P  Start, and stop
C             Cancel the running copy
Ctrl+K        Show or hide the transfers
Ctrl+L        Show the log

With the transfers in focus:

Left, Right   Change tabs
Enter         Show the details and output
Delete        Remove from the list
1 to 4        Priority of a waiting copy. Higher starts first.
5             Interrupt the running copy and start this one now
R             Try a failed copy again, or repeat a completed one
X             Clear the list of failed or completed copies

SITES AND SECURITY

Connections use ssh, with your own keys, configuration, and known hosts. A site can have a private key of its own. If a key has a passphrase, unlock it with ssh-add first. If ssh does not know a server, or its host key has changed, you see the fingerprint and decide. Passwords are not supported.

Servers need GNU find for browsing. If a Linux server has no bbcp, the app uploads one as ~/.bbcp. It updates a ~/.bbcp that it put there when it has a newer one, and keeps the old one as ~/.bbcp.old. It never replaces a newer bbcp, or one that somebody else put there. Each time it connects, it checks that ~/.bbcp is still the file it uploaded. Run "make remote-bbcp" once to build the programs it uploads.

File contents travel directly between the two bbcp programs. They are encrypted if both have version 2 of the protocol. If a firewall blocks them, both sides connect to each other at the same moment, and if that fails as well, the data goes through ssh. bbcp remembers which way worked for each server, so later copies start at once. Both sides need a recent bbcp for that. The log warns about copies that are not.

WATCHED FOLDERS

Press W to choose folders whose new files are copied or moved to a server. A program of its own does this in the background, also while this one is closed, and starts when you log in. Press S there to turn it on or off.

A file is sent when it has not changed for some seconds. With Move, it is deleted here only after the contents on both sides were compared. A file that the server already has with other contents stays where it is, and you see it as a problem.

Nobody can answer questions in the background. Connect to a server here once, so that ssh knows it, and use a key without a passphrase or one that an agent has unlocked. Press N for reports by email or through other services.

The command bbcptui-watch does all of this too.

COMMAND LINE

bbcpcli copies like scp, without this interface: bbcpcli file user@host:/folder/. It uses the sites and settings of this app. See bbcpcli --help.

OPTIONS

New copies    Start at once, or wait for F9.
Folders       Stream sends small files as one tar archive and large ones with bbcp. Per file lets bbcp send everything, which shows progress for the whole folder and is fast if both sides have protocol 2.
Compression   Saves time on slow links if the data compresses.
Verify        In transit detects damage on the way. Full also compares SHA-256 sums of the files on both hosts afterwards.
Streams       The most parallel connections. With protocol 2, bbcp keeps trying a few more or a few less during a copy, and keeps what is faster.
Speed limit   Such as 10 for 10 MiB per second, or 500K. It applies to each copy that starts afterwards. Blank is unlimited.
SSH agent     The socket of the agent that holds your keys, such as the one of a password manager. Blank lets SSH choose.

Options apply to copies added afterwards.

MOUSE

Click to select. Double-click a folder to open it, or a file to copy it. Right-click to mark. Click tabs, headings, and key names. Start with --no-mouse to select text in the terminal instead.
"""
