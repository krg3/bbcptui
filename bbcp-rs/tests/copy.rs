//! Runs real copies through the built program.
//!
//! Set `BBCP_REFERENCE` to the path of a C++ bbcp 17.12 to also test every mix
//! of old and new control, source, and sink processes.

use std::fs;
use std::io::Write;
use std::os::unix::fs::{symlink, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::channel;
use std::time::{Duration, Instant};

const NEW: &str = env!("CARGO_BIN_EXE_bbcp");

/// Each test gets its own directory, removed when the test passes.
struct Dir(PathBuf, &'static str);

impl Dir {
    fn new() -> Dir {
        Dir::with("")
    }

    /// Run everything in this directory with one version of the protocol.
    fn with(protocol: &'static str) -> Dir {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let name = format!("bbcp-test-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed));
        let path = std::env::temp_dir().canonicalize().unwrap().join(name);
        fs::create_dir(&path).unwrap();
        fs::create_dir(path.join("dst")).unwrap();
        Dir(path, protocol)
    }

    fn path(&self, name: &str) -> String {
        self.0.join(name).to_str().unwrap().into()
    }

    fn write(&self, name: &str, data: &[u8]) -> String {
        let path = self.0.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, data).unwrap();
        self.path(name)
    }

    fn read(&self, name: &str) -> Vec<u8> {
        fs::read(self.0.join(name)).unwrap_or_else(|error| panic!("{name}: {error}"))
    }

    fn exists(&self, name: &str) -> bool {
        self.0.join(name).symlink_metadata().is_ok()
    }
}

impl Drop for Dir {
    fn drop(&mut self) {
        if !std::thread::panicking() {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
}

/// Bytes that compress a little, so that -c changes their length.
fn data(size: usize) -> Vec<u8> {
    let mut state = 0x2545_f491_4f6c_dd1du64;
    (0..size).map(|at| {
        if at % 3 == 0 {
            return (at / 1000) as u8;
        }
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state as u8
    }).collect()
}

fn run_in(dir: &Path, program: &str, args: &[&str]) -> Output {
    let mut child = Command::new(program)
        .args(args).current_dir(dir).env("bbcp_CONFIGFN", "/dev/null")
        .stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped())
        .spawn().unwrap();
    let pid = child.id().to_string();
    let (done, waiting) = channel::<()>();
    let watchdog = std::thread::spawn(move || {
        if waiting.recv_timeout(Duration::from_secs(90)).is_err() {
            let _ = Command::new("kill").arg(pid).status();
        }
    });
    let (mut out, mut err) = (child.stdout.take().unwrap(), child.stderr.take().unwrap());
    let reader = std::thread::spawn(move || {
        let mut text = Vec::new();
        std::io::Read::read_to_end(&mut out, &mut text).unwrap();
        text
    });
    let mut stderr = Vec::new();
    std::io::Read::read_to_end(&mut err, &mut stderr).unwrap();
    let output = Output { status: child.wait().unwrap(), stdout: reader.join().unwrap(), stderr };
    let _ = done.send(());
    watchdog.join().unwrap();
    output
}

fn bbcp(dir: &Dir, args: &[&str]) -> (i32, String) {
    let protocol = ["-X", dir.1];
    let args = [if dir.1.is_empty() { &[][..] } else { &protocol[..] }, args].concat();
    let output = run_in(&dir.0, NEW, &args);
    (output.status.code().unwrap_or(-1), String::from_utf8_lossy(&output.stderr).into_owned())
}

#[track_caller]
fn succeeds(dir: &Dir, args: &[&str]) -> String {
    let (code, text) = bbcp(dir, args);
    assert_eq!(code, 0, "{args:?}\n{text}");
    text
}

#[track_caller]
fn fails(dir: &Dir, args: &[&str], message: &str) {
    let (code, text) = bbcp(dir, args);
    assert_ne!(code, 0, "{args:?}\n{text}");
    assert!(text.contains(message), "{args:?} should report {message:?}\n{text}");
}

macro_rules! with_both_protocols {
    ($($name:ident)*) => {
        mod protocol_1 {
            $(#[test] fn $name() { super::$name(super::Dir::with("1")); })*
        }
        mod protocol_2 {
            $(#[test] fn $name() { super::$name(super::Dir::with("2")); })*
        }
    };
}

with_both_protocols!(files_of_many_sizes directories symlinks relative_sources existing_files attributes checksums pipes resuming limits_and_reports strangers_are_turned_away);

fn files_of_many_sizes(dir: Dir) {
    for size in [0, 1, 4095, 4096, 4097, 147456, 159744, 163840, 3_000_001] {
        let source = dir.write("src/file", &data(size));
        for options in [&["-f"][..], &["-f", "-c", "1"], &["-f", "-o", "-s", "1"], &["-f", "-e"], &["-f", "-b", "4"], &["-f", "-u", "st"]] {
            if dir.1 == "2" && options.contains(&"-u") {
                continue;
            }
            succeeds(&dir, &[options, &[&source, "dst/"]].concat());
            assert!(dir.read("dst/file") == data(size), "{size} {options:?}");
        }
    }
    assert_eq!(fs::metadata(dir.0.join("dst/file")).unwrap().mode() & 0o777, 0o644 & !umask());
}

fn umask() -> u32 {
    let text = Command::new("sh").args(["-c", "umask"]).output().unwrap().stdout;
    u32::from_str_radix(String::from_utf8(text).unwrap().trim(), 8).unwrap()
}

fn make_tree(dir: &Dir) {
    dir.write("src/a", b"one");
    dir.write("src/with space/b c", b"two");
    dir.write("src/deep/er/big", &data(700_000));
    dir.write("src/none", b"");
    fs::create_dir(dir.0.join("src/empty")).unwrap();
    symlink("with space/b c", dir.0.join("src/link")).unwrap();
}

#[track_caller]
fn check_tree(dir: &Dir, root: &str) {
    for name in ["a", "with space/b c", "deep/er/big", "none"] {
        assert!(dir.read(&format!("{root}/{name}")) == dir.read(&format!("src/{name}")), "{name}");
    }
}

fn directories(dir: Dir) {
    make_tree(&dir);
    let source = dir.path("src");
    let text = succeeds(&dir, &["-r", "-v", &source, "dst/"]);
    assert!(text.contains("Copying 4 files and 0 links in 4 directories plus 1 empty directory."), "{text}");
    assert_eq!(text.matches(" created; ").count(), 4);
    check_tree(&dir, "dst/src");
    assert!(dir.exists("dst/src/empty") && !dir.exists("dst/src/link"));

    // -A creates the target and fills it with the directory's contents.
    succeeds(&dir, &["-r", "-A", "-^", &format!("{source}/"), "new"]);
    check_tree(&dir, "new");
    assert!(!dir.exists("new/empty"));

    fails(&dir, &["-r", &source, "missing"], "not found");
    fails(&dir, &[&source, "dst/"], "is a directory");
}

fn symlinks(dir: Dir) {
    make_tree(&dir);
    succeeds(&dir, &["-r", "-@", "keep", "src", "dst/"]);
    assert_eq!(fs::read_link(dir.0.join("dst/src/link")).unwrap(), Path::new("with space/b c"));
    succeeds(&dir, &["-r", "-A", "-@", "follow", "src", "followed"]);
    assert_eq!(dir.read("followed/link"), b"two");
    symlink("..", dir.0.join("src/deep/loop")).unwrap();
    fails(&dir, &["-r", "-A", "-@", "follow", "src", "looped"], "symlink loop");
}

fn relative_sources(dir: Dir) {
    make_tree(&dir);
    let base = dir.path("src");
    succeeds(&dir, &["-d", &base, "deep/er/big", "with space/b c", &dir.path("dst")]);
    assert!(dir.read("dst/deep/er/big") == dir.read("src/deep/er/big"));
    assert_eq!(dir.read("dst/with space/b c"), b"two");

    let list = dir.write("list", b"a\nnone\n");
    fs::create_dir(dir.0.join("listed")).unwrap();
    succeeds(&dir, &["-d", &base, "-I", &list, &dir.path("listed")]);
    assert!(dir.exists("listed/a") && dir.exists("listed/none"));

    // A source outside the current directory stays inside the target.
    fs::create_dir(dir.0.join("work")).unwrap();
    let output = run_in(&dir.0.join("work"), NEW, &["../src/a", "../dst/"]);
    assert!(!output.status.success() || dir.exists("dst/a") || dir.exists("dst/src/a"));
    assert!(dir.read("src/a") == b"one");
}

fn existing_files(dir: Dir) {
    let source = dir.write("src/a", b"new");
    dir.write("dst/a", b"older");
    fails(&dir, &[&source, "dst/"], "already exists");
    assert_eq!(dir.read("dst/a"), b"older");
    succeeds(&dir, &["-O", &source, "dst/"]);
    assert_eq!(dir.read("dst/a"), b"older");
    succeeds(&dir, &["-f", "-K", &source, "dst/"]);
    assert_eq!(dir.read("dst/a"), b"new");
    fs::create_dir_all(dir.0.join("dst/b/a")).unwrap();
    fails(&dir, &["-f", &source, "dst/b/"], "is a directory");
}

fn attributes(dir: Dir) {
    let source = dir.write("src/sub/a", b"data");
    assert!(Command::new("touch").args(["-t", "200102030405", &source]).status().unwrap().success());
    fs::set_permissions(&source, fs::Permissions::from_mode(0o600)).unwrap();
    fs::set_permissions(dir.0.join("src/sub"), fs::Permissions::from_mode(0o500)).unwrap();
    succeeds(&dir, &["-p", "-r", "src", "dst/"]);
    succeeds(&dir, &["-m", "640", &source, "dst/plain"]);
    succeeds(&dir, &["-~", &source, "dst/times"]);
    let info = |name: &str| fs::metadata(dir.0.join(name)).unwrap();
    let mtime = fs::metadata(&source).unwrap().mtime();
    assert_eq!((info("dst/src/sub/a").mode() & 0o777, info("dst/src/sub/a").mtime()), (0o600, mtime));
    assert_eq!(info("dst/src/sub").mode() & 0o777, 0o500);
    assert_eq!(info("dst/src").mtime(), info("src").mtime());
    assert_eq!(info("dst/plain").mode() & 0o777, 0o640);
    assert_eq!(info("dst/times").mtime(), mtime);
    for name in ["src/sub", "dst/src/sub"] {
        fs::set_permissions(dir.0.join(name), fs::Permissions::from_mode(0o700)).unwrap();
    }
}

fn checksums(dir: Dir) {
    let source = dir.write("src/a", b"123456789");
    for (kind, sum) in [
        ("a32", "091e01de"), ("c32", "377a6011"), ("c32z", "cbf43926"), ("c32c", "e3069283"),
        ("md5", "25f9e794323b453885f5181f1b624d0b"),
    ] {
        for options in [&["-E", &format!("{kind}=")][..], &["-E", &format!("%{kind}=")], &["-e", "-E", &format!("{kind}=")],
            &["-c", "1", "-E", &format!("%{kind}=")], &["-c", "1", "-e", "-E", &format!("{kind}=")]] {
            let text = succeeds(&dir, &[&["-f"], options, &[&source, "dst/a"]].concat());
            assert!(text.contains(&format!("Checksum: {kind} {sum} ")), "{options:?}\n{text}");
        }
        succeeds(&dir, &["-f", "-E", &format!("{kind}={sum}"), &source, "dst/a"]);
        succeeds(&dir, &["-f", "-E", &format!("%{kind}={sum}"), &source, "dst/a"]);
        let wrong = "0".repeat(sum.len());
        fails(&dir, &["-f", "-E", &format!("{kind}={wrong}"), &source, "dst/a"], "does not match");
        // Protocol 2 leaves the old file alone until the new one is complete.
        assert_eq!(dir.exists("dst/a"), dir.1 == "2");
        assert!(!dir.exists("dst/a.bbcp-part"));
        fails(&dir, &["-f", "-E", &format!("%{kind}={wrong}"), &source, "dst/a"], "does not match");
    }
    let report = dir.path("sums of files");
    succeeds(&dir, &["-E", &format!("md5={report}"), &source, "dst/b"]);
    assert!(String::from_utf8(dir.read("sums of files")).unwrap().contains("25f9e794323b453885f5181f1b624d0b"));
}

fn pipes(dir: Dir) {
    let big = data(2_000_000);
    let source = dir.write("src/a", &big);
    succeeds(&dir, &["-N", "io", &format!("cat {source}"), &format!("dd of={}", dir.path("dst/a"))]);
    assert!(dir.read("dst/a") == big);
    succeeds(&dir, &["-N", "i", "-c", "1", &format!("cat {source}"), "dst/b"]);
    assert!(dir.read("dst/b") == big);
    fails(&dir, &["-N", "i", "false", "dst/c"], "false failed");
    fails(&dir, &["-N", "o", &source, "false"], "false failed");
    fails(&dir, &["-N", "i", "no-such-program-here", "dst/c"], "running no-such-program-here");
}

fn resuming(dir: Dir) {
    let whole = data(1_000_000);
    let source = dir.write("src/a", &whole);
    fs::create_dir(dir.0.join("restart")).unwrap();
    let restart = dir.path("restart");
    for compress in [&[][..], &["-c", "1"]] {
        // Fail part way by limiting the time, keeping what was written.
        let args = [&["-a", restart.as_str(), "-k", "-x", "500k", "-t", "1"], compress, &[&source, "dst/a"]].concat();
        fails(&dir, &args, "Time limit exceeded");
        // Protocol 2 gives a file its name when it is complete. Before that, it
        // can have gaps, and a record of what arrived.
        let name = if dir.1 == "2" { "dst/a.bbcp-part" } else { "dst/a" };
        assert_eq!(dir.exists("dst/a"), dir.1 == "1");
        let partial = if dir.1 == "2" {
            let record = fs::read_dir(&restart).unwrap().next().unwrap().unwrap().path();
            fs::read_to_string(record).unwrap().lines().skip(1).map(|line| {
                let (start, end) = line.split_once(' ').unwrap();
                end.parse::<usize>().unwrap() - start.parse::<usize>().unwrap()
            }).sum()
        } else {
            fs::metadata(dir.0.join(name)).unwrap().len() as usize
        };
        assert!(partial > 0 && partial < whole.len(), "{partial}");
        let text = succeeds(&dir, &[&["-a", restart.as_str(), "-v"], compress, &[&source, "dst/a"]].concat());
        assert!(text.contains(&format!("{} bytes at", whole.len() - partial)), "{text}");
        assert!(dir.read("dst/a") == whole);
        assert_eq!(fs::read_dir(&restart).unwrap().count(), 0);
        let text = succeeds(&dir, &["-a", &restart, &source, "dst/a"]);
        assert!(text.contains("copy skipped"), "{text}");
        fs::remove_file(dir.0.join("dst/a")).unwrap();
    }
    dir.write("dst/a", b"something else");
    fails(&dir, &["-a", &restart, &source, "dst/a"], "append not possible");
    succeeds(&dir, &["-a", &restart, "-f", &source, "dst/a"]);
    assert!(dir.read("dst/a") == whole);
}

#[test]
fn realtime_copy_of_a_growing_file() {
    let dir = Dir::new();
    let source = dir.write("src/a", b"");
    // Hold a write lock in another process while adding to the file.
    let script = "import fcntl,sys,time\nf=open(sys.argv[1],'r+b',0)\nfcntl.lockf(f,fcntl.LOCK_EX)\n\
        print('ready',flush=True)\nfor i in range(8):\n f.write(bytes([i])*100000)\n time.sleep(0.2)\n";
    let mut writer = Command::new("python3").args(["-c", script, &source]).stdout(Stdio::piped()).spawn().unwrap();
    let mut ready = [0; 6];
    std::io::Read::read_exact(writer.stdout.as_mut().unwrap(), &mut ready).unwrap();
    succeeds(&dir, &["-R", "c=1,t", &source, "dst/a"]);
    assert!(writer.wait().unwrap().success());
    assert_eq!(dir.read("dst/a").len(), 800_000);
    assert!(dir.read("dst/a") == dir.read("src/a"));
    assert!(!dir.exists("dst/a_tmp"));
}

fn limits_and_reports(dir: Dir) {
    let source = dir.write("src/a", &data(1_500_000));
    let start = Instant::now();
    let text = succeeds(&dir, &["-x", "500k", "-P", "1", "-v", "-l", "log", &source, "dst/a"]);
    assert!(start.elapsed() > Duration::from_millis(2500));
    let log = String::from_utf8(dir.read("log")).unwrap();
    assert!(log.contains("% done; ") && log.contains(", avg ") && log.contains("File ./dst/a created;"), "{log}");
    assert!(text.contains("1 file copied at effectively"), "{text}");
    fails(&dir, &["-t", "1", "/dev/zero", "/dev/null"], "Time limit exceeded");
}

#[test]
fn a_dead_control_process_stops_the_agents() {
    let dir = Dir::new();
    let marker = dir.path("marker");
    let mut control = Command::new(NEW)
        .args(["-N", "i", &format!("sh -c sleep${{IFS}}3;touch${{IFS}}{marker}"), "dst/never"])
        .current_dir(&dir.0).env("bbcp_CONFIGFN", "/dev/null").spawn().unwrap();
    let running = || {
        let list = Command::new("ps").args(["-axo", "ppid=,pid=,command="]).output().unwrap().stdout;
        String::from_utf8_lossy(&list).lines().filter(|line| line.contains(NEW) && !line.contains("-N i"))
            .filter(|line| line.ends_with(" SRC") || line.ends_with(" SNK"))
            .filter(|line| line.split_whitespace().next() == Some(&control.id().to_string()))
            .map(|line| line.split_whitespace().nth(1).unwrap().to_string()).collect::<Vec<_>>()
    };
    let deadline = Instant::now() + Duration::from_secs(10);
    while running().len() < 2 {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(20));
    }
    let agents = running();
    control.kill().unwrap();
    control.wait().unwrap();
    let alive = |pid: &String| Command::new("kill").args(["-0", pid]).stderr(Stdio::null()).status().unwrap().success();
    while agents.iter().any(alive) {
        assert!(Instant::now() < deadline, "agents are still running");
        std::thread::sleep(Duration::from_millis(20));
    }
    // The program it started must not carry on either.
    std::thread::sleep(Duration::from_secs(4));
    assert!(!dir.exists("marker"));
}

/// Port scanners and stray clients must not disturb a copy.
fn strangers_are_turned_away(dir: Dir) {
    let source = dir.write("src/a", &data(100_000));
    let script = dir.write("intrude", format!(
        "#!/bin/sh\n# Connect to the sink before the real source hears of it.\n\
         {NEW} SNK | while read -r code label port rest; do\n\
         [ \"$label\" = Port: ] && printf 'login ctlr wrong wsz: 1\\n' | nc -w 1 127.0.0.1 \"$port\" >/dev/null 2>&1\n\
         echo \"$code $label $port $rest\"\ndone\n"
    ).as_bytes());
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    let text = succeeds(&dir, &["-T", &script, &source, &format!("localhost:{}", dir.path("dst/a"))]);
    assert!(text.contains("Invalid login"), "protocol {}: {text:?}", dir.1);
    assert!(dir.read("dst/a") == data(100_000));
}

#[test]
fn every_mix_of_old_and_new() {
    let reference = std::env::var("BBCP_REFERENCE").ok();
    let engines: Vec<&str> = [Some(NEW), reference.as_deref()].into_iter().flatten().collect();
    if reference.is_none() {
        let _ = writeln!(std::io::stderr(), "BBCP_REFERENCE is not set; testing only the new program");
    }
    let dir = Dir::new();
    make_tree(&dir);
    dir.write("src/large", &data(12_000_000));
    let modes: &[&[&str]] = &[
        &["-X", "1"], &["-X", "1", "-z", "-s", "16"], &["-X", "1", "-c", "1", "-E", "c32c"],
        &[], &["-z"], &["-s", "1"], &["-s", "32", "-w", "4m"], &["-s", "16", "-z", "-o"], &["-e"],
        &["-E", "c32c"], &["-E", "a32"], &["-E", "c32", "-z"], &["-c", "1"], &["-c", "9", "-s", "8", "-E", "c32z"],
        &["-E", "md5="], &["-E", "%md5="], &["-E", "%a32="], &["-e", "-E", "c32c="], &["-e", "-E", "c32="],
        &["-e", "-E", "md5="], &["-e", "-E", "a32="], &["-e", "-E", "%c32c="], &["-p"], &["-@", "keep"],
        &["-B", "64k"], &["-w", "64k"], &["-b", "3", "-b", "+4"], &["-4", "-n"], &["-P", "1", "-V"],
    ];
    let mut round = 0;
    for control in &engines {
        for source in &engines {
            for sink in &engines {
                for mode in modes {
                    // The old listener drops connections when many arrive at
                    // once, which its own peers do.
                    let listener = if mode.contains(&"-z") { source } else { sink };
                    let connector = if mode.contains(&"-z") { sink } else { source };
                    if *listener != NEW && *connector != NEW && mode.iter().any(|arg| ["16", "32"].contains(arg)) {
                        continue;
                    }
                    if *control != NEW && mode.contains(&"-X") {
                        continue;
                    }
                    // On macOS the old source cannot send an empty file with -b.
                    if *source != NEW && mode.contains(&"-b") {
                        continue;
                    }
                    round += 1;
                    let target = format!("out{round}");
                    fs::create_dir(dir.0.join(&target)).unwrap();
                    let from = format!("localhost:{}", dir.path("src"));
                    let to = format!("localhost:{}", dir.path(&target));
                    let args = [&["-S", source, "-T", sink, "-r"], *mode, &[&from, &to]].concat();
                    let output = run_in(&dir.0, control, &args);
                    let text = String::from_utf8_lossy(&output.stderr);
                    assert!(output.status.success(), "{control} {args:?}: {}\n{text}", output.status);
                    assert!(!text.contains("version of bbcp"), "{text}");
                    // Using the old protocol must never go unnoticed.
                    let mixed = *control == NEW && (*source == NEW) != (*sink == NEW) && !mode.contains(&"-X");
                    assert_eq!(text.contains("not encrypted"), mixed, "{text}");
                    check_tree(&dir, &format!("{target}/src"));
                    assert!(dir.read(&format!("{target}/src/large")) == data(12_000_000), "{control} {args:?}");
                    assert!(dir.exists(&format!("{target}/src/empty")));
                    if mode.contains(&"keep") {
                        let link = fs::read_link(dir.0.join(&target).join("src/link")).unwrap();
                        assert_eq!(link, Path::new("with space/b c"));
                    }
                    fs::remove_dir_all(dir.0.join(&target)).unwrap();
                }
            }
        }
    }
}

/// Stands between the two sides. Counts what passes, keeps a copy of some of
/// it, and interferes with the connections as told.
struct Proxy {
    port: u16,
    seen: std::sync::Arc<std::sync::Mutex<Vec<u8>>>,
    connections: std::sync::Arc<AtomicUsize>,
}

#[derive(Clone, Copy)]
enum Fate {
    Pass,
    /// Close after this many bytes.
    Cut(usize),
    /// Stay open, but stop forwarding after this many bytes.
    Freeze(usize),
    /// Change a byte after this many bytes.
    Damage(usize),
}

impl Proxy {
    /// `fate` gets the number of the connection. The control connection is 0.
    fn start(port_file: PathBuf, fate: impl Fn(usize) -> Fate + Send + 'static) -> Proxy {
        use std::io::Read;
        use std::net::{Shutdown, TcpListener, TcpStream};
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let proxy = Proxy {
            port: listener.local_addr().unwrap().port(), seen: Default::default(), connections: Default::default(),
        };
        let (seen, connections) = (proxy.seen.clone(), proxy.connections.clone());
        std::thread::spawn(move || for client in listener.incoming() {
            let mut client = client.unwrap();
            let fate = fate(connections.fetch_add(1, Ordering::SeqCst));
            let port: u16 = fs::read_to_string(&port_file).unwrap().trim().parse().unwrap();
            let Ok(mut server) = TcpStream::connect(("127.0.0.1", port)) else { continue };
            let (mut back_in, mut back_out) = (server.try_clone().unwrap(), client.try_clone().unwrap());
            std::thread::spawn(move || {
                let _ = std::io::copy(&mut back_in, &mut back_out);
                let _ = back_out.shutdown(Shutdown::Both);
            });
            let seen = seen.clone();
            std::thread::spawn(move || {
                let (mut total, mut buffer) = (0, vec![0; 16384]);
                while let Ok(read @ 1..) = client.read(&mut buffer) {
                    total += read;
                    match fate {
                        Fate::Cut(limit) if total > limit => break,
                        Fate::Freeze(limit) if total > limit => loop {
                            std::thread::sleep(Duration::from_secs(60));
                        },
                        Fate::Damage(limit) if total > limit => buffer[read / 2] ^= 1,
                        _ => {}
                    }
                    let mut seen = seen.lock().unwrap();
                    if seen.len() < 4_000_000 {
                        seen.extend(&buffer[..read]);
                    }
                    drop(seen);
                    if server.write_all(&buffer[..read]).is_err() {
                        break;
                    }
                }
                let _ = server.shutdown(Shutdown::Both);
                let _ = client.shutdown(Shutdown::Both);
            });
        });
        proxy
    }
}

/// Copy `src` with the source connecting to the sink through a proxy.
fn copy_through(dir: &Dir, options: &[&str], fate: impl Fn(usize) -> Fate + Send + 'static) -> (i32, String, Proxy) {
    copy_through_with(dir, options, true, fate)
}

/// Without `early`, the sink seems to be one that takes no streams before the
/// control connection, which is then the first connection.
fn copy_through_with(
    dir: &Dir, options: &[&str], early: bool, fate: impl Fn(usize) -> Fate + Send + 'static,
) -> (i32, String, Proxy) {
    let port_file = dir.0.join("port");
    let proxy = Proxy::start(port_file.clone(), fate);
    let hide = if early { "" } else { "rest=$(echo \"$rest\" | sed 's/Early: 1 //')\n" };
    let script = dir.write("divert", format!(
        "#!/bin/sh\n{NEW} SNK | while read -r code label port rest; do\n\
         if [ \"$label\" = Port: ]; then echo \"$port\" > '{}'; port={}; {hide}fi\n\
         echo \"$code $label $port $rest\"\ndone\n", port_file.display(), proxy.port
    ).as_bytes());
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    let target = format!("localhost:{}", dir.path("dst"));
    let (code, text) = bbcp(dir, &[options, &["-T", &script, "-r", "src", &target]].concat());
    (code, text, proxy)
}

#[test]
fn nothing_readable_crosses_the_network() {
    let dir = Dir::with("2");
    dir.write("src/very-secret-name", &b"very secret contents ".repeat(50_000));
    let (code, text, proxy) = copy_through(&dir, &[], |_| Fate::Pass);
    assert_eq!(code, 0, "{text}");
    assert!(dir.read("dst/src/very-secret-name") == dir.read("src/very-secret-name"));
    let seen = proxy.seen.lock().unwrap();
    assert!(seen.len() > 1_000_000);
    for word in [&b"secret"[..], b"login", b"v2-"] {
        assert!(!seen.windows(word.len()).any(|part| part == word));
    }
}

#[test]
fn lost_streams_are_replaced() {
    let dir = Dir::with("2");
    make_tree(&dir);
    dir.write("src/large", &data(60_000_000));
    for (name, fate) in [
        ("cut", (|at| if (1..=12).contains(&at) { Fate::Cut(at * 300_000) } else { Fate::Pass }) as fn(usize) -> Fate),
        ("damaged", |at| if (1..=5).contains(&at) { Fate::Damage(at * 400_000) } else { Fate::Pass }),
        ("frozen", |at| if at == 2 { Fate::Freeze(500_000) } else { Fate::Pass }),
    ] {
        let start = Instant::now();
        let (code, text, proxy) = copy_through(&dir, &["-f"], fate);
        assert_eq!(code, 0, "{name}: {text}");
        check_tree(&dir, "dst/src");
        assert!(dir.read("dst/src/large") == dir.read("src/large"), "{name}");
        assert!(proxy.connections.load(Ordering::SeqCst) > 8, "{name}");
        assert!(start.elapsed() < Duration::from_secs(30), "{name} took {:?}", start.elapsed());
        fs::remove_dir_all(dir.0.join("dst/src")).unwrap();
    }
}

#[test]
fn losing_the_control_stream_ends_the_copy() {
    let dir = Dir::with("2");
    dir.write("src/large", &data(60_000_000));
    let (code, text, _) =
        copy_through_with(&dir, &["-x", "10m"], false, |at| if at == 0 { Fate::Cut(260) } else { Fate::Pass });
    assert_ne!(code, 0);
    assert!(text.contains("was lost"), "{text}");
    assert!(!dir.exists("dst/src/large") && !dir.exists("dst/src/large.bbcp-part"));
}

#[test]
fn many_files_with_unusual_names() {
    let dir = Dir::with("2");
    for at in 0..3000 {
        dir.write(&format!("src/{}/file {at}", at % 40), format!("contents {at}").as_bytes());
    }
    let long = "n".repeat(250);
    for name in ["new\nline", "tab\tand \u{1a}", "ünïcödé", "-dash", &long] {
        dir.write(&format!("src/odd/{name}"), name.as_bytes());
    }
    let start = Instant::now();
    let text = succeeds(&dir, &["-r", "-v", "-p", "-c", "1", "src", "dst/"]);
    assert_eq!(text.matches(" created; ").count(), 3005);
    assert!(start.elapsed() < Duration::from_secs(20));
    let same = Command::new("diff").args(["-r", "src", "dst/src"]).current_dir(&dir.0).output().unwrap();
    assert!(same.status.success(), "{}", String::from_utf8_lossy(&same.stdout));
    let time = |name: &str| fs::metadata(dir.0.join(name)).unwrap().modified().unwrap();
    assert_eq!(time("src/odd/new\nline"), time("dst/src/odd/new\nline"));
}

#[test]
fn two_sources_with_one_name() {
    let dir = Dir::with("2");
    let (one, two) = (dir.write("one/a", b"1"), dir.write("two/a", b"2"));
    fails(&dir, &[&one, &two, "dst/"], "copied twice");
}

#[test]
fn encryption_can_be_required() {
    let dir = Dir::with("2");
    let source = dir.write("src/a", b"data");
    if let Ok(reference) = std::env::var("BBCP_REFERENCE") {
        let to = format!("localhost:{}", dir.path("dst/a"));
        fails(&dir, &["-T", &reference, &source, &to], "older bbcp");
        // Here the old program connects to the new one.
        fails(&dir, &["-S", &reference, &format!("localhost:{source}"), &dir.path("dst/a")], "bbcp");
        assert!(!dir.exists("dst/a"));
    }
    fails(&dir, &["-u", "s", &source, "dst/a"], "-X 2 cannot be used with -u");
}

/// A stand-in for ssh, which also prints what a login script would.
fn login(dir: &Dir, program: &str) -> String {
    let script = dir.write("login", format!("#!/bin/sh\necho Welcome\nexec {program} \"$@\"\n").as_bytes());
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    script
}

#[test]
fn copies_go_through_ssh_if_ports_are_blocked() {
    let dir = Dir::with("2");
    dir.write("src/large", &data(9_000_000));
    (0..40).for_each(|number| {
        dir.write(&format!("src/{number}"), &data(number * 700));
    });
    ["there", "one", "two"].iter().for_each(|name| fs::create_dir(dir.0.join(name)).unwrap());
    let login = login(&dir, NEW);
    let (there, back) = (format!("localhost:{}", dir.path("there")), format!("localhost:{}", dir.path("there/src")));
    let text = succeeds(&dir, &["--path", "ssh", "-v", "-T", &login, "-A", "-r", "src", &there]);
    assert!(text.contains("through ssh"), "{text}");
    // The source listens, and then the sink does.
    succeeds(&dir, &["--path", "ssh", "-z", "-S", &login, "-A", "-r", &back, &dir.path("one")]);
    succeeds(&dir, &["--path", "ssh", "-S", &login, "-A", "-r", &back, &dir.path("two")]);
    for copy in ["there/src", "one/src", "two/src"] {
        assert!(dir.read(&format!("{copy}/large")) == data(9_000_000), "{copy}");
        assert!(dir.read(&format!("{copy}/39")) == data(39 * 700), "{copy}");
    }
}

#[test]
fn a_copy_fails_if_its_only_route_does() {
    let dir = Dir::with("2");
    dir.write("a", b"x");
    let login = login(&dir, NEW);
    // Without a firewall or an address from ssh, nobody meets anybody.
    fails(&dir, &["--path", "punch", "-T", &login, "a", &format!("localhost:{}", dir.path("b"))], "unable to connect to port");
    assert!(!dir.exists("b"));
}
