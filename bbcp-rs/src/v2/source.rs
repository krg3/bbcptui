//! The source side of protocol 2.
//!
//! Worker threads read and compress blocks into a shared queue. One thread per
//! link takes blocks from it. A monitor watches what the sink confirms and
//! adjusts the number of links in use, the block size, and the compression.

use std::collections::{BTreeMap, VecDeque};
use std::fs::File;
use std::io::{self, Read};
use std::net::Shutdown;
use std::sync::atomic::{AtomicI32, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::checksum::{hex, Hasher};
use crate::config::Config;
use crate::debug;
use crate::fsys::{os_path, Fs};
use crate::link::PEER_GONE;
use crate::msg::{self, fail, io_fail, show, Fail, Res};
use crate::program::Program;
use crate::send::Pace;
use crate::source::{parent_dirs, Item};

use super::proto::{self, BlockHeader, Message, MAX_BLOCK};
use super::secure::{Reader, Writer};
use super::tuner::Tuner;
use super::{side, Channel, Link, Opener, PING_INTERVAL, SILENCE_LIMIT};

const SMALLEST_BLOCK: usize = 64 << 10;
const FIRST_BLOCK: usize = 256 << 10;
/// Blocks read but not yet taken by a link.
const READY_LIMIT: usize = 64 << 20;
/// Small blocks are sent together up to this size.
const BATCH: usize = 256 << 10;
/// How far reading may run ahead of an output that is written in order.
const ORDERED_WINDOW: u64 = 256 << 20;
/// Bytes that may wait in a socket before its link takes more blocks.
const UNSENT_LIMIT: u32 = 128 << 10;
const HIGHEST_LEVEL: i32 = 9;
const NO_LINK_LIMIT: Duration = Duration::from_secs(45);
const LINK_WAIT: Duration = Duration::from_secs(20);

/// Part of a file that still has to be read.
#[derive(Debug, Clone, Copy)]
struct Chunk {
    seq: u32,
    offset: u64,
    length: usize,
}

/// A block ready to send, or sent and not yet confirmed.
#[derive(Clone)]
struct Packed {
    header: BlockHeader,
    /// Dropped after sending if the block can be read again.
    data: Option<Arc<Vec<u8>>>,
}

#[derive(Default)]
struct Work {
    /// Blocks whose link was lost, to be read again.
    retry: VecDeque<Chunk>,
    jobs: VecDeque<(u32, VecDeque<(u64, u64)>)>,
    /// The sink has everything up to here in an ordered output.
    flushed: u64,
}

#[derive(Default)]
struct Ready {
    blocks: VecDeque<Packed>,
    bytes: usize,
}

struct Sent {
    block: Packed,
    when: Instant,
    /// A copy went out on another link.
    repeated: bool,
}

struct LinkState {
    sent: VecDeque<Sent>,
    confirmed: u64,
    progress: Instant,
    stream: std::net::TcpStream,
}

/// The output of a program, or a named pipe.
struct Stream {
    reader: Option<Box<dyn Read + Send>>,
    program: Option<Program>,
    offset: u64,
}

#[derive(Default)]
struct Stats {
    /// Bytes the sink confirmed, as sent and as in the files.
    wire: AtomicU64,
    plain: AtomicU64,
    /// Links that have nothing to send right now.
    waiting: AtomicUsize,
    /// Shortest round trip on the control connection in microseconds. Longer
    /// ones include time spent in queues.
    round_trip: AtomicU64,
}

struct Source {
    config: Config,
    items: Vec<Option<Item>>,
    control: Mutex<Writer>,
    work: Mutex<Work>,
    more_work: Condvar,
    ready: Mutex<Ready>,
    filled: Condvar,
    drained: Condvar,
    /// Ordered by age, so that the oldest links stay in use.
    links: Mutex<BTreeMap<u32, LinkState>>,
    gate: Condvar,
    active: AtomicUsize,
    joined: AtomicUsize,
    block: AtomicUsize,
    level: AtomicI32,
    stats: Stats,
    files: Mutex<VecDeque<(u32, Arc<File>)>>,
    stream: Mutex<Option<Stream>>,
    pace: Mutex<Pace>,
    outcome: Mutex<Option<Res<()>>>,
    ended: Condvar,
    started: Instant,
    heard: AtomicU64,
}

type Task = Box<dyn FnOnce(&Arc<Source>) + Send>;

fn lost(error: &io::Error) -> Fail {
    debug!("control connection: {error}");
    Fail(PEER_GONE)
}

pub fn run(config: &Config, channel: Channel, items: Res<Vec<Item>>) -> Res<()> {
    let Channel { mut writer, reader, joined, opener, round_trip, early } = channel;
    let items = match items {
        Ok(items) => items,
        Err(failure) => {
            let _ = proto::send(&mut writer, &[Message::EntriesEnd { code: failure.0 }]);
            linger(&writer);
            return Err(failure);
        }
    };
    let mut messages = Vec::new();
    for item in parent_dirs(config).iter().chain(&items) {
        match messages.last_mut() {
            Some(Message::Entries(entries)) if entries.len() < 1000 => entries.push(item.entry.clone()),
            _ => messages.push(Message::Entries(vec![item.entry.clone()])),
        }
    }
    messages.push(Message::EntriesEnd { code: 0 });

    // The list is indexed by sequence number, which skips omitted directories.
    let mut slots: Vec<Option<Item>> = Vec::new();
    for item in items {
        let at = item.entry.seq as usize;
        if slots.len() <= at {
            slots.resize_with(at + 1, || None);
        }
        slots[at] = Some(item);
    }
    let workers = thread::available_parallelism().map_or(2, |count| count.get().clamp(2, 8));
    let source = Arc::new(Source {
        items: slots,
        control: Mutex::new(writer),
        work: Mutex::default(),
        more_work: Condvar::new(),
        ready: Mutex::default(),
        filled: Condvar::new(),
        drained: Condvar::new(),
        links: Mutex::default(),
        gate: Condvar::new(),
        active: AtomicUsize::new(1),
        joined: AtomicUsize::new(0),
        block: AtomicUsize::new(FIRST_BLOCK),
        level: AtomicI32::new(config.compression as i32),
        // The handshake took about a round trip. Pings measure it better later.
        stats: Stats { round_trip: AtomicU64::new(round_trip.as_micros() as u64), ..Stats::default() },
        files: Mutex::default(),
        stream: Mutex::new(None),
        pace: Mutex::new(Pace::new(config.rate_limit)),
        outcome: Mutex::new(None),
        ended: Condvar::new(),
        started: Instant::now(),
        heard: AtomicU64::new(0),
        config: config.clone(),
    });

    // None of these threads is waited for. The agent exits when `run` returns.
    let spawn = |run: Task| {
        let source = source.clone();
        thread::spawn(move || run(&source));
    };
    spawn(Box::new(move |source| source.listen(reader)));
    spawn(Box::new(move |source| {
        for link in joined {
            let source = source.clone();
            thread::spawn(move || source.feed(link));
        }
    }));
    spawn(Box::new(move |source| {
        if let Err(error) = proto::send(&mut source.control.lock().unwrap(), &messages) {
            source.end(Err(lost(&error)));
        }
    }));
    for _ in 0..workers {
        spawn(Box::new(|source| {
            if let Err(failure) = source.pack() {
                source.end(Err(failure));
            }
        }));
    }
    spawn(Box::new(move |source| source.monitor(opener, early)));

    let result = source.wait();
    if let Err(Fail(code)) = result {
        if code != PEER_GONE {
            let mut control = source.control.lock().unwrap();
            let _ = proto::send(&mut control, &[Message::Finish { code }]);
            linger(&control);
        }
    }
    result
}

fn most_links(config: &Config) -> usize {
    super::route::most_streams(config.offer.as_ref().map_or(config.most_streams, |offer| offer.most_streams))
}

/// Let the peer read the last message before this process exits.
pub fn linger(writer: &Writer) {
    let stream = writer.stream();
    let _ = stream.shutdown(Shutdown::Write);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
    let deadline = Instant::now() + Duration::from_secs(3);
    let mut unused = [0; 4096];
    let mut stream = stream;
    while Instant::now() < deadline && matches!(stream.read(&mut unused), Ok(1..)) {}
}

impl Source {
    fn end(&self, result: Res<()>) {
        let mut outcome = self.outcome.lock().unwrap();
        if outcome.is_none() {
            *outcome = Some(result);
            self.ended.notify_all();
        }
    }

    fn wait(&self) -> Res<()> {
        let mut outcome = self.outcome.lock().unwrap();
        loop {
            if let Some(result) = *outcome {
                return result;
            }
            outcome = self.ended.wait(outcome).unwrap();
        }
    }

    fn send(&self, message: Message) {
        if let Err(error) = proto::send(&mut self.control.lock().unwrap(), &[message]) {
            self.end(Err(lost(&error)));
        }
    }

    fn now(&self) -> u64 {
        self.started.elapsed().as_micros() as u64
    }

    fn item(&self, seq: u32) -> Option<&Item> {
        self.items.get(seq as usize)?.as_ref()
    }

    /// Handle messages from the sink.
    fn listen(self: &Arc<Self>, mut reader: Reader) {
        loop {
            let message = match Message::read(&mut reader) {
                Ok(message) => message,
                Err(error) => return self.end(Err(lost(&error))),
            };
            self.heard.store(self.now(), Ordering::Relaxed);
            match message {
                Message::Want { seq, extents } => {
                    if self.item(seq).is_none_or(|item| !matches!(item.entry.kind, b'f' | b'p')) {
                        return self.end(fail(2, "Source", format_args!("file {seq} not found.")));
                    }
                    if self.config.checks.as_ref().is_some_and(|checks| checks.source) {
                        let source = self.clone();
                        thread::spawn(move || if let Err(failure) = source.checksum(seq) {
                            source.end(Err(failure));
                        });
                    }
                    if !extents.is_empty() {
                        self.work.lock().unwrap().jobs.push_back((seq, extents.into()));
                        self.more_work.notify_all();
                    }
                }
                Message::Acks(counts) => self.confirm(&counts),
                Message::Flushed { offset } => {
                    let mut work = self.work.lock().unwrap();
                    work.flushed = work.flushed.max(offset);
                    self.more_work.notify_all();
                }
                Message::Pong(sent) => {
                    self.stats.round_trip.fetch_min(self.now().saturating_sub(sent), Ordering::Relaxed);
                }
                Message::Ping(value) => self.send(Message::Pong(value)),
                Message::Finish { code: 0 } => return self.end(Ok(())),
                Message::Finish { code } => return self.end(Err(Fail(code))),
                other => return self.end(fail(1, "Source", format_args!("Unexpected message {other:?}"))),
            }
        }
    }

    fn confirm(&self, counts: &[(u32, u64)]) {
        let mut links = self.links.lock().unwrap();
        for (id, count) in counts {
            let Some(link) = links.get_mut(id) else { continue };
            while link.confirmed < *count {
                let Some(sent) = link.sent.pop_front() else { break };
                link.confirmed += 1;
                link.progress = Instant::now();
                self.stats.wire.fetch_add(u64::from(sent.block.header.stored), Ordering::Relaxed);
                self.stats.plain.fetch_add(u64::from(sent.block.header.length), Ordering::Relaxed);
            }
        }
    }

    fn checksum(&self, seq: u32) -> Res<()> {
        let (Some(checks), Some(item)) = (&self.config.checks, self.item(seq)) else { return Ok(()) };
        let sum = hash_file(os_path(&item.path), checks.kind)
            .or_else(|error| io_fail(&error, "Read", format_args!("reading {}", show(&item.path))))?;
        let found = &sum[..checks.kind.size()];
        if let Some(expect) = checks.expect.as_ref().filter(|expect| expect.as_slice() != found) {
            return fail(libc::EILSEQ, "Read", format_args!(
                "{} source checksum {} does not match {}", show(&item.path), hex(expect), hex(found)
            ));
        }
        if checks.send() {
            self.send(Message::FileSum { seq, sum });
        }
        Ok(())
    }

    /// Choose the next part to read. Waits until there is one.
    fn next_chunk(&self) -> Chunk {
        let mut work = self.work.lock().unwrap();
        loop {
            if let Some(chunk) = work.retry.pop_front() {
                return chunk;
            }
            let flushed = work.flushed;
            let size = self.block.load(Ordering::Relaxed) as u64;
            if let Some((seq, extents)) = work.jobs.front_mut() {
                let seq = *seq;
                let (offset, left) = *extents.front().expect("finished jobs are removed");
                if !self.config.pipe_out || offset < flushed + ORDERED_WINDOW {
                    let length = left.min(size);
                    if length == left {
                        extents.pop_front();
                    } else {
                        extents[0] = (offset + length, left - length);
                    }
                    if extents.is_empty() {
                        work.jobs.pop_front();
                    }
                    return Chunk { seq, offset, length: length as usize };
                }
            }
            work = self.more_work.wait(work).unwrap();
        }
    }

    fn has_work(&self) -> bool {
        let work = self.work.lock().unwrap();
        !work.jobs.is_empty() || !work.retry.is_empty() || !self.ready.lock().unwrap().blocks.is_empty()
    }

    fn open(&self, seq: u32, item: &Item) -> Res<Arc<File>> {
        let mut files = self.files.lock().unwrap();
        if let Some((_, file)) = files.iter().find(|(open, _)| *open == seq) {
            return Ok(file.clone());
        }
        let name = show(&item.path);
        let file = match File::open(os_path(&item.path)) {
            Ok(file) => Arc::new(file),
            Err(error) => return io_fail(&error, "SendFile", format_args!("opening {name}")),
        };
        self.check_size(&file, item)?;
        crate::sys::advise_sequential(&file);
        files.push_back((seq, file.clone()));
        if files.len() > 32 {
            files.pop_front();
        }
        Ok(file)
    }

    fn check_size(&self, file: &File, item: &Item) -> Res<()> {
        match file.metadata() {
            Ok(data) if data.len() == item.entry.size as u64 => Ok(()),
            Ok(_) => fail(29, "Read", format_args!("{} changed size during the copy", show(&item.path))),
            Err(error) => io_fail(&error, "Read", format_args!("stat {}", show(&item.path))),
        }
    }

    /// Read, compress, and queue blocks until the process ends.
    fn pack(&self) -> Res<()> {
        let streaming = self.config.pipe_in;
        // Data that does not compress is passed over for a while.
        let (mut skip, mut penalty) = (0, 0);
        let mut compressor = zstd::bulk::Compressor::default();
        let mut level = 0;
        loop {
            let chunk = if streaming { None } else { Some(self.next_chunk()) };
            let (seq, offset, data) = match chunk {
                Some(chunk) => (chunk.seq, chunk.offset, self.read(&chunk)?),
                None => match self.read_stream()? {
                    Some(block) => block,
                    None => return Ok(()),
                },
            };
            let delay = self.pace.lock().unwrap().delay(data.len());
            thread::sleep(delay);

            let wanted = self.level.load(Ordering::Relaxed);
            let mut stored = None;
            if wanted > 0 && data.len() >= 256 {
                if skip > 0 {
                    skip -= 1;
                } else {
                    if wanted != level {
                        level = wanted;
                        if compressor.set_compression_level(level).is_err() {
                            return fail(1, "Zstd", format_args!("Unable to use compression level {level}"));
                        }
                    }
                    stored = compressor.compress(&data).ok().filter(|small| small.len() < data.len() / 20 * 19);
                    penalty = if stored.is_some() { 0 } else { (penalty * 2 + 1).min(63) };
                    skip = penalty;
                }
            }
            let length = data.len() as u32;
            let data = stored.unwrap_or(data);
            let header = BlockHeader { seq, offset, length, stored: data.len() as u32 };
            self.queue(Packed { header, data: Some(Arc::new(data)) });
        }
    }

    fn read(&self, chunk: &Chunk) -> Res<Vec<u8>> {
        let item = self.item(chunk.seq).expect("checked when it was requested");
        let mut data = vec![0; chunk.length];
        if item.fs == Fs::Null {
            return Ok(data);
        }
        let file = self.open(chunk.seq, item)?;
        match crate::plat::read_exact_at(&file, &mut data, chunk.offset) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => {
                return fail(29, "Read", format_args!("{} became shorter during the copy", show(&item.path)));
            }
            Err(error) => return io_fail(&error, "Read", format_args!("reading {}", show(&item.path))),
        }
        if chunk.offset + chunk.length as u64 == item.entry.size as u64 {
            self.check_size(&file, item)?;
        }
        Ok(data)
    }

    /// Read the next block from a program or named pipe. The offsets come from
    /// the order of reading. `None` means that it has ended.
    fn read_stream(&self) -> Res<Option<(u32, u64, Vec<u8>)>> {
        let seq = {
            let mut work = self.work.lock().unwrap();
            while work.jobs.is_empty() {
                work = self.more_work.wait(work).unwrap();
            }
            work.jobs[0].0
        };
        let item = self.item(seq).expect("checked when it was requested");
        let mut stream = self.stream.lock().unwrap();
        if stream.is_none() {
            *stream = Some(if item.entry.kind == b'p' {
                let file = File::open(os_path(&item.path))
                    .or_else(|error| io_fail(&error, "SendFile", format_args!("opening {}", show(&item.path))))?;
                Stream { reader: Some(Box::new(file)), program: None, offset: 0 }
            } else {
                let mut program = Program::start(&item.path, false)?;
                let output = program.child.stdout.take().expect("stdout is piped");
                Stream { reader: Some(Box::new(output)), program: Some(program), offset: 0 }
            });
        }
        let stream = stream.as_mut().expect("opened above");
        let Some(reader) = &mut stream.reader else { return Ok(None) };
        {
            let mut work = self.work.lock().unwrap();
            while stream.offset >= work.flushed + ORDERED_WINDOW {
                work = self.more_work.wait(work).unwrap();
            }
        }
        let size = self.block.load(Ordering::Relaxed);
        let mut data = Vec::with_capacity(size);
        if let Err(error) = Read::take(&mut *reader, size as u64).read_to_end(&mut data) {
            return io_fail(&error, "Read", format_args!("reading {}", show(&item.path)));
        }
        let offset = stream.offset;
        stream.offset += data.len() as u64;
        if data.len() < size {
            stream.reader = None;
            if let Some(program) = &mut stream.program {
                // Its exit code decides whether the data can be trusted.
                program.finish()?;
            }
            self.work.lock().unwrap().jobs.clear();
            self.send(Message::InputEnd { size: stream.offset });
        }
        Ok((!data.is_empty()).then_some((seq, offset, data)))
    }

    fn queue(&self, block: Packed) {
        let mut ready = self.ready.lock().unwrap();
        while ready.bytes >= READY_LIMIT {
            ready = self.drained.wait(ready).unwrap();
        }
        ready.bytes += block.header.stored as usize;
        ready.blocks.push_back(block);
        self.filled.notify_one();
    }

    /// Take up to a batch of blocks for a link.
    fn take(&self) -> Vec<Packed> {
        let mut ready = self.ready.lock().unwrap();
        if ready.blocks.is_empty() {
            self.stats.waiting.fetch_add(1, Ordering::Relaxed);
            while ready.blocks.is_empty() {
                ready = self.filled.wait(ready).unwrap();
            }
            self.stats.waiting.fetch_sub(1, Ordering::Relaxed);
        }
        let (mut batch, mut bytes) = (Vec::new(), 0);
        while let Some(block) = ready.blocks.front() {
            let size = block.header.stored as usize;
            if !batch.is_empty() && bytes + size > BATCH {
                break;
            }
            bytes += size;
            batch.extend(ready.blocks.pop_front());
        }
        ready.bytes -= bytes;
        drop(ready);
        self.drained.notify_all();
        batch
    }

    /// Send blocks over one link until it fails.
    fn feed(&self, link: Link) {
        let Link { id, mut writer, reader } = link;
        let Ok(stream) = reader.stream().try_clone() else { return };
        crate::sys::limit_unsent(writer.stream(), UNSENT_LIMIT);
        let state = LinkState { sent: VecDeque::new(), confirmed: 0, progress: Instant::now(), stream };
        self.links.lock().unwrap().insert(id, state);
        self.joined.fetch_add(1, Ordering::SeqCst);
        loop {
            {
                // Links beyond the active number stay open but idle.
                let mut links = self.links.lock().unwrap();
                loop {
                    let Some(rank) = links.keys().position(|&other| other == id) else { return };
                    if rank < self.active.load(Ordering::SeqCst) {
                        break;
                    }
                    links = self.gate.wait(links).unwrap();
                }
            }
            // Let a faster link have the next blocks if this one is behind.
            crate::sys::wait_writable(writer.stream());
            let batch = self.take();
            {
                let mut links = self.links.lock().unwrap();
                let Some(state) = links.get_mut(&id) else {
                    drop(links);
                    self.repeat(batch);
                    return;
                };
                if state.sent.is_empty() {
                    state.progress = Instant::now();
                }
                state.sent.extend(batch.iter().map(|block| Sent {
                    // A program's output cannot be read again.
                    block: Packed { header: block.header, data: block.data.clone().filter(|_| self.config.pipe_in) },
                    when: Instant::now(),
                    repeated: false,
                }));
            }
            let headers: Vec<_> = batch.iter().map(|block| block.header.encode()).collect();
            let parts: Vec<&[u8]> = headers.iter().zip(&batch)
                .flat_map(|(header, block)| [header.as_slice(), block.data.as_ref().expect("not sent yet")])
                .collect();
            if let Err(error) = writer.send(&parts) {
                debug!("link {id} failed: {error}");
                return self.drop_link(id);
            }
        }
    }

    /// Give up on a link and send its unconfirmed blocks over others.
    fn drop_link(&self, id: u32) {
        let Some(state) = self.links.lock().unwrap().remove(&id) else { return };
        let _ = state.stream.shutdown(Shutdown::Both);
        self.gate.notify_all();
        self.repeat(state.sent.into_iter().map(|sent| sent.block).collect());
    }

    fn repeat(&self, blocks: Vec<Packed>) {
        for block in blocks.into_iter().rev() {
            let header = block.header;
            if block.data.is_some() {
                let mut ready = self.ready.lock().unwrap();
                ready.bytes += header.stored as usize;
                ready.blocks.push_front(block);
            } else {
                let chunk = Chunk { seq: header.seq, offset: header.offset, length: header.length as usize };
                self.work.lock().unwrap().retry.push_front(chunk);
            }
        }
        self.filled.notify_all();
        self.more_work.notify_all();
    }

    /// Replace links that have stalled, and hurry the last blocks along.
    fn check_links(&self, nothing_left: bool) {
        let round_trip = self.round_trip().unwrap_or_default();
        let stalled = Duration::from_secs(10).max(round_trip * 20);
        let late = Duration::from_millis(1500).max(round_trip * 4);
        let (mut dead, mut again) = (Vec::new(), Vec::new());
        {
            let mut links = self.links.lock().unwrap();
            for (id, link) in links.iter_mut() {
                if !link.sent.is_empty() && link.progress.elapsed() > stalled {
                    dead.push(*id);
                } else if nothing_left {
                    for sent in link.sent.iter_mut().filter(|sent| !sent.repeated && sent.when.elapsed() > late) {
                        sent.repeated = true;
                        again.push(sent.block.clone());
                    }
                }
            }
        }
        for id in dead {
            debug!("link {id} stalled");
            self.drop_link(id);
        }
        if !again.is_empty() {
            debug!("sending {} late blocks again", again.len());
            self.repeat(again);
        }
    }

    /// `early` streams were opened without being asked, when the control
    /// connection was made.
    fn monitor(&self, opener: Option<Opener>, early: usize) {
        let limit = (self.config.time_limit > 0).then(|| Duration::from_secs(self.config.time_limit));
        self.send(Message::Ping(self.now()));
        let round_trip = self.round_trip().unwrap_or_default();
        // The longer the path, the more each lost packet slows a stream.
        let first = match round_trip.as_millis() {
            0..20 => 8,
            20..80 => 16,
            _ => 32,
        };
        let mut tuner = Tuner::new(first, most_links(&self.config));
        self.active.store(tuner.streams(), Ordering::SeqCst);
        debug!("round trip {round_trip:?}, starting with {} links", tuner.streams());
        // When each link that was asked for was asked for. An older peer
        // opens none by itself, so those it should have opened are asked for
        // again soon.
        let asked = if opener.is_some() {
            Instant::now()
        } else {
            let grace = (round_trip * 4).max(Duration::from_secs(1));
            Instant::now().checked_sub(LINK_WAIT.saturating_sub(grace)).unwrap_or_else(Instant::now)
        };
        let mut pending: VecDeque<Instant> = std::iter::repeat_n(asked, early).collect();
        let mut last_link = Instant::now();
        let mut last_ping = Some(Instant::now());
        let mut round = Round::start(self);
        let mut at_once = true;
        loop {
            // The first look is at once, to ask for the streams still missing.
            if !std::mem::take(&mut at_once) {
                thread::sleep(Duration::from_millis(50));
            }
            round.samples += 1;
            round.waiting += self.stats.waiting.load(Ordering::Relaxed).min(round.active);
            if limit.is_some_and(|limit| self.started.elapsed() > limit) {
                return self.end(fail(libc::ETIMEDOUT, "Limit", "Time limit exceeded"));
            }
            if last_ping.is_none_or(|last| last.elapsed() > PING_INTERVAL) {
                last_ping = Some(Instant::now());
                self.send(Message::Ping(self.now()));
            }
            if Duration::from_micros(self.now().saturating_sub(self.heard.load(Ordering::Relaxed))) > SILENCE_LIMIT {
                return self.end(fail(PEER_GONE, "Source", "The other side has stopped responding."));
            }

            let busy = self.has_work();
            self.check_links(!busy);

            for _ in 0..self.joined.swap(0, Ordering::SeqCst) {
                pending.pop_front();
            }
            pending.retain(|asked| asked.elapsed() < LINK_WAIT);
            let (live, waiting) = {
                let links = self.links.lock().unwrap();
                (links.len(), links.values().any(|link| !link.sent.is_empty()))
            };
            let wanted = self.active.load(Ordering::SeqCst);
            if (busy || waiting) && live + pending.len() < wanted {
                let count = wanted - live - pending.len();
                pending.extend((0..count).map(|_| Instant::now()));
                match &opener {
                    Some(opener) => opener.open(count as u32),
                    None => self.send(Message::OpenLinks(count as u32)),
                }
            }
            if live > 0 || !(busy || waiting) {
                last_link = Instant::now();
            } else if last_link.elapsed() > NO_LINK_LIMIT {
                return self.end(fail(PEER_GONE, "Source", "Unable to open a data stream."));
            }

            // Only full rounds with data to send say anything about the link.
            if !busy || live == 0 {
                round = Round::start(self);
            } else if round.start.elapsed() > self.round_length() {
                let (rate, starved) = round.finish(self);
                round = Round::start(self);
                self.adjust(&mut tuner, rate, starved, live);
            }
        }
    }

    /// `None` until the first answer.
    fn round_trip(&self) -> Option<Duration> {
        let micros = self.stats.round_trip.load(Ordering::Relaxed);
        (micros != u64::MAX).then(|| Duration::from_micros(micros))
    }

    fn round_length(&self) -> Duration {
        let round_trip = self.round_trip().unwrap_or_default();
        (round_trip * 6).clamp(Duration::from_millis(500), Duration::from_secs(4))
    }

    fn adjust(&self, tuner: &mut Tuner, rate: f64, starved: f64, live: usize) {
        let streams = tuner.round(rate, starved);
        if streams != self.active.swap(streams, Ordering::SeqCst) {
            self.gate.notify_all();
        }
        // A block should take a link a fraction of a second, so that no block
        // holds up its file for long.
        let per_link = rate / live.min(streams).max(1) as f64;
        let block = ((per_link * 0.25) as usize).next_multiple_of(SMALLEST_BLOCK).clamp(SMALLEST_BLOCK, MAX_BLOCK);
        self.block.store(block, Ordering::Relaxed);
        let level = self.level.load(Ordering::Relaxed);
        if self.config.compression > 0 {
            // Spend more effort while the network is the bottleneck, and less
            // when the links wait for data.
            let full = self.ready.lock().unwrap().bytes > READY_LIMIT / 2;
            let next = if starved > 0.2 { level - 1 } else if full && starved < 0.02 { level + 1 } else { level };
            let highest = HIGHEST_LEVEL.max(self.config.compression as i32);
            self.level.store(next.clamp(0, highest), Ordering::Relaxed);
        }
        if self.config.very_verbose {
            msg::line(format_args!(
                "bbcp: {} {} streams of {live}, {} KiB blocks, compression {level}, {}, waiting for data {:.0}%",
                side(&self.config), streams, block >> 10, msg::rate(rate, 1.0), starved * 100.0
            ));
        }
    }
}

/// Counters at the start of a measurement.
struct Round {
    start: Instant,
    wire: u64,
    active: usize,
    samples: usize,
    /// Links found waiting for data, added up over all samples.
    waiting: usize,
}

impl Round {
    fn start(source: &Source) -> Round {
        Round {
            start: Instant::now(),
            wire: source.stats.wire.load(Ordering::Relaxed),
            active: source.active.load(Ordering::SeqCst),
            samples: 0,
            waiting: 0,
        }
    }

    /// Bytes per second, and the share of time that links had nothing to send.
    fn finish(&self, source: &Source) -> (f64, f64) {
        let seconds = self.start.elapsed().as_secs_f64();
        let wire = source.stats.wire.load(Ordering::Relaxed) - self.wire;
        (wire as f64 / seconds, self.waiting as f64 / (self.samples * self.active).max(1) as f64)
    }
}

pub fn hash_file(path: &std::path::Path, kind: crate::checksum::Kind) -> io::Result<crate::checksum::Sum> {
    let (mut file, mut hasher, mut buffer) = (File::open(path)?, Hasher::new(kind), vec![0; 1 << 20]);
    loop {
        match file.read(&mut buffer)? {
            0 => return Ok(hasher.finish()),
            read => hasher.update(&buffer[..read]),
        }
    }
}
