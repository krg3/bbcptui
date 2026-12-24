//! The sink side of protocol 2.
//!
//! One thread per link receives blocks and writes them where they belong, in
//! any order. A file gets its final name once all of it has arrived.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::net::Shutdown;
use crate::plat::{self, OsStrExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

use crate::checksum::{hex, Kind, Sum};
use crate::config::Config;
use crate::debug;
use crate::fsys::Fs;
use crate::link::PEER_GONE;
use crate::msg::{self, fail, io_fail, say, show, Fail, Res};
use crate::recv::{open as open_output, report_progress, sync, Counts, Incoming, Output};
use crate::sink::{make_dir, make_link, report_totals, set_attributes, Pending, Plan, Target};
use crate::sys;
use crate::wire::Entry;

use super::extents::Extents;
use super::proto::{self, BlockHeader, Message};
use super::secure::{Reader, Writer};
use super::source::{hash_file, linger};
use super::{Channel, Link, Opener, SILENCE_LIMIT};

const ACK_INTERVAL: Duration = Duration::from_millis(10);
const SAVE_INTERVAL: Duration = Duration::from_secs(2);
/// How often an ordered output reports how far it got.
const FLUSH_REPORT: u64 = 8 << 20;
const PART_SUFFIX: &str = ".bbcp-part";
const LONGEST_FILE_NAME: usize = 255;

/// The state of one file while its blocks arrive.
struct Progress {
    output: Destination,
    extents: Extents,
    /// Unknown until the end if the source is a program.
    size: Option<u64>,
    /// Threads writing to the file right now.
    writers: usize,
    started: Option<Instant>,
    received: u64,
    reported: u64,
    done: bool,
}

enum Destination {
    /// Not opened yet.
    Waiting,
    File(Arc<File>),
    Discard,
    /// A program or named pipe, with the blocks that are ahead of their turn.
    Ordered { output: Option<Output>, next: u64, held: BTreeMap<u64, Vec<u8>> },
}

struct Slot {
    item: Pending,
    /// Where the data is written until the file is complete.
    part: PathBuf,
    /// Remembers what arrived, for `-a`.
    record: Option<PathBuf>,
    progress: Mutex<Progress>,
}

#[derive(Default)]
struct Acks {
    /// Blocks written per link, and whether the source has not been told.
    counts: HashMap<u32, (u64, bool)>,
}

struct Sink {
    config: Config,
    fs: Fs,
    control: Mutex<Writer>,
    slots: OnceLock<HashMap<u32, Slot>>,
    /// Files that have been started and are not complete.
    open: Mutex<HashSet<u32>>,
    acks: Mutex<Acks>,
    counts: Arc<Counts>,
    /// Files, and checksums from the source, that are still to come.
    left: AtomicUsize,
    outcome: Mutex<Option<Res<()>>>,
    ended: Condvar,
    started: Instant,
    heard: AtomicU64,
}

/// For cleaning up when the control process disappears.
static CURRENT: OnceLock<Arc<Sink>> = OnceLock::new();

pub fn abandon() {
    if let Some(sink) = CURRENT.get() {
        sink.clean_up();
    }
}

fn lost(error: &io::Error) -> Fail {
    debug!("control connection: {error}");
    Fail(PEER_GONE)
}

/// What the control thread passes to the thread that plans the copy.
type Listing = Res<Option<Vec<Entry>>>;

pub fn run(config: &Config, channel: Channel) -> Res<()> {
    let mut target = match Target::find(config) {
        Ok(target) => target,
        Err(failure) => return refuse(channel, failure),
    };
    let Channel { writer, reader, joined, opener, .. } = channel;
    let peer = reader.stream().peer_addr().map_or_else(|_| "peer".into(), |peer| peer.ip().to_canonical().to_string());
    let sink = Arc::new(Sink {
        config: config.clone(),
        fs: target.fs,
        control: Mutex::new(writer),
        slots: OnceLock::new(),
        open: Mutex::default(),
        acks: Mutex::default(),
        counts: Arc::default(),
        left: AtomicUsize::new(0),
        outcome: Mutex::new(None),
        ended: Condvar::new(),
        started: Instant::now(),
        heard: AtomicU64::new(0),
    });
    let _ = CURRENT.set(sink.clone());

    // None of these threads is waited for. The agent exits when `run` returns.
    let (list, listing) = channel_pair();
    let listener = sink.clone();
    thread::spawn(move || listener.listen(reader, opener.as_ref(), &list));
    let receiver = sink.clone();
    thread::spawn(move || {
        for link in joined {
            let sink = receiver.clone();
            thread::spawn(move || sink.receive(link));
        }
    });

    let result = (|| {
        let mut plan = Plan::default();
        while let Some(entries) = listing.recv().unwrap_or(Err(Fail(PEER_GONE)))? {
            for entry in entries {
                plan.add(config, &mut target, &peer, entry)?;
            }
        }
        sink.copy(&target, &mut plan, &peer)?;
        report_totals(&plan);
        Ok(())
    })();
    if result.is_err() {
        // Stop writing before removing what is incomplete.
        sink.end(result);
        sink.clean_up();
        if let Some(created) = &target.created {
            // This only succeeds if the directory is still empty.
            let _ = fs::remove_dir(created);
        }
    }
    let code = result.err().map_or(0, |Fail(code)| code);
    let mut control = sink.control.lock().unwrap();
    let _ = proto::send(&mut control, &[Message::Finish { code }]);
    linger(&control);
    result
}

fn channel_pair() -> (Sender<Listing>, std::sync::mpsc::Receiver<Listing>) {
    channel()
}

fn refuse(mut channel: Channel, failure: Fail) -> Res<()> {
    let _ = proto::send(&mut channel.writer, &[Message::Finish { code: failure.0 }]);
    linger(&channel.writer);
    Err(failure)
}

/// The name of a file until it is complete.
fn part_path(path: &Path) -> PathBuf {
    let name = path.file_name().unwrap_or_default().as_bytes();
    if name.len() + PART_SUFFIX.len() <= LONGEST_FILE_NAME {
        let mut part = path.as_os_str().to_owned();
        part.push(PART_SUFFIX);
        return part.into();
    }
    path.with_file_name(format!("{}{PART_SUFFIX}", hex(&Kind::Md5.of(name))))
}

/// Describes the source file, so that only the same file is resumed.
fn identity(entry: &Entry) -> String {
    format!("bbcp2 {} {} {} {}", entry.fileid, entry.size, entry.mtime, entry.mtime_ns)
}

fn load_record(record: &Path, part: &Path, entry: &Entry) -> Option<Extents> {
    let text = fs::read_to_string(record).ok()?;
    let mut lines = text.lines();
    if lines.next()? != identity(entry) {
        return None;
    }
    let mut extents = Extents::default();
    for line in lines {
        let (start, end) = line.split_once(' ')?;
        extents.insert(start.parse().ok()?, end.parse().ok()?);
    }
    let end = extents.iter().last().map_or(0, |(_, end)| end);
    (fs::metadata(part).ok()?.len() >= end && end <= entry.size as u64).then_some(extents)
}

impl Sink {
    fn end(&self, result: Res<()>) {
        let mut outcome = self.outcome.lock().unwrap();
        if outcome.is_none() {
            *outcome = Some(result);
            self.ended.notify_all();
        }
    }

    fn stopped(&self) -> bool {
        self.outcome.lock().unwrap().is_some()
    }

    fn send(&self, messages: &[Message]) {
        if let Err(error) = proto::send(&mut self.control.lock().unwrap(), messages) {
            self.end(Err(lost(&error)));
        }
    }

    fn slot(&self, seq: u32) -> Option<&Slot> {
        self.slots.get()?.get(&seq)
    }

    fn now(&self) -> u64 {
        self.started.elapsed().as_micros() as u64
    }

    /// Handle messages from the source.
    fn listen(&self, mut reader: Reader, opener: Option<&Opener>, list: &Sender<Listing>) {
        let stop = |failure: Fail| {
            self.end(Err(failure));
            let _ = list.send(Err(failure));
        };
        loop {
            let message = match Message::read(&mut reader) {
                Ok(message) => message,
                Err(error) => return stop(lost(&error)),
            };
            self.heard.store(self.now(), Ordering::Relaxed);
            let result = match message {
                Message::Entries(entries) => {
                    let _ = list.send(Ok(Some(entries)));
                    Ok(())
                }
                Message::EntriesEnd { code: 0 } => {
                    let _ = list.send(Ok(None));
                    Ok(())
                }
                Message::EntriesEnd { code } | Message::Finish { code } => return stop(Fail(code)),
                Message::Ping(value) => {
                    self.send(&[Message::Pong(value)]);
                    Ok(())
                }
                Message::OpenLinks(count) => {
                    if let Some(opener) = opener {
                        opener.open(count.min(crate::config::MAX_STREAMS as u32));
                    }
                    Ok(())
                }
                Message::InputEnd { size } => self.input_ended(size),
                Message::FileSum { seq, sum } => self.report_sum(seq, &sum),
                other => fail(1, "Sink", format_args!("Unexpected message {other:?}")),
            };
            if let Err(failure) = result {
                return stop(failure);
            }
        }
    }

    /// Prepare one file. Returns the parts that the source has to send.
    fn prepare(&self, target: &Target, item: Pending) -> Res<(Slot, Vec<(u64, u64)>)> {
        let mut progress = Progress {
            output: Destination::Waiting, extents: Extents::default(),
            size: (!self.config.pipe_in).then_some(item.entry.size as u64),
            writers: 0, started: None, received: 0, reported: 0, done: false,
        };
        let (mut part, mut record) = (item.path.clone(), None);
        match target.fs {
            Fs::Null => progress.output = Destination::Discard,
            Fs::Pipe => {
                let incoming = Incoming { path: &item.path, fs: Fs::Pipe, fifo: target.fifo, start: 0, size: 0 };
                let output = open_output(&self.config, &incoming, &item.path)?;
                progress.output = Destination::Ordered { output: Some(output), next: 0, held: BTreeMap::new() };
            }
            // -K keeps the existing file, along with its owner and hard links.
            Fs::Unix if self.config.force && self.config.truncate_only && item.path.exists() => {}
            Fs::Unix => {
                part = part_path(&item.path);
                if self.config.append {
                    let name = hex(&Kind::Md5.of(item.path.file_name().unwrap_or_default().as_bytes()));
                    record = self.config.checkpoint_dir.as_ref()
                        .map(|dir| dir.join(format!("bbcp2.{:x}.{name}", target.dir_id)));
                    let saved = record.as_ref().and_then(|record| load_record(record, &part, &item.entry));
                    if let Some(extents) = saved {
                        progress.extents = extents;
                    } else if item.start > 0 && fs::rename(&item.path, &part).is_ok() {
                        // Protocol 1 left the beginning of the file.
                        progress.extents.insert(0, item.start as u64);
                    }
                    if self.config.verbose && progress.extents.total() > 0 {
                        say("Sink", format_args!("Will try to complete copying {}", item.path.display()));
                    }
                }
                if progress.extents.total() == 0 {
                    let _ = fs::remove_file(&part);
                }
            }
        }
        let wanted = progress.extents.missing(progress.size.unwrap_or(u64::MAX));
        Ok((Slot { item, part, record, progress: Mutex::new(progress) }, wanted))
    }

    fn copy(self: &Arc<Self>, target: &Target, plan: &mut Plan, peer: &str) -> Res<()> {
        let config = &self.config;
        plan.check(config, target, peer)?;
        for (dir, _) in plan.dirs.values() {
            make_dir(config, target.fs, &dir.path)?;
        }
        let mut links = Vec::new();
        let (mut slots, mut paths, mut wants) = (HashMap::new(), HashSet::new(), Vec::new());
        let loose = std::mem::take(&mut plan.loose);
        let nested = plan.dirs.values_mut().flat_map(|(_, children)| std::mem::take(children));
        for item in loose.into_iter().chain(nested) {
            if item.entry.kind == b'l' {
                links.push(item);
                continue;
            }
            if target.fs == Fs::Unix && !paths.insert(item.path.clone()) {
                return fail(17, "Sink", format_args!("{} would be copied twice.", item.path.display()));
            }
            let seq = item.entry.seq as u32;
            let (slot, extents) = self.prepare(target, item)?;
            wants.push(Message::Want { seq, extents });
            slots.insert(seq, slot);
        }
        let sums = if config.checks.as_ref().is_some_and(|checks| checks.send()) { slots.len() } else { 0 };
        self.left.store(slots.len() + sums, Ordering::SeqCst);
        // A failure on the way is kept in `outcome`, so nothing is missed.
        let _ = self.slots.set(slots);
        let slots = self.slots.get().expect("just set");

        let (_finished, done) = channel();
        if config.progress > 0 {
            // A copy that continues counts what arrived before.
            let (expected, already) = slots.values().fold((0i64, 0u64), |(expected, already), slot| {
                let size = slot.item.entry.size.max(0);
                let arrived = slot.progress.lock().unwrap().extents.total().min(size as u64);
                (expected.saturating_add(size), already + arrived)
            });
            let (config, counts) = (config.clone(), self.counts.clone());
            thread::spawn(move || report_progress(&config, expected, already, &counts, &done));
        }
        let housekeeper = self.clone();
        thread::spawn(move || housekeeper.keep_house());

        for batch in wants.chunks(1000) {
            self.send(batch);
        }
        for slot in slots.values() {
            // Empty files, and files that had already arrived completely.
            let mut progress = slot.progress.lock().unwrap();
            if progress.is_complete() && !progress.done {
                self.start_file(slot, &mut progress)?;
                progress.done = true;
                let output = std::mem::replace(&mut progress.output, Destination::Waiting);
                self.finish_file(slot, output, &progress)?;
            }
        }

        let mut outcome = self.outcome.lock().unwrap();
        while self.left.load(Ordering::SeqCst) > 0 && outcome.is_none() {
            outcome = self.ended.wait_timeout(outcome, Duration::from_millis(200)).unwrap().0;
        }
        if let Some(Err(failure)) = *outcome {
            return Err(failure);
        }
        drop(outcome);
        // Links come last, so that no file can be written through one.
        for link in &links {
            make_link(config, link)?;
        }
        plan.finish_dirs(config, target.fs);
        Ok(())
    }

    fn one_less(&self) {
        if self.left.fetch_sub(1, Ordering::SeqCst) == 1 {
            let _outcome = self.outcome.lock().unwrap();
            self.ended.notify_all();
        }
    }

    /// Receive blocks from one link until it closes.
    fn receive(&self, link: Link) {
        let Link { id, mut reader, writer: _writer } = link;
        let mut expander = zstd::bulk::Decompressor::default();
        let mut stored = Vec::new();
        loop {
            let mut raw = [0; BlockHeader::SIZE];
            let read = reader.read_exact(&mut raw).and_then(|()| {
                let header = BlockHeader::decode(&raw)
                    .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid block header"))?;
                stored.resize(header.stored as usize, 0);
                reader.read_exact(&mut stored)?;
                Ok(header)
            });
            let header = match read {
                Ok(header) => header,
                Err(error) => {
                    // The source sends whatever was lost over another link.
                    debug!("link {id} ended: {error}");
                    let _ = reader.stream().shutdown(Shutdown::Both);
                    return;
                }
            };
            let written = if header.stored < header.length {
                match expander.decompress(&stored, header.length as usize) {
                    Ok(data) if data.len() == header.length as usize => self.write(&header, data),
                    _ => fail(libc::EILSEQ, "Zstd", "Invalid compressed block"),
                }
            } else {
                self.write(&header, std::mem::take(&mut stored))
            };
            if let Err(failure) = written {
                return self.end(Err(failure));
            }
            let mut acks = self.acks.lock().unwrap();
            let count = acks.counts.entry(id).or_default();
            *count = (count.0 + 1, true);
        }
    }

    fn start_file(&self, slot: &Slot, progress: &mut Progress) -> Res<()> {
        progress.started.get_or_insert_with(Instant::now);
        if !matches!(progress.output, Destination::Waiting) {
            return Ok(());
        }
        self.open.lock().unwrap().insert(slot.item.entry.seq as u32);
        if self.config.very_verbose {
            say("Sink", format_args!("Creating {}", slot.item.path.display()));
        }
        let mut options = OpenOptions::new();
        plat::create_mode(options.write(true), 0o600);
        if slot.part != slot.item.path && progress.extents.total() == 0 {
            // Fails if two names are the same to this filesystem.
            options.create_new(true);
        }
        match options.open(&slot.part) {
            Ok(file) => progress.output = Destination::File(Arc::new(file)),
            Err(error) => return io_fail(&error, "Sink", format_args!("opening {}", slot.item.path.display())),
        }
        Ok(())
    }

    /// Put a block in its file, and finish the file if it was the last one.
    /// Blocks that arrive twice do no harm.
    fn write(&self, header: &BlockHeader, data: Vec<u8>) -> Res<()> {
        let Some(slot) = self.slot(header.seq) else {
            return fail(1, "Sink", format_args!("Received data for unknown file {}", header.seq));
        };
        let (start, end) = (header.offset, header.offset + u64::from(header.length));
        let mut progress = slot.progress.lock().unwrap();
        if progress.done || self.stopped() {
            return Ok(());
        }
        if progress.size.is_some_and(|size| end > size) {
            return fail(1, "Sink", format_args!("Received data past the end of {}", slot.item.path.display()));
        }
        self.start_file(slot, &mut progress)?;
        if let Destination::File(file) = &progress.output {
            let file = file.clone();
            progress.writers += 1;
            drop(progress);
            let result = plat::write_all_at(&file, &data, start);
            drop(file);
            progress = slot.progress.lock().unwrap();
            progress.writers -= 1;
            if let Err(error) = result {
                return io_fail(&error, "Write", format_args!("writing {}", slot.item.path.display()));
            }
        }
        let added = progress.extents.insert(start, end);
        progress.received += added;
        self.counts.written.fetch_add(added as i64, Ordering::Relaxed);
        if added > 0 {
            self.counts.packed.fetch_add(header.stored.into(), Ordering::Relaxed);
        }
        if let Destination::Ordered { output: Some(output), next, held } = &mut progress.output {
            if start >= *next {
                held.entry(start).or_insert(data);
            }
            while let Some(data) = held.remove(next) {
                output.write_stream(&data, &slot.item.path)?;
                *next += data.len() as u64;
            }
        }
        // Only a program as the source or target depends on this.
        let reached = progress.extents.prefix();
        if (self.config.pipe_in || self.config.pipe_out) && reached >= progress.reported + FLUSH_REPORT {
            progress.reported = reached;
            self.send(&[Message::Flushed { offset: reached }]);
        }
        self.finish_if_complete(slot, progress)
    }

    fn finish_if_complete(&self, slot: &Slot, mut progress: std::sync::MutexGuard<Progress>) -> Res<()> {
        if progress.done || progress.writers > 0 || !progress.is_complete() {
            return Ok(());
        }
        progress.done = true;
        let output = std::mem::replace(&mut progress.output, Destination::Waiting);
        self.finish_file(slot, output, &progress)
    }

    fn input_ended(&self, size: u64) -> Res<()> {
        // A program is always the only source.
        let Some(slot) = self.slots.get().and_then(|slots| slots.values().next()) else {
            return fail(1, "Sink", "Unexpected end of input");
        };
        let mut progress = slot.progress.lock().unwrap();
        progress.size = Some(size);
        if size == 0 {
            self.start_file(slot, &mut progress)?;
        }
        self.finish_if_complete(slot, progress)
    }

    /// Give a complete file its attributes and its final name.
    fn finish_file(&self, slot: &Slot, output: Destination, progress: &Progress) -> Res<()> {
        let (config, item) = (&self.config, &slot.item);
        let path = &item.path;
        match output {
            Destination::Waiting | Destination::Discard => {}
            Destination::Ordered { output, .. } => output.map_or(Ok(()), Output::finish_stream)?,
            Destination::File(file) => {
                // With -K the old file may have been longer.
                let closed = file.set_len(progress.size.unwrap_or(0))
                    .and_then(|()| sync(config, &slot.part, &file))
                    .and_then(|()| Arc::into_inner(file).map_or(Ok(()), sys::close));
                closed.or_else(|error| io_fail(&error, "Write", format_args!("closing {}", path.display())))?;
                let sum = self.verify(slot)?;
                set_attributes(config, self.fs, &slot.part, &item.entry, config.mode);
                if slot.part != *path {
                    if !config.force && path.symlink_metadata().is_ok() {
                        return fail(17, "Sink", format_args!("File {} already exists.", path.display()));
                    }
                    if let Err(error) = fs::rename(&slot.part, path) {
                        return io_fail(&error, "Sink", format_args!("renaming {}", slot.part.display()));
                    }
                }
                for record in [&slot.record, &item.signature].into_iter().flatten() {
                    let _ = fs::remove_file(record);
                }
                self.open.lock().unwrap().remove(&(item.entry.seq as u32));
                if let Some(sum) = sum {
                    print_sum(&sum, path)?;
                }
            }
        }
        if config.verbose {
            let seconds = progress.started.map_or(0.0, |started| started.elapsed().as_secs_f64());
            msg::line(format_args!(
                "File {} created; {} bytes at {}", path.display(), progress.received,
                msg::rate(progress.received as f64, seconds)
            ));
        }
        self.one_less();
        Ok(())
    }

    /// Check the file on disk if `-E` asks for it. Returns a sum to report.
    fn verify(&self, slot: &Slot) -> Res<Option<Vec<u8>>> {
        let Some(checks) = self.config.checks.as_ref().filter(|checks| checks.sink) else { return Ok(None) };
        let path = slot.item.path.display();
        let sum = match hash_file(&slot.part, checks.kind) {
            Ok(sum) => sum[..checks.kind.size()].to_vec(),
            Err(error) => return io_fail(&error, "Sink", format_args!("reading {path}")),
        };
        if let Some(expect) = checks.expect.as_ref().filter(|expect| **expect != sum) {
            return fail(libc::EILSEQ, "Sink", format_args!(
                "{path} target checksum {} does not match {}", hex(expect), hex(&sum)
            ));
        }
        Ok(checks.print.then_some(sum))
    }

    fn report_sum(&self, seq: u32, sum: &Sum) -> Res<()> {
        let (Some(slot), Some(checks)) = (self.slot(seq), &self.config.checks) else {
            return fail(1, "Sink", "Unexpected checksum");
        };
        print_sum(&sum[..checks.kind.size()], &slot.item.path)?;
        self.one_less();
        Ok(())
    }

    /// Confirm blocks, remember progress, and notice a silent source.
    fn keep_house(&self) {
        let mut saved = Instant::now();
        while !self.stopped() {
            thread::sleep(ACK_INTERVAL);
            let news: Vec<(u32, u64)> = {
                let mut acks = self.acks.lock().unwrap();
                acks.counts.iter_mut().filter(|(_, (_, new))| *new).map(|(id, (count, new))| {
                    *new = false;
                    (*id, *count)
                }).collect()
            };
            if !news.is_empty() {
                self.send(&[Message::Acks(news)]);
            }
            if self.config.append && saved.elapsed() > SAVE_INTERVAL {
                saved = Instant::now();
                self.save_records();
            }
            if Duration::from_micros(self.now().saturating_sub(self.heard.load(Ordering::Relaxed))) > SILENCE_LIMIT {
                self.end(fail(PEER_GONE, "Sink", "The other side has stopped responding."));
            }
        }
    }

    fn save_records(&self) {
        let open: Vec<u32> = self.open.lock().unwrap().iter().copied().collect();
        for slot in open.into_iter().filter_map(|seq| self.slot(seq)) {
            // Do not wait for a lock, because this also runs while exiting.
            let Ok(progress) = slot.progress.try_lock() else { continue };
            let Some(record) = slot.record.as_ref().filter(|_| !progress.done) else { continue };
            let mut text = identity(&slot.item.entry);
            for (start, end) in progress.extents.iter() {
                text += &format!("\n{start} {end}");
            }
            let new = record.with_extension("new");
            if let Err(error) = fs::write(&new, text + "\n").and_then(|()| fs::rename(&new, record)) {
                say("Sink", format_args!("{} saving {}", msg::describe(&error), record.display()));
            }
        }
    }

    /// Remove incomplete files, unless they are wanted for another try.
    fn clean_up(&self) {
        if self.config.append {
            return self.save_records();
        }
        if self.config.keep || self.config.truncate_only {
            return;
        }
        for slot in self.open.lock().unwrap().iter().filter_map(|&seq| self.slot(seq)) {
            let _ = fs::remove_file(&slot.part);
        }
    }
}

impl Progress {
    fn is_complete(&self) -> bool {
        self.size.is_some_and(|size| self.extents.prefix() >= size)
    }
}

/// Tell the control process about a checksum.
fn print_sum(sum: &[u8], path: &Path) -> Res<()> {
    let mut line = format!("200 cks: {} ", hex(sum)).into_bytes();
    line.extend(path.as_os_str().as_bytes());
    line.push(b'\n');
    let mut out = io::stdout().lock();
    out.write_all(&line).and_then(|()| out.flush())
        .or_else(|error| io_fail(&error, "Sink", format_args!("reporting {}", show(&line).trim_end())))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn part_names_fit_the_filesystem() {
        assert_eq!(part_path(Path::new("/a/b")), Path::new("/a/b.bbcp-part"));
        let long = part_path(&Path::new("/a").join("x".repeat(250)));
        assert!(long.file_name().unwrap().len() < 60 && long.parent() == Some(Path::new("/a")));
        assert_ne!(long, part_path(&Path::new("/a").join("y".repeat(250))));
    }
}
