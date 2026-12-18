//! The agent on the host that has the files. It lists them and then serves
//! the sink's requests.

use std::collections::{BTreeSet, HashMap};
use std::fs;
use crate::plat::OsStrExt;
use std::path::{Path, PathBuf};
use std::thread;
use std::time::{Duration, Instant};

use crate::config::{Config, Operand, Symlinks};
use crate::debug;
use crate::fsys::{os_path, Fs, Info};
use crate::link::PEER_GONE;
use crate::msg::{describe, fail, io_fail, say, show, Fail, Res};
use crate::net::words;
use crate::send::{send_file, Outgoing, SendPools};
use crate::session::Session;
use crate::sys;
use crate::v2::{self, Opened};
use crate::wire::{contained, Entry};

pub struct Item {
    pub entry: Entry,
    /// Where the file is, or the command line of a program.
    pub path: Vec<u8>,
    pub fs: Fs,
}

fn entry(seq: usize, info: Info, name: Vec<u8>, link: Option<Vec<u8>>) -> Entry {
    Entry {
        seq: seq as i32, kind: info.kind, fileid: info.fileid, mode: info.mode, size: info.size,
        atime: info.atime, mtime: info.mtime, atime_ns: info.atime_ns, mtime_ns: info.mtime_ns,
        group: info.group, name, link,
    }
}

fn first_word(command: &[u8]) -> &[u8] {
    words(command).first().copied().unwrap_or_default()
}

fn plural(count: usize, one: &str, many: &str) -> String {
    format!("{count} {}", if count == 1 { one } else { many })
}

/// Check one operand. The error has been reported.
fn find_operand(config: &Config, seq: usize, operand: &Operand) -> Res<Item> {
    let mut path = match &config.base {
        Some(base) if operand.is_relative() => [base.as_slice(), &operand.path].concat(),
        _ => operand.path.clone(),
    };
    let mut name = operand.name().to_vec();
    let stat_path = if config.pipe_in { first_word(&path).to_vec() } else { path.clone() };
    let fs = Fs::of(os_path(&stat_path), config.pipe_in);
    let info = match fs.stat(os_path(&stat_path)) {
        Ok(info) => info,
        Err(error) => return io_fail(&error, "Stat", format_args!("processing {}", show(&path))),
    };
    if config.pipe_in {
        name = first_word(&name).to_vec();
    }
    match info.kind {
        b'd' if !config.recurse => return fail(2, "Source", format_args!("{} is a directory.", show(&path))),
        b'd' => {
            // "dir/" names the same directory as "dir".
            while path.len() > 1 && path.last() == Some(&b'/') {
                path.pop();
            }
            name = Operand::parse(&operand.path).path;
            while name.len() > 1 && name.last() == Some(&b'/') {
                name.pop();
            }
            if !operand.is_relative() {
                name = name.rsplit(|&c| c == b'/').next().unwrap_or_default().to_vec();
            }
        }
        b'p' if !config.pipe_in => {
            return fail(2, "Source", format_args!("{} is a named pipe; use -N i to copy from it.", show(&path)));
        }
        b'f' | b'p' => {}
        _ => return fail(2, "Source", format_args!("{} is not a regular file.", show(&path))),
    }
    name = contained(&name);
    if name.is_empty() {
        name.push(b'.');
    }
    Ok(Item { entry: entry(seq, info, name, None), path, fs })
}

/// With -d, list the directories between the base and each file.
pub fn parent_dirs(config: &Config) -> Vec<Item> {
    let Some(base) = &config.base else { return Vec::new() };
    let mut dirs = BTreeSet::new();
    for operand in config.sources.iter().filter(|operand| operand.is_relative()) {
        for (slash, _) in operand.path.iter().enumerate().filter(|(_, &c)| c == b'/') {
            dirs.insert(&operand.path[..slash]);
        }
    }
    dirs.into_iter().filter_map(|dir| {
        let name = contained(dir);
        let path = [base.as_slice(), dir].concat();
        // A missing directory is reported for the file that needs it.
        let info = Fs::Unix.stat(os_path(&path)).ok()?;
        (name != b"." && !name.is_empty())
            .then(|| Item { entry: entry(0, info, name, None), path, fs: Fs::Unix })
    }).collect()
}

struct Directory {
    item: usize,
    /// Index of the directory this one was found in.
    parent: Option<usize>,
    identity: i64,
}

#[derive(Default)]
struct Tally {
    files: usize,
    links: usize,
    dirs: usize,
    empty: usize,
}

/// Add everything below the listed directories.
fn index(config: &Config, mut items: Vec<Item>) -> Res<Vec<Item>> {
    let talk = config.verbose || config.progress > 0;
    if talk {
        say("Dirlist", "Indexing files to be copied...");
    }
    let mut tally = Tally::default();
    let mut dirs: Vec<Directory> = items.iter().enumerate()
        .filter(|(_, item)| item.entry.kind == b'd')
        .map(|(at, item)| Directory { item: at, parent: None, identity: item.entry.fileid })
        .collect();
    tally.files = items.len() - dirs.len();
    let mut empty = BTreeSet::new();
    let interval = Duration::from_secs(config.progress.max(1));
    let mut report = Instant::now() + interval;
    let mut next = 0;
    while next < dirs.len() {
        tally.dirs += 1;
        if !list_directory(config, &mut items, &mut dirs, next, &mut tally)? {
            tally.empty += 1;
            empty.insert(dirs[next].item);
        }
        next += 1;
        if config.progress > 0 && Instant::now() >= report {
            say("Dirlist", format_args!(
                "Found {} and {} in {} ({} empty) so far...", plural(tally.files, "file", "files"),
                plural(tally.links, "link", "links"), plural(tally.dirs, "directory", "directories"), tally.empty
            ));
            report = Instant::now() + interval;
        }
    }
    if talk {
        let empties = plural(tally.empty, "empty directory", "empty directories");
        let suffix = match tally.empty {
            0 => String::new(),
            _ if config.omit_empty_dirs => format!(" with {empties} skipped"),
            _ => format!(" plus {empties}"),
        };
        say("Source", format_args!(
            "Copying {} and {} in {}{suffix}.", plural(tally.files, "file", "files"),
            plural(tally.links, "link", "links"),
            plural(tally.dirs - tally.empty, "directory", "directories")
        ));
    }
    if config.omit_empty_dirs {
        let mut at = 0;
        items.retain(|_| {
            at += 1;
            !empty.contains(&(at - 1))
        });
    }
    Ok(items)
}

/// Add the entries of one directory. Returns false if there are none.
fn list_directory(
    config: &Config, items: &mut Vec<Item>, dirs: &mut Vec<Directory>, current: usize, tally: &mut Tally,
) -> Res<bool> {
    let dir: PathBuf = os_path(&items[dirs[current].item].path).into();
    let dir_name = items[dirs[current].item].entry.name.clone();
    let skip = |why: &str, what: &str, path: &Path| {
        if config.verbose {
            say("Source", format_args!("Skipping {why} {what} {}", path.display()));
        }
    };
    let entries = match fs::read_dir(&dir) {
        Ok(entries) => entries,
        Err(error) => {
            // bbcp leaves such a directory out without saying so.
            say("Source", format_args!("Skipping contents of {}: {}", dir.display(), describe(&error)));
            return Ok(true);
        }
    };
    let before = items.len();
    for found in entries {
        let found = match found {
            Ok(found) => found,
            Err(error) => return io_fail(&error, "Source", format_args!("reading directory {}", dir.display())),
        };
        let path = found.path();
        // The file may have been removed since it was listed.
        let Ok(mut data) = fs::symlink_metadata(&path) else { continue };
        let is_link = data.file_type().is_symlink();
        let mut link = None;
        if is_link {
            match config.symlinks {
                Symlinks::Ignore => continue,
                Symlinks::Follow => match fs::metadata(&path) {
                    Ok(target) => data = target,
                    Err(_) => {
                        skip("unfollowable", "symlink", &path);
                        continue;
                    }
                },
                Symlinks::Keep => match fs::read_link(&path) {
                    Ok(target) => link = Some(target.into_os_string().as_bytes().to_vec()),
                    Err(_) => continue,
                },
            }
        }
        let info = Info::new(&data);
        match info.kind {
            b'f' if config.readable_only && !sys::can_access(&path, false) => {
                skip("unreadable", "file", &path);
                continue;
            }
            b'd' if config.readable_only && !sys::can_access(&path, true) => {
                skip("unsearchable", "directory", &path);
                continue;
            }
            b'f' => tally.files += 1,
            b'l' => tally.links += 1,
            b'd' => {
                let mut above = is_link.then_some(current);
                while let Some(at) = above {
                    // Windows gives no file numbers, so it cannot tell loops apart.
                    if info.fileid != 0 && dirs[at].identity == info.fileid {
                        return fail(2, "Extend", format_args!("symlink loop detected indexing {}", path.display()));
                    }
                    above = dirs[at].parent;
                }
                dirs.push(Directory { item: items.len(), parent: Some(current), identity: info.fileid });
            }
            _ => continue,
        }
        let name = [&dir_name, b"/".as_slice(), found.file_name().as_bytes()].concat();
        items.push(Item {
            entry: entry(items.len(), info, name, link),
            path: path.into_os_string().as_bytes().to_vec(),
            fs: Fs::Unix,
        });
    }
    Ok(items.len() > before)
}

pub fn run(config: &Config) -> Res<()> {
    // Report every missing file, but connect before giving up. Otherwise the
    // sink would wait for a connection that never comes.
    let mut problem = None;
    if let Some(file) = config.realtime.as_ref().and_then(|realtime| realtime.lock_file.as_ref()) {
        if let Err(error) = fs::File::open(file) {
            problem = io_fail::<()>(&error, "Config", format_args!("opening lock file {}", file.display())).err();
        }
    }
    let mut items = Vec::new();
    for (seq, operand) in config.sources.iter().enumerate() {
        match find_operand(config, seq, operand) {
            Ok(item) => items.push(item),
            Err(failure) => problem = Some(failure),
        }
    }
    let (opened, items) = thread::scope(|scope| {
        // Listing a large tree can take longer than the sink is willing to wait.
        let indexing = scope.spawn(|| match problem {
            Some(failure) => Err(failure),
            None if config.recurse => index(config, items).or_else(|_| {
                fail(2, "Source", "Recursive file indexing failed!")
            }),
            None => Ok(items),
        });
        let opened = v2::open(config);
        (opened, indexing.join().unwrap())
    });
    let mut session = match opened? {
        Opened::V2(channel) => return v2::source::run(config, *channel, items),
        Opened::V1(session) => *session,
    };
    let result = serve(config, &mut session, items);
    session.finish();
    result
}

fn serve(config: &Config, session: &mut Session, items: Res<Vec<Item>>) -> Res<()> {
    let items = match items {
        Ok(items) => items,
        Err(failure) => {
            // An empty list tells the sink that there is nothing to do.
            while let Some(line) = session.control.line()? {
                if line == b"flist" {
                    session.control.send(b"eol\n")?;
                }
                if line.starts_with(b"exit") {
                    break;
                }
            }
            return Err(failure);
        }
    };
    let pools = SendPools::new(session);
    let mut list = Vec::new();
    for item in parent_dirs(config).iter().chain(&items) {
        list.extend(item.entry.encode()?);
    }
    list.extend(b"eol\n");
    let items: HashMap<i32, Item> = items.into_iter().map(|item| (item.entry.seq, item)).collect();

    while let Some(line) = session.control.line()? {
        let fields = words(&line);
        match fields[..] {
            // The sink sends blank lines to keep idle connections open.
            [] => {}
            [b"flist"] => session.control.send(&list)?,
            [b"exit", code] => {
                return match std::str::from_utf8(code).ok().and_then(|code| code.parse().ok()) {
                    Some(0) => Ok(()),
                    Some(code) => Err(Fail(code)),
                    None => Err(Fail(22)),
                };
            }
            [b"get", _, seq, name, ref offset @ ..] => {
                let seq = std::str::from_utf8(seq).ok().and_then(|seq| seq.parse::<i32>().ok());
                let Some(item) = seq.and_then(|seq| items.get(&seq)).filter(|item| item.entry.wire_name() == name) else {
                    return fail(2, "Process_get", format_args!("file {} not found.", show(name)));
                };
                let start = match offset.first() {
                    None => Some(0),
                    Some(text) => std::str::from_utf8(text).ok().and_then(|text| text.parse::<i64>().ok()),
                };
                let Some(start) = start.filter(|start| (0..=item.entry.size.max(0)).contains(start)) else {
                    return fail(29, "Process_get", format_args!("Invalid offset for {}", show(&item.path)));
                };
                session.control.send(b"204 getok\n")?;
                debug!("sending {} from {start}", show(&item.path));
                let outgoing = Outgoing { path: &item.path, fs: item.fs, kind: item.entry.kind, start };
                match send_file(config, session, &pools, &outgoing) {
                    Ok(()) => {}
                    Err(Fail(PEER_GONE)) => {
                        // The sink stopped first and knows why.
                        return Err(Fail(session.control.exit_code().filter(|&code| code != 0).unwrap_or(PEER_GONE)));
                    }
                    Err(failure) => return Err(failure),
                }
            }
            _ => return fail(1, "Process", format_args!("Invalid command, '{}'.", show(&line))),
        }
    }
    fail(PEER_GONE, "Source", format_args!("Unexpected end of control stream from {}", session.control.peer))
}
