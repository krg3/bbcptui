//! The agent on the host that receives the files. It decides what to copy,
//! requests each file, and puts the results in place.

use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Write};
use crate::plat::OsStrExt;
use std::path::{Path, PathBuf};
use std::thread;
use std::time::Duration;

use crate::config::Config;
use crate::fsys::{join, os_path, Fs, Info};
use crate::msg::{describe, fail, io_fail, say, show, Fail, Res};
use crate::net::words;
use crate::recv::{recv_file, Incoming, RecvPools};
use crate::session::Session;
use crate::sys;
use crate::v2::{self, Opened};
use crate::wire::{contained, Entry};

/// Exit code when the list of files cannot be accepted.
const BAD_LIST: i32 = 22;
const KEEPALIVE: Duration = Duration::from_secs(180);

/// Where files go.
pub struct Target {
    pub fs: Fs,
    pub dir: PathBuf,
    pub dir_id: i64,
    /// The single file's new name, if the target is not a directory.
    rename: Option<Vec<u8>>,
    is_dir: bool,
    pub fifo: bool,
    /// Copy the contents of the source directory instead of the directory.
    trim: bool,
    /// A directory to remove if nothing ends up in it.
    pub created: Option<PathBuf>,
}

pub struct Pending {
    pub entry: Entry,
    pub path: PathBuf,
    /// Bytes already present from an interrupted copy.
    pub start: i64,
    pub signature: Option<PathBuf>,
}

#[derive(Default)]
pub struct Plan {
    /// Objects whose parent directory is not part of the copy.
    pub loose: Vec<Pending>,
    /// Sorted by name, so parents come before their subdirectories.
    pub dirs: BTreeMap<Vec<u8>, (Pending, Vec<Pending>)>,
    pub files: u64,
    pub links: u64,
    pub bytes: i64,
    /// Prefix of names when only the contents of a directory are wanted.
    trimmed: Option<Vec<u8>>,
}

impl Target {
    pub fn find(config: &Config) -> Res<Target> {
        let operand = config.target.as_ref().expect("checked for the sink");
        let whole = &operand.path;
        let name = if config.pipe_out { words(whole).first().copied().unwrap_or_default() } else { whole };
        let path = os_path(name);
        let fs = Fs::of(path, config.pipe_out);
        let mut info = fs.stat(path).ok();
        let mut target = Target {
            fs, dir: path.into(), dir_id: 0, rename: None, is_dir: false, fifo: false, trim: false, created: None,
        };
        if fs == Fs::Pipe {
            target.fifo = info.is_some_and(|info| info.kind == b'p');
            if target.fifo && words(whole).len() > 1 {
                return fail(libc::EINVAL, "RecvFile",
                    format_args!("Spaces disallowed in named output pipe {}", show(whole)));
            }
            target.dir = os_path(if target.fifo { name } else { whole }).into();
            return Ok(target);
        }
        if info.is_none() && config.make_target && (config.target_is_dir || config.recurse) {
            if let Err(error) = fs.make_dir(path, config.dir_create_mode) {
                return io_fail(&error, "Request", format_args!("creating target directory {}", path.display()));
            }
            info = fs.stat(path).ok();
            target.trim = !config.target_is_dir;
            target.created = Some(path.into());
        }
        if let Some(info) = info.filter(|info| info.kind == b'd') {
            target.is_dir = true;
            target.dir_id = info.fileid;
            return Ok(target);
        }
        let missing = || fail(2, "Request", format_args!("Target directory {} not found", path.display()));
        if whole.ends_with(b"/") {
            return missing();
        }
        target.rename = Some(operand.name().to_vec());
        target.dir = if operand.is_relative() {
            ".".into()
        } else {
            path.parent().unwrap_or(Path::new("/")).into()
        };
        match fs.stat(&target.dir) {
            Ok(info) if info.kind == b'd' => target.dir_id = info.fileid,
            _ => return missing(),
        }
        Ok(target)
    }

    fn place(&self, name: &[u8]) -> PathBuf {
        match &self.rename {
            _ if self.fs == Fs::Pipe => self.dir.clone(),
            Some(new_name) => join(&self.dir, new_name),
            None => join(&self.dir, name),
        }
    }
}

/// Put the final owner, mode, and times on a finished object.
pub fn set_attributes(config: &Config, fs: Fs, path: &Path, entry: &Entry, mode: u32) {
    if fs != Fs::Unix {
        return;
    }
    // Like cp and scp, report these problems without failing the copy.
    let check = |result: io::Result<()>, action: &str| if let Err(error) = result {
        say("setStat", format_args!("{} setting {action} on {}", describe(&error), path.display()));
    };
    let all = config.preserve && !config.preserve_times_only;
    if config.preserve {
        check(sys::set_times(path, (entry.atime, entry.atime_ns), (entry.mtime, entry.mtime_ns)), "time");
    }
    check(fs.set_mode(path, if all { entry.mode } else { mode }), "mode");
    if all {
        // Only root and members of the group can do this.
        #[cfg(unix)]
        if let Some(group) = sys::group_id(&entry.group) {
            let _ = std::os::unix::fs::chown(path, None, Some(group));
        }
    }
}

fn finalize(config: &Config, fs: Fs, item: &Pending) {
    set_attributes(config, fs, &item.path, &item.entry, config.mode);
    if let Some(signature) = &item.signature {
        let _ = fs::remove_file(signature);
    }
}

/// Decide whether to copy an object, given what is already at its target.
/// Returns false to leave it alone.
fn prepare(config: &Config, target: &Target, peer: &str, item: &mut Pending) -> Res<bool> {
    if target.fs == Fs::Pipe {
        return Ok(true);
    }
    let shown = item.path.display().to_string();
    if config.append && item.entry.kind == b'f' {
        let name = item.path.file_name().unwrap_or_default().as_bytes();
        let file = format!("bbcp.{peer}.{:x}.{}", target.dir_id, show(name));
        item.signature = config.checkpoint_dir.as_ref().map(|dir| dir.join(file));
    }
    let present = if item.entry.kind == b'l' {
        fs::symlink_metadata(&item.path).map(|data| Info::new(&data))
    } else {
        target.fs.stat(&item.path)
    };
    let Ok(present) = present else { return Ok(true) };
    if present.kind == b'd' {
        return fail(BAD_LIST, "Xfr_Done", format_args!("{shown} is a directory."));
    }
    if config.append && item.entry.kind == b'f' {
        return resume(config, target.fs, item, present.size);
    }
    if config.force {
        return Ok(true);
    }
    if config.omit_existing {
        if config.verbose {
            say("Xfr_Done", format_args!("Skipping {shown} already exists."));
        }
        return Ok(false);
    }
    fail(BAD_LIST, "Xfr_Done", format_args!("File {shown} already exists."))
}

/// Work out where an interrupted copy can continue, using the description of
/// the source that was saved when it started.
fn resume(config: &Config, fs: Fs, item: &mut Pending, present: i64) -> Res<bool> {
    let shown = item.path.display().to_string();
    let saved = item.signature.as_ref().and_then(|signature| fs::read(signature).ok());
    let reason = match saved {
        // -f replaces a file that no earlier try of this copy left a record
        // of, also if it has the same size.
        None if config.force => return Ok(true),
        None if present == item.entry.size => {
            say("Xfr_Done", format_args!("File {shown} appears to have already been copied; copy skipped."));
            finalize(config, fs, item);
            return Ok(false);
        }
        None => "changed since the copy completed",
        Some(line) => {
            let old = Entry::decode(&line, "restart file")?;
            let same = |old: &Entry, new: &Entry| {
                (old.fileid, old.size, old.mtime, &old.name) == (new.fileid, new.size, new.mtime, &new.name)
            };
            if same(&old, &item.entry) && present == item.entry.size {
                say("Xfr_Fixup", format_args!("File {shown} copy appears to have completed; finalizing copy now."));
                finalize(config, fs, item);
                return Ok(false);
            }
            if same(&old, &item.entry) && present < item.entry.size {
                if config.verbose {
                    say("Xfr_Fixup", format_args!("Will try to complete copying {shown}"));
                }
                item.start = present;
                return Ok(true);
            }
            "or its source changed after the previous copy ended"
        }
    };
    if !config.force {
        return fail(BAD_LIST, "Xfr_Done", format_args!("File {shown} {reason}; append not possible."));
    }
    say("Xfr_Done", format_args!("File {shown} {reason}; copy restarting."));
    Ok(true)
}

impl Plan {
    /// Add one object from the source's list, unless it is to be skipped.
    pub fn add(&mut self, config: &Config, target: &mut Target, peer: &str, entry: Entry) -> Res<()> {
        // A name must not lead outside the target directory.
        let name = contained(&entry.name);
        let inner = self.trimmed.as_ref().and_then(|prefix| name.strip_prefix(prefix.as_slice())).unwrap_or(&name);
        let mut item = Pending { path: target.place(inner), entry, start: 0, signature: None };
        if item.entry.kind == b'd' {
            if std::mem::take(&mut target.trim) {
                let mut prefix = name;
                prefix.push(b'/');
                self.trimmed = Some(prefix);
            } else {
                self.dirs.insert(name, (item, Vec::new()));
            }
            return Ok(());
        }
        target.trim = false;
        if !matches!(item.entry.kind, b'f' | b'l' | b'p') || !prepare(config, target, peer, &mut item)? {
            return Ok(());
        }
        if item.entry.kind == b'l' {
            self.links += 1;
        } else {
            self.files += 1;
            self.bytes = self.bytes.saturating_add(item.entry.size - item.start);
        }
        let parent = name.iter().rposition(|&c| c == b'/').and_then(|slash| self.dirs.get_mut(&name[..slash]));
        match parent {
            Some((_, children)) => children.push(item),
            None => self.loose.push(item),
        }
        Ok(())
    }

    pub fn is_empty(&self) -> bool {
        self.files + self.links == 0 && self.dirs.is_empty()
    }

    /// Check that the target can hold everything that was planned.
    pub fn check(&self, config: &Config, target: &Target, peer: &str) -> Res<()> {
        let needs_dir = self.files > 1 || self.links > 1 || config.target_is_dir || !self.dirs.is_empty();
        if needs_dir && !target.is_dir && target.fs != Fs::Pipe {
            let path = show(&config.target.as_ref().expect("checked for the sink").path);
            if target.place(b"").exists() {
                return fail(20, "Request", format_args!("Target {path} is not a directory."));
            }
            return fail(2, "Request", format_args!("Target directory {path} not found."));
        }
        if !config.skip_space_check && !target.fs.has_room(&target.dir, self.bytes, self.files) {
            return fail(28, "Sink", format_args!("Insufficient space to copy all the files from {peer}"));
        }
        Ok(())
    }

    /// Finish the directories. Adding to one changes its times and needs write
    /// permission, so this runs last and starts with the deepest.
    pub fn finish_dirs(&self, config: &Config, fs: Fs) {
        if config.preserve || config.dir_mode != config.dir_create_mode {
            for (dir, _) in self.dirs.values().rev() {
                set_attributes(config, fs, &dir.path, &dir.entry, config.dir_mode);
            }
        }
    }
}

pub fn make_dir(config: &Config, fs: Fs, path: &Path) -> Res<()> {
    match fs.make_dir(path, config.dir_create_mode) {
        Err(error) if !path.is_dir() => {
            io_fail(&error, "Create_Path", format_args!("creating path {}", path.display()))
        }
        _ => Ok(()),
    }
}

pub fn make_link(config: &Config, item: &Pending) -> Res<()> {
    let contents = os_path(item.entry.link.as_deref().unwrap_or_default());
    if config.force {
        let _ = fs::remove_file(&item.path);
    }
    // Windows lets only some accounts make links, and they point at files.
    #[cfg(windows)]
    let made = std::os::windows::fs::symlink_file(contents, &item.path);
    #[cfg(unix)]
    let made = std::os::unix::fs::symlink(contents, &item.path);
    made.or_else(|error| io_fail(&error, "Create_Link", format_args!("creating link {}", item.path.display())))
}

/// Tell the control process what was copied.
pub fn report_totals(plan: &Plan) {
    println!("200 End: {} {}", plan.files, plan.bytes);
    let _ = io::stdout().flush();
}

fn read_list(config: &Config, session: &mut Session, target: &mut Target) -> Res<Plan> {
    session.control.send(b"flist\n")?;
    let mut plan = Plan::default();
    loop {
        let Some(line) = session.control.line()? else {
            return fail(BAD_LIST, "Request_flist",
                format_args!("Premature end of file list from {}", session.control.peer));
        };
        match line.as_slice() {
            b"eol" => return Ok(plan),
            b"" => {}
            _ => {
                let entry = Entry::decode(&line, &session.control.peer)?;
                plan.add(config, target, &session.control.peer, entry)?;
            }
        }
    }
}

fn copy(config: &Config, session: &mut Session, pools: &RecvPools, target: &Target, item: &Pending) -> Res<()> {
    let entry = &item.entry;
    if entry.kind == b'l' {
        return make_link(config, item);
    }
    if !config.skip_space_check && !target.fs.has_room(&target.dir, entry.size.saturating_sub(item.start), 1) {
        return fail(28, "Request_get", format_args!("Insufficient space to create file {}", item.path.display()));
    }
    if let Some(signature) = &item.signature {
        let written = fs::write(signature, entry.encode()?);
        written.or_else(|error| io_fail(&error, "WriteSigFile", format_args!("creating restart file {}", signature.display())))?;
    }
    let mut request = format!("get 0 {} ", entry.seq).into_bytes();
    request.extend(entry.wire_name());
    request.extend(format!(" {}\n", item.start).into_bytes());
    session.control.send(&request)?;
    let reply = session.control.line()?.unwrap_or_default();
    if words(&reply).get(1).copied() != Some(b"getok") {
        return fail(1, "Request_get", format_args!(
            "get from {} failed to create {}", session.control.peer, item.path.display()
        ));
    }
    let incoming = Incoming {
        path: &item.path, fs: target.fs, fifo: target.fifo, start: item.start, size: entry.size,
    };
    let result = recv_file(config, session, pools, &incoming);
    if result.is_ok() {
        finalize(config, target.fs, item);
    }
    result
}

fn receive(config: &Config, session: &mut Session, target: &mut Target) -> Res<()> {
    let plan = read_list(config, session, target)?;
    if plan.is_empty() {
        report_totals(&plan);
        return Ok(());
    }
    plan.check(config, target, &session.control.peer)?;
    let pools = RecvPools::new(session);
    for item in &plan.loose {
        copy(config, session, &pools, target, item)?;
    }
    for (dir, children) in plan.dirs.values() {
        make_dir(config, target.fs, &dir.path)?;
        for item in children {
            copy(config, session, &pools, target, item)?;
        }
    }
    plan.finish_dirs(config, target.fs);
    report_totals(&plan);
    Ok(())
}

pub fn run(config: &Config) -> Res<()> {
    let mut session = match v2::open(config)? {
        Opened::V2(channel) => return v2::sink::run(config, *channel),
        Opened::V1(session) => *session,
    };
    // Some firewalls drop the control stream if it is idle during a long file.
    let sender = session.control.sender.clone();
    thread::spawn(move || loop {
        thread::sleep(KEEPALIVE);
        if sender.send(b"\n").is_err() {
            return;
        }
    });
    let result = Target::find(config).and_then(|mut target| {
        let result = receive(config, &mut session, &mut target);
        if let (Err(_), Some(created)) = (&result, &target.created) {
            // This only succeeds if the directory is still empty.
            let _ = fs::remove_dir(created);
        }
        result
    });
    let code = result.err().map_or(0, |Fail(code)| code);
    // After a failure the source may already be gone, which is not news.
    let _ = session.control.sender.send(format!("exit {code}\n").as_bytes());
    session.finish();
    result
}
